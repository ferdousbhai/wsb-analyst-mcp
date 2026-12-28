import asyncio
import base64
import heapq
import json
import logging
import os
import random
import re
import ssl
import sys
import time
from collections import deque
from collections.abc import Mapping, Sequence
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

logging.basicConfig(level=logging.INFO, stream=sys.stderr)
logger = logging.getLogger(__name__)

CACHE_TTL = 300  # Cache time-to-live in seconds (5 minutes)
CACHE: dict[str, tuple[float, dict]] = {}  # key -> (expiry, value)
DEFAULT_EXCLUDED_FLAIRS = ("Meme", "Shitpost", "Gain", "Loss")
EXCLUDED_LINK_DOMAINS = (
    "reddit.com",
    "redd.it",
    "imgur.com",
    "gfycat.com",
    "redgifs.com",
    "giphy.com",
    "imgflip.com",
    "youtu.be",
    "discord.gg",
)

USER_AGENT = "wsb-analyst-mcp/0.1.1 (MCP server; +https://github.com/ferdousbhai/wsb-analyst-mcp)"
HTTP_TIMEOUT = 16  # Seconds allowed per socket operation
MAX_RATELIMIT_WAIT = 600.0  # Reddit rate-limit window is 10 minutes
POST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,20}$")
TOOL_ERROR_TYPES = (OSError, ValueError, RuntimeError, KeyError, IndexError, TypeError)
RETRY_STATUSES = {408, 500, 502, 503, 504, 520, 522}
NASDAQ_LIST_URLS = (
    "https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt",
    "https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt",
)
REDDIT_TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
REDDIT_API_URL = "https://oauth.reddit.com"
REDDIT_PAGE_SIZE = 100  # Most posts Reddit returns per listing request
REDDIT_ATTEMPTS = 3

mcp = MCPServer("WSB Analyst")

# ---- Helper functions ----

def cache_get(key: str) -> dict | None:
    entry = CACHE.get(key)
    if entry and entry[0] > time.time():
        logger.info(f"Cache hit for {key}")
        return entry[1]
    return None

def cache_put(key: str, value: dict) -> None:
    now = time.time()
    for expired in [k for k, (expiry, _) in CACHE.items() if expiry <= now]:
        del CACHE[expired]
    CACHE[key] = (now + CACHE_TTL, value)

class _NoRedirectHandler(HTTPRedirectHandler):
    """Report redirects as HTTPError so credentials are never forwarded to another URL."""

    def redirect_request(self, *args, **kwargs):
        return None

_opener = build_opener(_NoRedirectHandler, HTTPSHandler(context=ssl.create_default_context()))

def http_fetch(
    url: str, headers: Mapping[str, str] | None = None, data: bytes | None = None
) -> tuple[bytes, Mapping[str, str]]:
    """GET a URL (or POST when data is given) and return its body and headers.

    Raises HTTPError for any non-2xx status and another OSError when the request itself fails.
    """
    request = Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with _opener.open(request, timeout=HTTP_TIMEOUT) as response:
            return response.read(), response.headers
    except HTTPError as e:
        e.close()
        raise
    except HTTPException as e:  # Malformed or cut-off response; not an OSError by itself
        raise URLError(e) from e

def is_transient(error: OSError) -> bool:
    """Whether a failed request is worth retrying: a server-side error or a dropped connection."""
    if isinstance(error, HTTPError):
        return error.code in RETRY_STATUSES
    # URLError wraps failures to connect; later ones are raised directly
    return isinstance(getattr(error, "reason", error), ConnectionError)

def flatten_comments(children: list[dict]) -> tuple[list[dict], bool]:
    """Flatten a Reddit comment tree breadth-first.

    Returns the loaded comments and whether any "more" stubs (unloaded comments) were found.
    """
    comments = []
    has_more = False
    queue = deque(children)
    while queue:
        child = queue.popleft()
        if child["kind"] == "more":
            has_more = True
            continue
        comment = child["data"]
        comments.append(comment)
        if comment.get("replies"):  # Reddit sends "" when there are no replies
            queue.extend(comment["replies"]["data"]["children"])
    return comments, has_more

