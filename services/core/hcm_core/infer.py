"""추론 모드(23 C06): llm_only, structure_only, hybrid, compare, auto. 웹·MCP·OpenAI API 가 모두 이 코드를 쓴다."""
from __future__ import annotations

import json
import re
import threading

from hcm_common import capdsl, nlparse
from hcm_common.errors import HcmError
from hcm_common.knowledge import Knowledge
from hcm_common.util import cjson, dec, new_id, redact

from .store import slim

MODES = ("auto", "structure_only", "llm_only", "hybrid", "compare")


def fmt_answer(r: dict) -> str:
    """구조 추론 결과를 정해진 문장으로."""
    if r["status"] == "abstain":
        return f"답할 수 없습니다(지원 범위 밖): {r.get('message', r.get('reason'))}"
    if r["status"] == "empty":
        return r["message"]
    if r.get("answers"):
        q = r["answers"]
        if q[0]["bindings"]:
            rows = [_v(next(iter(a["bindings"].values()))) if len(a["bindings"]) == 1 else ", ".join(f"{k}={_v(v)}" for k, v in a["bindings"].items()) for a in q[:200]]
            more = f" 외 {len(q) - 200}개" if len(q) > 200 else ""
            return ("; " if len(q[0]["bindings"]) > 1 else ", ").join(rows) + more
        return "예"
    if "solution" in r:
        s = r["solution"]
        return {"unique": f"{s['variable']} = {_v(s['solution'])}", "all": "모든 값이 해입니다", "none": "해가 없습니다"}[s["kind"]]
    v = r.get("value")
    if isinstance(v, bool):
        return "예" if v else "아니요"
    if "length" in r:
        return f"{' → '.join(_v(x) for x in v)} (길이 {r['length']})"
    s = _v(v)
    if r.get("unit"):
        s += f" {r['unit']}"
    if isinstance(v, dict) and "$q" in v and r.get("approx") is not None:
        s += f" (약 {r['approx']:.6g})"
    if r.get("inductive"):
        s += "  ※ 예제에서 추정한 조합이며 증명은 아닙니다"
    return s


def _v(v):
    d = dec(v)
    if isinstance(d, (list, dict, bool)):
        return capdsl.fmt_value(capdsl.from_json(v))
    return str(d)


