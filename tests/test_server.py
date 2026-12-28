import base64
import json
import threading
import unittest
from contextlib import contextmanager
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

import server

CREDENTIALS = {"REDDIT_CLIENT_ID": "id", "REDDIT_CLIENT_SECRET": "secret"}
HOT_PATH = "/r/wallstreetbets/hot.json"


def make_post(
    post_id: str,
    score: int = 200,
    num_comments: int = 20,
    flair: str | None = "DD",
    selftext: str = "",
    is_self: bool = True,
    url: str = "",
):
    return {
        "id": post_id,
        "permalink": f"/r/wallstreetbets/comments/{post_id}/title/",
        "title": f"Title {post_id}",
        "selftext": selftext,
        "is_self": is_self,
        "url": url or f"https://www.reddit.com/r/wallstreetbets/comments/{post_id}/title/",
        "score": score,
        "num_comments": num_comments,
        "upvote_ratio": 0.95,
        "link_flair_text": flair,
        "created_utc": 1700000000.0,
    }


def listing(children, after=None):
    return {"kind": "Listing", "data": {"children": children, "after": after}}


def make_comment(score: int, body: str, author: str = "trader", replies=()):
    return {
        "kind": "t1",
        "data": {
            "score": score,
            "body": body,
            "author": author,
            "replies": listing(list(replies)) if replies else "",
        },
    }


def make_more(count: int = 5):
    return {"kind": "more", "data": {"count": count, "children": []}}


def http_error(status: int, reason: str = "Error"):
    error = HTTPError("https://example.com", status, reason, Message(), None)
    error.close()
    return error


class FakeReddit:
    """Serves Reddit's OAuth2 and listing JSON in place of server.http_fetch."""

    def __init__(self, posts=(), submissions=None):
        self.posts = list(posts)
        self.submissions = submissions or {}  # post ID -> (post, comment children)
        self.token_requests = 0
        self.requests = []  # (path, query params) of each API request
        self.failures = []  # Raised in order by the next API requests
        self.headers = {}

    def __call__(self, url, headers=None, data=None):
        if url == server.REDDIT_TOKEN_URL:
            self.token_requests += 1
            return json.dumps({"access_token": f"token{self.token_requests}"}).encode(), {}

        assert headers is not None
        assert headers["Authorization"] == f"Bearer token{self.token_requests}"
        parts = urlsplit(url)
        params = {key: values[0] for key, values in parse_qs(parts.query).items()}
        self.requests.append((parts.path, params))
        if self.failures:
            raise self.failures.pop(0)

        if parts.path == HOT_PATH:
            start = int(params.get("after", 0))
            end = start + int(params["limit"])
            page = [{"kind": "t3", "data": post} for post in self.posts[start:end]]
            payload = listing(page, after=str(end) if end < len(self.posts) else None)
        else:
            post_id = parts.path.removeprefix("/comments/").removesuffix(".json")
            post, comments = self.submissions[post_id]
            payload = [listing([{"kind": "t3", "data": post}]), listing(comments)]
        return json.dumps(payload).encode(), self.headers

    @property
    def page_limits(self):
        return [params["limit"] for path, params in self.requests if path == HOT_PATH]


class FakeHTTP:
    """Maps each URL to a JSON payload, raw bytes, or exception in place of server.http_fetch."""

    def __init__(self, responses):
        self.responses = responses
        self.requested_urls = []

    def __call__(self, url, headers=None, data=None):
        self.requested_urls.append(url)
        response = self.responses[url]
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, bytes) else json.dumps(response).encode(), {}


@contextmanager
def serve(fake):
    """Answer the server's HTTP requests from a fake, with Reddit credentials set."""
    with patch.dict("os.environ", CREDENTIALS), patch.object(server, "http_fetch", fake):
        yield fake


