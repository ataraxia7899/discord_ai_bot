"""운영 검토에서 재현한 동작을 실제 결제나 외부 전송 없이 검증한다."""

import os
import secrets
import tempfile
import unittest
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from bot import Chun
from src.ai import DEFAULT, HYDROGEN, IMAGE, Gemini, cost, payload
from src.backup import backup, restore, secret
from src.dialogue import local
from src.local import route
from src.memory import private_context
from src.privacy import clean, sensitive
from src.store import Blocked, Store, now


class Regression(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(Path(tmp.name) / "test.sqlite")
        self.bot = Chun(1, {2, 20}, self.db, "dummy")
        self.bot._connection.user = NS(id=9)
        self.ai = self.bot.ai = Gemini(self.db, MagicMock(), "dummy")
        self.ai.request = AsyncMock(
            return_value={
                "usageMetadata": {"promptTokenCount": 10, "totalTokenCount": 30},
                "candidates": [{"content": {"parts": [{"text": "ok"}]}}],
            }
        )
        self.m = NS(
            id=12,
            guild=NS(id=2),
            channel=NS(id=3, typing=nullcontext),
            author=NS(id=4, bot=False),
            content="춘식아 그림 그려줘",
            webhook_id=None,
            reference=None,
            attachments=[],
            reply=AsyncMock(),
        )
        self.bot.pressure = lambda: False
        self.bot.history_text = AsyncMock(return_value="")

    @patch.dict(os.environ, BACKUP_ENCRYPTION_KEY=secrets.token_urlsafe(32))
    def test_readme_key(self):
        self.assertEqual(len(secret()), 32)
        target = self.db.path.parent / "recovered"
        restore(backup(self.db), target, self.db)
        self.assertTrue(Store(target).report()[1])
        with patch.dict(os.environ, BACKUP_ENCRYPTION_KEY="invalid!"):
            with self.assertRaises(ValueError):
                secret()

    def test_helium_pricing_and_thinking(self):
        self.assertEqual(DEFAULT, "gemini-helium")
        self.assertEqual(cost(DEFAULT, 1_000_000, 0), 1_500_000)
        self.assertEqual(cost(DEFAULT, 0, 1_000_000), 7_500_000)
        for model, feature, level in [
            (DEFAULT, "chat", "MINIMAL"),
            (HYDROGEN, "chat", "LOW"),
            (DEFAULT, "analysis", "MEDIUM"),
            (DEFAULT, "search", "LOW"),
        ]:
            config = payload(model, "", "hi", 1024, [], feature)["generationConfig"]
            self.assertEqual(config["thinkingConfig"], {"thinkingLevel": level})

    async def test_model_selection_and_private_chat(self):
        cmd = self.bot.tree.get_command("모델")
        choices = {choice.value for choice in cmd.parameters[0].choices}
        self.assertEqual(
            choices,
            {
                "gemini-helium",
                "gemini-4-hydrogen",
                "gemini-4-neon",
                "gemini-3.5-flash-lite",
            },
        )
        i = NS(
            id=31, guild_id=2, user=NS(id=4), response=MagicMock(), followup=AsyncMock()
        )
        i.response.is_done.return_value = True
        i.response.defer = AsyncMock()
        await cmd.callback(i, HYDROGEN)
        self.assertEqual(self.db.setting("model", DEFAULT), DEFAULT)
        i.user.id = self.bot.owner
        for model in (HYDROGEN, DEFAULT):
            await cmd.callback(i, model)
            self.assertEqual(Store(self.db.path).setting("model"), model)
            await self.bot.tree.get_command("버전").callback(i)
            self.assertIn(model, i.followup.send.await_args.args[0])
            await self.bot.tree.get_command("질문").callback(i, "안녕")
            self.assertEqual(self.ai.request.await_args.args[0], model)
            i.id += 1

    async def test_chat_model_overrides(self):
        for text, model in [
            ("춘식아 안녕", DEFAULT),
            ("춘식아 하이드로젠으로 한 줄만 설명해 줘", HYDROGEN),
            ("춘식아 네온으로 도움 줘", "gemini-4-neon"),
            ("춘식아 카본으로 도움 줘", "gemini-4-carbon"),
            ("춘식아 다시 안녕", DEFAULT),
        ]:
            self.m.id += 1
            self.m.content = text
            self.ai.request.reset_mock()
            await self.bot.on_message(self.m)
            self.ai.request.assert_awaited_once()
            self.assertEqual(self.ai.request.await_args.args[0], model)
        self.db.put("model", HYDROGEN)
        for text, model in [
            ("춘식아 헬륨으로 안녕", DEFAULT),
            ("춘식아 안녕", HYDROGEN),
        ]:
            self.m.content = text
            self.m.id += 1
            await self.bot.on_message(self.m)
            self.assertEqual(self.ai.request.await_args.args[0], model)
        self.assertEqual(self.db.setting("model"), HYDROGEN)

    async def test_helium_404_uses_hydrogen_in_same_provider(self):
        self.ai.vertex = MagicMock()
        self.ai.vertex.headers = AsyncMock(return_value={"Authorization": "test"})
        self.ai.request.side_effect = [
            aiohttp.ClientResponseError(MagicMock(), (), status=404),
            self.ai.request.return_value,
        ]
        with (
            patch("src.ai.asyncio.sleep", new=AsyncMock()),
            self.assertLogs(level="WARNING"),
        ):
            result = await self.ai.generate("newmodel", 4, "", "hi", guild=2)
        self.assertEqual(result, "ok")
        self.assertEqual(
            [c.args[0] for c in self.ai.request.await_args_list], [DEFAULT, HYDROGEN]
        )
        self.assertEqual(
            self.db.query("SELECT model,amount,pending FROM costs ORDER BY request"),
            [(DEFAULT, 0, 0), (HYDROGEN, 165, 0)],
        )
        self.assertEqual(self.ai.vertex.headers.await_count, 2)

    def test_sensitive(self):
        for text in (
            "내 API 키는 테스트문자열이야",
            "디스코드 토큰 abc",
            "내 비밀번호는 예시",
            "내 인증 번호 12",
            "api_key=abc",
            "전화 010-1234-5678",
            "내 ＡＰＩ 키는 예시",
        ):
            self.assertTrue(sensitive(text), text)
            self.assertEqual(clean(text), "[가림]")
            with self.assertRaises(Blocked):
                self.db.remember(2, 4, text)
        self.assertFalse(sensitive("내 취미는 게임이야"))
        self.assertEqual(self.db.memories(2, 4, False), [])

    async def test_before_history_or_upload(self):
        self.m.content = "춘식아 내 API 키는 테스트문자열이야 기억해 줘"
        await self.bot.on_message(self.m)
        self.bot.history_text.assert_not_awaited()
        self.ai.request.assert_not_awaited()
        self.assertEqual(self.db.memories(2, 4, False), [])
        self.assertEqual(self.db.query("SELECT * FROM turns"), [])

    def test_intent(self):
        for t in (
            "춘식아 이미지 생성 모델 설명해 줘",
            "사진 편집하지 말고 설명만 해줘",
            "심층 조사 말고 간단히 알려줘",
            "이미지 생성하지 말고 특징만 알려줘",
            "심층 조사는 어떻게 하는 거야?",
        ):
            self.assertEqual(route(t), "chat", t)
        for t in (
            "춘식아 사진 수정해줘",
            "강아지 그려 줘",
            "풍경 이미지 만들어 주세요",
        ):
            self.assertEqual(route(t), "image", t)
        self.assertEqual(route("춘식아 이거 제대로 조사해봐"), "research")

    async def test_banned_upload(self):
        self.m.attachments = [NS(filename="x.png")]
        self.db.put("daily:image", 0)
        with patch("src.dialogue.attachments") as upload:
            await self.bot.on_message(self.m)
            upload.return_value.__aenter__.assert_not_awaited()
            self.ai.request.assert_not_awaited()
        self.assertEqual(self.db.report()[2:], (0, 0))

    async def test_pdf_near_limit(self):
        self.db.reserve("prior", 4, DEFAULT, 9300000)
        self.db.settle("prior", 9300000)
        uploads = MagicMock()
        with self.assertRaises(Blocked):
            await self.ai.generate(
                "pdf",
                4,
                "",
                "pdf",
                DEFAULT,
                2048,
                feature="analysis",
                uploads=uploads,
                guild=2,
            )
        uploads.__aenter__.assert_not_awaited()
        self.ai.request.assert_not_awaited()
        self.assertEqual(self.db.report()[2:], (9300000, 0))

    async def test_pdf_too_many_tokens_and_cleanup(self):
        seen = []

        @asynccontextmanager
        async def upload():
            seen.append(self.db.report()[3])
            try:
                yield [{"fileData": {"mimeType": "application/pdf"}}], ""
            finally:
                seen.append("delete")

        self.ai.count_tokens = AsyncMock(return_value=500000)
        with self.assertRaises(Blocked):
            await self.ai.generate(
                "pdf", 4, "", "question", feature="analysis", uploads=upload(), guild=2
            )
        self.assertGreater(seen[0], 0)
        self.assertEqual(seen[1], "delete")
        self.ai.request.assert_not_awaited()
        self.assertEqual(self.db.report()[2:], (0, 0))

    async def test_valid_file_billed_once(self):
        self.ai.count_tokens = AsyncMock(return_value=10)
        result = await self.ai.generate(
            "pdf",
            4,
            "",
            "question",
            feature="analysis",
            files=[{"fileData": {"mimeType": "application/pdf"}}],
            guild=2,
        )
        self.assertEqual(result, "ok")
        self.assertEqual(self.db.report()[2:], (165, 0))
        self.assertEqual(self.db.query("SELECT guild FROM billing_scope"), [(2,)])

    async def test_failed_upload_releases_quota(self):
        @asynccontextmanager
        async def upload():
            raise TimeoutError
            yield [], ""

        self.db.put("daily:image", 1)
        with self.assertRaises(TimeoutError):
            await self.ai.generate(
                "im", 4, "", "img", IMAGE, feature="image", uploads=upload(), guild=2
            )
        self.assertEqual(self.db.report()[2:], (0, 0))
        self.db.reserve("next", 4, IMAGE, 10, "image", 2)

    async def test_pause_during_upload(self):
        @asynccontextmanager
        async def upload():
            self.db.query("UPDATE config SET paused=1")
            yield [], "memo"

        with self.assertRaises(Blocked):
            await self.ai.generate(
                "a", 4, "", "text", feature="analysis", uploads=upload()
            )
        self.ai.request.assert_not_awaited()
        self.assertEqual(self.db.report()[2:], (0, 0))

    async def test_http_402_no_charge_no_retry_or_secret_logging(self):
        self.db.reserve("prior", 4, DEFAULT, 5000, guild=2)
        self.ai.request.side_effect = aiohttp.ClientResponseError(
            MagicMock(),
            (),
            status=402,
            message="private-body",
            headers={"x-goog-api-key": "private-key"},
        )
        with self.assertLogs(level="WARNING") as logs:
            with self.assertRaisesRegex(Blocked, "HTTP 402") as error:
                await self.ai.generate(
                    "402", 4, "", "private-question", guild=2, progress=AsyncMock()
                )
        self.assertEqual(self.ai.request.await_count, 1)
        self.assertEqual(self.db.report()[2:], (5000, 5000))
        self.assertIn(
            "streamGenerateContent · HTTP 402 PAYMENT_REQUIRED", logs.output[0]
        )
        self.assertNotIn("private-", str(logs.output) + str(error.exception))

    async def test_http_503_single_hold_and_manual_settlement(self):
        self.ai.request.side_effect = aiohttp.ClientResponseError(
            MagicMock(), (), status=503
        )
        with self.assertLogs(level="WARNING") as logs:
            with self.assertRaises(aiohttp.ClientResponseError):
                await self.ai.generate("503", 4, "", "abc", guild=2)
        self.assertIn("generateContent · HTTP 503 SERVICE_UNAVAILABLE", logs.output[0])
        self.assertEqual(self.ai.request.await_count, 1)
        self.assertEqual(len(self.db.query("SELECT * FROM costs")), 1)
        self.assertGreater(self.db.report()[3], 0)
        with self.assertRaises(Blocked):
            self.db.reconcile("503", 123)
        self.db.query("UPDATE costs SET created=created-901")
        self.assertEqual(self.db.pending()[0][0], "503")
        self.db.reconcile("503", 123)
        self.assertEqual(self.db.report()[2:], (123, 0))
        with self.assertRaises(Blocked):
            self.db.reconcile("503", 0)

    async def test_429_retries_with_no_duplicate_hold(self):
        self.ai.request.side_effect = [
            aiohttp.ClientResponseError(MagicMock(), (), status=429),
            self.ai.request.return_value,
        ]
        with patch("src.ai.asyncio.sleep", new=AsyncMock()):
            await self.ai.generate("retry", 4, "", "abc", guild=2)
        self.assertEqual(self.ai.request.await_count, 2)
        self.assertEqual(self.db.report()[2:], (165, 0))

    async def test_expired_fts(self):
        self.db.remember(2, 4, "만료내용", days=-1)
        self.db.remember(2, 4, "만료내용", True, days=-1)
        self.assertEqual(self.db.memories(2, 4, True), [])
        self.assertEqual(self.db.memories(2, 4, False), [])
        self.assertNotIn("만료내용", private_context(self.db, 2, 4, "만료내용"))

    async def test_device(self):
        self.db.remember(2, 4, "내 예전 컴퓨터는 3090", kind="manual")
        self.db.remember(20, 4, "나는 그래픽카드 2060 쓰고 있어", kind="auto")
        for text in (
            "나 그래픽카드 5080 쓰고 있어",
            "나 그래픽카드 5090으로 바꿨어",
            "나 그래픽카드 5070으로 바꿀까?",
        ):
            self.m.content = "춘식아 " + text
            await local(self.bot, self.m)
        notes = str(self.db.memories(2, 4, False))
        self.assertNotIn("5080", notes)
        self.assertIn("5090", notes)
        self.assertIn("3090", notes)
        self.assertIn("2060", str(self.db.memories(20, 4, False)))

    async def test_stuck_alarms(self):
        for n in range(10):
            self.db.schedule(2, 99, 4, n, "stale", 0)
        self.db.schedule(20, 3, 1, 11, "valid", 0)
        active = NS(guild=NS(id=20), send=AsyncMock())
        self.bot.get_channel = lambda c: active if c == 3 else None
        await self.bot.remind()
        await self.bot.remind()
        self.assertEqual(active.send.await_count, 1)
        self.assertFalse(self.db.due())
        self.assertEqual(self.db.query("SELECT count(*) FROM alarm_retry"), [(10,)])

    async def test_report_scope(self):
        for g, amount in [(2, 123000), (20, 400000), (None, 200000)]:
            self.db.reserve(str(g), 4, DEFAULT, amount, guild=g)
            self.db.settle(str(g), amount)
        month = now().strftime("%Y-%m")
        self.assertIn("$0.7230", self.db.report_text(month))
        i = NS(
            user=NS(id=8),
            guild_id=2,
            permissions=NS(manage_guild=True),
            response=MagicMock(),
        )
        i.response.is_done.return_value = False
        i.response.send_message = AsyncMock()
        for cmd in ("사용량", "통계", "패널"):
            await self.bot.tree.get_command(cmd).callback(i)
            output = i.response.send_message.await_args.args[0]
            self.assertIn("$0.1230", output)
            self.assertNotIn("$0.7230", output)
        await self.bot.tree.get_command("미정산").callback(i)
        self.assertIn("소유자", i.response.send_message.await_args.args[0])

    def test_actual_cost_overrun_is_visible(self):
        self.db.reserve("err", 1, DEFAULT, 1000, guild=2)
        self.db.finish("err", 1400, True, 11)
        month = now().strftime("%Y-%m")
        self.assertIn("$0.000400", self.db.report_text(month, guild=2))
        self.assertNotIn("예약액을 넘긴", self.db.report_text(month, guild=20))

    def test_rescheduled_alarm_returns_to_queue(self):
        idx = self.db.schedule(2, 3, 4, 1, "old", 0)
        for _ in range(6):
            self.db.defer_alarm(idx, 1)
        self.assertFalse(self.db.due())
        self.db.query("UPDATE reminders SET stamp=2 WHERE id=?", idx)
        self.db.delivered(idx, 1)
        self.assertEqual(len(self.db.due()), 1)

    def test_existing_costs_preserved(self):
        month = now().strftime("%Y-%m")
        self.db.query(
            "INSERT INTO costs VALUES('old',?,2,?,3000000,0,1)", month, DEFAULT
        )
        db = Store(self.db.path)
        self.assertEqual(db.report()[2], 3000000)
        self.assertIn("$0.0000", db.report_text(month, guild=2))
        self.assertIn("$3.0000", db.report_text(month))

    def test_spreadsheet_shared_strings(self):
        from io import BytesIO
        from zipfile import ZipFile

        from src.files import extract

        f = BytesIO()
        with ZipFile(f, "w") as z:
            z.writestr("xl/sharedStrings.xml", "<sst><si><t>춘식이</t></si></sst>")
            z.writestr(
                "xl/worksheets/sheet1.xml",
                '<sheet><row><c t="s" r="A1"><v>0</v></c><c r="B1"><v>77</v></c></row></sheet>',
            )
        text = extract(f, ".xlsx")
        self.assertIn("A1=춘식이", text)
        self.assertIn("B1=77", text)

    async def test_count_failure_never_generates(self):
        self.ai.count_tokens = AsyncMock(side_effect=TimeoutError)
        with self.assertRaises(TimeoutError):
            await self.ai.generate(
                "count",
                4,
                "",
                "question",
                feature="analysis",
                files=[{"fileData": {"mimeType": "application/pdf"}}],
                guild=2,
            )
        self.ai.request.assert_not_awaited()
        self.assertEqual(self.db.report()[2:], (0, 0))
