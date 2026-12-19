"""공개 HTTPS 문서 한 건만 읽는다. 인증, 쿠키, 리디렉션, 스크립트 실행 없음."""

import asyncio
import ipaddress
import re
import socket
import time
from collections import OrderedDict
from html.parser import HTMLParser

import aiohttp
from yarl import URL

from .privacy import confidential

MAX_BYTES = 2 * 1024**2
_cache = OrderedDict()
_gate = asyncio.Semaphore(1)


class PublicResolver(aiohttp.ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        rows = await super().resolve(host, port, family)
        for row in rows:
            ip = ipaddress.ip_address(row["host"])
            if ip.version != 4 or not ip.is_global or ip.is_multicast or ip.is_reserved:
                raise OSError("non-public address")
        return rows


def target(text):
    links = re.findall(r'https?://[^\s<>"`]+', text, re.I)
    if len(links) != 1 or len(links[0]) > 1024:
        return None
    raw = links[0]
    if any(c in raw for c in "@?#\\") or confidential(raw):
        return None
    try:
        u = URL(raw)
        if (
            u.scheme == "https"
            and u.port == 443
            and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", u.raw_host or "")
            and not (u.raw_host or "").endswith((".internal", ".localhost", ".local"))
        ):
            return u
    except (ValueError, UnicodeError):
        pass
    return None


class Article(HTMLParser):
    skip = {
        "script",
        "style",
        "nav",
        "aside",
        "footer",
        "form",
        "noscript",
        "svg",
        "template",
        "button",
    }

    def __init__(self):
        super().__init__()
        self.hidden = []
        self.level = 0
        self.parts = []
        self.size = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.skip:
            self.hidden.append(tag)
        elif not self.hidden and tag in ("article", "main"):
            self.level += 1

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag in ("article", "main"):
            self.level = max(0, self.level - 1)

    def handle_data(self, data):
        if self.level and not self.hidden and self.size < 20000 and data.strip():
            part = " ".join(data.strip()[: 20000 - self.size].split())
            self.parts.append(part)
            self.size += len(part) + 1


def extract(raw, charset):
    parser = Article()
    html = raw.decode(charset or "utf-8")
    if html.count("<") > 30000 or re.search(r"<[^<>]{32768}", html):
        return None
    parser.feed(html)
    parser.close()
    body = " ".join(parser.parts)
    return body if len(body) >= 300 and not confidential(body) else None


async def download(url):
    conn = aiohttp.TCPConnector(resolver=PublicResolver(), family=socket.AF_INET)
    async with aiohttp.ClientSession(
        connector=conn, cookie_jar=aiohttp.DummyCookieJar(), auto_decompress=False
    ) as session:
        async with session.get(
            url, allow_redirects=False, headers={"Accept-Encoding": "identity"}
        ) as r:
            if (
                r.status != 200
                or r.content_type != "text/html"
                or r.headers.get("Content-Encoding", "identity") != "identity"
                or (r.content_length or 0) > MAX_BYTES
            ):
                return None, False
            raw = bytearray()
            async for chunk in r.content.iter_chunked(32768):
                if len(raw) + len(chunk) > MAX_BYTES:
                    return None, False
                raw.extend(chunk)
            policy = r.headers.get("Cache-Control", "").lower()
            lifetime = re.search(r"(?:^|,)\s*max-age=(\d{1,9})(?:,|$)", policy)
            public = (
                "public" in policy.split(", ")
                and lifetime
                and int(lifetime[1]) >= 1800
                and not re.search("private|no-store|no-cache|must-revalidate", policy)
                and "Set-Cookie" not in r.headers
                and "Age" not in r.headers
            )
            charset = (r.charset or "utf-8").lower()
            if charset not in ("utf-8", "utf8", "euc-kr", "cp949"):
                return None, False
            return await asyncio.to_thread(extract, raw, charset), public


async def read(url, scope, refresh=False):
    key = (*scope, str(url))
    if _gate.locked():
        return None
    async with _gate:
        entry = _cache.pop(key, None)
        if not refresh and entry and entry[0] > time.monotonic():
            _cache[key] = entry
            return entry[1]
        try:
            async with asyncio.timeout(5):
                body, public = await download(url)
        except (
            aiohttp.ClientError,
            OSError,
            ValueError,
            AssertionError,
            OverflowError,
        ):
            return None
        if (
            body
            and public
            and not re.search(r"[\w-]{32,}|token|secret|invite|share", url.path, re.I)
        ):
            _cache[key] = (time.monotonic() + 1800, body)
            if len(_cache) > 12:
                _cache.popitem(last=False)
        return body