class TestFindTopPosts(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.CACHE.clear()

    async def test_scans_past_50_by_default_and_supports_limit_over_50(self):
        posts = [make_post(f"meme_{i}", score=5000, flair="Meme") for i in range(55)]
        posts.extend(
            make_post(f"dd_{i}", score=100 + i, num_comments=25, flair="DD")
            for i in range(65)
        )
        fake_reddit = FakeReddit(posts=posts)

        with serve(fake_reddit):
            result = await server.find_top_posts(limit=60)

        self.assertEqual(fake_reddit.page_limits, ["100", "100"])
        self.assertEqual(result["count"], 60)
        self.assertEqual(result["matched_posts"], 65)
        self.assertEqual(result["scanned_posts"], 120)
        self.assertFalse(result["scan_truncated"])
        self.assertEqual(result["posts"][0]["id"], "dd_64")
        self.assertEqual(result["posts"][-1]["id"], "dd_5")

    async def test_handles_tied_scores_without_comparing_dicts(self):
        posts = [make_post(f"p{i}", score=500, num_comments=20, flair="DD") for i in range(5)]
        fake_reddit = FakeReddit(posts=posts)

        with serve(fake_reddit):
            result = await server.find_top_posts(limit=3)

        self.assertEqual([p["id"] for p in result["posts"]], ["p0", "p1", "p2"])
        self.assertEqual(result["matched_posts"], 5)

    async def test_respects_scan_limit_and_reports_truncation(self):
        posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(80)]
        fake_reddit = FakeReddit(posts=posts)

        with serve(fake_reddit):
            result = await server.find_top_posts(limit=5, scan_limit=20)

        self.assertEqual(fake_reddit.page_limits, ["20"])
        self.assertEqual(result["scanned_posts"], 20)
        self.assertTrue(result["scan_truncated"])
        self.assertEqual(result["posts"][0]["id"], "p19")

    async def test_not_truncated_when_listing_ends_within_or_at_scan_limit(self):
        posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(15)]
        fake_reddit_short = FakeReddit(posts=posts)

        with serve(fake_reddit_short):
            short_result = await server.find_top_posts(limit=5, scan_limit=20)
        self.assertEqual(short_result["scanned_posts"], 15)
        self.assertFalse(short_result["scan_truncated"])

        server.CACHE.clear()
        exact_posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(20)]
        fake_reddit_exact = FakeReddit(posts=exact_posts)

        with serve(fake_reddit_exact):
            exact_result = await server.find_top_posts(limit=5, scan_limit=20)
        self.assertEqual(exact_result["scanned_posts"], 20)
        self.assertFalse(exact_result["scan_truncated"])

    async def test_cache_key_separates_scan_limit_values(self):
        posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(60)]

        with serve(FakeReddit(posts=posts)) as fake_reddit:
            limited = await server.find_top_posts(limit=5, scan_limit=20)
            full = await server.find_top_posts(limit=5, scan_limit=None)
            full_cached = await server.find_top_posts(limit=5, scan_limit=None)

        self.assertEqual(fake_reddit.token_requests, 2)
        self.assertEqual(limited["scanned_posts"], 20)
        self.assertEqual(full["scanned_posts"], 60)
        self.assertEqual(full_cached, full)

    async def test_rejects_invalid_limit_and_scan_limit(self):
        with serve(FakeReddit()) as fake_reddit:
            err_zero_limit = await server.find_top_posts(limit=0)
            err_zero_scan = await server.find_top_posts(limit=5, scan_limit=0)
            err_smaller_scan = await server.find_top_posts(limit=20, scan_limit=10)

        self.assertIn("error", err_zero_limit)
        self.assertIn("error", err_zero_scan)
        self.assertIn("error", err_smaller_scan)
        self.assertEqual(fake_reddit.token_requests, 0)


