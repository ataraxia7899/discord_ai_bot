"""키와 실제 데이터 없이 Linux에서 실행하는 오프라인 자원 점검."""

import asyncio
import json
import platform
import resource
import tempfile
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from bot import Chun, bound_workers
from src.ai import Gemini
from src.store import Store


def rss():
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)


async def respond(request):
    await request.json()
    await asyncio.sleep(0.1)
    return web.json_response(
        {
            "candidates": [{"content": {"parts": [{"text": "안녕" * 200}]}}],
            "usageMetadata": {"promptTokenCount": 3300, "totalTokenCount": 3800},
        }
    )


async def probe():
    bound_workers()
    app = web.Application()
    app.router.add_post("/", respond)
    stats = {"python": platform.python_version(), "import_MiB": rss()}
    with tempfile.TemporaryDirectory() as tmp:
        db = Store(Path(tmp) / "tmp.sqlite")
        with db.connect() as conn:
            stats["fts5"] = bool(
                conn.execute(
                    "SELECT sqlite_compileoption_used('ENABLE_FTS5')"
                ).fetchone()[0]
            )
        bot = Chun(1, {1}, db, "offline")
        stats["client_MiB"] = rss()
        async with TestServer(app) as server, aiohttp.ClientSession() as session:

            class Local:
                def post(self, url, **kwargs):
                    return session.post(server.make_url("/"), **kwargs)

            ai = Gemini(db, Local(), "offline")
            for n in [1, 3, 5]:
                await asyncio.gather(
                    *(
                        ai.chat(f"{n}/{i}", i, bot.system, "대화" * 1800, "질문" * 200)
                        for i in range(n)
                    )
                )
                stats[f"peak_{n}_MiB"] = rss()
        await bot.close()
        stats["settled"] = db.report()[2:] == (9 * 8700, 0)
        if not stats["settled"]:
            raise RuntimeError("정산 확인 실패")
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    asyncio.run(probe())