def _parse_float_header(headers: Mapping[str, str], name: str, default: float) -> float:
    raw = headers.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


class RedditClient:
    """Read-only Reddit API client using the OAuth2 client_credentials grant."""

    def __init__(self, client_id: str, client_secret: str):
        credentials = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        self._basic_auth = f"Basic {credentials}"
        self._token: str | None = None
        self._resume_at = 0.0  # Monotonic time at which an exhausted rate limit resets

    async def _fetch_token(self) -> str:
        body, _ = await asyncio.to_thread(
            http_fetch,
            REDDIT_TOKEN_URL,
            {"Authorization": self._basic_auth},
            urlencode({"grant_type": "client_credentials"}).encode(),
        )
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise TypeError("Reddit OAuth2 response was not a JSON object")
        if "error" in payload:  # Reddit reports some OAuth2 errors with HTTP 200
            raise RuntimeError(f"Reddit OAuth2 error: {payload['error']}")
        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Reddit OAuth2 response missing access_token")
        return token

    async def _get(self, path: str, params: dict):
        """GET a Reddit API path as JSON, retrying transient failures and rejected tokens."""
        if (wait := self._resume_at - time.monotonic()) > 0:
            logger.warning(f"Reddit rate limit reached, waiting {wait:.0f}s")
            await asyncio.sleep(wait)

        # raw_json stops Reddit from HTML-escaping text and URLs
        url = f"{REDDIT_API_URL}/{path}?{urlencode({**params, 'raw_json': 1})}"
        for attempt in range(REDDIT_ATTEMPTS):
            try:
                if self._token is None:
                    self._token = await self._fetch_token()
                body, headers = await asyncio.to_thread(
                    http_fetch, url, {"Authorization": f"Bearer {self._token}"}
                )
                break
            except OSError as e:
                token_rejected = self._token is not None and getattr(e, "code", None) == 401
                if token_rejected:
                    self._token = None
                if attempt == REDDIT_ATTEMPTS - 1 or not (token_rejected or is_transient(e)):
                    raise
                logger.warning(f"Retrying Reddit request for {path}: {e}")
                await asyncio.sleep(2 * (attempt + random.random()))

        if _parse_float_header(headers, "x-ratelimit-remaining", 1.0) < 1:
            reset = _parse_float_header(headers, "x-ratelimit-reset", 1.0)
            self._resume_at = time.monotonic() + min(max(reset, 0.0), MAX_RATELIMIT_WAIT)
        return json.loads(body)

    async def hot_posts(self, limit: int | None) -> tuple[list[dict], bool]:
        """Return up to limit hot WSB posts (None for all) and whether the listing continues past them."""
        posts: list[dict] = []
        params: dict = {"limit": min(limit or REDDIT_PAGE_SIZE, REDDIT_PAGE_SIZE)}
        while True:
            listing = (await self._get("r/wallstreetbets/hot.json", params))["data"]
            posts.extend(child["data"] for child in listing["children"])
            after = listing.get("after")
            has_next = bool(listing["children"] and after and after != params.get("after"))
            if limit is not None and len(posts) >= limit:
                return posts[:limit], has_next or len(posts) > limit
            if not has_next:
                return posts, False
            params["after"] = after

    async def post_with_comments(self, post_id: str) -> tuple[dict, list[dict], bool]:
        """Return a post, its loaded comments, and whether Reddit left comments unloaded."""
        post_listing, comment_listing = await self._get(
            f"comments/{quote(post_id, safe='')}.json", {"limit": 2048, "sort": "confidence"}
        )
        children = post_listing["data"]["children"]
        if not children:
            raise ValueError(f"Reddit post '{post_id}' not found")
        post = children[0]["data"]
        return post, *flatten_comments(comment_listing["data"]["children"])

def get_reddit_client() -> RedditClient | None:
    client_id = os.environ.get("REDDIT_CLIENT_ID")
    client_secret = os.environ.get("REDDIT_CLIENT_SECRET")

    if not client_id or not client_secret:
        logger.error("Reddit API credentials not found in environment variables")
        return None

    return RedditClient(client_id, client_secret)