class TestFetchPostDetailsAndLinks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.CACHE.clear()

    def _make_submission(self, post_id="sub1", num_loaded=15, num_comments=None, more=()):
        comments = [
            make_comment(
                score=100 - i,
                body=f"Comment {i} https://example.com/comment-{i}",
                author=f"user_{i}" if i != 2 else "[deleted]",
            )
            for i in range(num_loaded)
        ]
        post = make_post(
            post_id=post_id,
            score=500,
            num_comments=num_loaded if num_comments is None else num_comments,
            selftext="Post body https://example.com/post-link",
        )
        return post, [*comments, *more]

    async def test_returns_all_loaded_comments_by_default(self):
        sub = self._make_submission(num_loaded=25, num_comments=25)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with serve(fake_reddit):
            result = await server.fetch_post_details("sub1")

        self.assertEqual(len(result["top_comments"]), 25)
        self.assertEqual(result["loaded_comments"], 25)
        self.assertEqual(result["total_comments"], 25)
        self.assertFalse(result["comments_truncated"])
        self.assertEqual(result["top_comments"][0]["score"], 100)
        self.assertEqual(result["top_comments"][-1]["score"], 76)
        self.assertEqual(result["top_comments"][1]["author"], "user_1")
        self.assertEqual(result["top_comments"][2]["author"], "[deleted]")
        self.assertIn("https://example.com/comment-24", result["extracted_links"])

    async def test_extracts_links_from_all_loaded_comments_even_when_comment_limit_set(self):
        sub = self._make_submission(num_loaded=15, num_comments=15)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with serve(fake_reddit):
            result = await server.fetch_post_details("sub1", comment_limit=5)

        self.assertEqual(len(result["top_comments"]), 5)
        self.assertEqual(result["loaded_comments"], 15)
        self.assertEqual(result["total_comments"], 15)
        self.assertTrue(result["comments_truncated"])
        self.assertIn("https://example.com/post-link", result["extracted_links"])
        self.assertIn("https://example.com/comment-0", result["extracted_links"])
        self.assertIn("https://example.com/comment-14", result["extracted_links"])

    async def test_marks_comments_truncated_when_reddit_has_unloaded_comments(self):
        sub = self._make_submission(num_loaded=15, num_comments=120, more=[make_more()])
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with serve(fake_reddit):
            result = await server.fetch_post_details("sub1")

        self.assertEqual(len(result["top_comments"]), 15)
        self.assertEqual(result["loaded_comments"], 15)
        self.assertEqual(result["total_comments"], 120)
        self.assertTrue(result["comments_truncated"])

    async def test_cache_key_separates_comment_limit_values(self):
        sub = self._make_submission(num_loaded=15, num_comments=15)

        with serve(FakeReddit(submissions={"sub1": sub})) as fake_reddit:
            capped = await server.fetch_post_details("sub1", comment_limit=3)
            full = await server.fetch_post_details("sub1", comment_limit=None)
            full_again = await server.fetch_post_details("sub1", comment_limit=None)

        self.assertEqual(len(fake_reddit.requests), 2)
        self.assertEqual(len(capped["top_comments"]), 3)
        self.assertEqual(len(full["top_comments"]), 15)
        self.assertEqual(full_again, full)

    async def test_comment_limit_zero_and_negative_validation(self):
        sub = self._make_submission(num_loaded=5, num_comments=5)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with serve(fake_reddit):
            neg_err = await server.fetch_post_details("sub1", comment_limit=-1)
            zero_res = await server.fetch_post_details("sub1", comment_limit=0)

        self.assertIn("error", neg_err)
        self.assertEqual(zero_res["top_comments"], [])
        self.assertEqual(zero_res["loaded_comments"], 5)
        self.assertTrue(zero_res["comments_truncated"])
        self.assertIn("https://example.com/comment-4", zero_res["extracted_links"])

    async def test_detailed_posts_and_external_links_flow_past_old_caps(self):
        posts = [make_post(f"meme_{i}", score=900, flair="Meme") for i in range(60)]
        deep_post = make_post(
            "deep65",
            score=400,
            num_comments=15,
            flair="DD",
            selftext="Check https://sec.gov/deep-post",
        )
        comments = [
            make_comment(score=100 - i, body=f"Note {i} https://research.example.com/c{i}")
            for i in range(15)
        ]
        posts.append(deep_post)

        with serve(FakeReddit(posts=posts, submissions={"deep65": (deep_post, comments)})):
            detailed = await server.fetch_detailed_wsb_posts(limit=5, comment_limit=3)
            links = await server.get_external_links(limit=5)

        self.assertEqual(detailed["count"], 1)
        self.assertEqual(detailed["scanned_posts"], 61)
        self.assertFalse(detailed["scan_truncated"])
        self.assertEqual(len(detailed["posts"]["deep65"]["top_comments"]), 3)
        self.assertTrue(detailed["posts"]["deep65"]["comments_truncated"])

        self.assertIn("https://sec.gov/deep-post", links["links"])
        self.assertIn("https://research.example.com/c14", links["links"])
        self.assertEqual(links["scanned_posts"], 61)
        self.assertFalse(links["scan_truncated"])

    async def test_fetch_batch_post_details_forwards_and_validates_comment_limit(self):
        sub = self._make_submission(num_loaded=10, num_comments=10)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with serve(fake_reddit):
            err = await server.fetch_batch_post_details(["sub1"], comment_limit=-1)
            batch = await server.fetch_batch_post_details(["sub1"], comment_limit=2)

        self.assertIn("error", err)
        self.assertEqual(len(batch["posts"]["sub1"]["top_comments"]), 2)
        self.assertTrue(batch["posts"]["sub1"]["comments_truncated"])


