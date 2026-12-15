"""텍스트 저장 및 외부 전송 공통 필터."""

import re
import unicodedata

_CREDENTIAL = re.compile(
    r"비\s*밀\s*번\s*호|비번|패스워드|인증\s*(?:번호|코드)|일회용\s*코드|보안\s*코드|"
    r"(?:api|에이피아이|액세스|접근|인증|비밀|시크릿|개인|암호화|백업)[\s_-]*(?:키|key)|"
    r"(?:디스코드|봇|인증|액세스|접근|api)\s*토큰|토큰\s*[:=]|주민(?:등록)?번호|계좌\s*번호|카드\s*번호|"
    r"password|passwd|client[_ -]?secret|private[_ -]?key|authorization\s*:|bearer\s+|"
    r"(?:access|discord|refresh|auth|bot)[ _-]*token|\b(?:token|otp|pin)\s*[:=]|"
    r"AIza[\w-]{30,}|[\w-]{23,}\.[\w-]{6}\.[\w-]{20,}|(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}|"
    r"(?<!\d)\d{6}[- ]?[1-4]\d{6}(?!\d)|(?<!\d)01[016789][- .]?\d{3,4}[- .]?\d{4}(?!\d)|(?<!\d)(?:\d{4}[ -]?){3}\d{4}(?!\d)",
    re.I,
)


def confidential(text):
    return bool(
        _CREDENTIAL.search(unicodedata.normalize("NFKC", text).replace("\u200b", ""))
    )


def clean(text):
    # 값이 다음 줄에 있는 경우도 보호한다.
    return "[가림]" if confidential(text) else text


def sensitive(text):
    return confidential(text) or bool(
        re.search(r"비밀|토큰|계좌|인증|주민|[0-9]{6}|@|https?://", text, re.I)
    )


def device_slot(t):
    """사용자가 직접 진술한 단일 장비 교체만 자동 갱신 대상으로 삼는다."""
    if not re.match(r"^(?:나|내|저|제)", t) or re.search(
        r"[?？ㅋ]|기억하지|싶|예정|살까|바꿀|아니|친구|추천|고민|만약|에서.+으로.+바꿀",
        t,
    ):
        return None
    if not re.search(r"쓰고 있어|사용해|사용 중|바꿨|교체했|업그레이드했|샀어", t):
        return None
    for slot, pattern in [
        ("gpu", r"그래픽\s*카드|gpu|rtx|gtx"),
        ("cpu", "cpu|프로세서"),
        ("ram", "램|ram|메모리"),
    ]:
        if re.search(pattern, t, re.I) and re.search(r"[0-9]", t):
            return "device:" + slot
    return None
