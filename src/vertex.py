"""Vertex AI global REST 인증과 대용량 첨부 요청 전송."""

import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass
from typing import BinaryIO

import aiohttp

from .store import Blocked


class Vertex:
    def __init__(self, project, credentials):
        if not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
            raise SystemExit("Google Cloud 프로젝트 ID를 확인하세요.")
        self.base = (
            f"https://aiplatform.googleapis.com/v1/projects/{project}"
            "/locations/global/publishers/google/models"
        )
        self.credentials = credentials
        self.lock = asyncio.Lock()

    @classmethod
    def load(cls, path):
        from google.oauth2.service_account import Credentials

        try:
            info = json.loads(path.read_text(encoding="utf-8-sig"))
            if (
                info["type"] != "service_account"
                or info["token_uri"] != "https://oauth2.googleapis.com/token"
                or info.get("universe_domain", "googleapis.com") != "googleapis.com"
            ):
                raise ValueError
            credentials = Credentials.from_service_account_info(
                info, scopes=["https://www.googleapis.com/auth/cloud-platform"]
            )
            return cls(info["project_id"], credentials)
        except Exception:
            raise SystemExit(
                "GOOGLE_APPLICATION_CREDENTIALS 경로와 Google 서비스 계정 JSON을 확인하세요."
            ) from None

    def _refresh(self):
        import urllib3
        from google.auth.transport.urllib3 import Request

        with urllib3.PoolManager(timeout=15, retries=False) as pool:
            self.credentials.refresh(Request(pool))

    async def headers(self):
        async with self.lock:
            if not self.credentials.valid:
                try:
                    await asyncio.to_thread(self._refresh)
                except Exception as exc:
                    logging.warning("[Vertex AI] 인증 실패 %s", type(exc).__name__)
                    raise Blocked("Vertex AI 서비스 계정 인증을 확인해 줘.") from None
            return {"Authorization": "Bearer " + self.credentials.token}


@dataclass
class InlineFile:
    file: BinaryIO
    size: int


def _segments(value):
    """JSON의 파일 필드만 전송 시점에 인코딩한다."""
    if isinstance(value, InlineFile):
        yield b'"'
        yield value
        yield b'"'
    elif isinstance(value, dict):
        yield b"{"
        for i, (k, v) in enumerate(value.items()):
            if i:
                yield b","
            yield json.dumps(k).encode() + b":"
            yield from _segments(v)
        yield b"}"
    elif isinstance(value, (tuple, list)):
        yield b"["
        for i, v in enumerate(value):
            if i:
                yield b","
            yield from _segments(v)
        yield b"]"
    else:
        yield json.dumps(value, ensure_ascii=False).encode()


class InlineBody(aiohttp.payload.Payload):
    """countTokens와 생성 요청마다 같은 임시 파일을 처음부터 다시 읽는다."""

    def __init__(self, body):
        super().__init__(body, content_type="application/json")
        self.segments = list(_segments(body))
        self._size = sum(
            ((s.size + 2) // 3) * 4 if isinstance(s, InlineFile) else len(s)
            for s in self.segments
        )

    def decode(self, encoding="utf-8", errors="strict"):
        raise TypeError("스트리밍 요청 본문")

    async def write(self, writer):
        for segment in self.segments:
            if isinstance(segment, bytes):
                await writer.write(segment)
                continue
            segment.file.seek(0)
            left = segment.size
            while left:
                n = min(left, 3 * 32768)
                block = await asyncio.to_thread(segment.file.read, n)
                if len(block) != n:
                    raise OSError("첨부 크기가 달라졌습니다.")
                await writer.write(base64.b64encode(block))
                left -= n