class Inference:
    def __init__(self, core):
        self.c, self.db = core, core.db
        self.cancels: dict[str, threading.Event] = {}

    # ---- 구조 추론
    def structure(self, sid, req: dict, *, revision=None, user=None, state=None, engine=None) -> dict:
        sp = self.c.store.spec(sid)
        st = state or self.c.store.infer_state(sid, revision, user)
        lim = self.c.cfg("inference")
        want = req.get("limits") or {}
        r = self.c.registry.engine(engine or sp["engine"]).infer(st, {**{k: req[k] for k in ("query", "text", "context") if k in req},
                                                                     "limits": {k: min(float(want.get(k, v)), v) for k, v in lim.items()}})
        r.update(specialist_id=sid, engine=engine or sp["engine"], revision=st["ref"]["revision"], state_hash=st["ref"]["state_hash"])
        if r["status"] in ("abstain", "empty") and revision is None:
            self.gap(sid, r, req.get("text") or cjson(req.get("query")))
        return r

    def gap(self, sid, r, text):
        """실패·미지원 질의를 학습 목표 후보로 남긴다. 원문은 비밀을 지우고 짧게만 둔다."""
        g = r.get("gap") or r.get("reason")
        if r.get("reason") in ("unparsed", "invalid_query") or not g:
            return
        self.db.run("""INSERT INTO gaps VALUES(?,?,?,1,?,?,NULL) ON CONFLICT(specialist_id,gap) DO UPDATE SET count=count+1,last_text=excluded.last_text,last_at=excluded.last_at,resolved_at=NULL""",
                    sid, str(g)[:200], r["reason"], redact(text)[:200], self.c.clock.iso())

    # ---- 라우팅
    def route(self, text, specialist_id, llm_model, query=None, context=None, user=None) -> dict:
        """AUTO: 지원 범위 → 최근 홀드아웃 성능 → 예산 순서로 정한다."""
        why = []
        cands = [specialist_id] if specialist_id not in (None, "auto", "none") else [] if specialist_id == "none" else [
            r["id"] for r in self.db.q("SELECT id FROM specialists WHERE status='active' ORDER BY (id=?) DESC, created_at", self.c.default_specialist())]
        best = None
        for sid in cands[:12]:
            try:
                r = self.structure(sid, {"text": text, **({"query": query} if query else {}), **({"context": context} if context else {})}, user=user) if len(cands) == 1 else self._try(sid, text, query, context, user)
            except HcmError:
                continue
            if r["status"] == "answered":
                p = self.performance(sid)
                k = (p["accuracy"] if p["n"] >= 20 else 0.5, -r["stats"]["ms"])
                if best is None or k > best[0]:
                    best = (k, sid, r, p)
        if best:
            _, sid, r, p = best
            why.append(f"{self.c.store.spec(sid)['name']} 이(가) 지원하는 질의" + (f", 최근 홀드아웃 정확도 {p['accuracy']} (n={p['n']})" if p["n"] >= 20 else ", 홀드아웃 표본 부족"))
            return {"mode": "structure_only", "specialist_id": sid, "result": r, "why": why}
        if cands:
            why.append("학습 모델의 지원 범위 밖")
        if llm_model == "none":
            return {"mode": "structure_only", "specialist_id": cands[0] if cands else None, "why": why + ["LLM 을 쓰지 않도록 설정됨"]}
        no = self.c.llm.available() or ("budget_exhausted" if self.c.llm.budget_state()["exhausted"] else None)
        if no and cands:
            return {"mode": "structure_only", "specialist_id": cands[0], "why": why + [f"LLM 사용 불가({no})"]}
        return {"mode": "hybrid" if cands else "llm_only", "specialist_id": cands[0] if cands else None, "why": why + ["자연어 해석이 필요해 LLM 과 협력"]}

    def _try(self, sid, text, query, context, user):
        sp, st = self.c.store.spec(sid), self.c.store.infer_state(sid, None, user)
        r = self.c.registry.engine(sp["engine"]).infer(st, {"text": text, **({"query": query} if query else {}), **({"context": context} if context else {}), "limits": self.c.cfg("inference")})
        r.update(specialist_id=sid, engine=sp["engine"], revision=st["ref"]["revision"], state_hash=st["ref"]["state_hash"])
        return r

    def performance(self, sid) -> dict:
        rs = self.db.q("SELECT family, correct, n FROM evaluations e WHERE specialist_id=? AND split='holdout' AND ts=(SELECT MAX(ts) FROM evaluations WHERE specialist_id=e.specialist_id AND family=e.family AND split='holdout')", sid)
        n = sum(r["n"] for r in rs)
        return {"n": n, "accuracy": round(sum(r["correct"] for r in rs) / n, 4) if n else None, "families": len(rs)}

    # ---- 실행
    def validate(self, mode, specialist_id, llm_model, paid_ok=False) -> str:
        """잘못된 조합은 실행 전에 거부한다. LLM 의 전역 ID 를 돌려준다."""
        if mode not in MODES:
            raise HcmError("bad_mode", f"모드는 {', '.join(MODES)} 중 하나여야 합니다")
        if specialist_id == "none" and llm_model == "none":
            raise HcmError("no_model", "LLM 과 학습 모델을 둘 다 끌 수는 없습니다")
        if mode in ("structure_only", "hybrid", "compare") and specialist_id == "none":
            raise HcmError("bad_combination", f"{mode} 에는 학습 모델이 필요합니다")
        if mode in ("llm_only", "hybrid", "compare") and llm_model == "none":
            raise HcmError("bad_combination", f"{mode} 에는 LLM 이 필요합니다")
        if specialist_id not in (None, "auto", "none"):
            sp = self.c.store.spec(specialist_id)
            if sp["status"] not in ("active", "candidate", "paused_quota"):
                raise HcmError("specialist_unavailable", f"쓸 수 없는 상태입니다: {sp['status']}", 409)
        if llm_model not in (None, "auto", "none") and mode != "structure_only":
            return self.c.llm.choose(llm_model, "chat", lane="chat", paid_ok=paid_ok)[0]
        return llm_model or "auto"

    def run(self, req: dict, principal, *, session_id=None):
        """사건을 만든다: route, llm, token, structure, final(마지막) 또는 error."""
        rid = req.get("request_id") or new_id("req")
        t0 = self.c.clock.time()
        mode, sid, llm = req.get("mode") or "auto", req.get("specialist_id") or "auto", req.get("llm_model") or "auto"
        paid_ok = req.get("confirm_paid_risk") is True
        llm = self.validate(mode, sid, llm, paid_ok)
        text = req.get("text") or ""
        ev = self.cancels.setdefault(rid, threading.Event())
        user, revision = principal.id, None
        if req.get("checkpoint_id"):
            if sid in ("auto", "none"):
                raise HcmError("bad_combination", "체크포인트를 고르려면 학습 모델을 지정해야 합니다")
            revision = self.c.checkpoint(sid, req["checkpoint_id"])["revision"]
        elif req.get("revision") is not None:
            revision = int(req["revision"])
        self.c.touch()
        why, pre = [], None
        out = {"request_id": rid, "mode": mode}
        try:
            if mode == "auto":
                d = self.route(text, sid, llm, req.get("query"), req.get("context"), user) if revision is None else {"mode": "structure_only", "specialist_id": sid, "why": ["과거 체크포인트를 지정해 학습 모델만 사용"]}
                mode, sid, why, pre = d["mode"], d["specialist_id"], d["why"], d.get("result")
            elif sid == "auto" and mode != "llm_only":
                d = self.route(text, "auto", "none", req.get("query"), req.get("context"), user)
                sid, why, pre = d["specialist_id"], d["why"], d.get("result")
            if mode != "llm_only" and not sid:
                raise HcmError("no_specialist", "사용할 수 있는 전문 모델이 없습니다", 409)
            pin = None if mode == "llm_only" else self.c.store.infer_state(sid, revision, user)  # 끝까지 이 revision 을 쓴다
            yield {"e": "route", "mode": mode, "specialist_id": sid if mode != "llm_only" else None, "revision": pin["ref"]["revision"] if pin else None, "why": why}
            kw = dict(request_id=rid, session_id=session_id, specialist_id=sid if mode != "llm_only" else None, model=llm, deadline=req.get("deadline"), paid_ok=paid_ok)
            if mode == "structure_only":
                r = pre if pre and pre["revision"] == pin["ref"]["revision"] else self.structure(sid, req, revision=revision, user=user, state=pin)
                out.update(self._structured(r), route="structure_only")
            elif mode == "llm_only":
                yield from self._llm(req, kw, out, ev)
                out["route"] = "llm_only"
            elif mode == "hybrid":
                yield from self._hybrid(req, sid, pin, pre, user, revision, kw, out, ev)
            else:
                yield from self._compare(req, sid, pin, user, revision, kw, out, ev)
            if ev.is_set() and out.get("status") != "error":
                out["status"], out["error"] = "cancelled", {"code": "cancelled", "message": "취소됨"}
            n = self.c.llm.calls(rid)
            out.update(n, why=why, latency_ms=round((self.c.clock.time() - t0) * 1000, 1), specialist_id=sid if mode != "llm_only" else None)
            out.setdefault("abstained", out.get("status") in ("abstain", "empty"))
            out.setdefault("proof", None)
            out.setdefault("revision", pin["ref"]["revision"] if pin else None)
            self.db.insert("inferences", id=new_id("inf"), ts=self.c.clock.iso(), actor=principal.id, specialist_id=out["specialist_id"], revision=out["revision"], mode=req.get("mode") or "auto", route=out["route"],
                           status=out["status"], reason=out.get("reason") or (out.get("error") or {}).get("code"), llm_calls=n["llm_calls"], tokens=n["tokens"], latency_ms=out["latency_ms"], llm_model=out.get("llm_model"))
            yield {"e": "final", **out}
        finally:
            self.cancels.pop(rid, None)

    def cancel(self, rid) -> bool:
        ev = self.cancels.get(rid)
        if ev:
            ev.set()
        n = any([self.c.llm.cancel(rid), *(self.c.llm.cancel(f"{rid}/{k}") for k in ("dsl", "say", "llm"))])
        return bool(ev) or n

    @staticmethod
    def _structured(r):
        return {"status": r["status"], "content": fmt_answer(r), "structure": r, "proof": r.get("proof") or [p for a in r.get("answers") or [] for p in a.get("proof", [])] or None,
                "revision": r["revision"], "abstained": r["status"] in ("abstain", "empty"), "reason": r.get("reason"), "engine": r.get("engine"), "used": r.get("used", [])}

    def _messages(self, req, system=None):
        h = [{"role": m["role"], "content": str(m["content"])[:8000]} for m in (req.get("history") or [])[-20:] if m.get("role") in ("user", "assistant", "system")]
        return ([{"role": "system", "content": system}] if system else []) + h + [{"role": "user", "content": req.get("text") or ""}]

    def _llm(self, req, kw, out, ev, messages=None):
        """LLM 스트림을 전달하고 out 을 채운다."""
        o = req.get("options") or {}
        for x in self.c.llm.stream(messages or self._messages(req), stream=True, max_tokens=int(o.get("max_tokens") or 1024), temperature=float(o.get("temperature", 0.3)), **kw):
            if x["e"] == "token":
                yield {"e": "token", "t": x["t"]}
            elif x["e"] == "done":
                out.update(status="answered", content=x["text"], llm_model=out.get("llm_model"), usage=x.get("usage"), finish_reason=x.get("finish_reason"), model_revision=x.get("fingerprint") or "unknown")
            elif x["e"] == "error":
                out.update(status="cancelled" if x["code"] == "cancelled" else "error", content=x.get("partial") or "", partial=bool(x.get("partial")),
                           error={"code": x["code"], "message": x.get("message"), "retry_at": x.get("retry_at")}, llm_model=x.get("model") or out.get("llm_model"))
            else:
                if x["e"] == "model":
                    out["llm_model"] = x["model"]
                yield {"e": "llm", "event": x}
            if ev.is_set() and x["e"] != "error":
                self.c.llm.cancel(kw["request_id"])

    def kb(self, st) -> Knowledge:
        return Knowledge(slim(st["records"]), st["ref"]["revision"])

    def _to_dsl(self, text, kb, kw):
        """LLM 이 자연어를 질의 DSL 로 바꾼다. 결과는 문법·이름 검사를 통과해야 쓴다."""
        preds = [f"{p}/{(kb.preds.get(p) or {}).get('arity') or 2}: {(kb.preds.get(p) or {}).get('doc') or (kb.preds.get(p) or {}).get('label') or ''}" for p in sorted(kb.defined_preds())][:80]
        caps = [f"{n}{c['signature']}" for n, c in sorted(kb.caps.items())][:80]
        m = [{"role": "system", "content": "사용자 질문을 아래 형식의 JSON 하나로만 바꿔라. 답을 계산하지 마라. 바꿀 수 없으면 {\"query\": null}.\n"
              "형식: {\"query\":{\"kind\":\"datalog\",\"goal\":\"rel(a, X)?\"}} | {\"query\":{\"kind\":\"call\",\"expr\":\"f(1, [2])\"}} | {\"query\":{\"kind\":\"arith\",\"expr\":\"1+2\"}} | "
              "{\"query\":{\"kind\":\"convert\",\"value\":1,\"from\":\"km\",\"to\":\"m\"}} | {\"query\":{\"kind\":\"path\",\"from\":\"a\",\"to\":\"b\"}} | {\"query\":{\"kind\":\"solve\",\"equation\":\"2*x=4\"}}\n"
              f"관계: {preds}\n능력: {caps}\n<<HCM:to_dsl>>"}, {"role": "user", "content": f"질문: {text}"}]
        r = self.c.llm.complete(m, role="chat", lane="chat", max_tokens=300, temperature=0, **{**kw, "request_id": kw["request_id"] + "/dsl"})
        if not r["ok"]:
            return None, r
        try:
            q = json.loads(re.search(r"\{.*\}", r["text"], re.S).group())["query"]
            if q is not None and (not isinstance(q, dict) or q.get("kind") not in ("datalog", "call", "arith", "convert", "path", "solve", "identity")):
                q = None
        except (AttributeError, ValueError, KeyError, TypeError):
            q = None
        return q, r

    def _hybrid(self, req, sid, pin, pre, user, revision, kw, out, ev):
        text, steps = req.get("text") or "", []
        kb = self.kb(pin)
        q = req.get("query") or nlparse.parse(text, kb)
        r = None
        if q and q.get("kind") not in ("unknown_predicate", "invalid"):
            r = self.structure(sid, {**req, "query": q}, revision=revision, user=user, state=pin)
            steps.append({"step": "parse", "by": "structure", "query": q})
        if (r is None or r["status"] == "abstain") and not ev.is_set():
            q, lr = self._to_dsl(text, kb, kw)
            steps.append({"step": "to_dsl", "by": lr.get("model"), "ok": lr["ok"], "query": q, "error": lr.get("code")})
            yield {"e": "llm", "event": {"e": "to_dsl", "ok": lr["ok"], "query": q, "code": lr.get("code")}}
            if q:
                r = self.structure(sid, {"query": q, "context": req.get("context")}, revision=revision, user=user, state=pin)
        if r is not None:
            yield {"e": "structure", "status": r["status"], "reason": r.get("reason")}
        if r and r["status"] == "answered":
            out.update(self._structured(r), route="hybrid")
            exact = fmt_answer(r)
            m = [{"role": "system", "content": "검증된 풀이 결과를 한국어 한두 문장으로 설명하라. 결과의 값은 그대로 쓰고 새로운 사실을 더하지 마라.\n<<HCM:verbalize>>"},
                 {"role": "user", "content": f"질문: {text}\n결과: {exact}"}]
            used = r.get("used") or []
            private = bool(used) and self.db.val(f"SELECT 1 FROM records WHERE specialist_id=? AND scope<>'public' AND id IN ({','.join('?' * len(used))}) LIMIT 1", sid, *used)
            if private or ev.is_set():  # 개인 영역 사실에서 나온 답은 외부 LLM 으로 보내지 않는다
                say = {"ok": False, "code": "private_data" if private else "cancelled"}
            else:
                say = self.c.llm.complete(m, role="chat", lane="chat", max_tokens=300, temperature=0, **{**kw, "request_id": kw["request_id"] + "/say"})
            # 문장화 결과가 증명된 값을 그대로 담았는지 확인하고, 아니면 정해진 문장을 쓴다
            keep = say["ok"] and all(tok in say["text"] for tok in re.findall(r"[^\s,\[\]()→=]+", exact)[:30])
            out["content"] = say["text"] if keep else exact
            out["llm_model"] = say.get("model")
            steps.append({"step": "verbalize", "by": say.get("model"), "ok": say["ok"], "verified": bool(keep), "error": say.get("code")})
            yield {"e": "token", "t": out["content"]}
        else:
            # 구조 모델이 풀지 못했다. LLM 답은 검증되지 않았음을 표시한다.
            if not ev.is_set():
                yield from self._llm(req, {**kw, "request_id": kw["request_id"] + "/llm"}, out, ev)
            else:
                out.update(status="cancelled", content="")
            out.update(route="hybrid:llm_fallback", unverified=True, structure=r, abstained=False, reason=(r or {}).get("reason") or "unparsed")
        out["steps"] = steps

    def _compare(self, req, sid, pin, user, revision, kw, out, ev):
        """두 경로를 동시에 돌려 나란히 보여 준다."""
        box, t0 = {}, self.c.clock.time()

        def work():
            try:
                box["r"] = self._structured(self.structure(sid, req, revision=revision, user=user, state=pin))
            except HcmError as e:
                box["r"] = {"status": "error", "content": "", "error": {"code": e.code, "message": e.message}}
            box["ms"] = round((self.c.clock.time() - t0) * 1000, 1)
        th = threading.Thread(target=work)
        th.start()
        lo: dict = {}
        yield from self._llm(req, {**kw, "request_id": kw["request_id"] + "/llm"}, lo, ev)
        lms = round((self.c.clock.time() - t0) * 1000, 1)
        th.join()
        s = box["r"]
        out.update(route="compare", status="answered" if "answered" in (s["status"], lo.get("status")) else s["status"], content=s["content"], proof=s.get("proof"), abstained=s.get("abstained", False),
                   llm_model=lo.get("llm_model"),
                   compare={"structure": {**s, "llm_calls": (s.get("structure") or {}).get("llm_calls", 0), "latency_ms": box["ms"]}, "llm": {**lo, **self.c.llm.calls(kw["request_id"] + "/llm"), "latency_ms": lms}})

    def once(self, req, principal, **kw) -> dict:
        last = None
        for x in self.run(req, principal, **kw):
            last = x
        return {k: v for k, v in last.items() if k != "e"}
