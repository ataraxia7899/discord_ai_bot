import asyncio
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from bot import Chun, main
from src.ai import DEFAULT, Gemini, called, clean, cost
from src.store import Blocked, Store


class StartupTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("bot.ROOT", root))
        self.enterContext(patch("bot.os.umask"))
        self.enterContext(patch.dict(os.environ, {"DATA_DIR": str(root)}, clear=True))
        self.client = self.enterContext(patch("bot.Chun"))
        self.env = root / ".env"

    def test_dotenv_with_host_override(self):
        self.env.write_text(
            "DISCORD_TOKEN=file-token\nGEMINI_API_KEY=file-key\nOWNER_ID=1\nGUILD_IDS=2,3\n",
            encoding="utf-8-sig",
        )
        os.environ["DISCORD_TOKEN"] = "host-token"
        main()
        owner, guilds, _, key = self.client.call_args.args
        self.assertEqual((owner, guilds, key), (1, {2, 3}, "file-key"))
        self.client.return_value.run.assert_called_once_with("host-token")

    def test_reports_only_missing_or_blank_names(self):
        self.env.write_text("DISCORD_TOKEN=file-token\nOWNER_ID=1\nGUILD_IDS='  '\n")
        with self.assertRaises(SystemExit) as error:
            main()
        self.assertEqual(
            str(error.exception), "누락 또는 빈 값 — GEMINI_API_KEY, GUILD_IDS"
        )
        self.client.assert_not_called()


class Base:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(Path(tmp.name) / "db.sqlite")


class Tests(Base, unittest.TestCase):
    def test_trigger(self):
        for t in ["춘식", "춘식아", "근데 춘식아 이거", "야 춘식이야!", "<@!12>"]:
            self.assertTrue(called(t, 12))
        for t in ["춘식이가", "춘식이는", "이춘식", "<@123>", "오늘 저녁?"]:
            self.assertFalse(called(t, 12))

    def test_mask(self):
        self.assertEqual(clean("비밀번호: secret"), "[가림]")

    def test_price(self):
        self.assertEqual(cost(DEFAULT, 2000, 500), 6750)

    def test_race(self):
        def attempt(i):
            try:
                self.db.reserve(str(i), i, DEFAULT, 950000)
                return 1
            except Blocked:
                return 0

        with ThreadPoolExecutor(5) as pool:
            self.assertEqual(sum(pool.map(attempt, range(18))), 10)
        self.assertEqual(Store(self.db.path).report()[2:], (9500000, 9500000))

    def test_settle(self):
        self.db.reserve("1", 1, DEFAULT, 100)
        self.db.settle("1", 19)
        self.assertEqual(self.db.report()[2:], (19, 0))
        with self.assertRaises(Blocked):
            self.db.reserve("1", 1, DEFAULT, 100)
        with self.assertRaises(ValueError):
            self.db.settle("1", 0)

    def test_stop(self):
        self.db.query("UPDATE config SET paused=1")
        with self.assertRaises(Blocked):
            self.db.reserve("1", 1, DEFAULT, 1)

    def test_month(self):
        self.db.reserve("x", 1, DEFAULT, 10)
        self.assertEqual(self.db.report("2000-01")[2], 0)

    def test_memory(self):
        self.db.query("INSERT INTO memory VALUES(1,1,2,0,'secret'),(2,1,2,1,'shared')")
        self.assertEqual(self.db.memories(1, 3, False), [])
        self.assertEqual(self.db.memories(2, 2, False), [])
        self.assertEqual(self.db.memories(1, 3, True), [(2, "shared")])
        self.assertFalse(self.db.delete(1, 3, 1, True))
        self.assertFalse(self.db.delete(1, 3, 2, False))
        self.assertTrue(self.db.delete(1, 3, 2, True))


