"""내부 서비스 HTTP 호출. 학습 모듈에는 상태 참조만 보내고, 모듈이 모르면(409) 레코드를 함께 보낸다."""
from __future__ import annotations

import threading

import httpx

from hcm_common.errors import HcmError

from .store import slim


def make_http(url: str, token: str, timeout=30.0) -> tuple[httpx.Client, str]:
    if url.startswith("unix://"):
        return httpx.Client(transport=httpx.HTTPTransport(uds=url[7:]), timeout=timeout, headers={"x-hcm-internal": token}, trust_env=False), "http://unix"
    return httpx.Client(timeout=timeout, headers={"x-hcm-internal": token}, trust_env=False), url.rstrip("/")


class Service:
    def __init__(self, url, token, name="서비스", timeout=30.0):
        self.url, self.name = url, name
        self.http, self.base = make_http(url, token, timeout)

    def call(self, method, path, json=None, timeout=None, **kw):
        try:
            r = self.http.request(method, self.base + path, json=json, **({"timeout": timeout} if timeout else {}), **kw)
        except httpx.HTTPError as e:
            raise HcmError("service_unavailable", f"{self.name} 에 연결할 수 없습니다({type(e).__name__})", 503)
        if r.status_code >= 400:
            try:
                e = r.json()["error"]
            except (ValueError, KeyError, TypeError):
                raise HcmError("service_error", f"{self.name} 오류 {r.status_code}", 502)
            raise HcmError(e["code"], e["message"], r.status_code, **e.get("details", {}))
        return r.json() if "json" in r.headers.get("content-type", "") else r.content

    def get(self, p, **k):
        return self.call("GET", p, **k)

    def post(self, p, j=None, **k):
        return self.call("POST", p, json=j if j is not None else {}, **k)

    def health(self, timeout=3.0):
        try:
            return self.get("/health", timeout=timeout)
        except HcmError as e:
            return {"status": "down", "reason": e.message}


class Learning:
    """버전별 학습 모듈 하나."""

    def __init__(self, svc: Service, options=None):
        self.svc, self.options, self.inflight, self.lock = svc, options, 0, threading.Lock()

    def _call(self, path, state, body, timeout=60.0):
        with self.lock:
            self.inflight += 1
        try:
            b = {**body, "state_ref": state["ref"]}
            if self.options:
                b["engine_options"] = self.options
            try:
                return self.svc.post(path, b, timeout=timeout)
            except HcmError as e:
                if e.code != "need_state":
                    raise
            return self.svc.post(path, {**b, "records": slim(state["records"])}, timeout=timeout)
        finally:
            with self.lock:
                self.inflight -= 1

    def infer(self, state, req):
        return self._call("/infer", state, req)

    def infer_batch(self, state, reqs):
        out = []
        for i in range(0, len(reqs), 25):
            out += self._call("/infer_batch", state, {"requests": reqs[i:i + 25]}, 120)["results"]
        return out

    def propose(self, state, goal):
        return self._call("/propose_learning", state, {"goal": goal}, 120)

    def validate(self, state, kind, body, seed, datasets=()):
        return self._call("/validate", state, {"kind": kind, "body": body, "seed": seed, "datasets": list(datasets)}, 120)
