import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from src import article
from src.ai import DEFAULT, Gemini


class ArticleTests(unittest.IsolatedAsyncioTestCase):
    def test_targets(self):
        for url in (
            "https://127.0.0.1",
            "https://[::1]",
            "https://user@a.com",
            "https://a.com:8443",
            "https://a.com/?secret",
            "https://abc.internal",
            "https://a.com https://b.com",
            "http://a.com",
        ):
            self.assertIsNone(article.target(url))
        self.assertEqual(
            str(article.target("춘식아 https://example.org/a 요약")),
            "https://example.org/a",
        )

    async def test_resolution(self):
        with patch.object(
            aiohttp.ThreadedResolver,
            "resolve",
            return_value=[{"host": "8.8.8.8"}, {"host": "169.254.169.254"}],
        ):
            with self.assertRaises(OSError):
                await article.PublicResolver().resolve("example.org")

    def test_extract(self):
        html = (
            "<nav>menu</nav><main><script>code</script><aside>ad</aside>"
            + "가" * 24000
            + "</main>"
        )
        self.assertEqual(article.extract(html.encode(), None), "가" * 20000)
        self.assertIsNone(article.extract(b"<main>loading</main>", None))

    async def test_cache(self):
        article._cache.clear()
        self.addCleanup(article._cache.clear)
        url = article.target("https://example.org/news")
        with patch.object(article, "download", return_value=("body", True)) as get:
            for uid in (1, 1, 2):
                self.assertEqual(await article.read(url, (1, 1, uid)), "body")
            await article.read(url, (1, 1, 1), True)
            self.assertEqual(get.await_count, 3)
        with patch.object(article, "download", side_effect=TimeoutError):
            self.assertIsNone(await article.read(url, (2, 2, 2)))

    async def test_stream(self):
        session = MagicMock()
        response = MagicMock()
        session.post.return_value.__aenter__.return_value = response
        link = "https://example.org/a"
        events = [
            {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]},
            {
                "candidates": [
                    {
                        "urlContextMetadata": {
                            "urlMetadata": [
                                {
                                    "urlRetrievalStatus": "URL_RETRIEVAL_STATUS_SUCCESS",
                                    "retrievedUrl": link,
                                }
                            ]
                        }
                    }
                ]
            },
            {"usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 120}},
        ]
        response.content.__aiter__.return_value = [
            b"data: " + json.dumps(e).encode() for e in events
        ]
        store = MagicMock()
        ai = Gemini(store, session, "fake")
        answer = await ai.generate(
            "id", 1, "sys", "question", DEFAULT, feature="url", progress=AsyncMock()
        )
        self.assertIn(link, answer)
        self.assertTrue(store.finish.call_args.args[2])
        self.assertGreater(store.finish.call_args.args[1], 0)
        self.assertIn("tools", session.post.call_args.kwargs["json"])
        answer = await ai.generate(
            "id2",
            1,
            "sys",
            "question",
            DEFAULT,
            feature="url",
            progress=AsyncMock(),
            article_url=link,
        )
        self.assertIn(link, answer)
        self.assertNotIn("tools", session.post.call_args.kwargs["json"])
        self.assertEqual(store.reserve.call_args.args[4], "url")
