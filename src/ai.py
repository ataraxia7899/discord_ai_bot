import asyncio
import re

import aiohttp

from .store import Blocked, now

# 100만 토큰당 달러. 비용은 마이크로달러 단위로 올림
RATES = {
    "gemini-4-hydrogen": (15, 75),
    "gemini-3.5-flash-lite": (3, 25),
    "gemini-4-neon": (30, 150),
    "gemini-4-carbon": (40, 200),
}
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

    async def generate(self, req, uid, prompt, question, model=DEFAULT, limit=1024):
        size = len(prompt.encode()) + len(question.encode())
        if size > 24000:
            raise Blocked("한 번에 보낼 내용이 너무 길어. 나눠서 보내줘.")
        data = {
            "systemInstruction": {"parts": [{"text": prompt}]},
            "contents": [{"role": "user", "parts": [{"text": question}]}],
            "generationConfig": {
                "maxOutputTokens": limit,
                "thinkingConfig": {
                    "thinkingLevel": "MINIMAL" if model == LITE else "LOW"
                },
            },
        }
        async with self.slots:
            await asyncio.to_thread(
                self.store.reserve, str(req), uid, model, cost(model, size + 512, limit)
            )
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            async with self.session.post(
                url,
                headers={"x-goog-api-key": self.key},
                json=data,
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=45),
            ) as r:
                r.raise_for_status()
                result = await r.json()
            usage = result.get("usageMetadata", {})
            inputs, total = usage.get("promptTokenCount"), usage.get("totalTokenCount")
            if (
                isinstance(inputs, int)
                and isinstance(total, int)
                and total >= inputs > 0
            ):
                await asyncio.to_thread(
                    self.store.settle, str(req), cost(model, inputs, total - inputs)
                )
            parts = (
                (result.get("candidates") or [{}])[0]
                .get("content", {})
                .get("parts", [])
            )
            answer = "".join(
                p.get("text", "") for p in parts if not p.get("thought")
            ).strip()
            if not answer:
                raise Blocked("답변을 만들지 못했어. 질문을 바꿔서 다시 물어봐.")
            return answer

    async def chat(self, req, uid, system, context, text, model=DEFAULT):
        prompt = system + "\n한국 시간 " + now().isoformat(timespec="minutes")
        return await self.generate(
            req,
            uid,
            prompt,
            clean("참고 대화\n" + context + "\n현재 질문\n" + text),
            model,
        )