class Integration(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.bot = Chun(1, {2}, self.db, "dummy")
        self.bot._connection.user = NS(id=3)
        self.bot.ai = AsyncMock()
        self.bot.ai.chat.return_value = "답변"
        self.m = NS(
            id=12,
            guild=NS(id=2),
            channel=NS(id=1, typing=nullcontext),
            content="춘식아 안녕",
            author=NS(id=5, bot=False),
            webhook_id=None,
            reference=None,
            reply=AsyncMock(),
        )
        p = patch.dict("os.environ", CHANNEL_CONTEXT="0")
        p.start()
        self.addCleanup(p.stop)

    async def test_dm_bot_server(self):
        for field, value in [
            ("guild", None),
            ("guild", NS(id=7)),
            ("author", NS(bot=True)),
            ("content", "그냥 잡담"),
        ]:
            await self.bot.on_message(NS(**{**vars(self.m), field: value}))
        self.bot.ai.chat.assert_not_awaited()
        self.bot.ai.generate.assert_not_awaited()

    async def test_follow(self):
        await self.bot.on_message(self.m)
        self.m.content = "내일은?"
        self.m.id += 1
        self.bot.ai.generate.return_value = "YES"
        await self.bot.on_message(self.m)
        self.assertEqual(self.bot.ai.chat.await_count, 2)
        self.bot.ai.generate.return_value = "NO"
        await self.bot.on_message(self.m)
        self.assertEqual(self.bot.ai.chat.await_count, 2)
        self.assertFalse(self.bot.per_user)

    async def test_separation(self):
        self.db.query("INSERT INTO memory VALUES(1,2,5,0,'secret')")
        await self.bot.on_message(self.m)
        self.assertNotIn("secret", str(self.bot.ai.chat.await_args))

    async def test_expire(self):
        self.bot.latest[(1, 5)] = (-100, "old", 1)
        self.m.content = "내일은?"
        await self.bot.on_message(self.m)
        self.bot.ai.generate.assert_not_awaited()

    async def test_api(self):
        session = MagicMock()
        response = session.post.return_value.__aenter__.return_value = MagicMock()
        response.json = AsyncMock(
            return_value={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "hidden"},
                                {"text": "hi"},
                            ]
                        }
                    }
                ],
                "usageMetadata": {"promptTokenCount": 2000, "totalTokenCount": 2500},
            }
        )
        ai = Gemini(self.db, session, "dummy")
        results = await asyncio.gather(*(ai.generate(i, 1, "a", "b") for i in range(5)))
        self.assertEqual(results, ["hi"] * 5)
        self.assertEqual(self.db.report()[2:], (33750, 0))
        self.assertNotIn("dummy", session.post.call_args.args[0])

    async def test_unknown_cost(self):
        session = MagicMock()
        session.post.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await Gemini(self.db, session, "dummy").generate("x", 1, "a", "b")
        self.assertGreater(self.db.report()[3], 0)

    async def test_owner(self):
        i = NS(user=NS(id=99), response=AsyncMock())
        await self.bot.tree.get_command("관리").callback(i, "중지")
        self.assertFalse(self.db.report()[1])

    async def test_fail_closed(self):
        self.db.query("DROP TABLE costs")
        session = MagicMock()
        import sqlite3

        with self.assertRaises(sqlite3.Error):
            await Gemini(self.db, session, "dummy").generate("x", 1, "a", "b")
        session.post.assert_not_called()


class Limits(Base, unittest.TestCase):
    def test_premium(self):
        self.db.reserve("a", 1, DEFAULT, 8500000)
        with self.assertRaises(Blocked):
            self.db.reserve("premium", 1, "gemini-4-neon", 1)
        self.db.reserve("cheap", 1, DEFAULT, 100)

    def test_durable_stop(self):
        self.db.query("UPDATE config SET paused=1")
        with self.assertRaises(Blocked):
            Store(self.db.path).reserve("a", 1, DEFAULT, 1)

    def test_reminder(self):
        self.db.query("INSERT INTO reminders VALUES(1,1,1,1,1,'ok')")
        self.assertEqual(
            Store(self.db.path).query("SELECT body FROM reminders"), [("ok",)]
        )
