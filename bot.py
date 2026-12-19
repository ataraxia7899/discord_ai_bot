import asyncio
import logging
import os
import random
import resource
import shutil
import time
import tomllib
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import Literal

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from src.ai import DEFAULT, LITE, Gemini, called, clean
from src.backup import backup
from src.commands import register_extra
from src.dialogue import respond, sensitive
from src.local import needs_channel_history
from src.memory import private_context
from src.privacy import confidential
from src.store import UNIT, Blocked, Store, now
from src.vertex import Vertex

ROOT = Path(__file__).resolve().parent


def personality():
    return (ROOT / "prompts/personality.md").read_text(encoding="utf-8")


def bound_workers():
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=2, thread_name_prefix="chun")
    )


class Commands(app_commands.CommandTree):
    async def interaction_check(self, i):
        return (
            i.guild_id in self.client.allowed
            and (i.guild_id, i.user.id) not in self.client.banned
        )

    async def on_error(self, i, error):
        if isinstance(getattr(error, "original", error), Blocked):
            from src.commands import respond as inform

            return await inform(i, str(getattr(error, "original", error)))
        logging.error("명령 오류 %s", type(getattr(error, "original", error)).__name__)
        if i.response.is_done():
            await i.followup.send("처리에 실패했어.", ephemeral=True)
        else:
            await i.response.send_message("처리에 실패했어.", ephemeral=True)


