import ast
import operator
import random
import re
from datetime import timedelta

from .store import Blocked, now

OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}


def calc(expr):
    def visit(n):
        if (
            isinstance(n, ast.Constant)
            and type(n.value) in (int, float)
            and abs(n.value) <= 1e15
        ):
            return n.value
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -visit(n.operand)
        if isinstance(n, ast.BinOp) and type(n.op) in OPS:
            result = OPS[type(n.op)](visit(n.left), visit(n.right))
            if abs(result) <= 1e15:
                return result
        raise ValueError

    if len(expr) > 100:
        raise ValueError
    return visit(ast.parse(expr.strip(), mode="eval").body)


def strip_call(text):
    return re.sub(
        r"^(?:야\s*)?(?:춘식(?:아|이야|이)?|<@!?\d+>)[,\s]*", "", text
    ).strip()


def simple(text):
    t = strip_call(text).replace(",", "")
    if re.fullmatch(r"(?:지금 )?(?:몇 시야|몇시야|현재 시간|오늘 날짜)\??", t):
        return now().strftime("%Y-%m-%d %H:%M KST")
    sale = re.fullmatch(r"(\d{1,13})원\s*(\d{1,3}(?:\.\d+)?)%\s*할인.*", t)
    if sale and 0 <= float(sale[2]) <= 100:
        return f"할인가 {int(sale[1]) * (1 - float(sale[2]) / 100):,.0f}원"
    gain = re.fullmatch(r"(\d{1,13})원?에서\s*(\d{1,13})원?\s*수익률.*", t)
    if gain and int(gain[1]):
        return f"수익률 {(int(gain[2]) / int(gain[1]) - 1) * 100:+.2f}%"
    if t.startswith("주사위"):
        return f"🎲 {random.randint(1, 6)}"
    m = re.fullmatch(r"(\d{1,13})원\s*(\d{1,5})명.*", t)
    if m and int(m[2]):
        each, extra = divmod(int(m[1]), int(m[2]))
        return f"1인당 {each:,}원" + (
            f", {extra}명이 1원씩 더 내면 돼." if extra else "이야."
        )
    m = re.fullmatch(
        r"(\d+(?:\.\d+)?)\s*(마일|인치|파운드|km|cm|kg)\s*(?:변환|은|는|이|가)?\??", t
    )
    if m:
        factor, unit = {
            "마일": (1.609344, "km"),
            "인치": (2.54, "cm"),
            "파운드": (0.45359237, "kg"),
            "km": (1 / 1.609344, "마일"),
            "cm": (1 / 2.54, "인치"),
            "kg": (1 / 0.45359237, "파운드"),
        }[m[2]]
        return f"{float(m[1]) * factor:.6g} {unit}"
    m = re.fullmatch(r"(?:계산\s*)?([0-9.()+*/%\s-]+)\s*(?:=|\?)?", t)
    if m:
        try:
            return f"{calc(m[1]):,.12g}"
        except (ArithmeticError, SyntaxError, ValueError):
            return "계산식을 확인해줘."


def alarm(text):
    t = strip_call(text)
    m = re.fullmatch(
        r"(\d{1,5})(분|시간|일)\s*(?:후|뒤)(?:에)?\s*(.+?)\s*알려줘[.!]?", t
    )
    if m and int(m[1]):
        return (
            int(now().timestamp())
            + int(m[1]) * {"분": 60, "시간": 3600, "일": 86400}[m[2]],
            m[3],
            0,
        )
    m = re.fullmatch(
        r"(오늘|내일|모레|매일|매주)\s*(오전|오후|저녁)?\s*(\d{1,2})시\s*(?:(\d{1,2})분)?(?:에)?\s*(.+?)\s*알려줘[.!]?",
        t,
    )
    if m:
        day, ampm, hour, minute, body = m.groups()
        h = int(hour)
        if h > 23 or int(minute or 0) > 59 or ampm and not 1 <= h <= 12:
            raise Blocked("시간을 다시 확인해줘.")
        h = h % 12 + 12 * (ampm != "오전") if ampm else h
        stamp = now().replace(
            hour=h, minute=int(minute or 0), second=0, microsecond=0
        ) + timedelta(days={"내일": 1, "모레": 2}.get(day, 0))
        period = {"매일": 86400, "매주": 604800}.get(day, 0)
        if stamp < now():
            if not period:
                raise Blocked("이미 지난 시간이야.")
            stamp += timedelta(seconds=period)
        return int(stamp.timestamp()), body, period


def route(text):
    # 비용이 큰 작업은 직접적인 요청 표현만 인정한다.
    t = strip_call(text).strip(" .!?~ㅋㅎ")
    if re.search(
        r"(?:하지|지는|진|지)\s*(?:마|말|않)|말고|말구|없이|금지|안\s*해|필요\s*없|않고",
        t,
    ):
        return "chat"
    if re.search(
        r"그려\s*(?:줘|줄래|주세요|봐|주라|주실래요)$|(?:그림|이미지|사진|일러스트|이모지|짤).{0,40}?(?:만들어|생성해|편집해|수정해|바꿔|그려)\s*(?:줘|줄래|주세요|주라|봐|주실래요)?$",
        t,
    ) or re.fullmatch(r"(?:그림|이미지|사진)\s*(?:생성|편집|수정)", t):
        return "image"
    if re.search(
        r"(?:심층\s*조사|제대로\s*조사|깊이\s*조사)(?:해\s*(?:줘|주세요|봐|줄래|주라)?|\s*부탁해)?$",
        t,
    ):
        return "research"
    if "https://" in text or "http://" in text:
        return "url"
    if re.search(
        r"검색|찾아봐|찾아줘|최신|시세|최저가|환율|날씨|뉴스|패치 노트|요즘|사실인지|실시간|주가",
        text,
    ):
        return "search"
    return "chat"


def ttl(text):
    for word, seconds in [
        ("날씨", 900),
        ("환율", 600),
        ("시세", 600),
        ("주가", 600),
        ("패치", 21600),
        ("사양", 604800),
        ("문서", 86400),
        ("가격", 3600),
    ]:
        if word in text:
            return seconds
    return 600
