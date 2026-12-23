"""한 학습 주기: planning → asking → verifying → committing → evaluating. 단계마다 checkpoint 를 저장해 재시작하면 이어서 한다."""
from __future__ import annotations

import json
import re

import httpx

from hcm_common import datasets
from hcm_common.errors import HcmError
from hcm_common.knowledge import normalize

NEED_LLM = {"auth_blocked", "no_api_key"}


class Halt(Exception):
    """작업을 놓고 나간다(상태는 Core 에 저장됨)."""


class Api:
    def __init__(self, url, token, owner):
        self.url, self.owner = url.rstrip("/"), owner
        self.h = httpx.Client(headers={"x-hcm-internal": token}, timeout=httpx.Timeout(300, connect=5), trust_env=False)

    def post(self, url, b=None):
        u = url if url.startswith("http") else self.url + url
        try:
            r = self.h.post(u, json=b or {})
        except httpx.HTTPError as e:
            raise HcmError("service_unavailable", f"연결할 수 없습니다: {type(e).__name__}", 503)
        if r.status_code >= 400:
            try:
                e = r.json()["error"]
            except (ValueError, KeyError, TypeError):
                raise HcmError("service_error", f"오류 {r.status_code}", 502)
            raise HcmError(e["code"], e["message"], r.status_code, **e.get("details", {}))
        return r.json()

    def job(self, i, path, **b):
        return self.post(f"/internal/jobs/{i}/{path}", {**b, "owner": self.owner})


def parse_candidates(text: str) -> list[dict]:
    """교사 응답에서 후보 목록만 꺼낸다. 형식이 틀리면 빈 목록."""
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S) or re.search(r"(\{.*\})", text, re.S)
    try:
        c = json.loads(m.group(1))["candidates"]
    except (AttributeError, ValueError, KeyError, TypeError):
        return []
    return [{"kind": x["kind"], "body": x["body"], "claim": str(x.get("claim") or "")[:300]} for x in c if isinstance(x, dict) and isinstance(x.get("body"), dict) and x.get("kind") in ("capability", "rule", "fact", "identity", "program", "concept")][:40] if isinstance(c, list) else []