class Chun(discord.Client):
    def __init__(self, owner, guilds, store, key, *, vertex=None):
        intents = discord.Intents.none()
        intents.guilds = intents.guild_messages = intents.message_content = True
        intents.members = os.getenv("TRACK_LEAVES") == "1"
        super().__init__(
            member_cache_flags=discord.MemberCacheFlags.none(),
            chunk_guilds_at_startup=False,
            intents=intents,
            max_messages=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self.owner, self.allowed, self.store, self.key = owner, guilds, store, key
        self.vertex = vertex
        self.provider = "Vertex AI" if vertex else "Gemini API"
        self.tree = Commands(self)
        self.system = personality()
        self.latest = OrderedDict()
        self.last_notice = None
        self.last_error = 0
        self.active = Counter()
        self.per_user = {}
        self.waiting = 0
        self.session = None
        self.cache = OrderedDict()
        self.heavy = {
            name: asyncio.Semaphore(1) for name in ("image", "research", "analysis")
        }
        self.banned = set(self.store.query("SELECT g,u FROM bans"))
        self.settings = tomllib.loads((ROOT / "settings.toml").read_text())["limits"]
        self.backup_lock = asyncio.Lock()
        for k, v in self.store.query("SELECT k,v FROM settings WHERE k LIKE 'guild:%'"):
            (self.allowed.add if v == "1" else self.allowed.discard)(
                int(k.split(":")[1])
            )
        register(self)
        register_extra(self)

    def pressure(self):
        rss = int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf(
            "SC_PAGE_SIZE"
        )
        return (
            rss > 105 * 1024**2
            or shutil.disk_usage(self.store.path.parent).free < 40 * 1024**2
        )

    async def on_raw_member_remove(self, payload):
        if payload.guild_id in self.allowed:
            await self.sql(
                "INSERT OR REPLACE INTO departed VALUES(?,?,?)",
                payload.guild_id,
                payload.user.id,
                int(time.time()),
            )

    async def on_member_join(self, member):
        await self.sql(
            "DELETE FROM departed WHERE g=? AND u=?", member.guild.id, member.id
        )

    async def setup_hook(self):
        bound_workers()
        self.session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=6))
        self.ai = Gemini(self.store, self.session, self.key, vertex=self.vertex)
        self.ai.slots = asyncio.Semaphore(self.settings["concurrency"])
        self.remind.start()
        self.housekeeping.start()

    async def on_ready(self):
        for g in self.guilds:
            if g.id in self.allowed:
                self.tree.copy_global_to(guild=g)
                synced = await self.tree.sync(guild=g)
                logging.getLogger("discord.chun").info(
                    "춘식이 · %s · 슬래시 명령어 %d개 동기화",
                    self.provider,
                    len(synced),
                )
        await self.notify(f"춘식이 연결 완료 · 0.4.2 · {self.provider}")

    async def close(self):
        self.housekeeping.cancel()
        self.remind.cancel()
        if self.session:
            await self.session.close()
        await super().close()

    async def on_error(self, event_method, *args, **kwargs):
        logging.error("이벤트 실패 %s", event_method)

    async def sql(self, sql, *args):
        return await asyncio.to_thread(self.store.query, sql, *args)

    async def notify(self, text):
        dest = os.getenv("ADMIN_CHANNEL_ID", "")
        if dest.isdecimal():
            ch = self.get_channel(int(dest))
            if ch and ch.guild.id in self.allowed:
                await ch.send(text)
                return True
        return False

    @tasks.loop(minutes=10)
    async def housekeeping(self):
        try:
            await asyncio.to_thread(self.store.purge)
            for k, v in list(self.cache.items()):
                if v[0] <= time.monotonic():
                    self.cache.pop(k, None)
            d = now()
            if d.day == 1:
                month = (d - timedelta(days=1)).strftime("%Y-%m")
                if await asyncio.to_thread(self.store.setting, "reported") != month:
                    text = await asyncio.to_thread(self.store.report_text, month)
                    if await self.notify(text):
                        await asyncio.to_thread(self.store.put, "reported", month)
            if (
                d.hour >= 4
                and os.getenv("BACKUP_ENCRYPTION_KEY")
                and await asyncio.to_thread(self.store.setting, "saved")
                != str(d.date())
            ):
                async with self.backup_lock:
                    await asyncio.to_thread(backup, self.store)
                    await asyncio.to_thread(self.store.put, "saved", d.date())
        except Exception as exc:
            logging.error("정기 작업 실패 %s", type(exc).__name__)

    @housekeeping.before_loop
    async def wait_ready(self):
        await self.wait_until_ready()

    async def budget_notice(self):
        destination = os.getenv("ADMIN_CHANNEL_ID", "")
        if not destination.isdecimal():
            return
        channel = self.get_channel(int(destination))
        if (
            not channel
            or getattr(getattr(channel, "guild", None), "id", None) not in self.allowed
        ):
            return
        limit, _, total, held = await asyncio.to_thread(self.store.report)
        stage = next((n for n in (95, 85, 70) if total * 100 >= limit * n), 0)
        marker = (now().strftime("%Y-%m"), stage)
        if stage and self.last_notice != marker:
            try:
                await channel.send(
                    f"춘식이 월 예산 {stage}% 도달 · 예약 포함 ${total / UNIT:.4f} / ${limit / UNIT:.2f}"
                )
            except discord.HTTPException:
                logging.warning("관리 채널에 알림을 보낼 수 없습니다.")
        self.last_notice = marker

    @tasks.loop(seconds=20)
    async def remind(self):
        try:
            for key, value in list(self.latest.items()):
                if time.monotonic() - value[0] > self.settings["follow_seconds"]:
                    del self.latest[key]
            await self.budget_notice()
            due = await asyncio.to_thread(self.store.due)
            for idx, g, c, u, stamp, body in due:
                channel = self.get_channel(c)
                if g in self.allowed and channel and channel.guild.id == g:
                    try:
                        await channel.send(
                            f"<@{u}> ⏰ {body}",
                            allowed_mentions=discord.AllowedMentions(
                                users=[discord.Object(u)]
                            ),
                        )
                    except (discord.HTTPException, TimeoutError, aiohttp.ClientError):
                        logging.warning("일정 전달 실패 #%s", idx)
                    else:
                        await asyncio.to_thread(self.store.delivered, idx, stamp)
                        continue
                tries = await asyncio.to_thread(self.store.defer_alarm, idx, stamp)
                if tries == 6:
                    logging.warning("장기 실패 알림 보류 #%s", idx)
        except Exception as e:
            logging.error("알림 오류 %s", type(e).__name__)

    @remind.before_loop
    async def start_reminders(self):
        await self.wait_until_ready()

    async def history_text(self, m, ref):
        lines = []
        mode = os.getenv("CHANNEL_CONTEXT", "0").strip()
        if mode == "1" or (
            mode == "2"
            and needs_channel_history(
                m.content,
                has_target=bool(ref or m.reference or getattr(m, "attachments", ())),
            )
        ):
            try:
                async for item in m.channel.history(
                    limit=self.settings["history_messages"],
                    before=m,
                    after=m.created_at
                    - timedelta(minutes=self.settings["history_minutes"]),
                    oldest_first=False,
                ):
                    if (
                        item.content
                        and (not ref or item.id != ref.id)
                        and not confidential(item.content)
                        and (not item.author.bot or item.author == self.user)
                    ):
                        lines.append(
                            f"{item.author.display_name[:30]}: {item.content[:180]}"
                        )
            except discord.Forbidden:
                pass
        if ref and not confidential(ref.content):
            lines.insert(0, "답장 대상: " + ref.content[:800])
        return "\n".join(reversed(lines))[-4500:]

    async def on_message(self, m, request=None, force=None):
        if (
            not m.guild
            or m.guild.id not in self.allowed
            or m.author.bot
            or m.webhook_id
            or not m.content.strip()
        ):
            return
        uid = m.author.id
        if (m.guild.id, uid) in self.banned:
            return
        key = (m.channel.id, uid)
        ref = m.reference.resolved if m.reference else None
        if not isinstance(ref, discord.Message) or ref.channel.id != m.channel.id:
            ref = None
        direct = (
            bool(request)
            or called(m.content, self.user.id)
            or (ref is not None and ref.author == self.user)
        )
        previous = self.latest.get(key)
        if not direct and (
            not previous
            or time.monotonic() - previous[0] > self.settings["follow_seconds"]
            or m.reference
        ):
            return
        if confidential(m.content):
            if direct:
                await m.reply(
                    "민감한 정보가 감지되어 저장 및 전송을 중단했어. 이미 올린 내용도 확인해줘.",
                    mention_author=False,
                )
            return
        if self.waiting >= self.settings["queue"]:
            if direct:
                await m.reply(
                    "요청이 밀려 있어. 조금 뒤에 다시 불러줘.", mention_author=False
                )
            return
        if self.active[uid] >= self.settings["per_user"] and direct:
            await m.reply("⏳ 앞선 요청 처리 중", mention_author=False, delete_after=5)
        self.waiting += 1
        self.active[uid] += 1
        sem = self.per_user.setdefault(
            uid, asyncio.Semaphore(self.settings["per_user"])
        )
        try:
            async with sem:
                await self.answer(m, direct, previous, key, ref, request, force)
        except Exception as e:
            logging.warning("대화 실패 %s", type(e).__name__)
            if not isinstance(e, Blocked) and time.monotonic() - self.last_error > 300:
                self.last_error = time.monotonic()
                try:
                    await self.notify("대화 처리 실패 · " + type(e).__name__)
                except discord.HTTPException:
                    pass
            if direct:
                msg = (
                    str(e)
                    if isinstance(e, Blocked)
                    else "지금은 답변을 만들 수 없어. 잠시 뒤 다시 불러줘."
                )
                await m.reply(msg, mention_author=False)
        finally:
            self.waiting -= 1
            self.active[uid] -= 1
            if not self.active[uid]:
                del self.active[uid], self.per_user[uid]

    async def answer(self, m, direct, previous, key, ref, request, force):
        uid = m.author.id
        text = m.content
        if (
            previous
            and time.monotonic() - previous[0] > self.settings["follow_seconds"]
        ):
            previous = None
        if not direct:
            if not previous:
                return
            verdict = await self.ai.generate(
                f"check:{m.id}",
                uid,
                "바로 앞 대화에 대한 후속 질문이면 YES, 아니면 NO만 출력해.",
                clean(previous[1] + "\n새 메시지: " + text),
                LITE,
                32,
                guild=m.guild.id,
            )
            if verdict.strip().upper() != "YES":
                return
        await respond(self, m, key, ref, previous, request, force)


