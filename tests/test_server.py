import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

import server


class FakeListingGenerator:
    """Async iterator mimicking AsyncPRAW's ListingGenerator."""

    def __init__(self, posts, limit=None, exhausted_at_end=False):
        self._posts = list(posts)
        self.limit = limit
        self._index = 0
        self._exhausted = False
        self._listing = None
        self._list_index = 0
        self._exhausted_at_end = exhausted_at_end

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.limit is not None and self._index >= self.limit:
            raise StopAsyncIteration
        if self._index >= len(self._posts):
            self._exhausted = True
            raise StopAsyncIteration
        item = self._posts[self._index]
        self._index += 1
        self._listing = self._posts[: self._index]
        self._list_index = self._index
        if self._exhausted_at_end and self._index >= len(self._posts):
            self._exhausted = True
        return item


def make_post(
    post_id: str,
    score: int = 200,
    num_comments: int = 20,
    flair: str = "DD",
    selftext: str = "",
    is_self: bool = True,
    url: str = "",
):
    return SimpleNamespace(
        id=post_id,
        permalink=f"/r/wallstreetbets/comments/{post_id}/title/",
        title=f"Title {post_id}",
        selftext=selftext,
        is_self=is_self,
        url=url or f"https://www.reddit.com/r/wallstreetbets/comments/{post_id}/title/",
        score=score,
        num_comments=num_comments,
        upvote_ratio=0.95,
        link_flair_text=flair,
        created_utc=1700000000.0,
    )


def make_comment(score: int, body: str, author_name: str | None = "trader"):
    author = SimpleNamespace(name=author_name) if author_name is not None else None
    return SimpleNamespace(score=score, body=body, author=author)


class FakeCommentForest:
    def __init__(self, comments, unreplaced_more=None):
        self._comments = list(comments)
        self._unreplaced_more = list(unreplaced_more or [])
        self.replace_more = AsyncMock(return_value=self._unreplaced_more)

    def list(self):
        return list(self._comments)


class FakeSubreddit:
    def __init__(self, posts, exhausted_at_end=False):
        self._posts = list(posts)
        self._exhausted_at_end = exhausted_at_end
        self.hot_calls = []

    def hot(self, limit=None):
        self.hot_calls.append(limit)
        return FakeListingGenerator(
            self._posts,
            limit=limit,
            exhausted_at_end=self._exhausted_at_end,
        )


class FakeReddit:
    def __init__(self, posts=None, submissions=None, exhausted_at_end=False):
        self.subreddit_obj = FakeSubreddit(posts or [], exhausted_at_end=exhausted_at_end)
        self._submissions = submissions or {}
        self.closed = False

    async def subreddit(self, name):
        assert name == "wallstreetbets"
        return self.subreddit_obj

    async def submission(self, id):
        return self._submissions[id]

    async def close(self):
        self.closed = True


