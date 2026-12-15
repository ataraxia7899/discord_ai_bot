"""실제 API 키나 유료 호출 없이 두 연결 방식의 경계를 검증한다."""

import asyncio
import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import urllib3
from aiohttp import web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from bot import Chun, main
from src.ai import DEFAULT, IMAGE, Gemini
from src.files import attachments
from src.store import Blocked, Store
from src.vertex import Vertex


class VertexTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.root / "test.sqlite")
        self.vertex = Vertex("test-project", NS(valid=True, token="offline"))
        self.session = MagicMock()
        self.ai = Gemini(self.store, self.session, "", vertex=self.vertex)
        self.response = self.session.post.return_value.__aenter__.return_value = (
            MagicMock()
        )
        self.answer = {
            "candidates": [{"content": {"parts": [{"text": "안녕"}]}}],
            "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 12},
        }
        self.response.json = AsyncMock(return_value=self.answer)

    async def test_startup_service_account_and_concurrent_refresh(self):
        key = await asyncio.to_thread(rsa.generate_private_key, 65537, 2048)
        secret = self.root / "private.json"
        secret.write_text(
            json.dumps(
                dict(
                    project_id="test-project",
                    type="service_account",
                    client_email="bot@example.invalid",
                    token_uri="https://oauth2.googleapis.com/token",
                    private_key=key.private_bytes(
                        serialization.Encoding.PEM,
                        serialization.PrivateFormat.PKCS8,
                        serialization.NoEncryption(),
                    ).decode(),
                )
            )
        )
        config = dict(
            DISCORD_TOKEN="sample",
            OWNER_ID="42",
            GUILD_IDS="1",
            AI_PROVIDER="vertex",
            DATA_DIR=str(self.root),
            GOOGLE_APPLICATION_CREDENTIALS=secret.name,
        )
        with (
            patch.dict(os.environ, config, clear=True),
            patch("bot.ROOT", self.root),
            patch("bot.os.umask"),
            patch("bot.Chun") as bot,
        ):
            main()
            self.assertEqual(bot.call_args.args[-1], "")
            vertex = bot.call_args.kwargs["vertex"]
        with patch(
            "urllib3.PoolManager.request",
            return_value=urllib3.HTTPResponse(
                body=b'{"access_token":"mock-token","expires_in":3600,"token_type":"Bearer"}',
                status=200,
            ),
        ) as request:
            headers = await asyncio.gather(*(vertex.headers() for _ in range(5)))
            request.assert_called_once()
            self.assertEqual(
                request.call_args.args[1], "https://oauth2.googleapis.com/token"
            )
            self.assertEqual(headers, [{"Authorization": "Bearer mock-token"}] * 5)

    def test_no_fallback_on_invalid_credentials_or_provider(self):
        config = dict(
            DISCORD_TOKEN="sample",
            OWNER_ID="42",
            GUILD_IDS="1",
            AI_PROVIDER="vertex",
            GEMINI_API_KEY="legacy",
            GOOGLE_APPLICATION_CREDENTIALS="missing.json",
        )
        with (
            patch.dict(os.environ, config, clear=True),
            patch("bot.ROOT", self.root),
            patch("bot.os.umask"),
            patch("bot.Chun") as bot,
        ):
            with self.assertRaisesRegex(SystemExit, "GOOGLE_APPLICATION_CREDENTIALS"):
                main()
            os.environ["AI_PROVIDER"] = "other"
            with self.assertRaisesRegex(SystemExit, "AI_PROVIDER"):
                main()
            bot.assert_not_called()

    async def test_auth_failure_no_generation_or_charge(self):
        self.vertex.credentials.valid = False
        with (
            patch.object(
                self.vertex, "_refresh", side_effect=ValueError("private-key")
            ),
            self.assertLogs(level="WARNING") as logs,
        ):
            with self.assertRaises(Blocked):
                await self.ai.generate("noauth", 1, "", "hello")
        self.assertNotIn("private-key", str(logs.output))
        self.session.post.assert_not_called()
        self.assertEqual(self.store.report()[2:], (0, 0))

    async def test_chat_stream_and_plain(self):
        self.store.put("off:analysis", "1")

        async def stream():
            yield b"data: " + json.dumps(self.answer).encode() + b"\n"

        self.response.content = stream()
        for i, method in enumerate(
            ["streamGenerateContent?alt=sse", "generateContent"]
        ):
            result = await self.ai.chat(
                str(i), 1, "", "", "안녕", progress=None if i else AsyncMock()
            )
            self.assertEqual(result, "안녕")
            call = self.session.post.call_args
            self.assertEqual(
                call.args[0],
                f"https://aiplatform.googleapis.com/v1/projects/test-project/locations/global/publishers/google/models/{DEFAULT}:{method}",
            )
            self.assertEqual(
                call.kwargs["headers"], {"Authorization": "Bearer offline"}
            )
            self.assertFalse(call.kwargs["allow_redirects"])
        self.assertEqual(self.store.report()[2:], (84, 0))

    async def test_vertex_permission_failure_no_provider_switch(self):
        self.response.raise_for_status.side_effect = aiohttp.ClientResponseError(
            MagicMock(), (), status=403
        )
        with (
            self.assertLogs(level="WARNING") as logs,
            self.assertRaisesRegex(Blocked, "Vertex AI HTTP 403"),
        ):
            await self.ai.generate("denied", 1, "", "test")
        self.assertIn("[Vertex AI]", str(logs.output))
        self.session.post.assert_called_once()
        self.assertEqual(self.store.report()[2:], (0, 0))

    async def test_diagnostics_do_not_generate(self):
        bot = Chun(2, {3}, self.store, "", vertex=self.vertex)
        bot.ai = self.ai
        i = NS(
            user=NS(id=2),
            response=MagicMock(),
            followup=AsyncMock(),
            app_permissions=MagicMock(),
        )
        i.response.defer = AsyncMock()
        self.response.json = AsyncMock(return_value={"totalTokens": 1})
        await bot.tree.get_command("점검").callback(i)
        self.assertIn("countTokens 성공", i.followup.send.await_args.args[0])
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        self.session.post.assert_called_once()
        self.assertTrue(self.session.post.call_args.args[0].endswith(":countTokens"))
        self.assertEqual(self.store.report()[2:], (0, 0))

    async def test_binary_upload_to_vertex_only(self):
        blob = b"mock-image" * 20001
        received = []

        async def handler(request):
            raw = await request.read()
            received.append(
                (request.path, request.content_length, len(raw), json.loads(raw))
            )
            if request.path.endswith(":countTokens"):
                return web.json_response({"totalTokens": 100})
            return web.json_response(self.answer)

        app = web.Application()
        app.router.add_post("/{rest:.*}", handler)

        async def chunks(n):
            for i in range(0, len(blob), n):
                yield blob[i : i + n]

        download = MagicMock()
        download.get.return_value.__aenter__.return_value = MagicMock()
        download.get.return_value.__aenter__.return_value.content.iter_chunked = chunks
        bot = NS(store=self.store, session=download, vertex=self.vertex)
        file = NS(
            filename="sample.png", url="https://cdn.discordapp.com/mock", size=len(blob)
        )
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            self.vertex.base = str(server.make_url("/test"))
            self.ai = Gemini(self.store, session, "", vertex=self.vertex)
            await self.ai.generate(
                "binary",
                1,
                "system",
                "질문",
                feature="analysis",
                uploads=attachments(bot, [file]),
            )
        download.post.assert_not_called()
        download.delete.assert_not_called()
        self.assertEqual(
            [row[0].split(":")[-1] for row in received],
            ["countTokens", "generateContent"],
        )
        for _, size, total, data in received:
            self.assertEqual(size, total)
            inline = data["contents"][0]["parts"][1]["inlineData"]
            self.assertEqual(inline["mimeType"], "image/png")
            self.assertEqual(base64.b64decode(inline["data"], validate=True), blob)

    async def test_image_and_search(self):
        self.answer["candidates"][0]["groundingMetadata"] = {
            "webSearchQueries": ["term"],
            "groundingChunks": [{"web": {"uri": "https://example.com"}}],
        }
        result = await self.ai.generate("search", 1, "", "term", feature="search")
        self.assertIn("https://example.com", result)
        self.assertEqual(
            self.session.post.call_args.kwargs["json"]["tools"], [{"googleSearch": {}}]
        )
        self.assertEqual(self.store.report()[2], 14042)
        self.answer["candidates"] = [
            {
                "content": {
                    "parts": [{"inlineData": {"mimeType": "image/png", "data": "YWJj"}}]
                }
            }
        ]

        async def output(n):
            yield json.dumps(self.answer).encode()

        self.response.content.iter_chunked = output
        images = []
        await self.ai.generate(
            "image", 1, "", "draw", IMAGE, feature="image", images=images
        )
        self.assertEqual(images, [("png", b"abc")])
        self.assertIn(
            self.vertex.base + "/" + IMAGE, self.session.post.call_args.args[0]
        )