def register(bot):
    cmd = bot.tree.command

    def admin(i):
        return i.user.id == bot.owner or i.permissions.manage_guild

    @cmd(name="사용량", description="이번 달 전체 사용량과 예약액 확인 (관리자)")
    async def usage(i: discord.Interaction):
        if not admin(i):
            return await i.response.send_message("관리자 전용이야.", ephemeral=True)
        if i.user.id != bot.owner:
            report = await asyncio.to_thread(
                bot.store.report_text, now().strftime("%Y-%m"), guild=i.guild_id
            )
            return await i.response.send_message(report, ephemeral=True)
        limit, paused, total, held = await asyncio.to_thread(bot.store.report)
        await i.response.send_message(
            f"{now():%Y-%m} KST · {'중지' if paused else '자동 한도 적용'}\n예산 ${limit / UNIT:.2f} · 95%에서 차단\n정산 ${(total - held) / UNIT:.6f} · 미정산 ${held / UNIT:.6f}",
            ephemeral=True,
        )

    @cmd(name="관리", description="봇 전체 설정 (소유자)")
    async def manage(
        i: discord.Interaction,
        작업: Literal["중지", "재개", "예산", "프롬프트 갱신"],
        달러: app_commands.Range[int, 1, 1000] = 10,
    ):
        if i.user.id != bot.owner:
            return await i.response.send_message("소유자 전용이야.", ephemeral=True)
        if 작업 == "예산":
            await bot.sql("UPDATE config SET budget=?", 달러 * UNIT)
        elif 작업 == "프롬프트 갱신":
            bot.system = personality()
        else:
            await bot.sql("UPDATE config SET paused=?", int(작업 == "중지"))
        await i.response.send_message(
            f"{작업} 적용 완료" + (f" · 월 ${달러}" if 작업 == "예산" else ""),
            ephemeral=True,
        )

    @cmd(name="기억", description="개인 기억 또는 서버 전체 공유 메모 관리")
    async def memory(
        i: discord.Interaction,
        작업: Literal["개인저장", "서버공유", "개인목록", "공용목록", "삭제"],
        내용: str = "",
    ):
        g, u = i.guild_id, i.user.id
        if 작업 == "삭제":
            ok = (
                내용.isdecimal()
                and len(내용) < 19
                and await asyncio.to_thread(bot.store.delete, g, u, int(내용), admin(i))
            )
            result = "삭제했어." if ok else "삭제할 수 없어. 내용에 메모 번호를 적어줘."
        elif 작업.endswith("목록"):
            rows = await asyncio.to_thread(bot.store.memories, g, u, 작업 == "공용목록")
            result = (
                "\n".join(f"#{idx} {text}" for idx, text in rows)
                or "저장된 기억이 없어."
            )
        elif not 1 <= len(내용.strip()) <= 80 or sensitive(내용):
            result = "민감한 정보 없이 1~80자로 적어줘."
        else:
            shared = 작업 == "서버공유"
            idx = await asyncio.to_thread(bot.store.remember, g, u, 내용, shared)
            result = f"#{idx} " + (
                "서버 전체에 공유했어." if shared else "개인 기억으로 저장했어."
            )
        await i.response.send_message(result[:1900], ephemeral=True)

    @cmd(name="질문", description="개인 기억을 참고해 나만 볼 수 있는 답변 받기")
    async def ask(i: discord.Interaction, 질문: str):
        await i.response.defer(ephemeral=True, thinking=True)
        notes = await asyncio.to_thread(
            private_context, bot.store, i.guild_id, i.user.id, 질문
        )
        try:
            result = await bot.ai.chat(
                i.id,
                i.user.id,
                bot.system + " 이 답변은 요청자만 볼 수 있어.",
                notes,
                질문,
                model=await asyncio.to_thread(bot.store.setting, "model", DEFAULT),
                guild=i.guild_id,
            )
        except Blocked as e:
            result = str(e)
        for start in range(0, len(result), 1900):
            await i.followup.send(result[start : start + 1900], ephemeral=True)

    @cmd(name="알림", description="현재 채널에 일정 알림 등록 (메시지는 공개됨)")
    async def alarm(
        i: discord.Interaction,
        분: app_commands.Range[int, 1, 525600],
        내용: app_commands.Range[str, 1, 500],
        반복: Literal["없음", "매일", "매주"] = "없음",
    ):
        if sensitive(내용):
            return await i.response.send_message(
                "민감한 내용은 알림에 넣을 수 없어.", ephemeral=True
            )
        stamp = int(time.time()) + 분 * 60
        idx = await asyncio.to_thread(
            bot.store.schedule,
            i.guild_id,
            i.channel_id,
            i.user.id,
            stamp,
            내용,
            {"없음": 0, "매일": 86400, "매주": 604800}[반복],
        )
        await i.response.send_message(
            f"#{idx} · <t:{stamp}:f> 이 채널에 알려줄게.", ephemeral=True
        )

    @cmd(name="일정", description="내 알림 조회 또는 번호로 취소")
    async def schedule(i: discord.Interaction, 취소번호: int = 0):
        if 취소번호:
            await bot.sql(
                "DELETE FROM reminders WHERE id=? AND guild=? AND uid=?",
                취소번호,
                i.guild_id,
                i.user.id,
            )
        rows = await bot.sql(
            "SELECT id,stamp,body FROM reminders WHERE guild=? AND uid=? ORDER BY stamp LIMIT 15",
            i.guild_id,
            i.user.id,
        )
        await i.response.send_message(
            "\n".join(f"#{idx} <t:{t}:f> {s[:60]}" for idx, t, s in rows)
            or "등록된 일정이 없어.",
            ephemeral=True,
        )

    @cmd(name="선택", description="쉼표로 구분한 항목 중 하나 선택")
    async def pick(i: discord.Interaction, 후보: str):
        options = [v.strip() for v in 후보.split(",") if v.strip()]
        await i.response.send_message(
            random.choice(options)[:500] if options else "후보가 없어."
        )

    @cmd(name="상태", description="연결 상태 및 프로세스 최대 메모리 확인")
    async def status(i: discord.Interaction):
        disk = shutil.disk_usage(bot.store.path.parent)
        await i.response.send_message(
            f"파일시스템 여유 {disk.free / 1024**2:.0f} MiB · 프로세스 CPU 누적 {time.process_time():.1f}초\n"
            f"지연 {bot.latency * 1000:.0f}ms · 최대 RSS {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.1f} MiB · 채팅 요청 {bot.waiting}개",
            ephemeral=True,
        )


