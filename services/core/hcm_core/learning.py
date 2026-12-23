"""자율 학습의 Core 쪽: 목표 선정(P 점수), 교사 질문, 검증 관문과 원자적 commit, 홀드아웃 평가, 회귀 시 되돌리기.

learning-worker 는 후보를 모으고 1차 검증을 하지만, 무엇을 verified 로 둘지는 여기서 다른 시드로 다시 검증해 정한다.
"""
from __future__ import annotations

import json
import random

from hcm_common import capdsl, datasets, tasks, verify
from hcm_common.errors import HcmError
from hcm_common.knowledge import Knowledge, normalize, record_id, record_key
from hcm_common.util import cjson, new_id, sha256

from .store import slim

DSL_DOC = """능력 DSL 문법: fn 이름(인자: 타입, ...) -> 타입 = 식
타입 int float bool str list[T] map[K,V]. 식: let x = e in e | if c then a else b | for i in range(n) with acc = 초깃값 do 식 | map(xs, x => e) | filter(xs, x => e) | fold(xs, 초깃값, (acc, x) => e)
연산 + - * // % / == != < <= > >= and or not, 색인 xs[i], 목록 [a, b], 자기 재귀 가능.
내장 len min max abs append slice range chars join split upper lower ord chr to_str to_int to_float floor isqrt has lookup put keys values. 그 밖의 함수·반복문·import 는 없다."""
RULE_DOC = "규칙 문법(Datalog): head(X,Z) :- p(X,Y), q(Y,Z), X != Y, not r(X). 변수는 대문자로 시작한다. 함수 기호는 없다."


