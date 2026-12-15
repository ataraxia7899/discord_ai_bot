import asyncio
import base64
import json
import re
import time

import aiohttp

from .store import Blocked, now

# 100만 토큰당 달러. 비용은 마이크로달러 단위로 올림
RATES = {
    "gemini-4-hydrogen": (15, 75),
    "gemini-3.5-flash-lite": (3, 25),
    "gemini-4-neon": (30, 150),
    "gemini-4-carbon": (40, 200),
}
IMAGE = "gemini-3.1-flash-lite-image"
RATES[IMAGE] = (3, 300)
DEFAULT = "gemini-4-hydrogen"
LITE = "gemini-3.5-flash-lite"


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


def clean(text):
    return re.sub(
        r"AIza[\w-]{30,}|(?:[\w-]{23,}\.[\w-]{6}\.[\w-]{20,})|\d{6}-[1-4]\d{6}|(?:비밀번호|인증번호|api[_ ]?key|password|token)\s*[:=]\s*\S+",
        "[가림]",
        text,
        flags=re.IGNORECASE,
    )


class Gemini:
    def __init__(self, store, session, key):
        self.store, self.session, self.key = store, session, key
        self.slots = asyncio.Semaphore(5)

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
    ):
        size = len(prompt.encode()) + len(question.encode())
        if size > 60000:
            raise Blocked("한 번에 보낼 내용이 너무 길어. 나눠서 보내줘.")
        search = feature in ("search", "research", "url")
        image = model == IMAGE
        key = str(req)
        # 재시도는 서버에서 요청 거절이 확인된 경우만 허용
        for attempt in range(4):
            config = {"maxOutputTokens": limit}
            data = {
                "contents": [{"role": "user", "parts": [{"text": question}, *files]}],
                "generationConfig": config,
            }
            if image:
                config["responseModalities"] = ["IMAGE"]
                config["imageConfig"] = {"imageSize": "1K"}
            else:
                config["thinkingConfig"] = {
                    "thinkingLevel": "MINIMAL"
                    if model == LITE
                    else "MEDIUM"
                    if feature in ("research", "analysis")
                    else "LOW"
                }
                data["systemInstruction"] = {"parts": [{"text": prompt}]}
            if search:
                data["tools"] = (
                    [{"urlContext": {}}] if feature == "url" else [{"googleSearch": {}}]
                )
            reserve = cost(
                model,
                size
                + 512
                + sum(
                    50000
                    if f.get("fileData", {}).get("mimeType") == "application/pdf"
                    else 4096
                    for f in files
                )
                + (20000 if search else 0),
                limit,
            ) + (56000 if search else 0)
            start = time.monotonic()
            async with self.slots:
                await asyncio.to_thread(
                    self.store.reserve, key, uid, model, reserve, feature
                )
                ok = False
                retry = 0
                try:
                    result = await self.request(model, data, progress)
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
                        amount = cost(model, inputs, total - inputs) + 14000 * len(
                            queries
                        )
                        await asyncio.to_thread(self.store.settle, key, amount)
                    parts = candidate.get("content", {}).get("parts", [])
                    answer = "".join(
                        p.get("text", "") for p in parts if not p.get("thought")
                    ).strip()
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
                        raise Blocked(
                            "답변을 만들지 못했어. 질문을 바꿔서 다시 물어봐."
                        )
                    if search:
                        links = []
                        for entry in meta.get("groundingChunks", []):
                            web = entry.get("web", {})
                            if web.get("uri", "").startswith("https://"):
                                links.append(web["uri"])
                        for item in candidate.get("urlContextMetadata", {}).get(
                            "urlMetadata", []
                        ):
                            if (
                                item.get("urlRetrievalStatus")
                                == "URL_RETRIEVAL_STATUS_SUCCESS"
                            ):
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
                    ok = True
                    return answer
                except aiohttp.ClientResponseError as exc:
                    if exc.status in (400, 401, 403, 404, 429):
                        await asyncio.to_thread(self.store.settle, key, 0)
                    if (
                        attempt == 3
                        or exc.status not in (429, 503, 502, 504, 404)
                        or image
                        or progress
                        and exc.status == 502
                    ):
                        raise
                    retry = max(
                        2**attempt, int((exc.headers or {}).get("Retry-After", "0"))
                    )
                    if retry > 60:
                        raise
                    if model == DEFAULT and (attempt >= 1 or exc.status == 404):
                        model = LITE
                finally:
                    await asyncio.to_thread(
                        self.store.query,
                        "UPDATE calls SET success=?,ms=? WHERE request=?",
                        int(ok),
                        int((time.monotonic() - start) * 1000),
                        key,
                    )
            await asyncio.sleep(retry)
            key = f"{req}:retry{attempt + 1}"

    async def request(self, model, data, progress):
        method = "streamGenerateContent?alt=sse" if progress else "generateContent"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:{method}"
        )
        async with self.session.post(
            url,
            headers={"x-goog-api-key": self.key},
            json=data,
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
            async for line in r.content:
                if not line.startswith(b"data:"):
                    continue
                event = json.loads(line[5:])
                if "usageMetadata" in event:
                    result["usageMetadata"] = event["usageMetadata"]
                for c in event.get("candidates", []):
                    for p in c.get("content", {}).get("parts", []):
                        if not p.get("thought"):
                            chunks.append(p.get("text", ""))
                await progress("".join(chunks))
            result["candidates"] = [{"content": {"parts": [{"text": "".join(chunks)}]}}]
            return result

    async def chat(self, req, uid, system, context, text, model=DEFAULT, **options):
        prompt = system + "\n한국 시간 " + now().isoformat(timespec="minutes")
        return await self.generate(
            req,
            uid,
            prompt,
            clean("참고 대화\n" + context + "\n현재 질문\n" + text),
            model,
            **options,
        )