def main():
    os.umask(0o077)

    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False, encoding="utf-8-sig")
    provider = os.getenv("AI_PROVIDER", "gemini").strip().lower()
    if provider not in ("gemini", "vertex"):
        raise SystemExit("AI_PROVIDER 값은 gemini 또는 vertex여야 합니다.")
    auth_var = (
        "GOOGLE_APPLICATION_CREDENTIALS" if provider == "vertex" else "GEMINI_API_KEY"
    )
    required = ("DISCORD_TOKEN", auth_var, "OWNER_ID", "GUILD_IDS")
    missing = [k for k in required if not os.getenv(k, "").strip()]
    if missing:
        raise SystemExit("누락 또는 빈 값 — " + ", ".join(missing))

    vertex = None
    if provider == "vertex":
        vertex = Vertex.load(ROOT / os.environ[auth_var].strip())
    path = Path(os.getenv("DATA_DIR", "data"))
    path.mkdir(parents=True, exist_ok=True)
    bot = Chun(
        int(os.environ["OWNER_ID"]),
        {int(x) for x in os.environ["GUILD_IDS"].split(",")},
        Store(path / "chun.sqlite"),
        "" if vertex else os.environ["GEMINI_API_KEY"],
        vertex=vertex,
    )
    bot.run(os.environ["DISCORD_TOKEN"])


if __name__ == "__main__":
    main()
