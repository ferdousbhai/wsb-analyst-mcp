import heapq
import logging
import os
import re
import time
from collections.abc import Sequence

import asyncpraw
import httpx2
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

CACHE_TTL = 300  # Cache time-to-live in seconds (5 minutes)
CACHE: dict[str, tuple[float, dict]] = {}  # key -> (expiry, value)
DEFAULT_EXCLUDED_FLAIRS = ("Meme", "Shitpost", "Gain", "Loss")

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

async def get_reddit_client():
    try:
        client_id = os.environ.get("REDDIT_CLIENT_ID")
        client_secret = os.environ.get("REDDIT_CLIENT_SECRET")

        if not client_id or not client_secret:
            logger.error("Reddit API credentials not found in environment variables")
            return None

        return asyncpraw.Reddit(
            client_id=client_id,
            client_secret=client_secret,
            user_agent="WSBAnalyzer/1.0 MCP"
        )
    except Exception as e:
        logger.error(f"Error creating Reddit client: {e}")
        return None

def is_valid_external_link(url: str) -> bool:
    excluded_domains = [
        "reddit.com", "redd.it", "imgur.com", "gfycat.com",
        "redgifs.com", "giphy.com", "imgflip.com",
        "youtu.be", "discord.gg",
    ]
    return not any(domain in url for domain in excluded_domains)

def extract_valid_links(text: str) -> list[str]:
    if not text:
        return []
    url_pattern = re.compile(
        r'https?://(?!(?:www\.)?reddit\.com|(?:www\.)?i\.redd\.it|(?:www\.)?v\.redd\.it|(?:www\.)?imgur\.com|'
        r'(?:www\.)?preview\.redd\.it|(?:www\.)?sh\.reddit\.com|[^.]*\.reddit\.com)'
        r'[^\s)\]}"\']+',
        re.IGNORECASE
    )
    links = url_pattern.findall(text)
    return [link for link in links if is_valid_external_link(link)]

async def filter_valid_tickers(tickers: list[str]) -> list[str]:
    """Filter out invalid tickers using NASDAQ's symbol list."""
    async with httpx2.AsyncClient() as client:
        try:
            nasdaq_response = await client.get("https://www.nasdaqtrader.com/dynamic/SymDir/nasdaqlisted.txt")
            other_response = await client.get("https://www.nasdaqtrader.com/dynamic/SymDir/otherlisted.txt")
            nasdaq_response.raise_for_status()
            other_response.raise_for_status()
        except httpx2.RequestError as e:
            logger.error(f"Error fetching NASDAQ ticker lists: {e}")
            return list(set(ticker.upper() for ticker in tickers))
        except httpx2.HTTPStatusError as e:
             logger.error(f"Error fetching NASDAQ ticker lists (status {e.response.status_code}): {e}")
             return list(set(ticker.upper() for ticker in tickers))

    # Skip each list's header and footer line
    valid_symbols = {
        line.split('|')[0]
        for resp in (nasdaq_response, other_response)
        for line in resp.text.splitlines()[1:-1]
    }

    unique_tickers = set(ticker.upper() for ticker in tickers)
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
    ctx: Context = None,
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

        reddit = await get_reddit_client()
        if not reddit:
            return {"error": "Unable to connect to Reddit API. Check your credentials."}

        try:
            # Fetch posts
            if ctx:
                await ctx.report_progress(1, 2)

            subreddit = await reddit.subreddit("wallstreetbets")
            # Pass scan_limit (None paginates the full hot listing up to Reddit's listing ceiling)
            hot_posts = subreddit.hot(limit=scan_limit)

            excluded_flair_set = set(excluded_flairs)
            top_posts_heap: list[tuple[int, int, dict]] = []  # Min-heap of (score, -scan_order, post_dict)
            scanned_posts = 0
            matched_posts = 0

            async for post in hot_posts:
                scanned_posts += 1
                if (
                    post.score >= min_score
                    and post.num_comments >= min_comments
                    and (post.link_flair_text or "") not in excluded_flair_set
                ):
                    matched_posts += 1
                    post_data = {
                        "id": post.id,
                        "url": f"https://www.reddit.com{post.permalink}",
                        "title": post.title,
                        "selftext": post.selftext,
                        "score": post.score,
                        "num_comments": post.num_comments,
                        "upvote_ratio": post.upvote_ratio,
                        "link_flair_text": post.link_flair_text or "",
                        "created_utc": post.created_utc
                    }

                    # Negative scan index breaks score ties in favor of earlier hot-ranked posts
                    # and avoids comparing post dicts in heapq.
                    entry = (post.score, -scanned_posts, post_data)
                    if len(top_posts_heap) < limit:
                        heapq.heappush(top_posts_heap, entry)
                    elif entry[:2] > top_posts_heap[0][:2]:
                        heapq.heapreplace(top_posts_heap, entry)

            scan_truncated = scan_limit is not None and scanned_posts >= scan_limit
            if scan_truncated:
                # AsyncPRAW's ListingGenerator marks _exhausted=True when Reddit returns no `after`
                # cursor; if all buffered items were also consumed, the listing ended right at scan_limit.
                listing = getattr(hot_posts, "_listing", None)
                list_index = getattr(hot_posts, "_list_index", None)
                if (
                    getattr(hot_posts, "_exhausted", None) is True
                    and listing is not None
                    and list_index is not None
                    and list_index >= len(listing)
                ):
                    scan_truncated = False

            top_posts = [
                item[2]
                for item in sorted(top_posts_heap, key=lambda item: (item[0], item[1]), reverse=True)
            ]

            logger.info(
                f"Scanned {scanned_posts} posts, matched {matched_posts}, selected top {len(top_posts)} posts"
            )

            if ctx:
                await ctx.report_progress(2, 2)

            result = {
                "count": len(top_posts),
                "matched_posts": matched_posts,
                "scanned_posts": scanned_posts,
                "scan_truncated": scan_truncated,
                "posts": top_posts
            }

            cache_put(cache_key, result)

            return result
        finally:
            await reddit.close()
    except Exception as e:
        logger.error(f"Error in find_top_posts: {e}")
        return {"error": f"Failed to fetch posts: {e}"}