class TestGetTopTrendingTickers(unittest.IsolatedAsyncioTestCase):
    async def test_paginates_all_pages_and_supports_num_stocks_over_100(self):
        page1 = {
            "count": 250,
            "pages": 3,
            "current_page": 1,
            "results": [
                {"ticker": f"S{i:03d}", "mentions": 300 - i, "upvotes": 300 - i}
                for i in range(100)
            ],
        }
        page2 = {
            "count": 250,
            "pages": 3,
            "current_page": 2,
            "results": [
                {"ticker": f"S{i:03d}", "mentions": 300 - i, "upvotes": 300 - i}
                for i in range(100, 200)
            ],
        }
        page3 = {
            "count": 250,
            "pages": 3,
            "current_page": 3,
            "results": [
                {"ticker": f"S{i:03d}", "mentions": 300 - i, "upvotes": 300 - i}
                for i in range(200, 250)
            ],
        }
        responses = {
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": page1,
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": page2,
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/3": page3,
        }
        http = FakeHTTP(responses)

        with (
            serve(http),
            patch.object(server, "filter_valid_tickers", AsyncMock(side_effect=lambda tickers: list(tickers))),
        ):
            tickers = await server.get_top_trending_tickers(num_stocks=150, filter="wallstreetbets")

        self.assertEqual(http.requested_urls, list(responses.keys()))
        self.assertEqual(len(tickers), 150)
        self.assertIn("S000", tickers)
        self.assertIn("S149", tickers)
        self.assertNotIn("S150", tickers)

    async def test_finds_high_upvote_ticker_on_later_page(self):
        page1 = {
            "count": 102,
            "pages": 2,
            "current_page": 1,
            "results": [
                {"ticker": f"T{i:03d}", "mentions": 200 - i, "upvotes": 50}
                for i in range(100)
            ],
        }
        page2 = {
            "count": 102,
            "pages": 2,
            "current_page": 2,
            "results": [
                {"ticker": "GME", "mentions": 2, "upvotes": 50000},
                {"ticker": "PLTR", "mentions": 1, "upvotes": 10},
            ],
        }
        responses = {
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": page1,
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": page2,
        }
        http = FakeHTTP(responses)

        with (
            serve(http),
            patch.object(server, "filter_valid_tickers", AsyncMock(side_effect=lambda tickers: list(tickers))),
        ):
            tickers = await server.get_top_trending_tickers(num_stocks=3, filter="wallstreetbets")

        self.assertIn("GME", tickers)
        self.assertIn("T000", tickers)
        self.assertIn("T001", tickers)
        self.assertIn("T002", tickers)

    async def test_filters_non_us_crypto_symbols_before_slicing_on_all_filter(self):
        page1 = {
            "count": 103,
            "pages": 2,
            "current_page": 1,
            "results": [
                {"ticker": f"COIN{i}.X", "mentions": 500 - i, "upvotes": 5000 - i}
                for i in range(100)
            ],
        }
        page2 = {
            "count": 103,
            "pages": 2,
            "current_page": 2,
            "results": [
                {"ticker": "NVDA", "mentions": 50, "upvotes": 500},
                {"ticker": "AAPL", "mentions": 40, "upvotes": 400},
                {"ticker": "MSFT", "mentions": 30, "upvotes": 300},
            ],
        }
        responses = {
            "https://apewisdom.io/api/v1.0/filter/all": page1,
            "https://apewisdom.io/api/v1.0/filter/all/page/2": page2,
        }
        http = FakeHTTP(responses)
        valid_us = {"NVDA", "AAPL", "MSFT"}

        with (
            serve(http),
            patch.object(
                server,
                "filter_valid_tickers",
                AsyncMock(side_effect=lambda tickers: [t for t in tickers if t in valid_us]),
            ),
        ):
            tickers = await server.get_top_trending_tickers(num_stocks=3, filter="all")

        self.assertEqual(tickers, ["AAPL", "MSFT", "NVDA"])

    async def test_fails_visibly_when_subsequent_page_errors(self):
        page1 = {
            "count": 200,
            "pages": 2,
            "current_page": 1,
            "results": [{"ticker": "NVDA", "mentions": 100, "upvotes": 500}],
        }
        responses = {
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": page1,
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": http_error(503),
        }
        http = FakeHTTP(responses)

        with (
            serve(http),
            self.assertRaises(ToolError) as ctx,
        ):
            await server.get_top_trending_tickers(num_stocks=20, filter="wallstreetbets")

        self.assertIn("HTTP 503", str(ctx.exception))
        self.assertIn("page 2", str(ctx.exception))

    async def test_fails_visibly_when_subsequent_page_has_network_error(self):
        page1 = {
            "count": 200,
            "pages": 2,
            "current_page": 1,
            "results": [{"ticker": "NVDA", "mentions": 100, "upvotes": 500}],
        }
        responses = {
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": page1,
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": URLError("timed out"),
        }
        http = FakeHTTP(responses)

        with (
            serve(http),
            self.assertRaises(ToolError) as ctx,
        ):
            await server.get_top_trending_tickers(num_stocks=20, filter="wallstreetbets")

        self.assertIn("page 2", str(ctx.exception))

    async def test_deduplicates_tickers_repeated_across_pages(self):
        page1 = {
            "count": 3,
            "pages": 2,
            "current_page": 1,
            "results": [
                {"ticker": "NVDA", "mentions": 100, "upvotes": 500},
                {"ticker": "AAPL", "mentions": 80, "upvotes": 400},
            ],
        }
        page2 = {
            "count": 3,
            "pages": 2,
            "current_page": 2,
            "results": [
                {"ticker": "AAPL", "mentions": 79, "upvotes": 399},
                {"ticker": "MSFT", "mentions": 50, "upvotes": 300},
            ],
        }
        responses = {
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": page1,
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": page2,
        }
        http = FakeHTTP(responses)

        with (
            serve(http),
            patch.object(server, "filter_valid_tickers", AsyncMock(side_effect=lambda tickers: list(tickers))),
        ):
            tickers = await server.get_top_trending_tickers(num_stocks=3, filter="wallstreetbets")

        self.assertEqual(tickers, ["AAPL", "MSFT", "NVDA"])

    async def test_fails_visibly_on_malformed_pagination_or_invalid_args(self):
        http = FakeHTTP({
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": {"pages": "two", "results": []}
        })

        with (
            serve(http),
            self.assertRaises(ToolError),
        ):
            await server.get_top_trending_tickers(num_stocks=10, filter="wallstreetbets")

        with self.assertRaises(ToolError):
            await server.get_top_trending_tickers(num_stocks=0)

    async def test_fails_visibly_on_unparseable_page_and_escapes_filter(self):
        http = FakeHTTP({"https://apewisdom.io/api/v1.0/filter/a%20b%3F": b"<html>"})

        with serve(http), self.assertRaises(ToolError) as ctx:
            await server.get_top_trending_tickers(filter="a b?")

        self.assertIn("Failed to parse ApeWisdom page 1 for filter 'a b?'", str(ctx.exception))


