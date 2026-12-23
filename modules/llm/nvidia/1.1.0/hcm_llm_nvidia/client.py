"""OpenAI 호환 호출 1건: 재시도·취소·스트리밍을 사건(event) 목록으로 내보낸다."""
from __future__ import annotations

import json
import random
import threading

import httpx

from hcm_common.util import Clock, redact

from .net import Blocked
from .retry import Gate, RetrySettings, decide, parse_retry_after


class NvidiaClient:
    def __init__(self, base_url: str, api_key: str | None, clock: Clock | None = None, gate: Gate | None = None, http: httpx.Client | None = None, seed=None, headers: dict | None = None, need_key=True, shared: "NvidiaClient | None" = None):
        self.base, self.key, self.clock = base_url.rstrip("/"), api_key, clock or Clock()
        self.gate = gate or Gate(self.clock)
        # httpx 는 자동 재시도를 하지 않는다(transport retries=0). 리다이렉트도 따라가지 않는다.
        self.http = http or httpx.Client(timeout=httpx.Timeout(120, connect=10), limits=httpx.Limits(max_connections=16))
        self.rng = random.Random(seed)
        self.extra, self.need_key = headers or {}, need_key
        # 취소 표시는 공급자가 달라도 서비스 전체가 함께 쓴다
        self.cancels: dict[str, threading.Event] = shared.cancels if shared else {}
        self.early: set = shared.early if shared else set()
        self.lock = shared.lock if shared else threading.Lock()

    def headers(self):
        return {"Accept": "application/json", **self.extra, **({"Authorization": f"Bearer {self.key}"} if self.key else {})}

    def clean(self, text) -> str:
        """제공자가 오류 문구에 키를 되돌려 보내도 밖으로 내보내지 않는다."""
        text = str(text)
        for s in sorted({x for x in (self.key, *self.extra.values()) if x}, key=len, reverse=True):
            text = text.replace(s, "[비밀 제거됨]")
        return redact(text)

    def list_models(self, verify_key=False) -> dict:
        if self.need_key and not self.key:
            return {"ok": False, "code": "no_api_key", "message": "API 키가 없습니다"}
        try:
            r = self.http.get(self.base + "/models", headers=self.headers(), timeout=20)
        except Blocked as e:
            return {"ok": False, "code": "blocked_address", "message": str(e)}
        except httpx.HTTPError as e:
            return {"ok": False, "code": "network", "message": self.clean(f"{type(e).__name__}: {e}")[:200]}
        if 300 <= r.status_code < 400:
            return {"ok": False, "code": "redirect", "status": r.status_code, "message": "다른 주소로 넘기는 응답입니다. 최종 주소를 직접 적으세요"}
        if r.status_code != 200:
            d = decide(r.status_code, None, 1, 1, RetrySettings(), self.rng)
            return {"ok": False, "code": d.code, "status": r.status_code, "message": self.clean(r.text)[:200]}
        try:
            ms = [m for m in r.json()["data"] if isinstance(m.get("id"), str) and 0 < len(m["id"]) <= 300][:5000]
        except (ValueError, KeyError, TypeError, AttributeError):
            return {"ok": False, "code": "bad_response", "message": "모델 목록 형식이 다릅니다"}
        checked = None
        if verify_key and self.key:  # 키 없이도 목록이 나오는 서버라면 목록 조회만으로는 키가 맞는지 알 수 없다
            try:
                checked = self.http.get(self.base + "/models", headers={"Accept": "application/json", **self.extra}, timeout=20).status_code in (401, 403)
            except (httpx.HTTPError, Blocked):
                pass
        return {"ok": True, "key_checked": checked, "models": [{"id": m["id"], "owned_by": m.get("owned_by"), "revision": m.get("revision") or "unknown", "paid": _paid(m)} for m in ms]}

    def cancel(self, rid: str) -> bool:
        with self.lock:
            ev = self.cancels.get(rid)
            if ev is None:
                self.early.add(rid)
                if len(self.early) > 1000:
                    self.early.pop()
                return False
        ev.set()
        return True

    def generate(self, req: dict):
        """사건을 차례로 만든다. 마지막은 done 또는 error."""
        rid, lane = req["request_id"], req.get("lane", "chat")
        s = RetrySettings.of(req.get("retry"))
        ev = threading.Event()
        with self.lock:
            self.cancels[rid] = ev
            if rid in self.early:
                self.early.discard(rid)
                ev.set()
        t0 = self.clock.time()
        got = waiting = False
        try:
            if self.need_key and not self.key:
                yield {"e": "error", "code": "no_api_key", "message": "API 키가 없습니다"}
                return
            budget = s.chat_retry_budget_seconds if lane == "chat" else s.background_session_seconds
            waited, queued = 0.0, False
            if lane == "chat":
                self.gate.chat_wait(1)
                waiting = True
            while (w := self.gate.try_acquire(lane)) is not None:
                if not queued:
                    queued = True
                    yield {"e": "queued", "gate": self.gate.snapshot()}
                if lane == "background" and self.gate.snapshot()["waiting_chat"]:
                    yield {"e": "error", "code": "yield_to_chat", "message": "채팅이 기다려 양보합니다", "retry_at": self.clock.time() + 1}
                    return
                w = min(w, 1.0)
                if waited + w > budget:
                    yield {"e": "error", "code": "queue_timeout", "message": "요청 한도 때문에 대기 시간이 초과됐습니다", "retry_at": self.clock.time() + w}
                    return
                waited += w
                if self.clock.sleep(w, ev):
                    yield {"e": "error", "code": "cancelled", "message": "취소됨"}
                    return
            got = True
            if waiting:
                self.gate.chat_wait(-1)
                waiting = False
            yield from self._attempts(req, s, lane, ev, budget, t0)
        finally:
            if waiting:
                self.gate.chat_wait(-1)
            if got:
                self.gate.release(lane)
            with self.lock:
                self.cancels.pop(rid, None)

    def _attempts(self, req, s, lane, ev, budget, t0):
        n503, nother, waited, attempt = int(req.get("consecutive_503", 0)), int(req.get("consecutive_other", 0)), 0.0, 0
        deadline = req.get("deadline")
        while True:
            attempt += 1
            if ev.is_set():
                yield {"e": "error", "code": "cancelled", "message": "취소됨"}
                return
            if attempt > 1:
                while (w := self.gate.retry_slot()) > 0:
                    if waited + w > budget:
                        yield {"e": "error", "code": "retry_budget_exhausted", "message": "분당 요청 한도로 재시도하지 못했습니다", "retry_at": self.clock.time() + w}
                        return
                    waited += w
                    if self.clock.sleep(w, ev):
                        yield {"e": "error", "code": "cancelled", "message": "취소됨"}
                        return
            yield {"e": "attempt", "n": attempt, "model": req["model"], "at": self.clock.time()}
            status = ra = None
            text, msg = "", ""
            try:
                for x in self._once(req, ev):
                    if x["e"] == "token":
                        text += x["t"]
                        if req.get("stream"):
                            yield x
                    elif x["e"] == "http":
                        status, ra, msg = x["status"], x["retry_after"], x["message"]
                    elif x["e"] == "done":
                        yield {**x, "text": text, "attempts": attempt, "waited": round(waited, 3), "latency_ms": round((self.clock.time() - t0) * 1000, 1)}
                        return
            except Blocked as e:
                yield {"e": "error", "code": "blocked_address", "message": str(e), "attempts": attempt}
                return
            except httpx.HTTPError as e:
                msg = self.clean(f"{type(e).__name__}: {e}")[:200]
            if ev.is_set():
                yield {"e": "error", "code": "cancelled", "message": "취소됨", "partial": text}
                return
            if text and req.get("stream"):
                # 이미 보낸 토큰 뒤에 새 응답을 이어 붙이지 않는다. 새 시도는 사용자가 명시적으로 한다.
                yield {"e": "error", "code": "stream_interrupted", "message": "응답이 중간에 끊겼습니다", "partial": text, "attempts": attempt}
                return
            if status == 503:
                n503, nother = n503 + 1, 0
            else:
                n503, nother = 0, nother + 1
            d = decide(status, ra, n503, nother, s, self.rng)
            yield {"e": "failure", "n": attempt, "status": status, "code": d.code, "message": msg, "retry_after": ra, "consecutive_503": n503, "at": self.clock.time()}
            if d.action == "fail":
                yield {"e": "error", "code": d.code, "status": status, "message": f"{d.reason}: {msg}"[:300], "attempts": attempt}
                return
            retry_at = self.clock.time() + d.delay
            if n503 >= s.circuit_open_after and lane == "background":
                yield {"e": "error", "code": "circuit_open", "message": f"연속 503 {n503}회", "consecutive_503": n503, "attempts": attempt}
                return
            if waited + d.delay > budget or deadline and retry_at > deadline:
                yield {"e": "error", "code": "retry_budget_exhausted" if lane == "chat" else "retry_later", "status": status,
                       "message": f"재시도 대기 상한 {budget:g}초를 넘었습니다" if lane == "chat" else "다음 재시도까지 작업을 큐에 둡니다",
                       "retry_at": retry_at, "consecutive_503": n503, "consecutive_other": nother, "attempts": attempt, "last_code": d.code}
                return
            yield {"e": "wait", "seconds": round(d.delay, 3), "until": retry_at, "reason": d.reason, "status": status}
            waited += d.delay
            if d.delay > 0 and self.clock.sleep(d.delay, ev):
                yield {"e": "error", "code": "cancelled", "message": "취소됨"}
                return

    def _once(self, req, ev):
        body = {"model": req["model"], "messages": req["messages"], "stream": bool(req.get("stream")), **{
            k: req[k] for k in ("temperature", "top_p", "max_tokens", "seed", "stop") if req.get(k) is not None}}
        if body["stream"]:
            body["stream_options"] = {"include_usage": True}
        with self.http.stream("POST", self.base + "/chat/completions", json=body, headers=self.headers()) as r:
            if r.status_code != 200:
                r.read()
                yield {"e": "http", "status": r.status_code, "retry_after": parse_retry_after(r.headers.get("retry-after"), self.clock.time()), "message": self.clean(r.text)[:200]}
                return
            usage, fin, model, rev = None, None, None, None
            if not body["stream"]:
                r.read()
                try:
                    j = r.json()
                    c = j["choices"][0]
                    yield {"e": "token", "t": c["message"].get("content") or ""}
                except (ValueError, KeyError, IndexError, TypeError):
                    raise httpx.RemoteProtocolError("응답 형식 오류")
                yield {"e": "done", "usage": j.get("usage"), "finish_reason": c.get("finish_reason"), "model": j.get("model"), "fingerprint": j.get("system_fingerprint")}
                return
            ended = False
            for line in r.iter_lines():
                if ev.is_set():
                    return
                if not line.startswith("data:"):
                    continue
                d = line[5:].strip()
                if d == "[DONE]":
                    ended = True
                    break
                try:
                    j = json.loads(d)
                except ValueError:
                    raise httpx.RemoteProtocolError("스트림 형식 오류")
                usage, model, rev = j.get("usage") or usage, j.get("model") or model, j.get("system_fingerprint") or rev
                for c in j.get("choices") or ():
                    fin = c.get("finish_reason") or fin
                    if t := (c.get("delta") or {}).get("content"):
                        yield {"e": "token", "t": t}
            if not ended and not fin:
                raise httpx.RemoteProtocolError("스트림이 끝나기 전에 끊김")
            yield {"e": "done", "usage": usage, "finish_reason": fin, "model": model, "fingerprint": rev}


def _paid(m) -> bool:
    p = m.get("pricing")
    return isinstance(p, dict) and any(str(v) not in ("0", "0.0", "None", "") for v in p.values())
