import base64
import io
import json
import os
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

from cryptography.exceptions import InvalidTag

from bot import Chun
from src.ai import DEFAULT, IMAGE, Gemini
from src.backup import backup, restore
from src.dialogue import chunks, sensitive
from src.files import M, extract, validate
from src.local import alarm, calc, route, simple
from src.store import Blocked, Store, now
from tests.test_bot import Base


class FeatureTests(Base, unittest.TestCase):
    def test_quotas(self):
        self.db.reserve("a", 1, IMAGE, 100000, "image")
        self.db.reserve("b", 1, IMAGE, 100000, "image")
        with self.assertRaises(Blocked):
            self.db.reserve("c", 1, IMAGE, 100000, "image")
        self.db.reserve("d", 2, IMAGE, 100000, "image")
        self.db.query("UPDATE calls SET success=0 WHERE request='b'")
        self.db.reserve("e", 1, IMAGE, 100000, "image")
        with self.assertRaises(Blocked):
            self.db.reserve("f", 3, IMAGE, 1800000, "image")

    def test_research(self):
        self.db.reserve("a", 1, DEFAULT, 1, "research")
        with self.assertRaises(Blocked):
            self.db.reserve("b", 1, DEFAULT, 1, "research")
        self.assertIn("research", self.db.report_text(now().strftime("%Y-%m")))

    def test_toggle(self):
        self.db.put("off:search", 1)
        with self.assertRaises(Blocked):
            self.db.reserve("a", 2, DEFAULT, 1000, "search")

    def test_old_data(self):
        self.db.remember(1, 2, "test", days=-1)
        self.db.remember(2, 2, "keep")
        self.db.purge()
        self.assertEqual(self.db.memories(1, 2, False), [])
        self.assertTrue(self.db.memories(2, 2, False))

    def test_departure(self):
        self.db.remember(1, 2, "secret")
        self.db.query("INSERT INTO departed VALUES(1,2,1)")
        self.db.purge()
        self.assertFalse(self.db.memories(1, 2, False))

    def test_repeat(self):
        idx = self.db.schedule(1, 2, 3, 1, "test", 86400)
        self.db.delivered(idx)
        self.assertGreater(
            self.db.query("SELECT stamp FROM reminders")[0][0], time.time()
        )
        self.db.query("DELETE FROM reminders")
        self.assertFalse(self.db.query("SELECT * FROM repeats"))

    @patch.dict(
        os.environ,
        BACKUP_ENCRYPTION_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
    )
    def test_backup_and_forgotten(self):
        idx = self.db.remember(1, 2, "test")
        f = backup(self.db)
        new = f.parent / "restore.db"
        restore(f, new, self.db)
        self.assertTrue(Store(new).report()[1])
        self.assertEqual(Store(new).memories(1, 2, False), [(idx, "test")])
        self.db.delete(1, 2, idx, False)
        with self.assertRaises(Blocked):
            restore(f, f.parent / "forbidden.db", self.db)

    @patch.dict(
        os.environ,
        BACKUP_ENCRYPTION_KEY=base64.urlsafe_b64encode(os.urandom(32)).decode(),
    )
    def test_tampered_backup(self):
        f = backup(self.db)
        data = bytearray(f.read_bytes())
        data[31] ^= 1
        f.write_bytes(data)
        with self.assertRaises(InvalidTag):
            restore(f, f.parent / "temp", self.db)

    def test_local(self):
        self.assertEqual(calc("5*(3-1)"), 10)
        with self.assertRaises(ValueError):
            calc("abs(4)")
        self.assertIn("5,000", simple("춘식아 15,000원 3명이서 나눠줘"))
        self.assertEqual(
            alarm("춘식아 매일 오후 5시에 운동 알려줘")[1:], ("운동", 86400)
        )
        self.assertTrue(sensitive("비밀번호: abc"))

    def test_modes(self):
        for txt, mode in [
            ("날씨", "search"),
            ("심층 조사", "research"),
            ("그림 그려줘", "image"),
            ("https://example.com", "url"),
            ("검색하지 마", "chat"),
        ]:
            self.assertEqual(route(txt), mode)

    def test_limits(self):
        with self.assertRaises(Blocked):
            validate([NS(size=11 * M, filename="test.jpg")])
        with self.assertRaises(Blocked):
            validate([NS(size=10 * M, filename="test.jpg")] * 4)
        self.assertTrue(
            all(len(v) < 2000 for v in chunks("```\n" + "가" * 5000 + "\n```"))
        )

    def test_xml(self):
        for ext, name, doc in [
            (".docx", "word/document.xml", "<t>hello</t>"),
            (".xlsx", "xl/worksheets/sheet1.xml", "<c r='A1'><v>hello</v></c>"),
            (".pptx", "ppt/slides/slide1.xml", "<t>hello</t>"),
        ]:
            f = io.BytesIO()
            with ZipFile(f, "w") as z:
                z.writestr(name, doc)
            self.assertIn("hello", extract(f, ext))

    def test_registration(self):
        bot = Chun(1, {2}, self.db, "test")
        cmds = [c.to_dict(bot.tree)["name"] for c in bot.tree.get_commands()]
        self.assertIn("패널", cmds)
        self.assertIn("요약", cmds)


