"""HCM 재시도 정책(23 C05). 재시도는 이 파일 한 곳에서만 한다."""
from __future__ import annotations

import email.utils
import random
import threading
from collections import deque
from dataclasses import dataclass


@dataclass
class RetrySettings:
    first_503_immediate: bool = True
    subsequent_503_seconds: float = 5.0
    respect_retry_after: bool = True
    chat_retry_budget_seconds: float = 60.0
    background_session_seconds: float = 30.0
    circuit_open_after: int = 60
    backoff_cap_429: float = 60.0
    backoff_cap_5xx: float = 30.0

    @classmethod
    def of(cls, d: dict | None):
        d = d or {}
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


def parse_retry_after(v: str | None, now: float) -> float | None:
    if not v:
        return None
    v = v.strip()
    try:
        return max(0.0, float(v))
    except ValueError:
        try:
            return max(0.0, email.utils.parsedate_to_datetime(v).timestamp() - now)
        except (TypeError, ValueError):
            return None


@dataclass
class Decision:
    action: str  # retry | fail
    code: str
    delay: float = 0.0
    reason: str = ""


def decide(status: int | None, retry_after: float | None, n503: int, nother: int, s: RetrySettings, rng: random.Random) -> Decision:
    """status None 은 네트워크 오류. n503 / nother 는 이번 것을 포함한 연속 횟수."""
    ra = retry_after if s.respect_retry_after else None
    if status == 503:
        if ra is not None:
            return Decision("retry", "http_503", ra, "서버 Retry-After")
        if n503 == 1 and s.first_503_immediate:
            return Decision("retry", "http_503", 0.0, "첫 503 즉시 재시도")
        return Decision("retry", "http_503", s.subsequent_503_seconds, "연속 503")
    if status == 429:
        if ra is not None:
            return Decision("retry", "http_429", ra, "서버 Retry-After")
        d = min(s.backoff_cap_429, 2.0 ** (nother - 1))
        return Decision("retry", "http_429", min(s.backoff_cap_429, d + rng.uniform(0, d * 0.25)), "지수 backoff")
    if status is None or status in (408, 500, 502, 504):
        d = ra if ra is not None else min(s.backoff_cap_5xx, 2.0 ** (nother - 1))
        return Decision("retry", "network" if status is None else f"http_{status}", d, "일시 오류")
    if status in (401, 403):
        return Decision("fail", "auth_blocked", reason="인증·권한 점검 필요")
    if status == 402:
        return Decision("fail", "blocked_paid", reason="과금 응답")
    if status == 404:
        return Decision("fail", "model_not_found", reason="카탈로그 갱신 필요")
    return Decision("fail", "bad_request" if 400 <= status < 500 else f"http_{status}", reason="요청 수정 필요")


class Gate:
    """공유 요청 수 제한(분당)과 동시 요청 제한. 채팅용 슬롯을 남겨 두고, 채팅이 기다리면 배경 작업은 시작하지 않는다."""

    def __init__(self, clock, rpm=30, concurrency=2, chat_reserved=1):
        self.clock, self.cv = clock, threading.Condition()
        self.starts: deque = deque()
        self.active = {"chat": 0, "background": 0}
        self.waiting_chat = 0
        self.configure(rpm, concurrency, chat_reserved)

    def configure(self, rpm, concurrency, chat_reserved):
        with self.cv:
            self.rpm, self.conc = max(1, int(rpm)), max(1, int(concurrency))
            self.reserved = min(int(chat_reserved), self.conc)
            self.cv.notify_all()

    def _free(self, lane):
        total = sum(self.active.values())
        if lane == "chat":
            return total < self.conc
        return self.waiting_chat == 0 and self.active["background"] < self.conc - self.reserved and total < self.conc

    def _rate_wait(self):
        now = self.clock.time()
        while self.starts and self.starts[0] <= now - 60:
            self.starts.popleft()
        return 0.0 if len(self.starts) < self.rpm else self.starts[0] + 60 - now

    def try_acquire(self, lane) -> float | None:
        """얻으면 None, 아니면 다시 볼 때까지의 초."""
        with self.cv:
            if not self._free(lane):
                return 0.2
            w = self._rate_wait()
            if w > 0:
                return w
            self.active[lane] += 1
            self.starts.append(self.clock.time())
            return None

    def retry_slot(self) -> float:
        """이미 슬롯을 가진 요청의 재시도도 분당 제한에 포함한다. 0 이면 기록하고 진행."""
        with self.cv:
            w = self._rate_wait()
            if w <= 0:
                self.starts.append(self.clock.time())
                return 0.0
            return w

    def release(self, lane):
        with self.cv:
            self.active[lane] -= 1
            self.cv.notify_all()

    def chat_wait(self, d):
        with self.cv:
            self.waiting_chat += d
            self.cv.notify_all()

    def snapshot(self):
        with self.cv:
            self._rate_wait()
            return {"active": dict(self.active), "waiting_chat": self.waiting_chat, "started_last_minute": len(self.starts), "rpm": self.rpm,
                    "concurrency": self.conc, "chat_reserved": self.reserved}
