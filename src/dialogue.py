import asyncio
import io
import logging
import re
import time
from contextlib import AsyncExitStack

import discord

from .ai import DEFAULT, HELIUM, HYDROGEN, IMAGE, called, clean
from .files import attachments
from .local import alarm, route, simple, strip_call, ttl
from .memory import adapt, consolidate
from .privacy import confidential, device_slot
from .privacy import sensitive as sensitive
from .store import Blocked


def chunks(text):
    buf = ""
    for line in text.splitlines(keepends=True):
        while line:
            n = min(1850 - len(buf), len(line))
            buf += line[:n]
            line = line[n:]
            if len(buf) == 1850:
                opened = buf.count("```") % 2
                yield buf + ("\n```" if opened else "")
                buf = "```\n" if opened else ""
    if buf.strip():
        yield buf


class Controls(discord.ui.View):
    def __init__(self, bot, m, answer="", task=None):
        super().__init__(timeout=180)
        self.bot, self.m, self.answer, self.task = bot, m, answer, task
        for button in self.children[:]:
            if (button.label == "중지") != bool(task):
                self.remove_item(button)

    async def interaction_check(self, i):
        if (
            i.user.id != self.m.author.id
            or i.guild_id not in self.bot.allowed
            or (i.guild_id, i.user.id) in self.bot.banned
        ):
            await i.response.send_message("요청자만 사용할 수 있어.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="중지", style=discord.ButtonStyle.danger)
    async def stop_request(self, i, b):
        if not self.task.done():
            self.task.cancel()
        await i.response.edit_message(content="생성을 중지했어.", view=None)

    @discord.ui.button(label="재생성")
    async def retry(self, i, b):
        await i.response.defer()
        self.stop()
        await i.message.edit(view=None)
        await asyncio.create_task(self.bot.on_message(self.m, request=i.id))

    @discord.ui.button(label="추가 조사")
    async def research(self, i, b):
        await i.response.defer()
        await asyncio.create_task(
            self.bot.on_message(self.m, request=i.id, force="research")
        )

    @discord.ui.button(label="파일")
    async def download(self, i, b):
        await i.response.send_message(
            file=discord.File(io.BytesIO(self.answer.encode()), filename="answer.txt"),
            ephemeral=True,
        )

    @discord.ui.button(label="기억")
    async def remember(self, i, b):
        note = self.answer[:80]
        if sensitive(note):
            return await i.response.send_message(
                "민감한 내용이나 링크는 저장하지 않아.", ephemeral=True
            )
        idx = await asyncio.to_thread(
            self.bot.store.remember, i.guild_id, i.user.id, note
        )
        await i.response.send_message(f"개인 기억 #{idx} · {note}", ephemeral=True)

    @discord.ui.button(label="삭제")
    async def delete(self, i, b):
        await i.response.defer()
        for msg in getattr(self, "messages", [i.message]):
            try:
                await msg.delete()
            except discord.NotFound:
                pass
        self.stop()


async def local(bot, m):
    text = m.content
    g, u = m.guild.id, m.author.id
    result = simple(text)
    if result:
        return result
    schedule = alarm(text)
    if schedule:
        stamp, title, period = schedule
        if sensitive(title) or len(title) > 500:
            raise Blocked("민감한 정보 없이 500자 이내로 적어줘.")
        idx = await asyncio.to_thread(
            bot.store.schedule, g, m.channel.id, u, stamp, title, period
        )
        return f"#{idx} · <t:{stamp}:f> 이 채널에 알려줄게."
    t = strip_call(text)
    match = re.fullmatch(r"(.+?)\s*기억해\s*(?:줘|둬|놔)[.!]?", t)
    if match:
        note = match[1].strip()
        if sensitive(note) or not 1 <= len(note) <= 80:
            raise Blocked("민감한 내용 없이 80자 이내로 적어줘.")
        idx = await asyncio.to_thread(bot.store.remember, g, u, note)
        return f"개인 기억 #{idx}에 저장했어. 공유하려면 /기억 을 사용해."
    if await asyncio.to_thread(bot.store.setting, "off:memory") == "1":
        return
    if re.search("존댓말로|반말로|짧게 대답|자세히 대답|장난 (?:치지|금지)", t):
        style = re.search(
            "존댓말로|반말로|짧게 대답|자세히 대답|장난 (?:치지|금지)", t
        )[0]
        await asyncio.to_thread(bot.store.put, f"style:{g}:{u}", style)
    if len(t) > 80 or sensitive(t) or re.search(r"[?？ㅋ]|기억하지", t):
        return
    kind = device_slot(t)
    if not kind and re.match("^(?:나는|내가|내 )", t):
        if re.search("개발 중|프로젝트", t):
            kind = "project"
        elif re.search("취미|좋아해|선호해", t):
            kind = "auto"
    if kind:
        await asyncio.to_thread(
            bot.store.remember, g, u, t, False, kind, 180 if kind == "project" else 0
        )


async def respond(bot, m, key, ref, previous, request, force):
    uid, g = m.author.id, m.guild.id
    req = request or m.id
    text = m.content
    if confidential(text):
        raise Blocked("인증정보나 개인정보가 포함된 요청은 저장하거나 전송하지 않아.")
    if not request:
        result = await local(bot, m)
        if result:
            await m.reply(result, mention_author=False)
            return
    items = list(getattr(m, "attachments", [])) or (
        list(ref.attachments) if ref else []
    )
    mode = force or route(text)
    if mode == "chat" and previous and not called(text, bot.user.id):
        old = route(previous[1].split("\n춘식이:")[0])
        if old == "search" and re.search(
            "오늘|내일|그럼|지역|어제|모레|은[?？]|는[?？]", text
        ):
            mode = "search"
    if mode == "chat" and ref and "https://" in ref.content and not items:
        mode = "url"
    if items and await asyncio.to_thread(bot.store.setting, "off:analysis") == "1":
        raise Blocked("첨부 분석 기능을 꺼 뒀어.")
    if items:
        limit, paused, total, _ = await asyncio.to_thread(bot.store.report)
        if paused or total * 100 >= 95 * limit:
            raise Blocked("유료 요청이 중지되어 첨부파일을 전송하지 않았어.")
    if items and mode == "chat":
        mode = "analysis"
    if mode in ("research", "image", "analysis") and bot.pressure():
        raise Blocked("서버 자원이 부족해. 잠시 후 시도해줘.")
    if (
        mode in ("research", "image", "analysis", "search", "url")
        and await asyncio.to_thread(bot.store.setting, "off:" + mode) == "1"
    ):
        raise Blocked("비활성화된 기능이야.")
    context = await bot.history_text(m, ref)
    channel_context = bool(context)
    if previous:
        context += "\n내 직전 대화: " + previous[1]
    if await asyncio.to_thread(bot.store.setting, "off:memory") != "1":
        common = await asyncio.to_thread(bot.store.memories, g, uid, True)
        if common:
            context += "\n공용 기억: " + "\n".join(t for _, t in common)[:900]
        style = await asyncio.to_thread(adapt, bot.store, g, uid)
        if style:
            context += "\n사용자 말투 선호: " + style
    model = await asyncio.to_thread(bot.store.setting, "model", DEFAULT)
    if mode == "image":
        model = IMAGE
    elif text.startswith(("춘식아 카본으로 ", "춘식아 Carbon ")):
        model = "gemini-4-carbon"
    elif mode == "research" or re.search(
        "네온으로|복잡한 코드|아키텍처 분석|심층 분석", text
    ):
        model = "gemini-4-neon"
    elif text.lower().startswith(("춘식아 헬륨으로 ", "춘식아 helium ")):
        model = HELIUM
    elif text.lower().startswith(
        ("춘식아 하이드로젠으로 ", "춘식아 하이드로겐으로 ", "춘식아 hydrogen ")
    ):
        model = HYDROGEN
    images = []
    status = None
    last = time.monotonic()

    async def show(body):
        nonlocal status
        if status is None:
            status = await m.reply(
                body,
                view=Controls(bot, m, task=asyncio.current_task()),
                mention_author=False,
            )
        else:
            await status.edit(content=body)

    async def progress(body):
        nonlocal last
        if time.monotonic() - last > 2 and len(body) > 50:
            last = time.monotonic()
            await show(body[:1800] + " …")

    cachekey = (g, m.channel.id, uid, model, text)
    cached = bot.cache.get(cachekey)
    cacheable = (
        mode == "search"
        and not items
        and not ref
        and not request
        and not previous
        and not channel_context
        and not re.search("최신|다시|재검색", text)
    )
    try:
        if cacheable and cached and cached[0] > time.monotonic():
            answer = cached[1]
        else:
            async with m.channel.typing(), AsyncExitStack() as stack:
                if mode != "chat":
                    await show(
                        {
                            "research": "📚 자료 조사 중",
                            "analysis": "📄 첨부 분석 중",
                            "image": "🎨 이미지 생성 중",
                        }.get(mode, "🔍 검색 중")
                    )
                if mode in ("research", "image"):
                    await stack.enter_async_context(bot.heavy[mode])
                uploads = None
                if items:
                    await stack.enter_async_context(bot.heavy["analysis"])
                    if (g, uid) in bot.banned or g not in bot.allowed or bot.pressure():
                        raise Blocked("현재 첨부 처리를 시작할 수 없어.")
                    uploads = attachments(bot, items)
                system = bot.system
                if mode == "research":
                    system += "\n공식 자료와 독립적인 여러 출처를 비교해 날짜, 근거, 한계와 결론을 정리해."
                if mode == "image":
                    context = ""
                answer = await bot.ai.chat(
                    req,
                    uid,
                    system,
                    context,
                    text,
                    model,
                    feature=mode,
                    uploads=uploads,
                    guild=g,
                    limit=4096 if mode in ("research", "image") else 2048,
                    progress=progress if mode == "chat" else None,
                    images=images,
                )
                if cacheable:
                    bot.cache[cachekey] = (time.monotonic() + ttl(text), answer)
                    if len(bot.cache) > 40:
                        bot.cache.popitem(last=False)
        messages = []
        pieces = list(chunks(answer))
        for j, piece in enumerate(pieces):
            opts = {}
            if j == 0 and images:
                ext, blob = images[0]
                opts["file"] = discord.File(io.BytesIO(blob), filename="chun." + ext)
            if j == len(pieces) - 1 and (len(answer) > 240 or mode != "chat"):
                opts["view"] = Controls(bot, m, answer)
                opts["view"].messages = messages
            if j == 0 and status:
                if "file" in opts:
                    opts["attachments"] = [opts.pop("file")]
                messages.append(
                    await status.edit(content=piece, **{"view": None, **opts})
                )
                status = None
            else:
                messages.append(await m.reply(piece, mention_author=False, **opts))
    except Exception:
        if status:
            await status.edit(content="작업을 완료하지 못했어.", view=None)
        raise
    if (
        not sensitive(text)
        and "기억하지" not in text
        and not device_slot(strip_call(text))
        and not items
        and await asyncio.to_thread(bot.store.setting, "off:memory") != "1"
    ):
        await bot.sql(
            "INSERT INTO turns VALUES(?,?,?,?,?,?)",
            g,
            m.channel.id,
            uid,
            clean(text)[:500],
            clean(answer)[:1200],
            int(time.time()),
        )
        try:
            await consolidate(bot, req, g, uid)
        except Exception as exc:
            logging.warning("이전 질문 요약 건너뜀 %s", type(exc).__name__)
    if key not in bot.latest or bot.latest[key][2] < req:
        bot.latest[key] = (
            time.monotonic(),
            text[:280] + "\n춘식이: " + answer[:500],
            req,
        )
        bot.latest.move_to_end(key)
        if len(bot.latest) > 128:
            bot.latest.popitem(last=False)