class Cycle:
    def __init__(self, api: Api, job: dict, modules: dict):
        self.a, self.job, self.id, self.mods, self.ck = api, job, job["id"], modules, dict(job["checkpoint"])

    def beat(self, status=None, **ck):
        self.ck.update(ck)
        r = self.a.job(self.id, "heartbeat", status=status, checkpoint=ck or None)
        if r["cancel"]:
            self.a.job(self.id, "release", status="cancelled", error="사용자가 취소함")
            raise Halt
        return r

    def say(self, msg, **data):
        self.a.job(self.id, "event", message=msg, data=data or None)

    def halt(self, status, **k):
        self.a.job(self.id, "release", status=status, **k)
        raise Halt

    # ---- 학습 모듈 호출(상태는 참조로)
    def module(self, path, engine, body):
        m = self.mods[engine]
        b = {**body, "state_ref": self.state["ref"], **({"engine_options": m["options"]} if m.get("options") else {})}
        try:
            return self.a.post(m["url"] + path, b)
        except HcmError as e:
            if e.code != "need_state":
                raise
        return self.a.post(m["url"] + path, {**b, "records": self.state["records"]})

    def run(self):
        with datasets.learning_context():  # 이 안에서는 홀드아웃을 만들 수 없다
            try:
                self._run()
            except Halt:
                pass
            except HcmError as e:
                if e.code == "lease_lost":
                    return
                if e.code == "service_unavailable":
                    try:
                        self.a.job(self.id, "release", status="retry_wait", retry_at=None, error=e.message)
                    except HcmError:
                        pass  # Core 가 내려갔다면 lease 가 끊긴 뒤 복구된다
                    return
                self.a.job(self.id, "release", status="failed", error=f"{e.code}: {e.message}", result={"summary": e.message, "error": e.code})

    def _run(self):
        self.beat("planning")
        plan = self.ck.get("plan")
        if not plan:
            plan = self.a.job(self.id, "plan")
            self.beat(plan=plan)
            self.say(plan["summary"], action=plan["action"], objective=plan.get("objective"), targets=plan.get("targets"), alternatives=plan.get("alternatives"))
        if plan["action"] == "none":
            self.halt("completed", result={"summary": plan["summary"], "outcome": plan["reason"]})
        if plan["action"] == "reverify":
            self.beat("verifying")
            r = self.a.job(self.id, "reverify", ids=plan["ids"])
            self.halt("completed", result=r)
        if not self.ck.get("submitted"):
            cands = self.collect(plan)
            self.beat("committing")
            sub = self.a.job(self.id, "submit", candidates=cands, plan=plan)
            self.ck["submitted"] = sub
        self.beat("evaluating")
        out = self.a.job(self.id, "finish", plan=plan)
        st = out.pop("status")
        self.halt(st, result=out)

    def collect(self, plan) -> list[dict]:
        """전략을 순서대로 써 본다. 앞 전략이 모든 대상을 해결하면 뒤 전략(교사 호출)은 하지 않는다."""
        self.state = self.a.job(self.id, "state")
        got, left = [], set(plan["targets"])
        for s in plan["strategies"]:
            if s["type"] == "dataset":
                got += [{**c, "teacher": None} for c in s["candidates"]]
                self.say(f"승인된 데이터셋에서 후보 {len(s['candidates'])}개")
                continue
            if not left:
                break
            if s["type"] == "self":
                self.beat("planning")
                for g in s["goals"]:
                    if self.beat().get("yield"):
                        self.halt("retry_wait", retry_at=None, error="채팅을 먼저 처리하도록 양보")
                    r = self.module("/propose_learning", plan["engine"], {"goal": g})
                    for l in r["log"]:
                        self.say(l)
                    got += [{**c, "origin": c["body"].pop("origin", "self")} for c in r["candidates"]]
            else:
                got += self.ask(plan, s)
            got = self.verify(plan, got)
            left -= {t for c in got if (c.get("evidence") or {}).get("verdict") == "pass" for t in (c["body"].get("implements"), (c["body"].get("text") or "").split("(")[0].strip()) if t}
        return self.verify(plan, got)

    def ask(self, plan, s) -> list[dict]:
        """교사별로 서로의 답을 보여 주지 않고 따로 묻는다. 받은 답은 checkpoint 에 남겨 다시 묻지 않는다."""
        ans = self.ck.setdefault("answers", {})
        out, soft = [], None
        for t in s["teachers"]:
            if t == "none":
                continue
            if t not in ans:
                self.beat("asking")
                r = self.a.job(self.id, "generate", messages=s["messages"], model=t, role="teacher")
                if not r["ok"]:
                    self.say(f"교사 {t}: {r['code']}", code=r["code"], retry_at=r.get("retry_at"))
                    if r["code"] in NEED_LLM:
                        soft = ("blocked", r)
                        break
                    if r["code"] == "cancelled":
                        self.beat()
                    if r.get("retry_at"):
                        soft = ("retry_wait", r)
                        continue
                    soft = ("skip", r)
                    continue
                ans[t] = {"model": r["model"], "text": r["text"][:60_000]}
                self.beat(answers=ans)
            c = parse_candidates(ans[t]["text"])
            self.say(f"교사 {ans[t]['model']}: 후보 {len(c)}개", model=ans[t]["model"], candidates=len(c))
            out += [{**x, "teacher": ans[t]["model"], "origin": "teacher"} for x in c]
        if not out and soft and soft[0] != "skip":
            st, r = soft
            # 데이터셋·자체 탐색으로 얻은 것이 있으면 그것만으로 계속하고, 없으면 큐에서 기다린다
            self.halt(st, retry_at=r.get("retry_at"), error=f"{r['code']}: {r.get('message')}")
        if len({t["model"] for t in ans.values()}) > 1:
            self.disagree(out)
        if s.get("critic") and out and "critic" not in self.ck:
            r = self.a.job(self.id, "generate", messages=[{"role": "system", "content": "후보의 오류와 반례만 JSON 으로 적어라. {\"issues\":[],\"counterexamples\":[]}\n<<HCM:critic>>"}, {"role": "user", "content": json.dumps([{k: c[k] for k in ("kind", "body")} for c in out], ensure_ascii=False)[:12000]}], model=s["critic"], role="critic", max_tokens=800)
            self.beat(critic={"ok": r["ok"], "text": (r.get("text") or "")[:2000]})
            self.say("비평 모델 의견을 기록했습니다(판정에는 쓰지 않음)", ok=r["ok"])
        return out

    def disagree(self, cands):
        """교사 사이의 불일치를 기록한다. 다수결로 정하지 않고 검증기가 정한다."""
        by = {}
        for c in cands:
            try:
                b = normalize(c["kind"], c["body"])
            except HcmError:
                continue
            k = b.get("implements") or b.get("name") or (b.get("text") or "").split("(")[0]
            by.setdefault(k, {}).setdefault(b.get("hash") or b.get("text") or "", set()).add(c["teacher"])
        diff = {k: [sorted(t) for t in v.values()] for k, v in by.items() if len(v) > 1}
        if diff:
            self.say(f"교사 답이 갈린 항목 {len(diff)}개. 독립 검증으로 정합니다", items=diff)

    def verify(self, plan, cands) -> list[dict]:
        """학습 모듈의 1차 검증. 최종 판정은 Core 가 다른 시드로 다시 한다."""
        self.beat("verifying")
        for i, c in enumerate(cands):
            if c.get("evidence") or c["kind"] in ("program", "predicate", "concept") or c.get("origin", "").startswith("dataset"):
                continue
            if i % 10 == 0:
                self.beat()
            try:
                c["evidence"] = self.module("/validate", plan["engine"], {"kind": c["kind"], "body": c["body"], "seed": plan["seed"], "datasets": self.state["datasets"] if c["kind"] in ("rule", "fact") else []})["evidence"]
            except HcmError as e:
                if e.code in ("service_unavailable", "lease_lost"):
                    raise
                c["evidence"] = {"verifier": "module.validate", "version": "1", "seed": plan["seed"], "verdict": "fail", "reason": e.code, "detail": e.message}
        return cands