class _LoopbackHTTPServer(ThreadingHTTPServer):
    routes: dict[str, tuple[int, dict[str, str], bytes]]
    received: list[tuple[str, str, Any, bytes]]


class TestHTTPFetch(unittest.TestCase):
    """Exercises http_fetch over a real loopback connection."""

    server_type = _LoopbackHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def respond(self):
            assert isinstance(self.server, _LoopbackHTTPServer)
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.server.received.append((self.command, self.path, self.headers, body))
            status, headers, payload = self.server.routes[self.path]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = respond

        def log_message(self, format: str, *args: object) -> None:
            pass

    def setUp(self):
        self.http = self.server_type(("127.0.0.1", 0), self.Handler)
        self.http.routes = {}
        self.http.received = []
        self.base_url = f"http://127.0.0.1:{self.http.server_port}"
        thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)

    def test_get_returns_body_and_case_insensitive_headers(self):
        self.http.routes["/ok"] = (200, {"X-Ratelimit-Remaining": "42"}, b"hello")

        body, headers = server.http_fetch(f"{self.base_url}/ok", {"Authorization": "Bearer t"})

        self.assertEqual(body, b"hello")
        self.assertEqual(headers.get("x-ratelimit-remaining"), "42")
        method, _, sent, _ = self.http.received[0]
        self.assertEqual(method, "GET")
        self.assertEqual(sent["User-Agent"], server.USER_AGENT)
        self.assertEqual(sent["Authorization"], "Bearer t")

    def test_data_is_sent_as_a_form_post(self):
        self.http.routes["/token"] = (200, {}, b"{}")

        server.http_fetch(f"{self.base_url}/token", data=b"grant_type=client_credentials")

        method, _, sent, body = self.http.received[0]
        self.assertEqual(method, "POST")
        self.assertEqual(sent["Content-Type"], "application/x-www-form-urlencoded")
        self.assertEqual(body, b"grant_type=client_credentials")

    def test_error_status_raises_http_error(self):
        self.http.routes["/down"] = (503, {}, b"unavailable")

        with self.assertRaises(HTTPError) as ctx:
            server.http_fetch(f"{self.base_url}/down")

        self.assertEqual(ctx.exception.code, 503)

    def test_redirects_are_not_followed(self):
        self.http.routes["/old"] = (302, {"Location": f"{self.base_url}/new"}, b"")
        self.http.routes["/new"] = (200, {}, b"moved")

        with self.assertRaises(HTTPError) as ctx:
            server.http_fetch(f"{self.base_url}/old", {"Authorization": "Bearer t"})

        self.assertEqual(ctx.exception.code, 302)
        self.assertEqual([path for _, path, _, _ in self.http.received], ["/old"])

    def test_cut_off_response_raises_url_error(self):
        self.http.routes["/short"] = (200, {"Content-Length": "100"}, b"partial")

        with self.assertRaises(URLError):
            server.http_fetch(f"{self.base_url}/short")

    def test_refused_connection_is_transient(self):
        with ThreadingHTTPServer(("127.0.0.1", 0), self.Handler) as unused:
            port = unused.server_port

        with self.assertRaises(OSError) as ctx:
            server.http_fetch(f"http://127.0.0.1:{port}/")

        self.assertTrue(server.is_transient(ctx.exception))


