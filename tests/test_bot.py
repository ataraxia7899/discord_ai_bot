import asyncio
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from bot import Chun, main
from src.ai import DEFAULT, Gemini, called, clean, cost
from src.local import needs_channel_history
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

    async def test_context_selection(self):
        for question in [
            "춘식아 저게 무슨 말이냐",
            "춘식아 저게 무슨 말이야?",
            "춘식아 얘네 무슨 얘기 하는 거야?",
            "춘식아 누가 맞는 말 하는 거야?",
            "춘식아 방금 대화 좀 설명해 줘.",
            "<@3> 이게 뭐야?",
            "춘식아 위 대화 참고해서 뭐 먹을지 추천해줘",
            "춘식아 쟤네 왜 싸우는 거임",
            "춘식아 방금 뭐라고 했어?",
        ]:
            with self.subTest(question=question):
                self.assertTrue(needs_channel_history(question))
        for question in [
            "춘식아 안녕",
            "춘식아 대한민국 수도가 어디야?",
            "춘식아 서울 날씨 알려줘",
            "춘식아 UBW가 무슨 뜻이야?",
            "춘식아 2+2",
            "춘식아 고양이 그려줘",
            "춘식아 이게 뭐야 https://example.com",
            "춘식아 이게 뭐야 'UBW'",
            "춘식아 위 대화 참고하지 말고 독립적으로 답해줘",
            "춘식아 방금 대화는 빼고 설명해줘",
            "춘식아 대화형 AI가 뭐야?",
        ]:
            with self.subTest(question=question):
                self.assertFalse(needs_channel_history(question))

    async def test_context_only_requested(self):
        os.environ["CHANNEL_CONTEXT"] = "2"
        self.m.created_at = datetime.now(timezone.utc)
        author = NS(display_name="친구", bot=False)

        async def history(**kwargs):
            yield NS(id=10, author=author, content="헤븐즈필도 보심?")
            yield NS(id=9, author=author, content="비밀번호 1234")
            yield NS(id=8, author=author, content="UBW 보셨어요?")

        self.m.channel.history = MagicMock(side_effect=history)
        self.m.content = "춘식아 저게 무슨 말이냐"
        await self.bot.on_message(self.m)
        self.m.channel.history.assert_called_once_with(
            limit=20,
            before=self.m,
            after=self.m.created_at - timedelta(minutes=10),
            oldest_first=False,
        )
        self.bot.ai.chat.assert_awaited_once()
        self.bot.ai.generate.assert_not_awaited()
        self.assertEqual(
            self.bot.ai.chat.await_args.args[3].partition("\n사용자 말투 선호:")[0],
            "친구: UBW 보셨어요?\n친구: 헤븐즈필도 보심?",
        )

    async def test_no_channel_read_for_standalone(self):
        os.environ["CHANNEL_CONTEXT"] = "2"
        self.m.channel.history = MagicMock(
            side_effect=AssertionError("unexpected history")
        )
        self.m.content = "춘식아 대한민국 수도가 어디야?"
        await self.bot.on_message(self.m)
        self.bot.ai.chat.assert_awaited_once()
        self.assertEqual(
            self.bot.ai.chat.await_args.args[3].partition("\n사용자 말투 선호:")[0], ""
        )
        self.bot.ai.generate.assert_not_awaited()
        self.m.channel.history.assert_not_called()

    async def test_reply_and_attachment_priority(self):
        os.environ["CHANNEL_CONTEXT"] = "2"
        self.m.created_at = datetime.now(timezone.utc)
        self.m.content = "춘식아 저게 무슨 말이냐"
        ref = NS(id=10, content="UBW", author=NS(bot=False, display_name="친구"))

        async def history(**kwargs):
            yield ref
            yield NS(id=8, content="페이트", author=ref.author)

        self.m.channel.history = MagicMock(side_effect=history)
        self.assertEqual(await self.bot.history_text(self.m, ref), "답장 대상: UBW")
        self.m.attachments = [NS()]
        self.assertEqual(await self.bot.history_text(self.m, None), "")
        self.m.channel.history.assert_not_called()
        self.m.content = "춘식아 위 대화도 참고해 줘"
        self.assertEqual(
            await self.bot.history_text(self.m, ref), "친구: 페이트\n답장 대상: UBW"
        )
        self.m.channel.history.assert_called_once()

    async def test_context_legacy_modes(self):
        self.m.created_at = datetime.now(timezone.utc)

        async def history(**kwargs):
            yield NS(id=1, content="채팅", author=NS(bot=False, display_name="친구"))

        self.m.channel.history = MagicMock(side_effect=history)
        self.m.content = "춘식아 방금 대화 요약해줘"
        for mode in ("0", "invalid"):
            os.environ["CHANNEL_CONTEXT"] = mode
            self.assertEqual(await self.bot.history_text(self.m, None), "")
        self.m.channel.history.assert_not_called()
        os.environ["CHANNEL_CONTEXT"] = "1"
        self.m.content = "춘식아 안녕"
        self.assertEqual(await self.bot.history_text(self.m, None), "친구: 채팅")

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