@mcp.tool()
async def fetch_post_details(
    post_id: str,
    comment_limit: int | None = None,
    ctx: Context = None,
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
    if comment_limit is not None and comment_limit < 0:
        return {"error": "comment_limit must be non-negative"}

    cache_key = f"fetch_post_details:{post_id}:{comment_limit}"
    if (cached := cache_get(cache_key)) is not None:
        return cached

    try:
        if ctx:
            await ctx.report_progress(0, 3)

        reddit = await get_reddit_client()
        if not reddit:
            return {"error": "Unable to connect to Reddit API. Check your credentials."}

        try:
            if ctx:
                await ctx.report_progress(1, 3)

            submission = await reddit.submission(id=post_id)

            # Load comments without extra MoreComments expansion requests
            if ctx:
                await ctx.report_progress(2, 3)

            unreplaced_more = await submission.comments.replace_more(limit=0)
            comments = submission.comments.list()
            loaded_comments = len(comments)
            raw_num_comments = getattr(submission, "num_comments", None)
            total_comments = raw_num_comments if isinstance(raw_num_comments, int) else loaded_comments

            sorted_comments = sorted(comments, key=lambda c: c.score, reverse=True)

            # Extract links from post content
            content_links = []
            if not submission.is_self and is_valid_external_link(submission.url):
                content_links.append(submission.url)
            elif submission.is_self:
                content_links.extend(extract_valid_links(submission.selftext))

            # Extract links across all loaded comments while capping serialized comments at comment_limit
            comment_links = []
            comment_data = []
            for idx, comment in enumerate(sorted_comments):
                try:
                    links_in_comment = extract_valid_links(comment.body)
                    if links_in_comment:
                        comment_links.extend(links_in_comment)

                    if comment_limit is None or idx < comment_limit:
                        author_name = comment.author.name if comment.author else "[deleted]"
                        comment_data.append({
                            "content": comment.body,
                            "score": comment.score,
                            "author": author_name
                        })
                except Exception as e:
                    logger.warning(f"Error processing comment: {e}")

            all_links = sorted(set(content_links + comment_links))

            returned_limit = loaded_comments if comment_limit is None else min(loaded_comments, comment_limit)
            has_unreplaced_more = isinstance(unreplaced_more, (list, tuple)) and len(unreplaced_more) > 0
            comments_truncated = (
                returned_limit < loaded_comments
                or loaded_comments < total_comments
                or has_unreplaced_more
            )

            result = {
                "post_id": post_id,
                "url": f"https://www.reddit.com{submission.permalink}",
                "title": submission.title,
                "selftext": submission.selftext if submission.is_self else "",
                "upvote_ratio": submission.upvote_ratio,
                "score": submission.score,
                "link_flair_text": submission.link_flair_text or "",
                "top_comments": comment_data,
                "loaded_comments": loaded_comments,
                "total_comments": total_comments,
                "comments_truncated": comments_truncated,
                "extracted_links": all_links
            }

            cache_put(cache_key, result)

            if ctx:
                await ctx.report_progress(3, 3)

            return result
        finally:
            await reddit.close()
    except Exception as e:
        logger.error(f"Error in fetch_post_details: {e}")
        return {"error": f"Failed to fetch post details: {e}"}

@mcp.tool()
async def fetch_batch_post_details(
    post_ids: list[str],
    comment_limit: int | None = None,
    ctx: Context = None,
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
    ctx: Context = None,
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

async def _fetch_apewisdom_page(
    client: httpx2.AsyncClient,
    url: str,
    filter_name: str,
    page: int,
) -> dict:
    """Fetch and validate a single ApeWisdom paginated response."""
    try:
        response = await client.get(url)
        response.raise_for_status()
        payload = response.json()
    except httpx2.RequestError as e:
        logger.error(f"Error fetching ApeWisdom page {page}: {e}")
        raise ToolError(f"Failed to fetch ApeWisdom page {page} for filter '{filter_name}': {e}") from e
    except httpx2.HTTPStatusError as e:
        logger.error(f"ApeWisdom API returned error {e.response.status_code} on page {page}: {e}")
        raise ToolError(
            f"ApeWisdom API returned HTTP {e.response.status_code} on page {page} for filter '{filter_name}'"
        ) from e
    except (ValueError, TypeError) as e:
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
    if not filter or not filter.strip() or "/" in filter:
        raise ToolError("filter must be a non-empty ApeWisdom filter name")

    api_url = f"https://apewisdom.io/api/v1.0/filter/{filter}"
    logger.info(f"Fetching trending tickers from {api_url}")

    async with httpx2.AsyncClient() as client:
        first_page = await _fetch_apewisdom_page(client, api_url, filter, page=1)
        all_results = list(first_page["results"])

        raw_pages = first_page.get("pages", 1)
        if isinstance(raw_pages, bool) or not isinstance(raw_pages, int) or raw_pages < 0:
            logger.error(f"Invalid 'pages' value received from ApeWisdom API: {raw_pages!r}")
            raise ToolError(f"Invalid pagination metadata from ApeWisdom API for filter '{filter}'")

        total_pages = raw_pages
        for page in range(2, total_pages + 1):
            page_data = await _fetch_apewisdom_page(client, f"{api_url}/page/{page}", filter, page=page)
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
    ctx: Context = None,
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
