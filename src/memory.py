"""비공개 개인화에는 본인이 입력한 문장만 사용한다."""

import re
import time

from .ai import clean
from .store import now


def private_context(store, g, u, question):
    if store.setting("off:memory") == "1":
        return ""
    rows = store.query(
        "SELECT body FROM memory WHERE guild=? AND uid=? AND shared=0 ORDER BY id DESC LIMIT 300",
        g,
        u,
    )
    terms = set(re.findall(r"[A-Za-z0-9가-힣]{2,}", question.lower()))

    tokens = " OR ".join('"' + t + '"' for t in sorted(terms)[:12])
    if tokens and store.query("SELECT 1 FROM sqlite_master WHERE name='words'"):
        hits = store.query(
            "SELECT memory.body FROM words JOIN memory ON memory.id=words.rowid WHERE words MATCH ? AND guild=? AND uid=? AND shared=0 ORDER BY rank LIMIT 12",
            tokens,
            g,
            u,
        )
        rows = list(dict.fromkeys(hits + rows))

    def rank(row):
        return sum(word[:3] in row[0].lower() for word in terms)

    relevant = sorted(rows, key=rank, reverse=True)[:12]
    turns = store.query(
        "SELECT question,stamp FROM turns WHERE g=? AND u=? AND stamp>? ORDER BY stamp DESC LIMIT 50",
        g,
        u,
        int(time.time()) - 2592000,
    )
    history = []
    for q, t in sorted(turns, key=rank, reverse=True)[:8]:
        day = now().fromtimestamp(t, tz=now().tzinfo).date()
        history.append(f"{day} · {clean(q[:140])}")
    return (
        "내 개인 기억\n"
        + "\n".join(row[0] for row in relevant)
        + "\n과거 내 질문\n"
        + "\n".join(history)
    )


def adapt(store, g, u):
    if store.setting("off:memory") == "1":
        return ""
    style = store.setting(f"style:{g}:{u}")
    rows = store.query(
        "SELECT question FROM turns WHERE g=? AND u=? ORDER BY stamp DESC LIMIT 20",
        g,
        u,
    )
    if not style and len(rows) >= 5:
        polite = sum(bool(re.search("요[.?!]?$|습니다", t[0])) for t in rows)
        style = "존댓말" if polite * 2 > len(rows) else "친근한 반말"
    if len(rows) < 3:
        style += " 처음에는 놀리거나 욕하지 않기."
    elif len(rows) >= 15:
        style += " 자주 대화하는 상대. 친근하게 답하되 사적인 사실은 언급하지 않기."
    return style
