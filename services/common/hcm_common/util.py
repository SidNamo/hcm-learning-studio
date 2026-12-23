"""정규 JSON, 해시, 시계, ID, 비밀 제거."""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import secrets
import threading
import time
from fractions import Fraction


def norm_num(v):
    """정수로 표현되는 유리수는 int 로 만든다."""
    if isinstance(v, Fraction) and v.denominator == 1:
        return int(v)
    return v


def enc(v):
    """논리 값(int·str·Fraction)을 JSON 값으로."""
    if isinstance(v, Fraction):
        v = norm_num(v)
        return v if isinstance(v, int) else {"$q": f"{v.numerator}/{v.denominator}"}
    if isinstance(v, (list, tuple)):
        return [enc(x) for x in v]
    if isinstance(v, dict):
        return {k: enc(x) for k, x in v.items()}
    return v


def dec(v):
    """enc 의 역변환. 목록은 튜플이 아니라 목록으로 돌려준다."""
    if isinstance(v, dict):
        if set(v) == {"$q"}:
            return norm_num(Fraction(v["$q"]))
        return {k: dec(x) for k, x in v.items()}
    if isinstance(v, list):
        return [dec(x) for x in v]
    if isinstance(v, float):
        return norm_num(Fraction(str(v)))
    return v


def cjson(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256(data) -> str:
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def iso(ts: float) -> str:
    return _dt.datetime.fromtimestamp(ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_iso(s: str) -> float:
    d = _dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("시간대가 없는 시각입니다. UTC 는 Z 를 붙이세요")
    return d.timestamp()


class Clock:
    """주입 가능한 시계. 운영은 실제 시각, 테스트는 FakeClock."""

    def time(self) -> float:
        return time.time()

    def sleep(self, seconds: float, cancel: threading.Event | None = None) -> bool:
        """취소되면 True."""
        if cancel is None:
            time.sleep(max(0.0, seconds))
            return False
        return cancel.wait(max(0.0, seconds))

    def iso(self) -> str:
        return iso(self.time())


class FakeClock(Clock):
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start
        self.sleeps: list[float] = []
        self.on_sleep = None

    def time(self) -> float:
        return self.now

    def sleep(self, seconds, cancel=None):
        self.sleeps.append(round(seconds, 6))
        self.now += max(0.0, seconds)
        if self.on_sleep:
            self.on_sleep(self)
        return bool(cancel and cancel.is_set())

    def advance(self, s: float):
        self.now += s


_SECRET_PATTERNS = [
    re.compile(r"nvapi-[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\bhcm_[a-z]+_[A-Za-z0-9_\-]{16,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S),
    re.compile(r"(?i)\b(api[_-]?key|password|passwd|secret|access[_-]?token)\b(\s*[=:]\s*)[\"']?[^\s\"',;]{6,}"),
]


_KNOWN: set[str] = set()


def remember_secret(v: str):
    """모양으로 알 수 없는 비밀(등록한 공급자 키)을 정확히 일치하는 문자열로 가린다. 8자보다 짧으면 보통 낱말과 겹쳐 제외."""
    if len(v) >= 8:
        _KNOWN.add(v)


def redact(text: str) -> str:
    """로그·프롬프트·내보내기에서 비밀로 보이는 문자열을 지운다."""
    for s in tuple(_KNOWN):
        if s in text:
            text = text.replace(s, "[비밀 제거됨]")
    for p in _SECRET_PATTERNS:
        text = p.sub("[비밀 제거됨]", text)
    return text


def redact_obj(v):
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, list):
        return [redact_obj(x) for x in v]
    if isinstance(v, dict):
        return {k: redact_obj(x) for k, x in v.items()}
    return v


def has_secret(text: str) -> bool:
    return redact(text) != text