class Network(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.session = MagicMock()
        self.ai = Gemini(self.db, self.session, "dummy")
        self.r = self.session.post.return_value.__aenter__.return_value = MagicMock()
        self.answer = {"content": {"parts": [{"text": "hello"}]}}
        self.r.json = AsyncMock(
            return_value={
                "candidates": [self.answer],
                "usageMetadata": {"totalTokenCount": 20, "promptTokenCount": 10},
            }
        )

    async def test_grounding(self):
        self.answer["groundingMetadata"] = {
            "webSearchQueries": ["q"],
            "groundingChunks": [{"web": {"uri": "https://example.com"}}],
        }
        result = await self.ai.generate("q", 1, "", "test", feature="search")
        self.assertIn("https://example.com", result)
        self.assertEqual(self.db.report()[2], 14090)

    async def test_search_missing_source(self):
        with self.assertRaises(Blocked):
            await self.ai.generate("q", 1, "", "test", feature="search")
        self.assertEqual(self.db.query("SELECT success FROM calls"), [(0,)])

    async def test_image(self):
        self.answer["content"]["parts"] = [
            {"inlineData": {"mimeType": "image/png", "data": "YWJj"}}
        ]

        async def response(size):
            yield json.dumps(self.r.json.return_value).encode()

        self.r.content.iter_chunked = response
        images = []
        await self.ai.generate(
            "q", 1, "", "test", IMAGE, feature="image", images=images
        )
        self.assertEqual(images, [("png", b"abc")])

    async def test_stream(self):
        async def stream():
            yield b'data: {"candidates":[{"content":{"parts":[{"text":"hello"}]}}]}\n'
            yield b'data: {"usageMetadata":{"totalTokenCount":20,"promptTokenCount":10}}\n'

        self.r.content = stream()
        progress = AsyncMock()
        self.assertEqual(
            await self.ai.generate("q", 1, "", "test", progress=progress), "hello"
        )
        self.assertEqual(self.db.report()[3], 0)
        progress.assert_awaited_with("hello")


class Isolation(Base, unittest.TestCase):
    def test_fts_private(self):
        from src.memory import private_context

        self.db.remember(2, 3, "그래픽카드 5080")
        self.db.remember(2, 4, "그래픽카드 4090")
        self.db.remember(3, 3, "그래픽카드 3060")
        info = private_context(self.db, 2, 3, "그래픽카드")
        self.assertIn("5080", info)
        self.assertNotIn("4090", info)
        self.assertNotIn("3060", info)

    def test_upgrade(self):
        import sqlite3

        p = self.db.path.parent / "old.sqlite"
        with sqlite3.connect(p) as db:
            db.execute(
                "CREATE TABLE memory(id INTEGER PRIMARY KEY,guild INTEGER,uid INTEGER,shared INTEGER,body TEXT)"
            )
            db.execute("INSERT INTO memory VALUES(1,1,1,0,'기존')")
        db.close()
        self.assertEqual(Store(p).memories(1, 1, False), [(1, "기존")])

    def test_purge_history(self):
        self.db.query("INSERT INTO turns VALUES(1,1,1,'a','b',1)")
        self.db.purge()
        self.assertEqual(self.db.query("SELECT * FROM turns"), [])

    def test_journal(self):
        self.db.reserve("r", 1, IMAGE, 100, "image")
        self.db.settle("r", 50)
        self.assertEqual(Store(self.db.path).report()[2:], (50, 0))


class FinalChecks(Base, unittest.IsolatedAsyncioTestCase):
    async def test_digest_scope(self):
        from src.memory import consolidate, private_context

        bot = Chun(1, {2}, self.db, "test")
        bot.ai = AsyncMock()
        bot.ai.generate.return_value = "취미 대화 요약"
        self.db.query(
            "INSERT INTO turns VALUES(2,1,9,'other','secret',?)", int(time.time())
        )
        with self.db.connect() as db:
            db.executemany(
                "INSERT INTO turns VALUES(2,1,3,?,?,?)",
                [(f"메시지 {n}", "답변", int(time.time())) for n in range(24)],
            )
        await consolidate(bot, 1, 2, 3)
        self.assertNotIn("other", str(bot.ai.generate.await_args))
        self.assertIn("취미 대화 요약", private_context(self.db, 2, 3, "취미"))
        self.assertNotIn("취미 대화 요약", private_context(self.db, 2, 9, "취미"))
        await consolidate(bot, 2, 2, 3)
        self.assertEqual(bot.ai.generate.await_count, 1)

    async def test_schedule_permissions(self):
        bot = Chun(1, {2}, self.db, "test")
        entry = self.db.schedule(2, 5, 3, 1, "old", 0)
        actor = NS(user=NS(id=4), guild_id=2, channel_id=5, response=MagicMock())
        actor.response.is_done.return_value = False
        actor.response.send_message = AsyncMock()
        await bot.tree.get_command("일정수정").callback(actor, entry, 10, "new")
        self.assertEqual(self.db.query("SELECT body FROM reminders"), [("old",)])

    async def test_math(self):
        self.assertIn("8,000", simple("춘식아 10000원 20% 할인"))
        self.assertIn("+25.00%", simple("춘식아 100원에서 125원 수익률"))