def is_valid_external_link(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    return not any(
        host == domain or host.endswith(f".{domain}")
        for domain in EXCLUDED_LINK_DOMAINS
    )

def extract_valid_links(text: str | None) -> list[str]:
    if not text:
        return []
    url_pattern = re.compile(r'https?://[^\s)\]}"\']+', re.IGNORECASE)
    links = [match.rstrip(".,;:!?") for match in url_pattern.findall(text)]
    return [link for link in links if is_valid_external_link(link)]

async def filter_valid_tickers(tickers: list[str]) -> list[str]:
    """Filter out invalid tickers using NASDAQ's symbol list."""
    unique_tickers = {ticker.upper() for ticker in tickers}
    try:
        responses = await asyncio.gather(*(asyncio.to_thread(http_fetch, url) for url in NASDAQ_LIST_URLS))
    except OSError as e:
        logger.error(f"Error fetching NASDAQ ticker lists: {e}")
        return list(unique_tickers)

    # Skip each list's header and footer line
    valid_symbols = {
        line.split('|')[0]
        for body, _ in responses
        for line in body.decode(errors="replace").splitlines()[1:-1]
    }

    return [ticker for ticker in unique_tickers if ticker in valid_symbols]

def _scan_metadata(posts_result: dict) -> dict:
    return {
        "scanned_posts": posts_result["scanned_posts"],
        "matched_posts": posts_result["matched_posts"],
        "scan_truncated": posts_result["scan_truncated"],
    }

# ---- MCP Tools ----

@mcp.tool()
async def find_top_posts(
    min_score: int = 100,
    min_comments: int = 10,
    limit: int = 10,
    excluded_flairs: Sequence[str] = DEFAULT_EXCLUDED_FLAIRS,
    scan_limit: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """
    Fetch and filter hot WSB posts based on criteria. Caches results for 5 minutes.

    By default, scans Reddit's hot listing until exhausted (up to Reddit's listing
    ceiling) unless scan_limit is provided to bound how many hot posts are scanned.

    Args:
        min_score: Minimum score (upvotes) required
        min_comments: Minimum number of comments required
        limit: Maximum number of matching posts to return (must be >= 1)
        excluded_flairs: List of post flairs to exclude. Defaults to ["Meme", "Shitpost", "Gain", "Loss"].
        scan_limit: Optional maximum number of hot posts to scan (must be >= limit when set). Defaults to None (full listing).

    Returns:
        A dictionary with filtered posts and scan metadata (count, matched_posts, scanned_posts, scan_truncated, posts)
    """
    if limit < 1:
        return {"error": "limit must be at least 1"}
    if scan_limit is not None and scan_limit < limit:
        return {"error": f"scan_limit ({scan_limit}) cannot be smaller than limit ({limit})"}

    # Sort flairs to ensure consistent key regardless of order
    excluded_flairs_tuple = tuple(sorted(excluded_flairs))
    cache_key = f"find_top_posts:{min_score}:{min_comments}:{limit}:{excluded_flairs_tuple}:{scan_limit}"
    if (cached := cache_get(cache_key)) is not None:
        return cached

    try:
        if ctx:
            await ctx.report_progress(0, 2)

        reddit = get_reddit_client()
        if not reddit:
            return {"error": "Unable to connect to Reddit API. Check your credentials."}

        if ctx:
            await ctx.report_progress(1, 2)

        hot_posts, scan_truncated = await reddit.hot_posts(scan_limit)

        excluded_flair_set = set(excluded_flairs)
        matched_posts = [
            post for post in hot_posts
            if post["score"] >= min_score
            and post["num_comments"] >= min_comments
            and (post["link_flair_text"] or "") not in excluded_flair_set
        ]

        # nlargest keeps hot-listing order between posts with equal scores
        top_posts = [
            {
                "id": post["id"],
                "url": f"https://www.reddit.com{post['permalink']}",
                "title": post["title"],
                "selftext": post["selftext"],
                "score": post["score"],
                "num_comments": post["num_comments"],
                "upvote_ratio": post["upvote_ratio"],
                "link_flair_text": post["link_flair_text"] or "",
                "created_utc": post["created_utc"]
            }
            for post in heapq.nlargest(limit, matched_posts, key=lambda post: post["score"])
        ]

        logger.info(
            f"Scanned {len(hot_posts)} posts, matched {len(matched_posts)}, selected top {len(top_posts)} posts"
        )

        if ctx:
            await ctx.report_progress(2, 2)

        result = {
            "count": len(top_posts),
            "matched_posts": len(matched_posts),
            "scanned_posts": len(hot_posts),
            "scan_truncated": scan_truncated,
            "posts": top_posts
        }

        cache_put(cache_key, result)

        return result
    except TOOL_ERROR_TYPES as e:
        logger.error(f"Error in find_top_posts: {e}")
        return {"error": f"Failed to fetch posts: {e}"}

@mcp.tool()
async def fetch_post_details(
    post_id: str,
    comment_limit: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """
    Fetch detailed information about a specific WSB post, its comments, and external links. Caches results for 5 minutes.

    Links are extracted from the post and all loaded comments even when comment_limit
    caps the returned comments list.

    Args:
        post_id: Reddit post ID
        comment_limit: Optional maximum number of top-scored comments to return. Defaults to None (all loaded comments).

    Returns:
        Detailed post data including comments, loaded_comments, total_comments, comments_truncated, and extracted links
    """
    if not post_id or not post_id.strip():
        return {"error": "post_id is required"}
    post_id = post_id.strip()
    if not POST_ID_PATTERN.fullmatch(post_id):
        return {"error": "post_id must contain only letters, digits, underscores, or hyphens"}
    if comment_limit is not None and comment_limit < 0:
        return {"error": "comment_limit must be non-negative"}

    cache_key = f"fetch_post_details:{post_id}:{comment_limit}"
    if (cached := cache_get(cache_key)) is not None:
        return cached

    try:
        if ctx:
            await ctx.report_progress(0, 3)

        reddit = get_reddit_client()
        if not reddit:
            return {"error": "Unable to connect to Reddit API. Check your credentials."}

        if ctx:
            await ctx.report_progress(1, 3)

        post, comments, has_unloaded_comments = await reddit.post_with_comments(post_id)

        if ctx:
            await ctx.report_progress(2, 3)

        loaded_comments = len(comments)
        total_comments = post.get("num_comments", loaded_comments)

        # Extract links from post content
        links = set()
        if post["is_self"]:
            links.update(extract_valid_links(post["selftext"]))
        elif is_valid_external_link(post["url"]):
            links.add(post["url"])

        # Extract links across all loaded comments, not only the ones returned
        for comment in comments:
            links.update(extract_valid_links(comment.get("body")))

        top_comments = [
            {
                "content": comment.get("body"),
                "score": comment["score"],
                "author": comment.get("author") or "[deleted]"
            }
            for comment in sorted(comments, key=lambda c: c["score"], reverse=True)[:comment_limit]
        ]

        comments_truncated = (
            len(top_comments) < loaded_comments
            or loaded_comments < total_comments
            or has_unloaded_comments
        )

        result = {
            "post_id": post_id,
            "url": f"https://www.reddit.com{post['permalink']}",
            "title": post["title"],
            "selftext": post["selftext"] if post["is_self"] else "",
            "upvote_ratio": post["upvote_ratio"],
            "score": post["score"],
            "link_flair_text": post["link_flair_text"] or "",
            "top_comments": top_comments,
            "loaded_comments": loaded_comments,
            "total_comments": total_comments,
            "comments_truncated": comments_truncated,
            "extracted_links": sorted(links)
        }

        cache_put(cache_key, result)

        if ctx:
            await ctx.report_progress(3, 3)

        return result
    except TOOL_ERROR_TYPES as e:
        logger.error(f"Error in fetch_post_details: {e}")
        return {"error": f"Failed to fetch post details: {e}"}

@mcp.tool()
async def fetch_batch_post_details(
    post_ids: list[str],
    comment_limit: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """
    Fetch details for multiple posts efficiently.

    Args:
        post_ids: List of Reddit post IDs
        comment_limit: Optional maximum number of top-scored comments to return per post. Defaults to None (all loaded comments).

    Returns:
        Dictionary with details for all requested posts
    """
    if not post_ids:
        return {"error": "No post IDs provided"}
    if comment_limit is not None and comment_limit < 0:
        return {"error": "comment_limit must be non-negative"}

    results = {}
    total = len(post_ids)

    for i, post_id in enumerate(post_ids):
        if ctx:
            await ctx.report_progress(i, total)

        detail = await fetch_post_details(post_id, comment_limit=comment_limit)
        results[post_id] = detail

    if ctx:
        await ctx.report_progress(total, total)

    return {
        "count": len(results),
        "posts": results
    }

@mcp.tool()
async def fetch_detailed_wsb_posts(
    min_score: int = 100,
    min_comments: int = 10,
    limit: int = 10,
    excluded_flairs: Sequence[str] = DEFAULT_EXCLUDED_FLAIRS,
    scan_limit: int | None = None,
    comment_limit: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """
    Fetch and filter WSB posts, then get detailed information including comments and links for each.

    Args:
        min_score: Minimum score (upvotes) required
        min_comments: Minimum number of comments required
        limit: Maximum number of matching posts to return
        excluded_flairs: List of post flairs to exclude. Defaults to ["Meme", "Shitpost", "Gain", "Loss"].
        scan_limit: Optional maximum number of hot posts to scan. Defaults to None (full listing).
        comment_limit: Optional maximum number of top-scored comments to return per post. Defaults to None (all loaded comments).

    Returns:
        A dictionary with detailed data and scan metadata for the filtered posts.
    """
    if comment_limit is not None and comment_limit < 0:
        return {"error": "comment_limit must be non-negative"}

    if ctx:
        await ctx.report_progress(0, 3)

    # Step 1: Fetch initial posts based on criteria
    posts_result = await find_top_posts(
        min_score=min_score,
        min_comments=min_comments,
        limit=limit,
        excluded_flairs=excluded_flairs,
        scan_limit=scan_limit,
        ctx=None  # Don't pass context down, manage progress here
    )

    if "error" in posts_result:
        logger.error(f"Error during initial post fetch in fetch_detailed_wsb_posts: {posts_result['error']}")
        if ctx:
            await ctx.report_progress(3, 3)
        return {"error": f"Failed during initial post fetch: {posts_result['error']}"}

    scan_meta = _scan_metadata(posts_result)

    if not posts_result["posts"]:
        logger.info("No posts found matching criteria in fetch_detailed_wsb_posts.")
        if ctx:
            await ctx.report_progress(3, 3)
        return {"count": 0, "posts": {}, **scan_meta}

    post_ids = [post["id"] for post in posts_result["posts"]]
    logger.info(f"Found {len(post_ids)} posts matching criteria, fetching details...")

    if ctx:
        await ctx.report_progress(1, 3)

    # Step 2: Fetch detailed information for the filtered posts
    # Pass the context down to fetch_batch_post_details for finer-grained progress within that step
    details_result = await fetch_batch_post_details(
        post_ids=post_ids,
        comment_limit=comment_limit,
        ctx=ctx,
    )

    # Progress reporting completion is handled within fetch_batch_post_details
    logger.info(f"Successfully fetched details for {len(details_result.get('posts', {}))} posts.")

    return {**details_result, **scan_meta}

async def _fetch_apewisdom_page(url: str, filter_name: str, page: int) -> dict:
    """Fetch and validate a single ApeWisdom paginated response."""
    try:
        body, _ = await asyncio.to_thread(http_fetch, url)
        payload = json.loads(body)
    except HTTPError as e:
        logger.error(f"ApeWisdom API returned error {e.code} on page {page}: {e}")
        raise ToolError(
            f"ApeWisdom API returned HTTP {e.code} on page {page} for filter '{filter_name}'"
        ) from e
    except OSError as e:
        logger.error(f"Error fetching ApeWisdom page {page}: {e}")
        raise ToolError(f"Failed to fetch ApeWisdom page {page} for filter '{filter_name}': {e}") from e
    except ValueError as e:
        logger.error(f"Error parsing ApeWisdom page {page}: {e}")
        raise ToolError(f"Failed to parse ApeWisdom page {page} for filter '{filter_name}': {e}") from e

    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        logger.error(f"Invalid data structure received from ApeWisdom API on page {page}.")
        raise ToolError(f"Invalid response structure from ApeWisdom API on page {page} for filter '{filter_name}'")

    return payload

@mcp.tool()
async def get_top_trending_tickers(num_stocks: int = 20, filter: str = "wallstreetbets") -> list[str]:
    """
    Fetch top trending stock tickers across all ApeWisdom pages for a filter, kept only if listed on NASDAQ or other US exchanges.

    Args:
        num_stocks: Number of top valid stocks to take by upvotes and by mentions. Defaults to 20.
        filter: ApeWisdom filter category (e.g., 'wallstreetbets', 'all'). Defaults to 'wallstreetbets'.

    Returns:
        A sorted list of valid, trending US-listed tickers.
    """
    if num_stocks < 1:
        raise ToolError("num_stocks must be at least 1")
    if (
        not filter
        or not filter.strip()
        or filter.strip() in {".", ".."}
        or any(ch in filter for ch in ("/", "\\", "\r", "\n", "\0"))
    ):
        raise ToolError("filter must be a non-empty ApeWisdom filter name")

    api_url = f"https://apewisdom.io/api/v1.0/filter/{quote(filter, safe='')}"
    logger.info(f"Fetching trending tickers from {api_url}")

    first_page = await _fetch_apewisdom_page(api_url, filter, page=1)
    all_results = list(first_page["results"])

    total_pages = first_page.get("pages", 1)
    if isinstance(total_pages, bool) or not isinstance(total_pages, int) or total_pages < 0:
        logger.error(f"Invalid 'pages' value received from ApeWisdom API: {total_pages!r}")
        raise ToolError(f"Invalid pagination metadata from ApeWisdom API for filter '{filter}'")

    for page in range(2, total_pages + 1):
        page_data = await _fetch_apewisdom_page(f"{api_url}/page/{page}", filter, page=page)
        all_results.extend(page_data["results"])

    logger.info(
        f"Successfully fetched {len(all_results)} rows across {max(total_pages, 1)} page(s) from ApeWisdom for filter '{filter}'"
    )

    # Deduplicate tickers in case rankings shift between page requests
    deduped_by_ticker: dict[str, dict] = {}
    for stock in all_results:
        if not isinstance(stock, dict):
            continue
        ticker = stock.get("ticker")
        if not isinstance(ticker, str) or not ticker.strip():
            continue
        normalized = ticker.strip().upper()
        if normalized not in deduped_by_ticker:
            deduped_by_ticker[normalized] = {**stock, "ticker": normalized}

    if not deduped_by_ticker:
        logger.info("No potential tickers found after processing ApeWisdom results.")
        return []

    # Filter against US exchange symbol lists before taking top num_stocks so non-US
    # or crypto tickers (e.g., under filter='all') do not crowd out valid stocks.
    valid_ticker_set = set(await filter_valid_tickers(list(deduped_by_ticker.keys())))
    valid_stocks = [
        stock for ticker, stock in deduped_by_ticker.items()
        if ticker in valid_ticker_set
    ]

    if not valid_stocks:
        logger.info("No valid US-listed tickers found after filtering ApeWisdom results.")
        return []

    selected_tickers: set[str] = set()
    for metric in ("upvotes", "mentions"):
        scored_stocks = [
            stock for stock in valid_stocks
            if isinstance(stock.get(metric), (int, float)) and not isinstance(stock.get(metric), bool)
        ]
        sorted_stocks = sorted(scored_stocks, key=lambda item: item[metric], reverse=True)
        for stock in sorted_stocks[:num_stocks]:
            selected_tickers.add(stock["ticker"])

    valid_tickers = sorted(selected_tickers)
    logger.info(f"Filtered down to {len(valid_tickers)} valid trending tickers.")

    return valid_tickers

@mcp.tool()
async def get_external_links(
    min_score: int = 100,
    min_comments: int = 10,
    limit: int = 10,
    excluded_flairs: Sequence[str] = DEFAULT_EXCLUDED_FLAIRS,
    scan_limit: int | None = None,
    ctx: Context | None = None,
) -> dict:
    """
    Get all external links from top WSB posts and all of their loaded comments.

    Args:
        min_score: Minimum score (upvotes) required
        min_comments: Minimum number of comments required
        limit: Maximum number of matching posts to inspect
        excluded_flairs: List of post flairs to exclude. Defaults to ["Meme", "Shitpost", "Gain", "Loss"].
        scan_limit: Optional maximum number of hot posts to scan. Defaults to None (full listing).

    Returns:
        Dictionary with all unique external links found and scan metadata
    """
    if ctx:
        await ctx.report_progress(0, 3)

    # Get filtered posts
    posts_result = await find_top_posts(
        min_score=min_score,
        min_comments=min_comments,
        limit=limit,
        excluded_flairs=excluded_flairs,
        scan_limit=scan_limit,
    )
    if "error" in posts_result:
        return {"error": posts_result["error"]}

    scan_meta = _scan_metadata(posts_result)

    if len(posts_result["posts"]) == 0:
        return {"count": 0, "links": [], **scan_meta}

    # Collect post IDs
    post_ids = [post["id"] for post in posts_result["posts"]]

    if ctx:
        await ctx.report_progress(1, 3)

    # Get details for all posts (extracts links across all loaded comments)
    details_result = await fetch_batch_post_details(post_ids)

    # Extract all links
    all_links = []
    for post_detail in details_result["posts"].values():
        if "extracted_links" in post_detail:
            all_links.extend(post_detail["extracted_links"])

    if ctx:
        await ctx.report_progress(2, 3)

    # Remove duplicates and sort
    unique_links = sorted(set(all_links))

    if ctx:
        await ctx.report_progress(3, 3)

    return {
        "count": len(unique_links),
        "links": unique_links,
        **scan_meta,
    }

# ---- MCP Prompts ----

@mcp.prompt()
def analyze_wsb_market() -> str:
    """Create a prompt for analyzing WSB market sentiment and finding opportunities."""

    return """Analyze these WallStreetBets posts to identify market opportunities and sentiment.

Use the fetch_detailed_wsb_posts tool to get the complete content of filtered posts.

First, review the data to understand what retail investors are discussing.
Then, create a market analysis report with the following sections:

1. **Title:** Witty and thematic
2. **Key Market Opportunities (2-3 bullets):** Highlight promising opportunities with specific stock tickers
3. **Analysis (3-5 paragraphs):** Synthesize findings on market trends, include bold takes (backed by evidence)
4. **Potential Options Plays (1-2 recommendations):** Suggest specific options strategies/contracts
5. **Conclusion:** Punchy summary

Guidelines:
- Be concise, witty, and data-driven
- Focus on market opportunities and catalysts
- Include specific tickers when relevant
- Be objective and analytical

Additional instructions:
- Examine external links shared in posts using the get_external_links tool
- Consider what information sources retail investors are valuing
"""

@mcp.prompt()
def find_market_movers(ticker: str = "") -> str:
    """
    Create a prompt for identifying what's moving a specific stock or the market.

    Args:
        ticker: Optional specific stock ticker to focus on
    """
    if ticker:
        prompt = f"""Analyze WallStreetBets discussions about ${ticker} to understand what's driving its price movement.

Use the find_top_posts tool to get recent posts, looking specifically for mentions of ${ticker}.
Then use fetch_post_details to get detailed content of relevant posts.

In your analysis:
1. Identify key catalysts being discussed
2. Summarize the prevailing sentiment (bullish/bearish)
3. Note any upcoming events that might impact the stock
4. List any external links being shared about this ticker
"""
    else:
        prompt = """Analyze WallStreetBets to identify which stocks are seeing unusual attention and why.

Use the find_top_posts tool to get recent popular posts.
Then use fetch_batch_post_details to gather more information.

In your analysis:
1. Identify the top 3-5 stocks being discussed most actively
2. For each, summarize the catalysts driving attention
3. Note the sentiment direction for each (bullish/bearish)
4. Highlight any unusual patterns in the discussions
"""

    return prompt

def main():
    mcp.run(transport='stdio')

# Run the server
if __name__ == "__main__":
    main()