class Learn:
    def __init__(self, core):
        self.c, self.db, self.store, self.clock = core, core.db, core.store, core.clock

    # ---- 승인 데이터셋
    def add_dataset(self, body: dict, actor, approve=False, source=None) -> dict:
        """사실 묶음 등록. 관리자가 승인해야 검증 근거로 쓴다."""
        name = str(body.get("name") or "")
        if not name or ":" in name or len(name) > 80:
            raise HcmError("bad_dataset", "이름이 필요합니다(: 는 쓸 수 없음)")
        facts = []
        for f in body.get("facts") or []:
            b = normalize("fact", {"text": f} if isinstance(f, str) else {"pred": f[0], "args": f[1]})
            facts.append([b["pred"], b["args"]])
        if not facts and not body.get("predicates") or len(facts) > 50_000:
            raise HcmError("bad_dataset", "사실이 1~50,000개 있어야 합니다")
        preds = [normalize("predicate", p) for p in body.get("predicates") or []]
        closed = [str(p) for p in body.get("closed") or []]
        if set(closed) - {f[0] for f in facts}:
            raise HcmError("bad_dataset", "closed 에 적은 술어의 사실이 없습니다")
        doc = {"name": name, "facts": facts, "closed": closed, "predicates": preds, "source": source or body.get("source")}
        sha = sha256(cjson(doc))
        old = self.db.one("SELECT * FROM datasets WHERE name=? AND status IN('approved','pending')", name)
        if old and old["sha256"] == sha:
            return {**old, "duplicate": True}
        did, now = new_id("ds"), self.clock.iso()
        with self.db.tx():
            blob = self.c.blobs.put(cjson(doc).encode(), "dataset", did, mime="application/json")
            self.db.insert("datasets", id=did, name=name, sha256=sha, status="pending", body_blob=blob, facts=len(facts), closed=closed, source=doc["source"], created_at=now)
            self.c.audit(actor, "dataset.add", did, {"sha256": sha})
            if approve:
                self.approve_dataset(did, actor)
            else:
                self.c.approvals.create("dataset", did, f"데이터셋 승인: {name} (사실 {len(facts)}개)", {"sha256": sha}, actor)
        return self.db.one("SELECT * FROM datasets WHERE id=?", did)

    def approve_dataset(self, did, actor):
        d = self.db.one("SELECT * FROM datasets WHERE id=?", did)
        if not d:
            raise HcmError("not_found", "데이터셋이 없습니다", 404)
        with self.db.tx():
            self.db.run("UPDATE datasets SET status='superseded' WHERE name=? AND status='approved'", d["name"])
            self.db.update("datasets", {"id": did}, status="approved", approved_by=actor, approved_at=self.clock.iso())
            self.c.audit(actor, "dataset.approve", did, {"sha256": d["sha256"]})

    def datasets(self) -> list[dict]:
        out = []
        for d in self.db.q("SELECT * FROM datasets WHERE status='approved' ORDER BY name"):
            out.append({**json.loads(self.c.blobs.get(d["body_blob"])), "sha256": d["sha256"], "id": d["id"]})
        return out

    def dataset(self, name):
        return next((d for d in self.datasets() if d["name"] == name), None)

    def train_views(self) -> list[dict]:
        return [datasets.dataset_train_view(d) for d in self.datasets()]

    # ---- 평가
    def items(self, ev: str, split: str, n: int, seed: int):
        if ev.startswith("dataset:"):
            _, name, p = ev.split(":")
            d = self.dataset(name)
            if not d:
                raise HcmError("no_dataset", f"승인된 데이터셋이 없습니다: {name}", 409)
            return datasets.dataset_items(d, p, n, seed, split)
        return datasets.generate(ev, split, n, seed)

    def evaluate(self, sid, ev, *, n=20, seed=0, split="holdout", revision=None, engine=None, job_id=None, phase=None, save=True, state=None) -> dict:
        """학습 모듈이 새 문제를 실제로 풀게 하고 채점한다. LLM 은 부르지 않는다."""
        sp = self.store.spec(sid)
        t0 = self.clock.time()
        if ev in ("image_shapes", "video_scenes") or ev.startswith("code:"):
            r = self.c.engines.evaluate(sid, ev, n=n, seed=seed, split=split)
        else:
            items = self.items(ev, split, n, seed)
            st = state or self.store.infer_state(sid, revision)
            rs = self.c.registry.engine(engine or sp["engine"]).infer_batch(st, [{k: i[k] for k in ("query", "context")} for i in items])
            sc = [datasets.score(i, x) for i, x in zip(items, rs)]
            ms = sorted(x["stats"]["ms"] for x in rs) or [0]
            r = {"n": len(items), "correct": sc.count("correct"), "wrong": sc.count("wrong"), "abstain": sc.count("abstain"), "p50_ms": ms[len(ms) // 2], "p95_ms": ms[min(len(ms) - 1, int(len(ms) * .95))],
                 "fingerprint": datasets.fingerprint(items), "revision": st["ref"]["revision"]}
        r = {"id": new_id("eval"), "specialist_id": sid, "revision": r.pop("revision", sp["revision"]), "ts": self.clock.iso(), "family": ev, "split": split, "seed": seed, **r,
             "duration_ms": round((self.clock.time() - t0) * 1000, 1), "engine": engine or sp["engine"], "dataset_rev": datasets.DATASET_REVISION, "job_id": job_id, "phase": phase, "llm_calls": 0}
        r["accuracy"] = round(r["correct"] / r["n"], 4) if r["n"] else None
        if save:
            self.db.insert("evaluations", **{k: v for k, v in r.items() if k not in ("accuracy", "detail")})
        return r

    # ---- 목표 선정
    def stats(self, sid) -> dict:
        return {r["objective"]: r for r in self.db.q("SELECT * FROM objective_stats WHERE specialist_id=?", sid)}

    def bump(self, sid, key, **d):
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO objective_stats(specialist_id,objective) VALUES(?,?)", (sid, key))
            for k, v in d.items():
                c.execute(f"UPDATE objective_stats SET {k}={'?' if k in ('cooldown_until', 'consecutive_fails', 'last_at') else k + '+?'} WHERE specialist_id=? AND objective=?", (v, sid, key))

    def targets(self, ev: str, kb: Knowledge) -> list[str]:
        """평가 계열 안에서 아직 배우지 못한 관계·과제."""
        h, _, s = ev.partition(":")
        have = {c["implements"] for c in kb.caps.values()} | set(kb.funcs)
        heads = {r.head.pred for r in kb.rules}
        if h in datasets.WORLDS:
            w = datasets.WORLDS[h]
            return [p for p in ([s] if s else w.doc) if p not in w.base and p not in heads]
        if h == "task":
            return [s] if s not in have else []
        if h in tasks.FAMILIES:
            return [t.id for t in tasks.TASKS.values() if t.family == h and t.id not in have]
        if h in ("compose", "synth"):
            from hcm_common.datasets import _LI, _LL
            return [t for t in _LL + _LI if t not in have]
        if h == "unit_convert":
            d = self.dataset("units")
            return ["unit_factor"] if d and any(tuple(f[1][:2]) not in {t[:2] for t in kb.fact_index.get("unit_factor", {})} for f in d["facts"]) else []
        if h == "dataset":
            return [ev.split(":")[2]] if ev.split(":")[2] not in heads else []
        return []

    def matches(self, gap: str, ev: str) -> bool:
        h, _, s = ev.partition(":")
        if h in datasets.WORLDS:
            return gap == s if s else gap in datasets.WORLDS[h].doc
        if h in tasks.FAMILIES:
            return gap in tasks.TASKS and tasks.TASKS[gap].family == h
        return gap in ev.split(":") or h == "unit_convert" and gap == "unit_factor"

    def rank(self, sid, kb=None) -> list[dict]:
        """P = 0.25G + 0.20U + 0.20F + 0.20N - 0.10C - 0.05D. 모두 0~1 로 맞춘다."""
        k, cur, st = self.c.cfg("learning.priority"), self.c.curriculum.get(sid), self.stats(sid)
        gaps = self.db.q("SELECT gap,reason,count FROM gaps WHERE specialist_id=? AND resolved_at IS NULL", sid)
        mx = max([g["count"] for g in gaps], default=0)
        ev = {r["family"]: r for r in self.db.q("SELECT family,correct,wrong,n FROM evaluations e WHERE specialist_id=? AND split='holdout' AND ts=(SELECT MAX(ts) FROM evaluations WHERE specialist_id=e.specialist_id AND family=e.family AND split='holdout')", sid)}
        uses = self.db.val("SELECT COUNT(*) FROM inferences WHERE specialist_id=?", sid) or 0
        tok = max([s["tokens"] for s in st.values()], default=0)
        out, now = [], self.clock.time()
        for o in self.c.curriculum.ready(cur):
            s, e = st.get(o["key"], {}), ev.get(o["evaluator"])
            hit = sum(g["count"] for g in gaps if self.matches(g["gap"], o["evaluator"]))
            G = 1 - e["correct"] / e["n"] if e and e["n"] else 1.0
            F = max(hit / mx if mx else 0.0, s["fails"] / s["attempts"] if s.get("attempts") and o["state"] == "regressed" else 0.0)
            U = min(1.0, hit / uses) if uses else 0.0
            U = max(U, o["priority"] * 0.5)  # 사용자가 정한 우선순위를 활용도에 반영
            N = 1 / (1 + s.get("attempts", 0))
            C = s.get("tokens", 0) / tok if tok else 0.0
            D = s["duplicates"] / s["candidates"] if s.get("candidates") else 0.0
            f = {"G": round(G, 4), "U": round(U, 4), "F": round(F, 4), "N": round(N, 4), "C": round(C, 4), "D": round(min(1.0, D), 4)}
            p = k["G"] * f["G"] + k["U"] * f["U"] + k["F"] * f["F"] + k["N"] * f["N"] - k["C"] * f["C"] - k["D"] * f["D"]
            out.append({"objective": o["key"], "title": o["title"], "evaluator": o["evaluator"], "stage": o["stage"], "P": round(p, 4), "factors": f, "attempts": s.get("attempts", 0), "cooldown": max(0.0, round(s.get("cooldown_until", 0) - now, 1))})
        out.sort(key=lambda x: (-x["P"], x["attempts"], x["objective"]))
        return out

    def plan(self, job) -> dict:
        """이번 주기의 목표·전략·교사 질문을 정한다."""
        sid = job["specialist_id"]
        sp, st = self.store.spec(sid), self.store.infer_state(sid)
        kb = Knowledge(slim(st["records"]), st["ref"]["revision"])
        want = job["payload"].get("objective")
        ranked = self.rank(sid)
        if want:
            o = next((o for o in self.c.curriculum.get(sid)["objectives"] if o["key"] == want), None)
            if not o:
                raise HcmError("not_found", f"목표가 없습니다: {want}", 404)
            if not o["evaluator"]:
                return {"action": "none", "reason": "no_evaluator", "summary": "평가기가 없는 목표는 자동으로 학습할 수 없습니다. 데이터셋을 승인하거나 직접 확인하세요"}
            pick = next((r for r in ranked if r["objective"] == want), {"objective": want, "title": o["title"], "evaluator": o["evaluator"], "P": None, "factors": None})
        else:
            free = [r for r in ranked if r["cooldown"] <= 0]
            if not free:
                cand = self.reverify_target(sid)
                if cand:
                    return {"action": "reverify", "ids": cand, "summary": f"후보 {len(cand)}개 재검증"}
                return {"action": "none", "reason": "cooldown" if ranked else "nothing_ready", "summary": "지금 학습할 목표가 없습니다"}
            explore = sp["cycles"] % self.c.cfg("learning.exploration_every") == self.c.cfg("learning.exploration_every") - 1
            pick = min(free, key=lambda r: (r["attempts"], -r["P"])) if explore else free[0]
            pick["exploration"] = explore
        ev = pick["evaluator"]
        seed = int(sha256(job["id"])[:8], 16) % 1_000_000
        tg = self.targets(ev, kb)
        gaps = {g["gap"]: g["count"] for g in self.db.q("SELECT gap,count FROM gaps WHERE specialist_id=? AND resolved_at IS NULL", sid)}
        tg.sort(key=lambda t: -gaps.get(t, 0))
        h, _, rel = ev.partition(":")
        again = not tg and h in datasets.WORLDS and rel and pick.get("attempts", 0) > 0
        if again:  # 규칙이 있어도 홀드아웃에서 모자라면(예: 재귀 규칙 누락) 빠진 규칙을 다시 찾는다
            tg = [rel]
        out = {"action": "learn", "objective": pick, "alternatives": ranked[:5], "evaluator": ev, "targets": tg[:3], "seed": seed, "strategies": [], "expected_verification": self.method(ev),
               "revision": st["ref"]["revision"], "engine": sp["engine"]}
        cands = self.dataset_candidates(ev, kb)
        if cands:
            out["strategies"].append({"type": "dataset", "candidates": cands})
        lang = ev.split(":")[1] if ev.startswith("code:") else None
        if lang:
            fam = ev.split(":")[2]
            have = {r["body"]["implements"] for r in self.store.records(sid, "program", "verified") if r["body"]["lang"] == lang}
            tg = [t for t in ([fam] if fam in tasks.TASKS else [t.id for t in tasks.TASKS.values() if t.family == fam]) if t not in have]
            out["targets"] = tg[:2]
        elif ev.partition(":")[0] in datasets.WORLDS or ev.startswith("dataset:") or tg and (ev.partition(":")[0] in tasks.FAMILIES or ev.startswith("task:") or ev in ("compose", "synth")):
            g = {"seed": seed, "max_seconds": 4}
            if ev.startswith("dataset:"):
                g.update(dataset=datasets.dataset_train_view(self.dataset(ev.split(":")[1])), target=ev.split(":")[2])
                out["strategies"].append({"type": "self", "goals": [g]})
            elif ev.partition(":")[0] in datasets.WORLDS:
                out["strategies"].append({"type": "self", "goals": [{**g, "evaluator": f"{h}:{t}", "again": again} for t in out["targets"]]})
            else:
                out["strategies"].append({"type": "self", "goals": [{**g, "evaluator": f"task:{t}"} for t in out["targets"]]})
        no = self.c.llm.available() if out["targets"] and not cands else None
        if no:  # 교사를 쓸 수 없으면 스스로 할 수 있는 데까지만 하고, 막힌 채로 다른 목표를 붙잡지 않는다
            out["teacher_unavailable"] = no
            self.c.put_setting("#teacher_down", True)
        elif out["targets"] and not cands:
            out["strategies"].append({"type": "teacher", "teachers": self.teachers(sp), "messages": self.question(sp, pick, out["targets"], kb, lang), "critic": (sp["teachers"].get("critic") or [None])[0]})
        # 메타 학습: 이 계열에서 최근 통과율이 높은 전략을 먼저 쓴다
        ms = sp["meta"].get("strategy", {})
        rate = lambda t: (ms.get(f"{t}:{ev.partition(':')[0]}") or {"t": 0, "v": 0})
        out["strategies"].sort(key=lambda s: (s["type"] != "dataset", -((rate(s["type"])["v"] + 1) / (rate(s["type"])["t"] + 2)), s["type"] != "self"))
        out["summary"] = f"{pick['title']} — 대상 {', '.join(out['targets']) or '평가만'}"
        return out

    @staticmethod
    def method(ev):
        h = ev.partition(":")[0]
        return {"kinship": "생성 세계의 정답 확장과 비교", "graph": "생성 세계의 정답 확장과 비교", "unit_convert": "승인 데이터셋 대조", "dataset": "승인 데이터셋의 닫힌 술어와 비교", "code": "격리 실행 + HCM 기준 구현과 비교"}.get(h, "HCM 기준 구현과 무작위 입력 비교")

    def teachers(self, sp) -> list[str]:
        t = sp["teachers"].get("teacher") or ["auto"]
        return list(dict.fromkeys(t if isinstance(t, list) else [t]))[:5]

    def dataset_candidates(self, ev, kb) -> list[dict]:
        h, _, s = ev.partition(":")
        name = {"unit_convert": "units", "dataset": s.partition(":")[0]}.get(h, h)
        d = self.dataset(name)
        if not d:
            return []
        out = [{"kind": "predicate", "body": p, "origin": f"dataset:{name}"} for p in d["predicates"] if p["name"] not in kb.preds]
        if h in ("unit_convert", "dataset"):
            view = datasets.dataset_train_view(d)
            drop = s.partition(":")[2] if h == "dataset" else None  # 목표 관계는 외우게 하지 않고 규칙으로 배우게 한다
            for p, a in view["facts"]:
                b = {"pred": p, "args": a}
                if p != drop and tuple(datasets.dec(x) for x in a) not in kb.fact_index.get(p, {}):
                    out.append({"kind": "fact", "body": b, "origin": f"dataset:{name}"})
        return out[:500]

    def question(self, sp, pick, targets, kb, lang=None) -> list[dict]:
        rows = []
        for t in targets:
            k = tasks.TASKS.get(t)
            if k:
                rows.append(f"- {t}{k.signature}: {k.desc}" + (f" → {lang} 전체 프로그램. 표준입력의 각 줄은 인자의 JSON 배열이고, 줄마다 결과 JSON 한 줄을 출력" if lang else ""))
            else:
                d = next((w.doc[t] for w in datasets.WORLDS.values() if t in w.doc), t)
                rows.append(f"- 관계 {d}")
        w = next((datasets.WORLDS[k] for k in datasets.WORLDS if any(t in datasets.WORLDS[k].doc for t in targets)), None)
        base = [w.doc[p] for p in w.doc if p in w.base or p in kb.defined_preds()] if w else []
        fails = [r for r in self.store.records(sp["id"], ("rule", "capability"), "rejected") if any(t in cjson(r["body"]) for t in targets)][-3:]
        fmt = '{"kind":"program","body":{"lang":"%s","implements":"과제 id","source":"…"}}' % lang if lang else \
            '{"kind":"capability","body":{"implements":"과제 id","source":"fn …"}} 또는 {"kind":"rule","body":{"text":"head(X,Y) :- …."}}'
        return [{"role": "system", "content": f"너는 학습 모델의 교사다. 검증 가능한 후보만 JSON 으로 낸다. 설명 문장은 쓰지 마라.\n형식: {{\"candidates\":[{fmt}, …]}}\n{'' if lang else DSL_DOC + chr(10) + RULE_DOC}"},
                {"role": "user", "content": f"학습 방향: {sp['goal']}\n이번 목표: {pick['title']}\n배울 것:\n" + "\n".join(rows) + (f"\n쓸 수 있는 관계: {'; '.join(base)}" if base else "")
                 + (f"\n이미 검증된 능력: {', '.join(sorted(kb.funcs))[:1500]}" if kb.funcs and not lang else "")
                 + ("\n이전에 틀린 답(반복하지 마라):\n" + "\n".join(f"- {(r['body'].get('source') or r['body'].get('text'))[:300]} / 반례 {cjson((r['evidence'] or [{}])[-1].get('counterexample'))[:200]}" for r in fails) if fails else "")
                 + f"\n<<HCM:teach:{','.join(targets)}>>"}]

    def reverify_target(self, sid) -> list[str]:
        """근거가 무효화됐거나 의존성이 나중에 채워진 후보를 다시 본다. 같은 상태에서 반복하지는 않는다."""
        rev = self.db.val("SELECT infer_hash FROM specialists WHERE id=?", sid)
        out = [r["id"] for r in self.store.records(sid, ("rule", "capability", "identity"), "candidate") if r["scope"] == "public" and (r["evidence"] or [{}])[-1].get("state") != rev]
        return out[:20]

    # ---- 검증 관문과 commit
    def gate(self, kind, body, kb, seed, views) -> dict:
        """worker 의 판정과 무관하게 Core 가 다른 시드로 다시 검증한다."""
        if kind == "program":
            return self.c.engines.verify_program(body, seed)
        if kind == "predicate":
            t = next((d for d in views if any(cjson(p) == cjson(normalize("predicate", body)) for p in d.get("predicates", []))), None)
            return {"verifier": "predicate.dataset", "version": verify.VERSION, "seed": seed, "inputs": 1, "passed": int(bool(t)), "failed": 0, "duration_ms": 0, "verdict": "pass" if t else "insufficient",
                    "oracle": f"승인 데이터셋 {t['name']}" if t else None, "reason": None if t else "needs_approval"}
        return verify.verify(kind, body, kb, seed, views)

    def submit(self, job, cands: list[dict], plan: dict) -> dict:
        """후보 → 정규화 → 중복·충돌 → 재검증 → 한 번의 commit. 같은 작업을 다시 내도 한 번만 반영된다."""
        sid, idem = job["specialist_id"], f"learn:{job['id']}"
        if self.db.val("SELECT 1 FROM journal WHERE specialist_id=? AND idempotency_key=?", sid, idem):
            return {**(job["checkpoint"].get("submitted") or {}), "duplicate": True}
        ev = plan.get("evaluator")
        n = self.c.cfg("learning.eval_samples")
        res = {"verified": [], "candidate": [], "rejected": [], "duplicates": 0, "revision": None}
        for attempt in range(3):
            st = self.store.infer_state(sid)
            kb = Knowledge(slim(st["records"]), st["ref"]["revision"])
            views, changes, seen = self.train_views(), [], {}
            res.update(verified=[], candidate=[], rejected=[], duplicates=0)
            for i, c in enumerate(self.order(cands)[:600]):
                try:
                    body = normalize(c["kind"], c["body"])
                except HcmError as e:
                    res["rejected"].append({"kind": c.get("kind"), "reason": e.code, "message": e.message, "teacher": c.get("teacher")})
                    continue
                rid = record_id(c["kind"], record_key(c["kind"], body))
                old = self.store.rec(sid, rid)
                h = body.get("hash") or cjson(body)
                if (rid, h) in seen:
                    seen[(rid, h)]["source"].setdefault("teachers", []).append(c.get("teacher"))
                    res["duplicates"] += 1
                    continue
                if old and (old["status"] == "verified" or old["status"] == "rejected" and (old["body"].get("hash") or cjson(old["body"])) == h):
                    res["duplicates"] += 1
                    continue
                e = self.gate(c["kind"], body, kb, plan.get("seed", 0) + 7919 + i, views)
                e["state"] = st["ref"]["state_hash"]
                src = {"origin": c.get("origin") or "teacher", "teachers": [c["teacher"]] if c.get("teacher") else [], "job": job["id"], "claim": str(c.get("claim") or "")[:300]}
                status = {"pass": "verified", "fail": "rejected"}.get(e["verdict"], "candidate")
                if status != "verified" and any(x["id"] == rid and x["status"] == "verified" for x in seen.values()):
                    status = "skip"
                ch = {"op": "put", "kind": c["kind"], "body": body, "status": status, "evidence": ([c["evidence"]] if c.get("evidence") else []) + [e], "source": src, "id": rid}
                if status == "skip":
                    res["rejected"].append({"kind": c["kind"], "id": rid, "reason": e.get("reason") or e["verdict"], "teacher": c.get("teacher")})
                    continue
                if any(x["id"] == rid for x in seen.values()):  # 같은 이름의 다른 구현: 검증된 쪽만 남긴다
                    prev = next(x for x in seen.values() if x["id"] == rid)
                    if status == "verified" and prev["status"] != "verified":
                        changes.remove(prev)
                        res[prev["status"]] = [x for x in res[prev["status"]] if x.get("id") != rid]
                        res["rejected"].append({"kind": prev["kind"], "id": rid, "reason": "superseded", "teachers": prev["source"]["teachers"]})
                    else:
                        res["duplicates"] += 1
                        continue
                seen[(rid, h)] = ch
                changes.append(ch)
                res[status].append({"id": rid, "kind": c["kind"], "key": record_key(c["kind"], body), "teachers": src["teachers"], "origin": src["origin"], "reason": e.get("reason"), "counterexample": e.get("counterexample")})
                if status == "verified":  # 같은 묶음 안의 뒤 후보가 앞 후보에 기댈 수 있게 한다
                    try:
                        kb._add(rid, c["kind"], body)
                        kb.fact_index.clear()
                        for p, t, x in kb.facts:
                            kb.fact_index.setdefault(p, {})[t] = x
                    except HcmError:
                        pass
            if ev and "before" not in res:
                res["before"] = self.brief(self.evaluate(sid, ev, n=n, seed=plan["seed"], job_id=job["id"], phase="before", state=st))
            guard = self.guard_scores(sid, ev, st) if any(c["kind"] in ("rule", "constraint") and c["status"] == "verified" for c in changes) else {}
            try:
                with self.db.tx():  # commit 과 작업 기록을 한 거래로 묶어, 중간에 꺼져도 결과를 잃지 않게 한다
                    r = self.store.commit(sid, changes, expected_rev=st["ref"]["revision"], actor="learning", job_id=job["id"], idem=idem, reason=plan.get("summary", "학습")) if changes else {"revision": st["ref"]["revision"], "changed": 0}
                    res["revision"], res["changed"] = r["revision"], r["changed"]
                    self.db.run("UPDATE jobs SET checkpoint=json_set(checkpoint,'$.submitted',json(?)) WHERE id=?", json.dumps({**res, "guard": guard}, ensure_ascii=False), job["id"])
                break
            except HcmError as e:
                if e.code != "revision_conflict" or attempt == 2:
                    raise
        for t in {t for c in cands if (t := c.get("teacher"))}:
            self.c.llm.record_teacher(t, sum(c.get("teacher") == t for c in cands), sum(t in x["teachers"] for x in res["verified"]))
        self.c.event("learning.commit", f"검증 {len(res['verified'])} · 후보 {len(res['candidate'])} · 거부 {len(res['rejected'])} · 중복 {res['duplicates']}", sid, job["id"], {"revision": r["revision"]})
        return {**res, "guard": guard}

    @staticmethod
    def order(cands):
        """의존 능력이 먼저 오도록. 규칙은 모든 규칙이 모인 뒤 검증해도 순서에 영향이 없다."""
        rank = {"predicate": 0, "concept": 0, "fact": 1, "identity": 2, "rule": 3, "capability": 4}

        def deps(c):
            try:
                f = capdsl.parse_fn(c["body"]["source"])
                return len(capdsl.calls(f.body) - {f.name})
            except (HcmError, KeyError, TypeError):
                return 0
        return sorted((c for c in cands if isinstance(c, dict) and isinstance(c.get("body"), dict)), key=lambda c: (rank.get(c.get("kind"), 5), deps(c) if c.get("kind") == "capability" else 0))

    def guard_scores(self, sid, ev, st) -> dict:
        fams = [r["evaluator"] for r in self.c.curriculum.get(sid)["objectives"] if r["state"] == "passed" and r["evaluator"] != ev and r["evaluator"].split(":")[0] in ("kinship", "graph", "dataset")][:5]
        return {f: self.evaluate(sid, f, n=10, seed=11, save=False, state=st)["accuracy"] for f in fams}

    @staticmethod
    def brief(e):
        return {k: e[k] for k in ("n", "correct", "wrong", "abstain", "accuracy", "revision", "family", "seed")}

    def finish(self, job, plan) -> dict:
        """commit 뒤 같은 새 문제로 다시 평가하고, 회귀면 되돌리고, 목표 상태를 갱신한다."""
        sid, ev = job["specialist_id"], plan["evaluator"]
        sub = self.jobs_checkpoint(job["id"]).get("submitted") or {}
        key = plan["objective"]["objective"]
        o = next((x for x in self.c.curriculum.get(sid)["objectives"] if x["key"] == key), None)
        n = max(self.c.cfg("learning.eval_samples"), (o or {}).get("pass_criteria", {}).get("min_samples", 5))
        after = self.brief(self.evaluate(sid, ev, n=self.c.cfg("learning.eval_samples"), seed=plan["seed"], job_id=job["id"], phase="after"))
        drop, before = self.c.cfg("learning.regression_drop"), sub.get("before") or {}
        bad = [ev] if before.get("accuracy") is not None and after["accuracy"] is not None and before["accuracy"] - after["accuracy"] > drop else []
        for f, a in (sub.get("guard") or {}).items():
            b = self.evaluate(sid, f, n=10, seed=11, save=False)["accuracy"]
            if a is not None and b is not None and a - b > drop:
                bad.append(f)
        out = {"before": before, "after": after, "regression": bad, "verified": len(sub.get("verified", [])), "candidate": len(sub.get("candidate", [])), "rejected": len(sub.get("rejected", [])), "duplicates": sub.get("duplicates", 0),
               "objective": key, "evaluator": ev, "exploration": plan["objective"].get("exploration", False)}
        if bad and sub.get("changed"):
            r = self.revert(sid, sub["revision"], actor="learning", reason=f"회귀: {', '.join(bad)}")
            out["rolled_back"] = r["revision"]
            self.c.event("learning.rollback", f"평가가 나빠져 되돌렸습니다: {', '.join(bad)}", sid, job["id"])
        passed = False
        if o and o["state"] != "excluded":
            th = o["pass_criteria"]["threshold"]
            if not bad and after["accuracy"] is not None and after["accuracy"] >= th:
                # 통과 판정은 학습에 쓰지 않은 별도 시드로 한 번 더 한다
                need = 5 if ev.startswith("dataset:") else o["pass_criteria"]["min_samples"]  # 작은 데이터셋은 최소 5개, 부족하면 근거에 표시
                fin = self.brief(self.evaluate(sid, ev, n=n, seed=plan["seed"] + 1, job_id=job["id"], phase="pass_check"))
                passed = fin["accuracy"] is not None and fin["accuracy"] >= th and fin["n"] >= need
                if fin["n"] < o["pass_criteria"]["min_samples"]:
                    fin["limited_samples"] = f"데이터셋의 홀드아웃 개체가 {fin['n']}개뿐입니다"
                if passed:
                    self.c.curriculum.set_state(sid, key, "passed", {**fin, "ts": self.clock.iso(), "threshold": th, "job": job["id"]}, job_id=job["id"])
                    out["passed"] = fin
        st = self.stats(sid).get(key, {})
        good = passed or not bad and (len(sub.get("verified", [])) > 0 or (after["accuracy"] or 0) > (before.get("accuracy") or 0))
        cf = 0 if good else st.get("consecutive_fails", 0) + 1
        tok = self.db.val("SELECT COALESCE(SUM(prompt_tokens+completion_tokens),0) FROM llm_calls WHERE job_id=?", job["id"])
        self.bump(sid, key, attempts=1, fails=0 if good else 1, consecutive_fails=cf, duplicates=out["duplicates"], candidates=out["verified"] + out["candidate"] + out["rejected"] + out["duplicates"], tokens=tok, last_at=self.clock.iso(),
                  cooldown_until=self.clock.time() + self.c.cfg("learning.cooldown_seconds") if cf >= self.c.cfg("learning.cooldown_after_failures") or cf and plan.get("teacher_unavailable") else 0)
        self.meta(sid, ev, sub, plan)
        for x in sub.get("verified", []):
            name = x["key"].split("(")[0]
            self.db.run("UPDATE gaps SET resolved_at=? WHERE specialist_id=? AND gap=? AND resolved_at IS NULL", self.clock.iso(), sid, name)
        self.db.run("UPDATE specialists SET cycles=cycles+1 WHERE id=?", sid)
        out["tokens"] = tok
        out["summary"] = f"{plan['objective']['title']}: 새 문제 정확도 {_pct(before.get('accuracy'))} → {_pct(after['accuracy'])} (n={after['n']}), 검증 {out['verified']}개" + (", 목표 통과" if passed else "") + (", 회귀로 되돌림" if bad else "")
        if plan.get("teacher_unavailable") and not good:
            out["teacher_unavailable"] = plan["teacher_unavailable"]
            out["summary"] += f". 교사 LLM 을 쓸 수 없어({plan['teacher_unavailable']}) 이 목표는 잠시 쉽니다"
        out["status"] = "completed" if good or not cands_made(sub) else "rejected"
        return out

    def jobs_checkpoint(self, jid):
        return self.c.jobs.get(jid)["checkpoint"]

    def meta(self, sid, ev, sub, plan):
        """전략별 시도·성공을 누적해 다음 주기의 전략 순서에 쓴다."""
        fam = ev.partition(":")[0]
        m = self.store.spec(sid)["meta"]
        s = m.setdefault("strategy", {})
        for x in sub.get("verified", []) + sub.get("candidate", []) + sub.get("rejected", []):
            org = "teacher" if x.get("teachers") or x.get("teacher") else "dataset" if str(x.get("origin", "")).startswith("dataset") else "self"
            r = s.setdefault(f"{org}:{fam}", {"t": 0, "v": 0})
            r["t"] += 1
            r["v"] += x in sub.get("verified", [])
        self.db.update("specialists", {"id": sid}, meta=m)

    def reverify(self, job, ids) -> dict:
        sid = job["specialist_id"]
        st = self.store.infer_state(sid)
        kb, views, ch, out = Knowledge(slim(st["records"]), st["ref"]["revision"]), self.train_views(), [], {"verified": 0, "rejected": 0, "candidate": 0}
        for rid in ids:
            r = self.store.rec(sid, rid)
            if not r or r["status"] != "candidate":
                continue
            e = {**self.gate(r["kind"], r["body"], kb, int(sha256(job["id"] + rid)[:6], 16), views), "state": st["ref"]["state_hash"]}
            s = {"pass": "verified", "fail": "rejected"}.get(e["verdict"], "candidate")
            out[s] += 1
            ch.append({"op": "status", "id": rid, "status": s, "evidence": [e]})
        r = self.store.commit(sid, ch, expected_rev=st["ref"]["revision"], actor="learning", job_id=job["id"], idem=f"reverify:{job['id']}", reason="후보 재검증")
        return {**out, "revision": r["revision"], "summary": f"재검증: 통과 {out['verified']} · 거부 {out['rejected']} · 보류 {out['candidate']}", "status": "completed"}

    def revert(self, sid, revision, *, actor, reason) -> dict:
        """그 commit 이 바꾼 레코드만 이전 상태로. 그 뒤에 다시 바뀐 레코드는 건드리지 않는다. 기록은 지우지 않고 새 commit 으로 남긴다."""
        j = self.db.one("SELECT changes FROM journal WHERE specialist_id=? AND revision=?", sid, revision)
        if not j:
            raise HcmError("not_found", "변경 기록이 없습니다", 404)
        ch = []
        for x in json.loads(j["changes"]):
            now = self.store.rec(sid, x["id"])
            if (now or {}).get("hash") != (x["after"] or {}).get("hash"):
                continue
            b = x["before"]
            if b and not b.get("erased"):
                ch.append({"op": "put", **{k: b[k] for k in ("kind", "body", "status", "evidence", "source", "scope")}})
            elif now:
                ch.append({"op": "status", "id": x["id"], "status": "deprecated", "evidence": [{"verifier": "regression", "version": "1", "verdict": "fail", "reason": reason}]})
        return self.store.commit(sid, ch, actor=actor, reason=f"revision {revision} 되돌림: {reason}")

    # ---- 주기적 재평가·압축
    def reevaluate(self, sid, job_id=None) -> dict:
        """통과했던 목표를 새 시드로 다시 평가해 퇴화를 찾는다."""
        seed = int(self.clock.time()) % 1_000_000
        out = {"checked": 0, "regressed": []}
        for o in self.c.curriculum.get(sid)["objectives"]:
            if o["state"] != "passed" or not o["evaluator"]:
                continue
            e = self.evaluate(sid, o["evaluator"], n=o["pass_criteria"]["min_samples"], seed=seed, job_id=job_id, phase="reevaluate")
            out["checked"] += 1
            if e["accuracy"] is not None and e["accuracy"] < o["pass_criteria"]["threshold"] - 1e-9:
                self.c.curriculum.set_state(sid, o["key"], "regressed", {**self.brief(e), "ts": self.clock.iso()}, job_id=job_id)
                out["regressed"].append(o["key"])
                self.c.event("learning.regressed", f"능력 퇴화: {o['title']} ({_pct(e['accuracy'])})", sid, job_id)
        m = self.store.spec(sid)["meta"]
        self.db.update("specialists", {"id": sid}, meta={**m, "reevaluated_at": self.clock.time()})
        out["summary"] = f"재평가 {out['checked']}개, 퇴화 {len(out['regressed'])}개"
        return out

    def compress(self, sid, *, actor, job_id=None, dry_run=False) -> dict:
        """없어도 결과가 같은 규칙을 폐기(deprecated)한다. 스냅샷 → 폐기 → 같은 문제로 회귀 평가 → 나빠지면 되돌린다."""
        rs = self.store.records(sid, "rule", "verified")
        by, drop = {}, []
        for r in rs:
            by.setdefault(r["key"].split("(")[0], []).append(r)
        for p, rr in by.items():
            w = datasets.world_of(p)
            if not w or len(rr) < 2:
                continue
            worlds = [datasets.make_world(w, "validation", 97, i) for i in range(12)]
            base = datasets.WORLDS[w].base

            def ext(rules):
                from hcm_common import datalog
                k = [datalog.parse_rule(x["body"]["text"]) for x in rules]
                out = []
                for x in worlds:
                    f = datasets.world_facts(x, base)
                    m = datalog.forward(f, datalog.relevant_rules(k, {p}), datalog.Limits(max_rows=100_000, max_seconds=5))
                    out.append(set(m.rels[p].rows) if p in m.rels else set())
                return out
            full = ext(rs)
            for r in sorted(rr, key=lambda r: (-len(r["body"]["text"]), r["id"])):
                left = [x for x in rs if x["id"] not in drop and x["id"] != r["id"]]
                if ext(left) == full:
                    drop.append(r["id"])
        est = sum(len(cjson(r["body"])) + len(cjson(r["evidence"])) for r in rs if r["id"] in drop)
        out = {"redundant": drop, "estimated_bytes": est, "dry_run": dry_run, "applied": False}
        if dry_run or not drop:
            return out
        fams = [o["evaluator"] for o in self.c.curriculum.get(sid)["objectives"] if o["state"] == "passed"][:10]
        self.store.checkpoint(sid, reason="before_compress", protected=False)
        b = {f: self.evaluate(sid, f, n=20, seed=5, save=False)["accuracy"] for f in fams}
        r = self.store.commit(sid, [{"op": "status", "id": i, "status": "deprecated", "evidence": [{"verifier": "subsumption", "version": "1", "verdict": "redundant", "worlds": 12}]} for i in drop], actor=actor, job_id=job_id, reason="중복 규칙 압축")
        a = {f: self.evaluate(sid, f, n=20, seed=5, save=False)["accuracy"] for f in fams}
        if any(a[f] < b[f] for f in fams):
            self.revert(sid, r["revision"], actor=actor, reason="압축 뒤 회귀")
            return {**out, "regression": True, "before": b, "after": a}
        return {**out, "applied": True, "revision": r["revision"], "before": b, "after": a}

    # ---- 사용자·관리자 학습 입력
    def teach(self, sid, body: dict, principal) -> dict:
        """채팅·MCP 로 들어온 후보. 동의와 영역 제한을 지키고, 검증을 통과해야만 쓰인다."""
        kind = body.get("kind") or "fact"
        st = self.store.infer_state(sid)
        kb = Knowledge(slim(st["records"]), st["ref"]["revision"])
        b = body.get("body")
        if b is None and body.get("text"):
            from hcm_common.nlparse import parse_statement
            b = parse_statement(body["text"], kb) if kind == "fact" else {"text": body["text"]}
            if b is None:
                raise HcmError("unparsed", "지원하는 형식의 진술이 아닙니다. 예: '서울의 나라는 한국이다' 또는 rel(a, b).")
        b = normalize(kind, b)
        rid = record_id(kind, record_key(kind, b))
        old = self.store.rec(sid, rid)
        if old and old["status"] == "verified":
            return {"id": rid, "status": "verified", "duplicate": True}
        e = {**self.gate(kind, b, kb, random.randrange(10 ** 6), self.train_views()), "state": st["ref"]["state_hash"]}
        priv = principal.role != "admin" and kind == "fact"
        status = {"pass": "verified", "fail": "rejected"}.get(e["verdict"], "candidate")
        r = self.store.commit(sid, [{"op": "put", "kind": kind, "body": b, "status": status, "evidence": [e], "source": {"origin": "user", "by": principal.id}, "scope": f"user:{principal.id}" if priv else "public"}], actor=principal.id, reason="사용자 입력 학습")
        return {"id": rid, "status": status, "evidence": e, "revision": r["revision"], "key": record_key(kind, b)}

    def decide(self, sid, rid, approve: bool, actor, note="") -> dict:
        """관리자 수동 승인·거부. 승인도 모순 검사는 통과해야 한다."""
        r = self.store.rec(sid, rid)
        if not r:
            raise HcmError("not_found", "레코드가 없습니다", 404)
        if approve and r["status"] != "verified":
            st = self.store.infer_state(sid)
            kb = Knowledge(slim(st["records"]), st["ref"]["revision"])
            if r["kind"] == "rule":
                from hcm_common.datalog import parse_rule
                bad = verify.consistency(kb, [parse_rule(r["body"]["text"])])
            elif r["kind"] == "fact":
                t = tuple(datasets.dec(a) for a in r["body"]["args"])
                bad = verify.consistency(kb, [], [(r["body"]["pred"], t, rid)]) if not r["body"]["neg"] else []
            elif r["kind"] in ("capability", "program"):
                e = self.gate(r["kind"], r["body"], kb, 1, self.train_views())
                bad = [e] if e["verdict"] == "fail" or e.get("reason") in ("unverified_dependency", "engine_unavailable") else []
            else:
                bad = []
            if bad:
                raise HcmError("contradiction", "검증된 지식과 모순되거나 실행할 수 없어 승인할 수 없습니다", 409, conflicts=bad[:3])
        res = self.store.commit(sid, [{"op": "status", "id": rid, "status": "verified" if approve else "rejected", "evidence": [{"verifier": "admin.manual", "version": "1", "verdict": "pass" if approve else "fail", "by": actor, "note": note[:300]}]}],
                                actor=actor, reason="관리자 승인" if approve else "관리자 거부") if approve or r["status"] != "verified" else self.store.remove(sid, rid, actor=actor, mode="rejected", reason="관리자 거부")
        self.c.audit(actor, "record.approve" if approve else "record.reject", f"{sid}/{rid}")
        return res


def cands_made(sub):
    return bool(sub.get("verified") or sub.get("candidate") or sub.get("rejected"))


def _pct(a):
    return "N/A" if a is None else f"{a * 100:.0f}%"