class TestFlattenComments(unittest.TestCase):
    def test_flattens_nested_replies_breadth_first(self):
        tree = [
            make_comment(1, "a", replies=[make_comment(1, "a1", replies=[make_comment(1, "a1x")]), make_comment(1, "a2")]),
            make_comment(1, "b", replies=[make_comment(1, "b1")]),
        ]

        comments, has_more = server.flatten_comments(tree)

        self.assertEqual([c["body"] for c in comments], ["a", "b", "a1", "a2", "b1", "a1x"])
        self.assertFalse(has_more)

    def test_detects_more_stubs_at_any_depth_without_counting_them(self):
        # A "continue this thread" link is a more stub with a count of 0
        nested = [make_comment(1, "a", replies=[make_comment(1, "a1", replies=[make_more(count=0)])])]

        for tree, loaded in ((nested, 2), ([make_comment(1, "a"), make_more()], 1), ([make_more()], 0)):
            comments, has_more = server.flatten_comments(tree)
            self.assertEqual(len(comments), loaded)
            self.assertTrue(has_more)

    def test_empty_tree(self):
        self.assertEqual(server.flatten_comments([]), ([], False))


class TestRedditClient(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.CACHE.clear()
        self.client = server.RedditClient("id", "secret")
        sleep_patch = patch.object(server.asyncio, "sleep", AsyncMock())
        self.sleep = sleep_patch.start()
        self.addCleanup(sleep_patch.stop)

    async def test_token_request_uses_client_credentials_grant(self):
        calls = []

        def fetch(*args):
            calls.append(args)
            return b'{"access_token": "abc"}', {}

        with patch.object(server, "http_fetch", fetch):
            token = await self.client._fetch_token()

        self.assertEqual(token, "abc")
        [(url, headers, data)] = calls
        self.assertEqual(url, "https://www.reddit.com/api/v1/access_token")
        self.assertEqual(headers, {"Authorization": "Basic " + base64.b64encode(b"id:secret").decode()})
        self.assertEqual(data, b"grant_type=client_credentials")

    async def test_token_is_reused_across_pages_and_cursor_is_forwarded(self):
        posts = [make_post(f"p{i}") for i in range(250)]

        with serve(FakeReddit(posts=posts)) as fake_reddit:
            hot_posts, truncated = await self.client.hot_posts(None)

        self.assertEqual([p["id"] for p in hot_posts], [p["id"] for p in posts])
        self.assertFalse(truncated)
        self.assertEqual(fake_reddit.token_requests, 1)
        self.assertEqual(
            fake_reddit.requests,
            [
                (HOT_PATH, {"limit": "100", "raw_json": "1"}),
                (HOT_PATH, {"limit": "100", "raw_json": "1", "after": "100"}),
                (HOT_PATH, {"limit": "100", "raw_json": "1", "after": "200"}),
            ],
        )
        self.sleep.assert_not_awaited()

    async def test_hot_posts_truncation_at_page_boundaries(self):
        # (posts available, limit) -> (posts returned, truncated)
        cases = {
            (180, 150): (150, True),  # Limit falls inside the last page
            (200, 100): (100, True),  # Limit falls on a page end, with another page after it
            (100, 100): (100, False),  # Limit falls on the end of the listing
            (0, 10): (0, False),
        }
        for (available, limit), expected in cases.items():
            with self.subTest(available=available, limit=limit):
                client = server.RedditClient("id", "secret")
                with serve(FakeReddit(posts=[make_post(f"p{i}") for i in range(available)])):
                    hot_posts, truncated = await client.hot_posts(limit)
                self.assertEqual((len(hot_posts), truncated), expected)

    async def test_hot_posts_stops_when_cursor_repeats(self):
        page = listing([{"kind": "t3", "data": make_post("p")}], after="same")

        with patch.object(self.client, "_get", AsyncMock(return_value=page)) as get:
            hot_posts, truncated = await self.client.hot_posts(None)

        self.assertEqual(get.await_count, 2)
        self.assertEqual(len(hot_posts), 2)
        self.assertFalse(truncated)

    async def test_post_with_comments_requests_full_tree_and_escapes_post_id(self):
        with serve(FakeReddit(submissions={"a%2F..%3Fb": (make_post("x"), [make_comment(1, "hi")])})) as fake_reddit:
            post, comments, has_more = await self.client.post_with_comments("a/..?b")

        self.assertEqual((post["id"], len(comments), has_more), ("x", 1, False))
        self.assertEqual(
            fake_reddit.requests,
            [("/comments/a%2F..%3Fb.json", {"limit": "2048", "sort": "confidence", "raw_json": "1"})],
        )

    async def test_retries_transient_failures_then_succeeds(self):
        fake_reddit = FakeReddit(posts=[make_post("p")])
        fake_reddit.failures = [http_error(503), ConnectionResetError("reset")]

        with serve(fake_reddit):
            hot_posts, _ = await self.client.hot_posts(None)

        self.assertEqual(len(hot_posts), 1)
        self.assertEqual(len(fake_reddit.requests), 3)
        first, second = (call.args[0] for call in self.sleep.await_args_list)
        self.assertTrue(0 <= first <= 2 <= second <= 4)

    async def test_gives_up_after_three_attempts(self):
        fake_reddit = FakeReddit()
        fake_reddit.failures = [http_error(502)] * 5

        with serve(fake_reddit), self.assertRaises(HTTPError):
            await self.client.hot_posts(None)

        self.assertEqual(len(fake_reddit.requests), 3)

    async def test_does_not_retry_permanent_failures(self):
        for failure in (http_error(403), http_error(404), http_error(429), TimeoutError("timed out")):
            with self.subTest(failure=failure):
                fake_reddit = FakeReddit()
                fake_reddit.failures = [failure]
                client = server.RedditClient("id", "secret")

                with serve(fake_reddit), self.assertRaises(type(failure)):
                    await client.hot_posts(None)

                self.assertEqual(len(fake_reddit.requests), 1)

    async def test_rejected_token_is_replaced(self):
        fake_reddit = FakeReddit(posts=[make_post("p")])
        fake_reddit.failures = [http_error(401)]

        with serve(fake_reddit):
            hot_posts, _ = await self.client.hot_posts(None)

        self.assertEqual(len(hot_posts), 1)
        self.assertEqual(fake_reddit.token_requests, 2)

    async def test_waits_for_exhausted_rate_limit_before_next_request(self):
        fake_reddit = FakeReddit(posts=[make_post(f"p{i}") for i in range(150)])
        fake_reddit.headers = {"x-ratelimit-remaining": "0.0", "x-ratelimit-reset": "30"}

        with serve(fake_reddit):
            await self.client.hot_posts(None)

        [wait] = self.sleep.await_args_list  # Not after the last page
        self.assertAlmostEqual(wait.args[0], 30, delta=1)

    async def test_tools_report_bad_or_missing_credentials(self):
        token_url = server.REDDIT_TOKEN_URL
        http = FakeHTTP({token_url: http_error(401, reason="Unauthorized")})
        with serve(http):
            rejected = await server.find_top_posts()
        self.assertEqual(rejected, {"error": "Failed to fetch posts: HTTP Error 401: Unauthorized"})
        self.assertEqual(http.requested_urls, [token_url])

        with serve(FakeHTTP({token_url: {"error": "unsupported_grant_type"}})):
            oauth_error = await server.fetch_post_details("p")
        self.assertIn("unsupported_grant_type", oauth_error["error"])

        with serve(FakeHTTP({})), patch.dict("os.environ", {"REDDIT_CLIENT_SECRET": ""}):
            missing = await server.find_top_posts()
        self.assertEqual(missing, {"error": "Unable to connect to Reddit API. Check your credentials."})


class TestFilterValidTickers(unittest.IsolatedAsyncioTestCase):
    async def test_keeps_listed_symbols_and_skips_header_and_footer(self):
        nasdaq_url, other_url = server.NASDAQ_LIST_URLS
        responses = {
            nasdaq_url: b"Symbol|Security Name\r\nNVDA|NVIDIA\r\nFile Creation Time: 1|\r\n",
            other_url: b"ACT Symbol|Security Name\r\nGME|GameStop\r\nFile Creation Time: 1|\r\n",
        }

        with serve(FakeHTTP(responses)):
            tickers = await server.filter_valid_tickers(["nvda", "GME", "BTC.X", "Symbol", "NVDA"])

        self.assertEqual(sorted(tickers), ["GME", "NVDA"])

    async def test_returns_all_tickers_when_lists_are_unavailable(self):
        for failure in (http_error(500), URLError("down")):
            with self.subTest(failure=failure), serve(FakeHTTP(dict.fromkeys(server.NASDAQ_LIST_URLS, failure))):
                tickers = await server.filter_valid_tickers(["nvda", "BTC.X"])
            self.assertEqual(sorted(tickers), ["BTC.X", "NVDA"])


class TestMCPToolRegistration(unittest.IsolatedAsyncioTestCase):
    async def test_schemas_expose_new_optional_parameters_and_tool_error(self):
        tools = {t.name: t for t in await server.mcp.list_tools()}

        self.assertIn("scan_limit", tools["find_top_posts"].input_schema["properties"])
        self.assertIn("comment_limit", tools["fetch_post_details"].input_schema["properties"])
        self.assertIn("comment_limit", tools["fetch_batch_post_details"].input_schema["properties"])
        self.assertIn("scan_limit", tools["fetch_detailed_wsb_posts"].input_schema["properties"])
        self.assertIn("comment_limit", tools["fetch_detailed_wsb_posts"].input_schema["properties"])
        self.assertIn("scan_limit", tools["get_external_links"].input_schema["properties"])

        try:
            await server.mcp.call_tool("get_top_trending_tickers", {"num_stocks": 0})
            self.fail("Expected ToolError for num_stocks=0")
        except UnexpectedToolError as exc:
            self.fail(f"Expected deliberate ToolError, got UnexpectedToolError: {exc}")
        except ToolError as exc:
            self.assertIn("num_stocks", str(exc))


class TestSecurityAndValidation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.CACHE.clear()

    def test_is_valid_external_link_matches_hostname_and_scheme(self):
        self.assertTrue(server.is_valid_external_link("https://www.reuters.com/tech/reddit.com-ipo"))
        self.assertTrue(server.is_valid_external_link("https://myreddit.com/research"))
        self.assertFalse(server.is_valid_external_link("https://WWW.REDDIT.COM/r/wallstreetbets"))
        self.assertFalse(server.is_valid_external_link("https://old.reddit.com/r/wallstreetbets"))
        self.assertFalse(server.is_valid_external_link("https://i.redd.it/abc.png"))
        self.assertFalse(server.is_valid_external_link("javascript:alert(1)"))
        self.assertFalse(server.is_valid_external_link("file:///etc/passwd"))

    def test_extract_valid_links_handles_none_and_trailing_punctuation(self):
        self.assertEqual(server.extract_valid_links(None), [])
        links = server.extract_valid_links(
            "See https://sec.gov/filing. Also https://www.reddit.com/r/wsb and https://example.com/a, done!"
        )
        self.assertEqual(links, ["https://sec.gov/filing", "https://example.com/a"])

    async def test_rate_limit_headers_tolerate_malformed_and_clamp_reset(self):
        client = server.RedditClient("id", "secret")
        sleep = AsyncMock()
        fake = FakeReddit(posts=[make_post(f"p{i}") for i in range(150)])
        fake.headers = {"x-ratelimit-remaining": "not-a-number", "x-ratelimit-reset": "bad"}
        with serve(fake), patch.object(server.asyncio, "sleep", sleep):
            await client.hot_posts(None)
        sleep.assert_not_awaited()

        client2 = server.RedditClient("id", "secret")
        sleep2 = AsyncMock()
        fake2 = FakeReddit(posts=[make_post(f"p{i}") for i in range(150)])
        fake2.headers = {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "999999"}
        with serve(fake2), patch.object(server.asyncio, "sleep", sleep2):
            await client2.hot_posts(None)
        [wait] = sleep2.await_args_list
        self.assertLessEqual(wait.args[0], server.MAX_RATELIMIT_WAIT)

    async def test_rejects_invalid_post_id_and_apewisdom_traversal_filters(self):
        with serve(FakeReddit()) as fake:
            bad_post = await server.fetch_post_details("../secret")
        self.assertIn("error", bad_post)
        self.assertEqual(fake.token_requests, 0)

        for bad_filter in ("..", ".", "foo\\bar", "wall\nstreet"):
            with self.subTest(bad_filter=bad_filter), self.assertRaises(ToolError):
                await server.get_top_trending_tickers(filter=bad_filter)

    async def test_missing_post_returns_clean_error_and_never_leaks_secrets(self):
        secret = "super-secret-reddit-token-value"
        cid = "super-secret-client-id"
        creds = {"REDDIT_CLIENT_ID": cid, "REDDIT_CLIENT_SECRET": secret}

        def missing_token_http(url, headers=None, data=None):
            return b"{}", {}

        with (
            patch.dict("os.environ", creds),
            patch.object(server, "http_fetch", missing_token_http),
            self.assertLogs("server", level="ERROR") as logs,
        ):
            result = await server.find_top_posts()
        self.assertIn("error", result)
        combined = json.dumps(result) + "\n".join(logs.output)
        self.assertNotIn(secret, combined)
        self.assertNotIn(cid, combined)

        def empty_post_http(url, headers=None, data=None):
            if url == server.REDDIT_TOKEN_URL:
                return b'{"access_token": "tok"}', {}
            return json.dumps([listing([]), listing([])]).encode(), {}

        with patch.dict("os.environ", creds), patch.object(server, "http_fetch", empty_post_http):
            not_found = await server.fetch_post_details(" missing123 ")
        self.assertIn("not found", not_found["error"])


if __name__ == "__main__":
    unittest.main()
