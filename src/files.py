import asyncio
import logging
import re
import tempfile
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

from defusedxml.ElementTree import iterparse

from .privacy import clean
from .store import Blocked
from .vertex import InlineFile

M = 1024**2
TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
}
TEXT = set(
    ".txt .md .log .csv .tsv .json .yaml .yml .py .js .ts .html .css .java .toml .sql .go .rs .c .cpp .xml".split()
)
OFFICE = {
    ".docx": r"word/document.xml",
    ".pptx": r"ppt/slides/slide\d+.xml",
    ".xlsx": r"xl/(sharedStrings|worksheets/sheet\d+).xml",
}


def validate(items):
    if len(items) > 5 or sum(i.size for i in items) > 30 * M:
        raise Blocked("첨부는 최대 5개, 합계 30MB까지 가능해.")
    for item in items:
        ext = Path(item.filename).suffix.lower()
        if ext not in TYPES and ext not in TEXT and ext not in OFFICE:
            raise Blocked("이 파일 형식은 지원하지 않아.")
        if (
            not 0
            < item.size
            <= (10 if TYPES.get(ext, "").startswith("image") else 20) * M
        ):
            raise Blocked("이미지는 10MB, 문서는 20MB까지 가능해.")


def extract(f, ext):
    if ext in TEXT:
        raw = f.read(24001)
        return clean(raw[:24000].decode("utf-8-sig", "replace")) + (
            "\n[이후 생략]" if len(raw) > 24000 else ""
        )
    parts = []
    size = 0
    with ZipFile(f) as z:
        if len(z.filelist) > 1500 or sum(i.file_size for i in z.filelist) > 32 * M:
            raise Blocked("압축 해제 후 용량이 너무 커.")
        strings = []
        for entry in sorted(z.namelist()):
            if not re.fullmatch(OFFICE[ext], entry):
                continue
            parts.append(entry)
            shared = entry.endswith("sharedStrings.xml")
            with z.open(entry) as stream:
                # 처리한 셀과 행은 부모에서도 제거해 빈 노드가 커지지 않도록 한다.
                parents = []
                capture = None
                for event, e in iterparse(
                    stream, events=("start", "end"), forbid_dtd=True
                ):
                    tag = e.tag.split("}")[-1]
                    if event == "start":
                        if len(parents) >= 128:
                            raise Blocked("문서의 중첩이 너무 깊어.")
                        parents.append(e)
                        if ext == ".xlsx" and tag in ("si", "c") and capture is None:
                            capture = e
                        continue
                    parents.pop()
                    if capture is not None and capture is not e:
                        continue
                    value = ""
                    if e is capture:
                        value = "".join(e.itertext())
                        capture = None
                        if shared:
                            if len(strings) >= 18000:
                                return clean(" ".join(parts)[:18000]) + " [이후 생략]"
                            strings.append(value)
                        elif (
                            e.get("t") == "s"
                            and value.isdecimal()
                            and len(value) < 9
                            and int(value) < len(strings)
                        ):
                            value = strings[int(value)]
                        if not shared:
                            value = e.get("r", "") + "=" + value
                    elif ext != ".xlsx" and tag == "t":
                        value = e.text or ""
                    e.clear()
                    if parents:
                        parents[-1].remove(e)
                    if value:
                        size += len(value) + 1
                        if not shared:
                            parts.append(value)
                        if size > 18000:
                            return clean(" ".join(parts)[:18000]) + " [이후 생략]"
    return clean(" ".join(parts))


async def upload(bot, f, size, mime):
    auth = {"x-goog-api-key": bot.key}
    headers = {
        **auth,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size),
        "X-Goog-Upload-Header-Content-Type": mime,
    }
    async with bot.session.post(
        "https://generativelanguage.googleapis.com/upload/v1beta/files",
        headers=headers,
        json={"file": {"displayName": "attachment"}},
        allow_redirects=False,
    ) as r:
        r.raise_for_status()
        target = r.headers["X-Goog-Upload-URL"]
        if (
            urlsplit(target).scheme != "https"
            or urlsplit(target).hostname != "generativelanguage.googleapis.com"
        ):
            raise Blocked("업로드 주소를 확인할 수 없어.")
    async with bot.session.post(
        target,
        headers={
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
            "Content-Length": str(size),
            "Content-Type": mime,
        },
        data=f,
        allow_redirects=False,
    ) as r:
        r.raise_for_status()
        return (await r.json())["file"]


@asynccontextmanager
async def attachments(bot, items):
    validate(items)
    remote = []
    temp_files = ExitStack()
    parts = []
    documents = []
    try:
        for item in items:
            ext = Path(item.filename).suffix.lower()
            if urlsplit(item.url).hostname not in (
                "cdn.discordapp.com",
                "media.discordapp.net",
            ) or not item.url.startswith("https://"):
                raise Blocked("Discord 첨부만 처리할 수 있어.")
            with ExitStack() as local:
                inline = bot.vertex is not None and ext in TYPES
                stack = temp_files if inline else local
                f = stack.enter_context(
                    tempfile.TemporaryFile(dir=bot.store.path.parent)
                )
                async with bot.session.get(item.url, allow_redirects=False) as r:
                    r.raise_for_status()
                    async for block in r.content.iter_chunked(65536):
                        if f.tell() + len(block) > item.size:
                            raise Blocked("첨부파일 크기가 달라졌어.")
                        f.write(block)
                if f.tell() != item.size:
                    raise Blocked("다운로드가 완료되지 않았어.")
                f.seek(0)
                if inline:
                    parts.append(
                        {
                            "inlineData": {
                                "mimeType": TYPES[ext],
                                "data": InlineFile(f, item.size),
                            }
                        }
                    )
                elif ext in TYPES:
                    file = await upload(bot, f, item.size, TYPES[ext])
                    remote.append(file["name"])
                    parts.append(
                        {"fileData": {"fileUri": file["uri"], "mimeType": TYPES[ext]}}
                    )
                else:
                    documents.append(await asyncio.to_thread(extract, f, ext))
        yield parts, "\n".join(documents)
    finally:
        temp_files.close()
        for name in remote:
            if not re.fullmatch("files/[a-zA-Z0-9_-]+", name):
                continue
            try:
                async with bot.session.delete(
                    "https://generativelanguage.googleapis.com/v1beta/" + name,
                    headers={"x-goog-api-key": bot.key},
                    allow_redirects=False,
                    timeout=15,
                ) as r:
                    r.raise_for_status()
            except Exception:
                logging.warning("Gemini 임시 첨부 삭제 실패")
