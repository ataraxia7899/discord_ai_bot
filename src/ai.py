import asyncio
import base64
import json
import logging
import re
import time
from contextlib import AsyncExitStack
from http import HTTPStatus

import aiohttp

from .privacy import clean as clean
from .privacy import confidential
from .store import Blocked, now
from .vertex import InlineBody

HELIUM = "gemini-helium"
HYDROGEN = "gemini-4-hydrogen"
DEFAULT = HELIUM
LITE = "gemini-3.5-flash-lite"
IMAGE = "gemini-3.1-flash-lite-image"
FALLBACKS = {HELIUM: HYDROGEN, HYDROGEN: LITE}

# 100만 토큰당 USD 단가의 10배. 비용은 마이크로달러 단위로 올림
RATES = {
    HELIUM: (15, 75),
    HYDROGEN: (15, 75),
    LITE: (3, 25),
    IMAGE: (3, 300),
    "gemini-4-neon": (30, 150),
    "gemini-4-carbon": (40, 200),
}


def cost(model, inputs, outputs):
    a, b = RATES[model]
    return (inputs * a + outputs * b + 9) // 10


def called(text, bot_id):
    return bool(
        re.search(
            rf"<@!?{bot_id}>|(?<![가-힣\w])춘식(?:아|이야|이)?(?=$|[\s!?.,~ㅋㅎㅠㅜ])",
            text,
        )
    )


FILE_TOKENS = 131072
QUERY_FEE = 14000


def estimate(model, prompt, question, limit, large, feature):
    inputs = (
        FILE_TOKENS if large else len(prompt.encode()) + len(question.encode()) + 512
    )
    # 외부 도구 입력은 요청 전 정확한 길이를 알 수 없어 추가 여유분을 둔다.
    extra = {"url": 1048576, "search": 65536, "research": 131072}.get(feature, 0)
    queries = {"search": 12, "research": 24}.get(feature, 0)
    return cost(model, inputs + extra, limit) + queries * QUERY_FEE


def payload(model, prompt, question, limit, files, feature):
    config = {"maxOutputTokens": limit}
    data = {
        "contents": [{"role": "user", "parts": [{"text": question}, *files]}],
        "generationConfig": config,
    }
    if model == IMAGE:
        config.update(responseModalities=["IMAGE"], imageConfig={"imageSize": "1K"})
    else:
        if model == LITE or (model == HELIUM and feature == "chat"):
            level = "MINIMAL"
        elif feature in ("research", "analysis"):
            level = "MEDIUM"
        else:
            level = "LOW"
        config["thinkingConfig"] = {"thinkingLevel": level}
        data["systemInstruction"] = {"parts": [{"text": prompt}]}
    if feature in ("search", "research", "url"):
        data["tools"] = [{"urlContext" if feature == "url" else "googleSearch": {}}]
    return data


def decode(candidate, meta, image, images, search, feature):
    parts = candidate.get("content", {}).get("parts", [])
    answer = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if image:
        for p in parts:
            blob = p.get("inlineData", {})
            if blob.get("mimeType") in (
                "image/png",
                "image/jpeg",
                "image/webp",
            ):
                images.append(
                    (
                        blob["mimeType"].split("/")[1],
                        base64.b64decode(blob["data"], validate=True),
                    )
                )
                break
        if not images:
            raise Blocked("이미지 생성에 실패했어. 횟수는 돌려줄게.")
        answer = answer or "완성했어!"
    if not answer:
        raise Blocked("답변을 만들지 못했어. 질문을 바꿔서 다시 물어봐.")
    if search:
        links = []
        for entry in meta.get("groundingChunks", []):
            web = entry.get("web", {})
            if web.get("uri", "").startswith("https://"):
                links.append(web["uri"])
        for item in candidate.get("urlContextMetadata", {}).get("urlMetadata", []):
            if item.get("urlRetrievalStatus") == "URL_RETRIEVAL_STATUS_SUCCESS":
                links.append(item["retrievedUrl"])
        if feature == "research" and len(set(links)) < 2:
            raise Blocked("교차 검증할 출처를 충분히 확보하지 못했어.")
        if not links:
            raise Blocked(
                "확인할 수 있는 출처를 받지 못했어. 최신 정보로 단정하기 어려워."
            )
        answer += "\n\n**참고 자료**\n" + "\n".join(
            f"<{url}>" for url in list(dict.fromkeys(links))[:5]
        )
    return answer


