"""LLM 관문: 공급자별 모델 목록, 무료 판정, 예산, 회로, 선택, 호출 기록. 실제 HTTP 와 재시도는 LLM 어댑터가 한다."""
from __future__ import annotations

import json
import threading

import httpx
import yaml

from hcm_common.errors import HcmError
from hcm_common.util import new_id, redact, redact_obj

from .providers import SEP, Providers

RETRYABLE = {"retry_later", "queue_timeout", "circuit_open", "yield_to_chat", "retry_budget_exhausted", "service_unavailable", "stream_interrupted"}


ROLES = ("chat", "planner", "teacher", "critic")


class LLM:
    def __init__(self, core, svc, vault):
        self.c, self.db, self.cfg, self.svc = core, core.db, core.cfg, svc
        self.providers = Providers(core, svc, vault)
        self.chat_waiting, self.lock = 0, threading.Lock()

    # ---- 카탈로그와 무료 판정
    def allowlist(self, kind_id="nvidia") -> dict:
        """운영자가 관리하는 무료 확인 파일(23 C04). 공급자 종류의 manifest 가 free_list 로 가리킨다."""
        name = (self.providers.kinds().get(kind_id) or {}).get("free_list")
        try:
            ms = (yaml.safe_load((self.cfg.dir / name).read_text()) or {}).get("models") or [] if name and "/" not in name else []
        except (OSError, yaml.YAMLError):
            return {}
        return {m["model_id"]: m for m in ms if m.get("model_id") and str(m.get("evidence_url", "")).startswith("https://") and m.get("checked_on") and m.get("checked_by")}

    def configure(self):
        b = self.cfg("budget")
        for s in (self.svc, *self.providers.others.values()):
            try:
                s.post("/configure", {k: b[k] for k in ("rpm", "concurrency", "chat_reserved")}, timeout=3)
            except HcmError:
                pass

    def refresh(self, actor="system", provider=None) -> dict:
        """켜져 있는 공급자(또는 하나)의 모델 목록을 다시 받는다. 한 곳이 실패해도 나머지는 갱신한다."""
        rs = [self.providers.row(provider)] if provider else [r for r in self.providers.rows() if r["enabled"]]
        if not rs:
            return {"ok": False, "code": "no_provider", "message": "등록된 AI 공급자가 없습니다", "models": 0, "providers": []}
        out = [self._refresh(r, actor) for r in rs]
        bad = [x for x in out if not x["ok"]]
        w, a = (" AND provider=?", [provider]) if provider else ("", [])
        res = {"ok": not bad, "models": sum(x.get("models", 0) for x in out), "verified_free": self.db.val(f"SELECT COUNT(*) FROM llm_models WHERE status='verified_free' AND in_catalog=1{w}", *a), "providers": out}
        return res | ({"code": bad[0]["code"], "message": "; ".join(f"{x['provider']}: {x['message']}" for x in bad)} if bad else {})

    def _refresh(self, p, actor) -> dict:
        pid = p["id"]
        try:
            r = self.providers.fetch(p["kind"], self.providers.conn(p))
        except HcmError as e:
            if e.code != "key_unreadable":
                raise
            self.providers.mark(pid, "key_unreadable", e.message)
            return {"provider": pid, "ok": False, "code": e.code, "message": e.message}
        now = self.c.clock.iso()
        if not r["ok"]:
            if r["code"] == "auth_blocked":
                self.block_auth(pid, r["message"])
            else:
                self.providers.mark(pid, "error", r["message"])
            self.c.event("llm.catalog_failed", f"{p['name']}: 모델 목록 갱신 실패({r['code']}). 기존 목록을 유지합니다", data={"code": r["code"], "provider": pid})
            return {"provider": pid, "ok": False, "code": r["code"], "message": r["message"]}
        allow = self.allowlist(p["kind"])
        with self.db.tx() as c:
            c.execute("UPDATE llm_models SET in_catalog=0 WHERE provider=?", (pid,))
            for m in r["models"]:
                gid = pid + SEP + m["id"]
                old = self.db.one("SELECT * FROM llm_models WHERE id=?", gid)
                a = allow.get(m["id"])
                if a:
                    ev = (a["evidence_url"], str(a["checked_on"]), a["checked_by"], "file")
                elif old and old["evidence_source"] == "operator":
                    ev = (old["evidence_url"], old["checked_on"], old["checked_by"], "operator")
                elif p["evidence_url"]:
                    ev = (p["evidence_url"], p["evidence_on"], p["evidence_by"], "provider")
                else:
                    ev = (None,) * 4
                st = "blocked_paid" if m["paid"] or old and old["status"] == "blocked_paid" else "verified_free" if ev[0] else "unverified"
                roles = json.dumps(a.get("roles", [])) if a else old["roles"] if old else "[]"
                c.execute("""INSERT INTO llm_models(id,provider,model,status,evidence_url,checked_on,checked_by,evidence_source,roles,revision,owned_by,in_catalog,catalog_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,1,?)
                  ON CONFLICT(id) DO UPDATE SET status=excluded.status,evidence_url=excluded.evidence_url,checked_on=excluded.checked_on,checked_by=excluded.checked_by,evidence_source=excluded.evidence_source,
                  roles=excluded.roles,revision=excluded.revision,owned_by=excluded.owned_by,in_catalog=1,catalog_at=excluded.catalog_at""",
                          (gid, pid, m["id"], st, *ev, roles, str(m.get("revision") or "unknown")[:200], str(m["owned_by"])[:200] if m.get("owned_by") else None, now))
            self.providers.mark(pid, "ok", refreshed_at=now)
        self.c.audit(actor, "llm.refresh", pid, {"count": len(r["models"])})
        return {"provider": pid, "ok": True, "models": len(r["models"])}

    def resolve(self, mid: str) -> dict:
        """전역 ID '<공급자>::<모델>'. 공급자 없는 옛 ID 도 한 곳으로 정해지면 받는다."""
        m = self.db.one("SELECT * FROM llm_models WHERE id=?", mid)
        if m:
            return m
        rs = self.db.q("SELECT * FROM llm_models WHERE model=? ORDER BY in_catalog DESC", mid)
        live = [r for r in rs if r["in_catalog"]] or rs
        if len(live) > 1:
            live = [r for r in live if r["provider"] == "nvidia"] or live
        if len(live) > 1:
            raise HcmError("ambiguous_model", f"여러 공급자에 있는 모델입니다. 공급자까지 적으세요: {', '.join(r['id'] for r in live[:5])}", 409)
        if not live:
            raise HcmError("model_not_found", f"모델 목록에 없습니다: {mid}", 404)
        return live[0]

    def set_evidence(self, mid, url, checked_by, actor, roles=()):
        try:
            m = self.resolve(mid)
        except HcmError as e:
            if e.code != "model_not_found":
                raise
            m = None
        if not m or not m["in_catalog"]:
            raise HcmError("not_found", "실제 모델 목록에 없는 모델입니다. 먼저 목록을 갱신하세요", 404)
        if m["status"] == "blocked_paid":
            raise HcmError("blocked_paid", "과금 표시가 있는 모델은 쓸 수 없습니다", 409)
        url = self.providers.evidence_url(url, self.providers.row(m["provider"]))
        self.db.update("llm_models", {"id": m["id"]}, status="verified_free", evidence_url=url, checked_on=self.c.clock.iso()[:10], checked_by=checked_by, evidence_source="operator", roles=list(roles))
        self.c.audit(actor, "llm.evidence", m["id"], {"url": url})

    def models(self, provider=None) -> list[dict]:
        """selectable: AUTO·학습·역할에 쓸 수 있음. manual: 경고를 확인하면 채팅에서 직접 고를 수 있음."""
        now, ps = self.c.clock.time(), {p["id"]: p for p in self.providers.rows()}
        out = self.db.q("SELECT * FROM llm_models WHERE ? IS NULL OR provider=? ORDER BY status='verified_free' DESC, provider, model", provider, provider)
        for m in out:
            p = ps.get(m["provider"])
            live = bool(m["in_catalog"]) and p is not None and self.providers.usable(p)
            m["provider_name"] = p["name"] if p else m["provider"]
            m["roles"], m["selectable"], m["manual"] = json.loads(m["roles"]), live and m["status"] == "verified_free", live and m["status"] == "unverified"
            m["circuit_open"] = m["circuit_until"] > now
            m["stats"] = self.stats(m["id"])
        return out

    # ---- 역할 배정(채팅·커리큘럼·교사·비평). 자동 선택일 때 먼저 쓸 모델
    def roles(self) -> dict:
        return {k: v for k, v in (self.c.setting("#llm_roles") or {}).items() if k in ROLES}

    def set_roles(self, b: dict, actor) -> dict:
        if not isinstance(b, dict) or set(b) - set(ROLES):
            raise HcmError("bad_request", f"역할은 {', '.join(ROLES)} 입니다")
        new = {**self.roles(), **{k: self.choose(v, k)[0] if v and v != "auto" else None for k, v in b.items()}}
        new = {k: v for k, v in new.items() if v}
        self.c.put_setting("#llm_roles", new, str(actor))
        self.c.audit(actor, "llm.roles", None, new)
        return new

    def stats(self, mid, n=50) -> dict:
        rs = self.db.q("SELECT status,latency_ms FROM llm_calls WHERE model=? ORDER BY ts DESC LIMIT ?", mid, n)
        ok = [r["latency_ms"] for r in rs if r["status"] == "ok" and r["latency_ms"] is not None]
        q = self.c.setting(f"#teacher_stats:{mid}") or {}
        return {"calls": len(rs), "success_rate": round(sum(r["status"] == "ok" for r in rs) / len(rs), 4) if rs else None,
                "p50_ms": sorted(ok)[len(ok) // 2] if ok else None, "candidates": q.get("candidates", 0), "verified": q.get("verified", 0),
                "verified_rate": round(q["verified"] / q["candidates"], 4) if q.get("candidates") else None}

    def record_teacher(self, mid, candidates, verified):
        k = f"#teacher_stats:{mid}"
        with self.db.tx():
            q = self.c.setting(k) or {"candidates": 0, "verified": 0}
            self.c.put_setting(k, {"candidates": q["candidates"] + candidates, "verified": q["verified"] + verified})

    def choose(self, requested: str | None, role: str, exclude=(), *, lane="background", paid_ok=False) -> tuple[str, str]:
        """(모델 전역 ID, 선택 이유). 근거 없는 모델은 채팅에서 사람이 고르고 유료 위험을 확인한 때만 허용한다."""
        now = self.c.clock.time()
        if requested and requested not in ("auto", "none"):
            m = self.resolve(requested)
            p = self.providers.row(m["provider"])
            if not self.providers.usable(p):
                raise HcmError("provider_unavailable", f"공급자 '{p['name']}' 을(를) 쓸 수 없습니다: {'꺼져 있음' if not p['enabled'] else p['reason'] or p['status']}", 409)
            if not m["in_catalog"]:
                raise HcmError("model_not_found", f"모델 목록에 없습니다: {requested}", 404)
            if m["status"] == "verified_free":
                return m["id"], "수동 선택"
            if m["status"] != "unverified" or lane != "chat":
                raise HcmError("model_not_free", f"무료 근거가 확인되지 않은 모델입니다({m['status']}): {requested}", 409)
            if not paid_ok:
                raise HcmError("paid_risk_unconfirmed", f"무료인지 확인되지 않은 모델이라 요금이 나올 수 있습니다: {m['id']}. 계속 쓰려면 유료 가능성을 확인해 주세요(confirm_paid_risk)", 409, model=m["id"])
            return m["id"], "수동 선택(무료 미확인, 유료 가능성 확인함)"
        fixed = self.roles().get(role)
        if fixed and fixed not in exclude:
            m = next((m for m in self.models() if m["id"] == fixed), None)
            if m and m["selectable"] and not m["circuit_open"]:
                return fixed, "역할 배정"
        ms = [m for m in self.models() if m["selectable"] and m["id"] not in exclude and (not m["roles"] or role in m["roles"])]
        if not ms:
            raise HcmError("no_free_model", "무료로 확인된 사용 가능한 모델이 없습니다. AI 공급자 화면에서 공급자를 등록하고 모델에 무료 근거를 등록하세요", 409)
        open_ = [m for m in ms if m["circuit_until"] <= now and m["health"] != "failed"] or [m for m in ms if m["circuit_until"] <= now] or ms

        def key(m):
            s = m["stats"]
            q = s["verified_rate"] if role in ("teacher", "critic") and s["candidates"] >= 5 else None
            return (-(q if q is not None else 0.5), -(s["success_rate"] if s["calls"] >= 5 else 0.5), s["p50_ms"] or 1e9, m["id"])
        m = min(open_, key=key)
        s = m["stats"]
        why = f"AUTO: 후보 {len(ms)}개 중 " + (f"검증 통과율 {s['verified_rate']}" if s["verified_rate"] is not None and role == "teacher" else f"성공률 {s['success_rate']}" if s["calls"] >= 5 else "표본 부족으로 기본 순서")
        return m["id"], why

    # ---- 예산
    def usage(self, specialist_id=None) -> dict:
        day = self.c.clock.iso()[:10]
        w, a = ("AND specialist_id=?", [specialist_id]) if specialist_id else ("", [])
        r = self.db.one(f"SELECT COALESCE(SUM(attempts),0) r, COALESCE(SUM(prompt_tokens+completion_tokens),0) t FROM llm_calls WHERE day=? {w}", day, *a)
        return {"day": day, "requests": r["r"], "tokens": r["t"]}

    def budget_state(self, sp=None) -> dict:
        b, u = self.cfg("budget"), self.usage()
        out = {"limits": b, "used": u, "remaining_requests": max(0, b["daily_requests"] - u["requests"]), "remaining_tokens": max(0, b["daily_tokens"] - u["tokens"])}
        if sp and sp["budget"]:
            su = self.usage(sp["id"])
            out["model_used"] = su
            for k, f in (("daily_requests", "requests"), ("daily_tokens", "tokens")):
                if sp["budget"].get(k) is not None:
                    out[f"remaining_{f}"] = min(out[f"remaining_{f}"], max(0, sp["budget"][k] - su[f]))
        out["exhausted"] = out["remaining_requests"] <= 0 or out["remaining_tokens"] <= 0
        return out

    def next_day(self) -> float:
        now = self.c.clock.time()
        return now - now % 86400 + 86400

    def block_auth(self, pid, msg):
        self.providers.mark(pid, "auth_blocked", redact(msg or "인증이 거부됐습니다")[:200])
        self.c.event("llm.auth_blocked", f"공급자 '{pid}' 의 인증이 거부돼 이 공급자의 호출을 멈췄습니다. 키를 확인하세요", data={"provider": pid})

    def blocked(self) -> str | None:
        """쓸 수 있는 공급자가 하나도 없으면 그 이유 코드."""
        rs = [r for r in self.providers.rows() if r["enabled"]]
        if any(self.providers.usable(r) for r in rs):
            return None
        return "auth_blocked" if any(r["status"] == "auth_blocked" for r in rs) else "no_api_key"

    def status(self) -> dict:
        h, b = self.svc.health(), self.blocked()
        rs = [r for r in self.providers.rows() if r["enabled"]]
        why = {"auth_blocked": next((r["reason"] for r in rs if r["status"] == "auth_blocked"), None), "no_api_key": "등록된 AI 공급자가 없습니다" if not rs else "쓸 수 있는 공급자가 없습니다. 키를 확인하세요"}.get(b)
        return {"status": "auth_blocked" if b == "auth_blocked" else "degraded" if b or h.get("status") == "down" else "ok", "reason": why or h.get("reason"), "key": "설정됨(가려짐)" if any(r["secrets"].get("api_key") for r in rs) else "없음", "gate": h.get("gate"),
                "providers": {"total": len(self.providers.rows()), "usable": sum(self.providers.usable(r) for r in rs)}, "budget": self.budget_state(), "chat_waiting": self.chat_waiting}

    def available(self) -> str | None:
        """배경 작업이 LLM 을 쓸 수 없으면 그 이유 코드."""
        return self.blocked() or ("service_unavailable" if self.svc.health().get("status") == "down" else None)

    # ---- 호출
    def stream(self, messages, *, role="chat", lane="chat", model="auto", request_id=None, specialist_id=None, job_id=None, session_id=None, stream=False, max_tokens=1024, temperature=0.2, deadline=None, budget_sp=None, paid_ok=False):
        """사건을 만든다. 마지막 사건은 done 또는 error. 호출 기록·예산·회로를 여기서 갱신한다."""
        rid = request_id or new_id("req")
        messages = redact_obj(messages)
        if no := self.blocked():
            yield {"e": "error", "code": no, "message": "공급자 인증이 막혀 있습니다. AI 공급자 화면에서 키를 확인하세요" if no == "auth_blocked" else "쓸 수 있는 AI 공급자가 없습니다. AI 공급자 화면에서 등록하세요"}
            return
        bs = self.budget_state(budget_sp)
        if bs["exhausted"]:
            yield {"e": "error", "code": "budget_exhausted", "message": "오늘의 LLM 예산을 모두 썼습니다", "retry_at": self.next_day()}
            return
        if lane == "background" and self.cfg("learning.chat_priority") and self.chat_waiting:
            yield {"e": "error", "code": "yield_to_chat", "message": "채팅이 기다려 양보합니다", "retry_at": self.c.clock.time() + 1}
            return
        manual, tried = model not in (None, "auto"), []
        if lane == "chat":
            with self.lock:
                self.chat_waiting += 1
        try:
            while True:
                try:
                    mid, why = self.choose(model if not tried else "auto", role, tried, lane=lane, paid_ok=paid_ok)
                except HcmError as e:
                    if not tried:
                        yield {"e": "error", "code": e.code, "message": e.message}
                    else:
                        yield last
                    return
                m = self.db.one("SELECT * FROM llm_models WHERE id=?", mid)
                if m["circuit_until"] > self.c.clock.time() and lane == "background":
                    yield {"e": "error", "code": "circuit_open", "message": f"{mid} 회로가 열려 있습니다", "retry_at": m["circuit_until"], "model": mid}
                    return
                yield {"e": "model", "model": mid, "reason": why}
                last = None
                for x in self._one(mid, m, messages, rid, role, lane, specialist_id, job_id, session_id, stream, max_tokens, temperature, deadline):
                    if x["e"] == "error":
                        last = {**x, "model": mid}
                    else:
                        yield x
                if last is None:
                    return
                tried.append(mid)
                # AUTO 는 무료로 확인된 다른 모델로만 넘어간다. 수동 선택은 사용자가 허용했을 때만.
                may = (not manual or self.cfg("llm.manual_fallback")) and lane == "chat" and not last.get("partial") and last["code"] in ("retry_budget_exhausted", "model_not_found", "blocked_paid", "bad_request", "auth_blocked", "blocked_address", "key_unreadable")
                if not may or last["code"] == "bad_request" or deadline and self.c.clock.time() > deadline:
                    yield last
                    return
                yield {"e": "fallback", "from": mid, "code": last["code"]}
        finally:
            if lane == "chat":
                with self.lock:
                    self.chat_waiting -= 1

    def _one(self, mid, m, messages, rid, role, lane, specialist_id, job_id, session_id, stream, max_tokens, temperature, deadline):
        cid, t0, now = new_id("call"), self.c.clock.time(), self.c.clock.iso()
        self.db.insert("llm_calls", id=cid, request_id=rid, ts=now, day=now[:10], lane=lane, role=role, model=mid, specialist_id=specialist_id, job_id=job_id, session_id=session_id, status="running", free=int(m["status"] == "verified_free"))
        log, att, n503, n429, final = [], 0, 0, 0, None
        n5, no = m["consecutive_503"], m["consecutive_other"]
        try:
            p = self.providers.row(m["provider"])
            req = {"request_id": rid, "model": m["model"], "messages": messages, "lane": lane, "stream": stream, "max_tokens": max_tokens, "temperature": temperature, "deadline": deadline,
                   "retry": self.cfg("retry"), "consecutive_503": n5 if lane == "background" else 0, "consecutive_other": no if lane == "background" else 0}
            for x in self._events(p, req):
                if x["e"] == "attempt":
                    att += 1
                elif x["e"] == "failure":
                    n503 += x["status"] == 503
                    n429 += x["status"] == 429
                    n5, no = x["consecutive_503"], (no + 1 if x["status"] != 503 else 0)
                    log.append({k: x[k] for k in ("n", "status", "code", "at", "retry_after")})
                elif x["e"] == "wait":
                    log.append({"wait": x["seconds"], "until": x["until"], "reason": x["reason"]})
                    self.db.update("llm_models", {"id": mid}, next_retry_at=x["until"])
                    self.c.event("llm.retry_wait", f"{mid}: {x['reason']} — {x['seconds']}초 뒤 재시도", specialist_id, job_id, {"until": x["until"], "status": x["status"]})
                elif x["e"] == "done":
                    final, n5, no = ("ok", x), 0, 0
                elif x["e"] == "error":
                    if x["code"] == "circuit_open":
                        x["retry_at"] = self.c.clock.time() + self.cfg("retry.circuit_cooldown_seconds")
                    final = (x["code"], x)
                yield x
        except GeneratorExit:
            final = ("cancelled", {"e": "error", "code": "cancelled"})
            self.cancel(rid)
            raise
        finally:
            st, x = final or ("error", {})
            u = x.get("usage") or {}
            est = not u.get("total_tokens") and bool(x.get("text") or x.get("partial"))
            pt = u.get("prompt_tokens") or (sum(len(str(k.get("content"))) for k in messages) // 4 if est else 0)
            ct = u.get("completion_tokens") or (len(x.get("text") or x.get("partial") or "") // 4 if est else 0)
            self.db.update("llm_calls", {"id": cid}, status=st, attempts=att, n503=n503, n429=n429, prompt_tokens=pt, completion_tokens=ct, tokens_estimated=int(est),
                           latency_ms=round((self.c.clock.time() - t0) * 1000, 1), log=log, error=redact(str(x.get("message") or ""))[:300] or None)
            up = {"consecutive_503": n5, "consecutive_other": no, "next_retry_at": x.get("retry_at")}
            if st == "circuit_open" or n5 >= self.cfg("retry.circuit_open_after"):
                up["circuit_until"] = self.c.clock.time() + self.cfg("retry.circuit_cooldown_seconds")
                up["consecutive_503"] = 1  # 쿨다운 뒤에는 5초 간격 재시도로 돌아간다
                self.c.event("llm.circuit_open", f"{mid}: 연속 503 {n5}회, {self.cfg('retry.circuit_cooldown_seconds')}초 동안 쉽니다", specialist_id, job_id, {"until": up["circuit_until"]})
            if st == "blocked_paid":
                up["status"] = "blocked_paid"
                self.c.event("llm.blocked_paid", f"{mid}: 과금 응답을 받아 차단했습니다")
            if st == "model_not_found":
                up["in_catalog"] = 0
            if st == "ok":
                up["health"], up["health_at"] = "ok", self.c.clock.iso()
            self.db.update("llm_models", {"id": mid}, **up)
            if st == "auth_blocked":
                self.block_auth(m["provider"], x.get("message", ""))

    def _events(self, p, req):
        svc = self.providers.adapter(p["kind"])
        try:
            conn = self.providers.conn(p)
        except HcmError as e:
            self.providers.mark(p["id"], "key_unreadable", e.message)
            yield {"e": "error", "code": e.code, "message": e.message}
            return
        try:
            with svc.http.stream("POST", svc.base + "/generate", json={**req, "provider": conn}, timeout=httpx.Timeout(300, connect=5)) as r:
                if r.status_code != 200:
                    r.read()
                    yield {"e": "error", "code": "service_error", "message": f"LLM 모듈 오류 {r.status_code}"}
                    return
                for line in r.iter_lines():
                    if line:
                        yield json.loads(line)
        except httpx.HTTPError as e:
            yield {"e": "error", "code": "service_unavailable", "message": f"LLM 모듈에 연결할 수 없습니다({type(e).__name__})", "retry_at": self.c.clock.time() + 10}

    def complete(self, messages, **kw) -> dict:
        """마지막 사건만. {ok, text, model, ...} 또는 {ok: False, code, retry_at}."""
        model, out = None, None
        for x in self.stream(messages, **kw):
            if x["e"] == "model":
                model = x["model"]
            elif x["e"] == "done":
                out = {"ok": True, "text": x["text"], "usage": x.get("usage"), "model": model, "attempts": x["attempts"]}
            elif x["e"] == "error":
                out = {"ok": False, "code": x["code"], "message": x.get("message"), "retry_at": x.get("retry_at"), "model": x.get("model") or model}
        return out or {"ok": False, "code": "no_response", "message": "응답이 없습니다"}

    def cancel(self, rid):
        done = False
        for svc in (self.svc, *self.providers.others.values()):
            try:
                done = svc.post(f"/cancel/{rid}", timeout=3)["cancelled"] or done
            except HcmError:
                pass
        return done

    def calls(self, request_id) -> dict:
        """이 요청이 실제로 일으킨 LLM 호출 수와 토큰(기록에서 셈)."""
        r = self.db.one("SELECT COUNT(*) n, COALESCE(SUM(prompt_tokens+completion_tokens),0) t FROM llm_calls WHERE request_id=? OR request_id LIKE ?", request_id, request_id + "/%")
        return {"llm_calls": r["n"], "tokens": r["t"]}

    def probe(self, mid=None) -> list[dict]:
        out, mid = [], self.resolve(mid)["id"] if mid else None
        for m in self.models():
            if not m["selectable"] or mid and m["id"] != mid:
                continue
            r = self.complete([{"role": "user", "content": "Reply with: ok"}], role="probe", lane="background", model=m["id"], max_tokens=16, temperature=0)
            self.db.update("llm_models", {"id": m["id"]}, health="ok" if r["ok"] else "failed" if r["code"] not in RETRYABLE else "retrying", health_at=self.c.clock.iso())
            out.append({"id": m["id"], "ok": r["ok"], "code": r.get("code")})
        return out