class FakeHTTPResponse:
    def __init__(self, url: str, status_code: int = 200, json_data=None, text: str = ""):
        self.url = url
        self.status_code = status_code
        self._json_data = json_data
        self.text = text
        self.request = httpx2.Request("GET", url)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx2.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=self.request,
                response=httpx2.Response(self.status_code, request=self.request),
            )

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class FakeAsyncClient:
    def __init__(self, handler):
        self._handler = handler
        self.requested_urls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, *args, **kwargs):
        self.requested_urls.append(url)
        result = self._handler(url)
        if isinstance(result, Exception):
            raise result
        return result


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

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
            result = await server.find_top_posts(limit=60)

        self.assertEqual(fake_reddit.subreddit_obj.hot_calls, [None])
        self.assertTrue(fake_reddit.closed)
        self.assertEqual(result["count"], 60)
        self.assertEqual(result["matched_posts"], 65)
        self.assertEqual(result["scanned_posts"], 120)
        self.assertFalse(result["scan_truncated"])
        self.assertEqual(result["posts"][0]["id"], "dd_64")
        self.assertEqual(result["posts"][-1]["id"], "dd_5")

    async def test_handles_tied_scores_without_comparing_dicts(self):
        posts = [make_post(f"p{i}", score=500, num_comments=20, flair="DD") for i in range(5)]
        fake_reddit = FakeReddit(posts=posts)

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
            result = await server.find_top_posts(limit=3)

        self.assertEqual([p["id"] for p in result["posts"]], ["p0", "p1", "p2"])
        self.assertEqual(result["matched_posts"], 5)

    async def test_respects_scan_limit_and_reports_truncation(self):
        posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(80)]
        fake_reddit = FakeReddit(posts=posts)

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
            result = await server.find_top_posts(limit=5, scan_limit=20)

        self.assertEqual(fake_reddit.subreddit_obj.hot_calls, [20])
        self.assertEqual(result["scanned_posts"], 20)
        self.assertTrue(result["scan_truncated"])
        self.assertEqual(result["posts"][0]["id"], "p19")

    async def test_not_truncated_when_listing_ends_within_or_at_scan_limit(self):
        posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(15)]
        fake_reddit_short = FakeReddit(posts=posts)

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit_short)):
            short_result = await server.find_top_posts(limit=5, scan_limit=20)
        self.assertEqual(short_result["scanned_posts"], 15)
        self.assertFalse(short_result["scan_truncated"])

        server.CACHE.clear()
        exact_posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(20)]
        fake_reddit_exact = FakeReddit(posts=exact_posts, exhausted_at_end=True)

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit_exact)):
            exact_result = await server.find_top_posts(limit=5, scan_limit=20)
        self.assertEqual(exact_result["scanned_posts"], 20)
        self.assertFalse(exact_result["scan_truncated"])

    async def test_cache_key_separates_scan_limit_values(self):
        posts = [make_post(f"p{i}", score=100 + i, flair="DD") for i in range(60)]
        reddit_calls = []

        async def make_client():
            client = FakeReddit(posts=posts)
            reddit_calls.append(client)
            return client

        with patch.object(server, "get_reddit_client", side_effect=make_client):
            limited = await server.find_top_posts(limit=5, scan_limit=20)
            full = await server.find_top_posts(limit=5, scan_limit=None)
            full_cached = await server.find_top_posts(limit=5, scan_limit=None)

        self.assertEqual(len(reddit_calls), 2)
        self.assertEqual(limited["scanned_posts"], 20)
        self.assertEqual(full["scanned_posts"], 60)
        self.assertEqual(full_cached, full)

    async def test_rejects_invalid_limit_and_scan_limit(self):
        mock_client = AsyncMock()
        with patch.object(server, "get_reddit_client", mock_client):
            err_zero_limit = await server.find_top_posts(limit=0)
            err_zero_scan = await server.find_top_posts(limit=5, scan_limit=0)
            err_smaller_scan = await server.find_top_posts(limit=20, scan_limit=10)

        self.assertIn("error", err_zero_limit)
        self.assertIn("error", err_zero_scan)
        self.assertIn("error", err_smaller_scan)
        mock_client.assert_not_awaited()