class Gemini:
    def __init__(self, store, session, key, *, vertex=None):
        self.store, self.session, self.key = store, session, key
        self.vertex = vertex
        self.base = (
            vertex.base
            if vertex
            else "https://generativelanguage.googleapis.com/v1beta/models"
        )
        self.slots = asyncio.Semaphore(5)

    async def headers(self):
        if self.vertex:
            return await self.vertex.headers()
        return {"x-goog-api-key": self.key}

    def body(self, data):
        if self.vertex and any(
            "inlineData" in part for c in data["contents"] for part in c["parts"]
        ):
            return {"data": InlineBody(data)}
        return {"json": data}

    async def generate(
        self,
        req,
        uid,
        prompt,
        question,
        model=DEFAULT,
        limit=1024,
        *,
        feature="chat",
        files=(),
        progress=None,
        images=None,
        guild=None,
        uploads=None,
        article_url=None,
    ):
        if confidential(question):
            raise Blocked("인증정보나 개인정보를 제거하고 다시 요청해줘.")
        wire = "article" if article_url and feature == "url" else feature
        search = wire in ("search", "research", "url")
        image = model == IMAGE
        if not 1 <= limit <= 4096:
            raise Blocked("출력 토큰 한도를 확인해줘.")
        if len(prompt.encode()) + len(question.encode()) > 60000:
            raise Blocked("한 번에 보낼 내용이 너무 길어. 나눠서 보내줘.")
        async with self.slots, AsyncExitStack() as stack:
            for attempt in range(4):
                key = str(req) if attempt == 0 else f"{req}:retry{attempt}"
                start = time.monotonic()
                # 첨부를 내려받기 전에 예산과 일일 횟수를 한 트랜잭션에서 확보한다.
                large = bool(files or uploads)
                reserve = estimate(model, prompt, question, limit, large, wire)
                await asyncio.to_thread(
                    self.store.reserve, key, uid, model, reserve, feature, guild
                )
                ok = False
                amount = 0
                try:
                    if uploads and not attempt:
                        await asyncio.to_thread(self.store.verify_hold, key)
                        async with asyncio.timeout(180):
                            files, docs = await stack.enter_async_context(uploads)
                        if docs:
                            if confidential(docs):
                                raise Blocked("첨부에서 민감한 정보를 발견했어.")
                            question += "\n첨부 자료: " + docs
                    if len(prompt.encode()) + len(question.encode()) > 60000:
                        raise Blocked("한 번에 보낼 내용이 너무 길어. 나눠서 보내줘.")
                    data = payload(model, prompt, question, limit, files, wire)
                    if files:
                        tokens = await self.count_tokens(model, data["contents"])
                        if tokens + len(prompt.encode()) + 512 > FILE_TOKENS:
                            raise Blocked(
                                "첨부 입력 토큰 한도를 초과했어. 문서를 나눠서 요청해줘."
                            )
                    headers = await self.headers()
                    if large or self.vertex:
                        await asyncio.to_thread(
                            self.store.verify_hold, key, attachments=large
                        )
                    # 전송 이후 비용을 모르면 예약액을 유지한다.
                    amount = None
                    result = await self.request(model, data, progress, headers=headers)
                    usage = result.get("usageMetadata", {})
                    inputs, total = (
                        usage.get("promptTokenCount"),
                        usage.get("totalTokenCount"),
                    )
                    candidate = (result.get("candidates") or [{}])[0]
                    meta = candidate.get("groundingMetadata", {})
                    queries = meta.get("webSearchQueries") or []
                    if (
                        isinstance(inputs, int)
                        and isinstance(total, int)
                        and total >= inputs > 0
                    ):
                        amount = cost(model, inputs, total - inputs) + QUERY_FEE * len(
                            queries
                        )
                    answer = decode(candidate, meta, image, images, search, feature)
                    if article_url:
                        answer += f"\n\n**원문** <{article_url}>"
                    ok = True
                    return answer
                except aiohttp.ClientResponseError as exc:
                    if amount is not None:
                        raise
                    # 헤더, 응답 본문, 예외 문자열에는 키나 사용자 데이터가 포함될 수 있다.
                    try:
                        status = HTTPStatus(exc.status).name
                    except ValueError:
                        status = "UNKNOWN"
                    logging.warning(
                        "[%s] %s · %s · HTTP %d %s",
                        "Vertex AI" if self.vertex else "Gemini",
                        model,
                        "streamGenerateContent" if progress else "generateContent",
                        exc.status,
                        status,
                    )
                    if exc.status in (400, 401, 402, 403, 404, 429):
                        amount = 0
                    if self.vertex and (
                        exc.status in (401, 402, 403)
                        or (exc.status == 404 and model not in FALLBACKS)
                    ):
                        tip = {
                            401: "서비스 계정 인증을 확인해 줘.",
                            402: "Google Cloud 결제 상태를 확인해 줘.",
                            403: "프로젝트 API 활성화와 서비스 계정 권한을 확인해 줘.",
                            404: "global 리전의 모델 제공 여부를 확인해 줘.",
                        }[exc.status]
                        raise Blocked(f"Vertex AI HTTP {exc.status} · {tip}") from None
                    if exc.status == 402:
                        raise Blocked(
                            "Gemini가 결제 문제로 요청을 거절했어(HTTP 402). "
                            "봇 소유자가 AI Studio에서 프로젝트 결제 상태와 선불 잔액을 확인해 줘."
                        ) from None
                    # 5xx/타임아웃은 처리 여부를 확인할 수 없어 재전송하지 않는다.
                    if (
                        attempt == 3
                        or image
                        or not (
                            exc.status == 429
                            or (exc.status == 404 and model in FALLBACKS)
                        )
                    ):
                        raise
                    delay = (exc.headers or {}).get("Retry-After", "0")
                    if not delay.isdecimal() or int(delay) > 60:
                        raise
                    retry = max(2**attempt, int(delay))
                    if model in FALLBACKS and (attempt >= 1 or exc.status == 404):
                        model = FALLBACKS[model]
                finally:
                    await asyncio.to_thread(
                        self.store.finish,
                        key,
                        amount,
                        ok,
                        int((time.monotonic() - start) * 1000),
                    )
                await asyncio.sleep(retry)

    async def count_tokens(self, model, contents):
        async with self.session.post(
            f"{self.base}/{model}:countTokens",
            headers=await self.headers(),
            **self.body({"contents": contents}),
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=30),
        ) as r:
            r.raise_for_status()
            count = (await r.json()).get("totalTokens")
            if not isinstance(count, int) or count <= 0:
                raise Blocked("토큰 수를 확인하지 못해서 생성을 중단했어.")
            return count

    async def request(self, model, data, progress, *, headers=None):
        method = "streamGenerateContent?alt=sse" if progress else "generateContent"
        async with self.session.post(
            f"{self.base}/{model}:{method}",
            headers=headers or await self.headers(),
            **self.body(data),
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=120),
        ) as r:
            r.raise_for_status()
            if not progress:
                if model == IMAGE:
                    raw = bytearray()
                    async for block in r.content.iter_chunked(65536):
                        raw.extend(block)
                        if len(raw) > 8 * 1024**2:
                            raise Blocked(
                                "생성 결과가 너무 커. 작은 이미지로 다시 요청해줘."
                            )
                    return json.loads(raw)
                return await r.json()
            chunks = []
            result = {}
            candidate = {}
            async for line in r.content:
                if not line.startswith(b"data:"):
                    continue
                if line[5:].strip() == b"[DONE]":
                    break
                event = json.loads(line[5:])
                if "usageMetadata" in event:
                    result["usageMetadata"] = event["usageMetadata"]
                for c in event.get("candidates", []):
                    for field in ("urlContextMetadata", "groundingMetadata"):
                        if c.get(field):
                            candidate.setdefault(field, {}).update(c[field])
                    for p in c.get("content", {}).get("parts", []):
                        if not p.get("thought"):
                            chunks.append(p.get("text", ""))
                await progress("".join(chunks))
            candidate["content"] = {"parts": [{"text": "".join(chunks)}]}
            result["candidates"] = [candidate]
            return result

    async def chat(self, req, uid, system, context, text, model=DEFAULT, **options):
        prompt = system + "\n한국 시간 " + now().isoformat(timespec="minutes")
        return await self.generate(
            req,
            uid,
            prompt,
            "참고 대화\n" + context + "\n현재 질문\n" + text,
            model,
            **options,
        )