class TestFetchPostDetailsAndLinks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        server.CACHE.clear()

    def _make_submission(self, post_id="sub1", num_loaded=15, num_comments=None, unreplaced_more=None):
        comments = [
            make_comment(
                score=100 - i,
                body=f"Comment {i} https://example.com/comment-{i}",
                author_name=f"user_{i}" if i != 2 else None,
            )
            for i in range(num_loaded)
        ]
        submission = make_post(
            post_id=post_id,
            score=500,
            num_comments=num_loaded if num_comments is None else num_comments,
            selftext="Post body https://example.com/post-link",
        )
        submission.comments = FakeCommentForest(comments, unreplaced_more=unreplaced_more)
        return submission

    async def test_returns_all_loaded_comments_by_default(self):
        sub = self._make_submission(num_loaded=25, num_comments=25)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
            result = await server.fetch_post_details("sub1")

        self.assertEqual(len(result["top_comments"]), 25)
        self.assertEqual(result["loaded_comments"], 25)
        self.assertEqual(result["total_comments"], 25)
        self.assertFalse(result["comments_truncated"])
        self.assertEqual(result["top_comments"][0]["score"], 100)
        self.assertEqual(result["top_comments"][-1]["score"], 76)
        self.assertIn("https://example.com/comment-24", result["extracted_links"])

    async def test_extracts_links_from_all_loaded_comments_even_when_comment_limit_set(self):
        sub = self._make_submission(num_loaded=15, num_comments=15)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
            result = await server.fetch_post_details("sub1", comment_limit=5)

        self.assertEqual(len(result["top_comments"]), 5)
        self.assertEqual(result["loaded_comments"], 15)
        self.assertEqual(result["total_comments"], 15)
        self.assertTrue(result["comments_truncated"])
        self.assertIn("https://example.com/post-link", result["extracted_links"])
        self.assertIn("https://example.com/comment-0", result["extracted_links"])
        self.assertIn("https://example.com/comment-14", result["extracted_links"])

    async def test_marks_comments_truncated_when_reddit_has_unloaded_comments(self):
        sub = self._make_submission(num_loaded=15, num_comments=120, unreplaced_more=[object()])
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
            result = await server.fetch_post_details("sub1")

        self.assertEqual(len(result["top_comments"]), 15)
        self.assertEqual(result["loaded_comments"], 15)
        self.assertEqual(result["total_comments"], 120)
        self.assertTrue(result["comments_truncated"])

    async def test_cache_key_separates_comment_limit_values(self):
        sub = self._make_submission(num_loaded=15, num_comments=15)
        call_count = 0

        async def make_client():
            nonlocal call_count
            call_count += 1
            return FakeReddit(submissions={"sub1": sub})

        with patch.object(server, "get_reddit_client", side_effect=make_client):
            capped = await server.fetch_post_details("sub1", comment_limit=3)
            full = await server.fetch_post_details("sub1", comment_limit=None)
            full_again = await server.fetch_post_details("sub1", comment_limit=None)

        self.assertEqual(call_count, 2)
        self.assertEqual(len(capped["top_comments"]), 3)
        self.assertEqual(len(full["top_comments"]), 15)
        self.assertEqual(full_again, full)

    async def test_comment_limit_zero_and_negative_validation(self):
        sub = self._make_submission(num_loaded=5, num_comments=5)
        fake_reddit = FakeReddit(submissions={"sub1": sub})

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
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
        deep_post.comments = FakeCommentForest(
            [
                make_comment(
                    score=100 - i,
                    body=f"Note {i} https://research.example.com/c{i}",
                )
                for i in range(15)
            ]
        )
        posts.append(deep_post)

        async def make_client():
            return FakeReddit(posts=posts, submissions={"deep65": deep_post})

        with patch.object(server, "get_reddit_client", side_effect=make_client):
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

        with patch.object(server, "get_reddit_client", AsyncMock(return_value=fake_reddit)):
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
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets", json_data=page1
            ),
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2", json_data=page2
            ),
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/3": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/3", json_data=page3
            ),
        }
        client = FakeAsyncClient(lambda url: responses[url])

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
            patch.object(server, "filter_valid_tickers", AsyncMock(side_effect=lambda tickers: list(tickers))),
        ):
            tickers = await server.get_top_trending_tickers(num_stocks=150, filter="wallstreetbets")

        self.assertEqual(client.requested_urls, list(responses.keys()))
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
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets", json_data=page1
            ),
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2", json_data=page2
            ),
        }
        client = FakeAsyncClient(lambda url: responses[url])

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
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
            "https://apewisdom.io/api/v1.0/filter/all": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/all", json_data=page1
            ),
            "https://apewisdom.io/api/v1.0/filter/all/page/2": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/all/page/2", json_data=page2
            ),
        }
        client = FakeAsyncClient(lambda url: responses[url])
        valid_us = {"NVDA", "AAPL", "MSFT"}

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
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
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets", json_data=page1
            ),
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2", status_code=503
            ),
        }
        client = FakeAsyncClient(lambda url: responses[url])

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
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
        req = httpx2.Request("GET", "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2")
        responses = {
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets", json_data=page1
            ),
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": httpx2.ConnectError(
                "timeout", request=req
            ),
        }
        client = FakeAsyncClient(lambda url: responses[url])

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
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
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets", json_data=page1
            ),
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2": FakeHTTPResponse(
                "https://apewisdom.io/api/v1.0/filter/wallstreetbets/page/2", json_data=page2
            ),
        }
        client = FakeAsyncClient(lambda url: responses[url])

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
            patch.object(server, "filter_valid_tickers", AsyncMock(side_effect=lambda tickers: list(tickers))),
        ):
            tickers = await server.get_top_trending_tickers(num_stocks=3, filter="wallstreetbets")

        self.assertEqual(tickers, ["AAPL", "MSFT", "NVDA"])

    async def test_fails_visibly_on_malformed_pagination_or_invalid_args(self):
        bad_pages_resp = FakeHTTPResponse(
            "https://apewisdom.io/api/v1.0/filter/wallstreetbets",
            json_data={"pages": "two", "results": []},
        )
        client = FakeAsyncClient(lambda url: bad_pages_resp)

        with (
            patch.object(server.httpx2, "AsyncClient", return_value=client),
            self.assertRaises(ToolError),
        ):
            await server.get_top_trending_tickers(num_stocks=10, filter="wallstreetbets")

        with self.assertRaises(ToolError):
            await server.get_top_trending_tickers(num_stocks=0)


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


if __name__ == "__main__":
    unittest.main()
