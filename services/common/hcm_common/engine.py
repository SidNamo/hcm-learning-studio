"""학습 모듈 공통 뼈대. 각 버전은 여기서 datalog()·call()·synthesize()·propose() 를 바꾼다.

무상태 계산기: 상태(레코드)는 Core 가 넘기고, 결과와 변경 제안만 돌려준다. commit 하지 않는다.
"""
from __future__ import annotations

import time
from collections import deque

from . import SCHEMA_VERSION, capdsl, datalog, datasets, mathx, mining, nlparse, verify
from .datalog import Limits
from .errors import HcmError, LimitExceeded
from .knowledge import Knowledge
from .util import dec, enc, norm_num


def abstain(reason, message, **kw):
    return {"status": "abstain", "reason": reason, "message": message, **kw}


class Engine:
    version = "0"
    capabilities: list[str] = []
    record_kinds = ("fact", "rule", "capability", "predicate", "concept", "identity", "constraint", "task")
    default_options = {"join_order": "greedy", "mine_len": 2, "compose_depth": 0}

    def __init__(self, options=None):
        self.options = {**self.default_options, **(options or {})}

    # ---- 추론
    def infer(self, kb: Knowledge, req: dict) -> dict:
        t0 = time.monotonic()
        lim = req.get("limits") or {}
        limits = Limits(min(int(lim.get("max_depth", 32)), 64), min(int(lim.get("max_rows", 10_000)), 100_000), min(float(lim.get("max_seconds", 2.0)), 30.0))
        opts = {**self.options, **(req.get("options") or {})}
        q = req.get("query")
        parsed = None
        try:
            if q is None:
                q = parsed = nlparse.parse(req.get("text") or "", kb)
                if q is None:
                    res = abstain("unparsed", "제한 자연어 파서의 지원 범위 밖 입력입니다")
            if q is not None:
                h = {"datalog": self._datalog, "path": self._path, "convert": self._convert, "arith": self._arith, "call": self._call,
                     "identity": self._identity, "solve": self._solve, "synthesize": self._synth}.get(q.get("kind"))
                if h:
                    res = h(kb, q, req.get("context"), limits, opts)
                elif q.get("kind") == "unknown_predicate":
                    res = abstain("unknown_predicate", f"아직 배우지 않은 관계입니다: {q['name']}", gap=q["name"])
                else:
                    res = abstain("invalid_query", q.get("message") or f"지원하지 않는 질의 종류: {q.get('kind')}")
        except LimitExceeded as e:
            res = abstain(e.code, e.message)
        except HcmError as e:
            res = abstain(e.code, e.message, **({"gap": e.details["name"]} if "name" in e.details else {}))
        res["engine_version"] = self.version
        res["revision"] = kb.revision
        res["query"] = q
        if parsed:
            res["parsed_from_text"] = True
        res["stats"] = {**res.get("stats", {}), "ms": round((time.monotonic() - t0) * 1000, 3)}
        return res

    def _datalog(self, kb, q, ctx, lim, opts):
        goal = datalog.parse_query(q["goal"])
        facts, rules = kb.with_context(ctx)
        atoms = [l for l in goal if isinstance(l, datalog.Atom)]
        defined = {f[0] for f in facts} | {r.head.pred for r in rules}
        for a in atoms:
            if a.pred not in defined:
                closed = kb.preds.get(a.pred, {}).get("closed")
                if not closed:
                    return abstain("unknown_predicate", f"아직 배우지 않은 관계입니다: {a.pred}", gap=a.pred)
        answers, stats, trunc = self.datalog(kb, facts, rules, goal, lim, opts)
        ground = not datalog.goal_vars(goal)
        if trunc:
            return abstain(trunc, "추론 깊이 제한에 걸려 완전한 답을 보장할 수 없습니다", stats=stats)
        used = set()
        for a in answers:
            for p in a.get("proof", []):
                datalog.proof_ids(p, used)
        if answers:
            return {"status": "answered", "answers": answers, "value": True if ground else [a["bindings"] for a in answers],
                    "used": sorted(used), "stats": stats}
        if ground and len(atoms) == 1 and len(goal) == 1:
            a = atoms[0]
            neg = kb.neg.get((a.pred, a.args))
            if neg:
                return {"status": "answered", "answers": [], "value": False, "used": [neg], "stats": stats,
                        "proof": [{"fact": "not " + datalog.fmt_lit(a), "source": neg}]}
            c = kb.functional_conflicts(a.pred, a.args)
            if c:
                return {"status": "answered", "answers": [], "value": False, "used": [c[0][1]], "stats": stats,
                        "proof": [{"fact": datalog.fmt_lit(datalog.Atom(a.pred, c[0][0])), "source": c[0][1], "note": "값이 하나뿐인 관계"}]}
        if all(kb.preds.get(a.pred, {}).get("closed") for a in atoms):
            return {"status": "answered", "answers": [], "value": False if ground else [], "used": [], "stats": stats,
                    "proof": [{"absent": datalog.fmt_lit(a), "assumption": "완전하다고 승인된 관계"} for a in atoms]}
        return {"status": "empty", "answers": [], "value": None, "reason": "no_derivation", "stats": stats,
                "message": "아는 범위에서는 답을 끌어낼 수 없습니다(거짓이라는 뜻은 아닙니다)"}

    def datalog(self, kb, facts, rules, goal, lim, opts):
        ans, m = datalog.solve_forward(facts, rules, goal, lim, opts["join_order"])
        return ans, {"method": "forward", "rounds": m.rounds, "ops": m.ops}, m.truncated

    def _path(self, kb, q, ctx, lim, opts):
        facts, _ = kb.with_context(ctx)
        via = set(q.get("via") or [])
        adj = {}
        for p, t, i in facts:
            if len(t) == 2 and (not via or p in via):
                adj.setdefault(t[0], []).append((t[1], p, i))
        a, b = dec(q["from"]), dec(q["to"])
        nodes = set(adj) | {x[0] for v in adj.values() for x in v}
        if a not in nodes or b not in nodes:
            return abstain("unknown_entity", f"그래프에 없는 대상입니다: {a if a not in nodes else b}")
        prev, todo = {a: None}, deque([a])
        while todo and b not in prev:
            x = todo.popleft()
            for y, p, i in adj.get(x, ()):
                if y not in prev:
                    prev[y] = (x, p, i)
                    todo.append(y)
                    if len(prev) > lim.max_rows:
                        raise LimitExceeded("row_limit")
        if b not in prev:
            return {"status": "empty", "value": None, "length": None, "reason": "no_path", "message": "아는 연결로는 경로가 없습니다", "stats": {"visited": len(prev)}}
        steps, x = [], b
        while prev[x]:
            y, p, i = prev[x]
            steps.append({"fact": datalog.fmt_lit(datalog.Atom(p, (y, x))), "source": i})
            x = y
        steps.reverse()
        return {"status": "answered", "value": [enc(a)] + [enc(dec(s)) for s in self._path_nodes(prev, b)], "length": len(steps), "proof": steps,
                "used": sorted({s["source"] for s in steps}), "stats": {"visited": len(prev)}}

    @staticmethod
    def _path_nodes(prev, b):
        out, x = [], b
        while prev[x]:
            out.append(x)
            x = prev[x][0]
        return out[::-1]

    def _convert(self, kb, q, ctx, lim, opts):
        facts, _ = kb.with_context(ctx)
        adj = {}
        for p, t, i in facts:
            if p == "unit_factor" and len(t) == 3 and t[2]:
                adj.setdefault(t[0], []).append((t[1], mathx.Fraction(t[2]), i))
                adj.setdefault(t[1], []).append((t[0], 1 / mathx.Fraction(t[2]), i))
        a, b = q["from"], q["to"]
        for u in (a, b):
            if u not in adj:
                return abstain("unknown_unit", f"아직 배우지 않은 단위입니다: {u}", gap="unit_factor")
        prev, todo = {a: None}, deque([a])
        while todo and b not in prev:
            x = todo.popleft()
            for y, k, i in adj[x]:
                if y not in prev:
                    prev[y] = (x, k, i)
                    todo.append(y)
        if b not in prev:
            return abstain("unit_mismatch", f"{a} 와(과) {b} 사이의 변환을 모릅니다(차원이 다를 수 있음)")
        steps, x = [], b
        while prev[x]:
            y, k, i = prev[x]
            steps.append({"fact": f"1 {y} = {k} {x}", "source": i, "k": k})
            x = y
        v = mathx.Fraction(dec(q["value"]))
        for s in reversed(steps):
            v *= s.pop("k")
        return {"status": "answered", "value": enc(norm_num(v)), "approx": float(v), "unit": b, "proof": steps[::-1], "used": sorted({s["source"] for s in steps})}

    def _arith(self, kb, q, ctx, lim, opts):
        v = norm_num(mathx.evaluate(mathx.parse(q["expr"])))
        return {"status": "answered", "value": enc(v), "approx": float(v) if abs(v) < 10 ** 300 else None,
                "proof": [{"calc": f"{q['expr']} = {v}", "method": "유리수 정확 계산"}], "used": []}

    def _solve(self, kb, q, ctx, lim, opts):
        s = mathx.solve_linear(q["equation"])
        return {"status": "answered", "value": enc(s["solution"]) if s["solution"] is not None else None, "solution": enc(s), "used": [],
                "proof": [{"calc": f"{s['variable']} = {s['solution']}" if s["kind"] == "unique" else {"all": "모든 값이 해", "none": "해 없음"}[s["kind"]],
                           "method": "일차방정식 정확 풀이", "check": s.get("check")}]}

    def _identity(self, kb, q, ctx, lim, opts):
        c = mathx.check_identity(q["equation"], seed=0)
        if c["symbolic"] is None and c["variables"] and not c["failed"]:
            return abstain("not_provable", "표본에서는 성립하지만 기호 증명 범위 밖입니다", check=c)
        return {"status": "answered", "value": bool(c["holds"]), "used": [], "proof": [{"calc": q["equation"], "method": "기호 정규화" if c["symbolic"] is not None else "정확 계산",
                "counterexample": c["counterexample"]}]}

    def _call(self, kb, q, ctx, lim, opts):
        e = capdsl.parse_expr(q["expr"])
        names = capdsl.calls(e)
        ren = {}
        for n in names:
            r = kb.resolve_cap(n)
            if r is None:
                return abstain("unknown_capability", f"아직 배우지 않은 능력입니다: {n}", gap=n)
            ren[n] = r
        return self.call(kb, _rename(e, ren), q, lim)

    def call(self, kb, e, q, lim):
        """1.0.0: 능력 하나에 상수 인자를 넣는 호출만 지원한다."""
        if e[0] != "call" or e[1] in capdsl.BUILTINS or any(capdsl.calls(a) or any(x[0] == "call" for x in capdsl.walk(a)) for a in e[2]):
            return abstain("nested_call_unsupported", f"학습 엔진 {self.version} 은 능력의 중첩 호출을 지원하지 않습니다")
        return self.run_expr(kb, e, q, lim)

    def run_expr(self, kb, e, q, lim):
        v, steps, ty = capdsl.run_expr(e, kb.funcs, capdsl.ExecLimits(max_seconds=lim.max_seconds))
        used, todo = set(), list(capdsl.calls(e))
        while todo:
            n = todo.pop()
            if kb.caps[n]["id"] not in used:
                used.add(kb.caps[n]["id"])
                todo += capdsl.calls(kb.funcs[n].body)
        return {"status": "answered", "value": capdsl.to_json(v), "type": ty, "used": sorted(used), "stats": {"steps": steps},
                "proof": [{"calc": f"{q['expr']} = {capdsl.fmt_value(v)[:2000]}", "method": "검증된 능력 실행", "capabilities": sorted(capdsl.calls(e)), "steps": steps}]}

    def _synth(self, kb, q, ctx, lim, opts):
        return abstain("synthesis_unsupported", f"학습 엔진 {self.version} 은 능력 조합 탐색을 지원하지 않습니다")

    # ---- 학습 제안·검증
    def propose(self, kb: Knowledge, goal: dict) -> dict:
        """LLM 없이 만드는 후보. goal.evaluator 가 생성 세계의 관계면 규칙을 유도한다."""
        with datasets.learning_context():
            fam, _, sub = (goal.get("evaluator") or "").partition(":")
            seed = int(goal.get("seed", 0))
            out = {"candidates": [], "log": []}
            if fam in datasets.WORLDS:
                self._mine(kb, fam, sub, seed, out, bool(goal.get("again")))
            elif goal.get("dataset"):
                self._mine_dataset(kb, goal["dataset"], goal.get("target"), out)
            else:
                self.propose_more(kb, goal, fam, sub, seed, out)
            return out

    def propose_more(self, kb, goal, fam, sub, seed, out):
        out["log"].append(f"엔진 {self.version} 은 이 목표의 후보를 스스로 만들 수 없습니다")

    def _mine(self, kb, fam, sub, seed, out, again=False):
        w = datasets.WORLDS[fam]
        known = set(w.base) | {r.head.pred for r in kb.rules if r.head.pred in w.doc}
        for t in ([sub] if sub else [p for p in w.doc if p not in w.base]):
            if not again and any(r.head.pred == t for r in kb.rules):
                continue
            r = mining.induce(t, mining.train_worlds(fam, seed), sorted(known - {t}), max_len=self.options["mine_len"])
            out["log"].append(f"{t}: 후보 {r['explored']}개 탐색, 규칙 {len(r['rules'])}개, 훈련 사례 포함률 {r.get('train_coverage', 0)}")
            out["candidates"] += [{"kind": "rule", "body": {"text": x, "origin": "induction"}} for x in r["rules"]]
            if r["rules"] and r.get("train_coverage", 0) == 1:
                known.add(t)

    def _mine_dataset(self, kb, ds, target, out):
        rels = verify.dataset_rels(ds)
        for t in [target] if target else ds.get("closed", []):
            r = mining.induce(t, [rels], sorted(set(rels) - {t}), max_len=self.options["mine_len"])
            out["log"].append(f"{t}: 후보 {r['explored']}개 탐색, 규칙 {len(r['rules'])}개")
            out["candidates"] += [{"kind": "rule", "body": {"text": x, "origin": "induction"}} for x in r["rules"]]

    def validate(self, kb, kind, body, seed, datasets_=()):
        if kind not in self.record_kinds:
            return {"verdict": "insufficient", "reason": "unsupported_kind", "verifier": "engine", "version": self.version, "seed": seed}
        ev = verify.verify(kind, body, kb, seed, datasets_)
        ev["engine_version"] = self.version
        return ev

    def info(self):
        return {"version": self.version, "capabilities": self.capabilities, "record_kinds": list(self.record_kinds), "options": self.options, "schema_version": SCHEMA_VERSION}


def _rename(e, ren):
    if isinstance(e, tuple):
        if e and e[0] == "call":
            return ("call", ren.get(e[1], e[1]), [_rename(a, ren) for a in e[2]])
        if e and e[0] == "lit":
            return e
        return tuple(_rename(x, ren) for x in e)
    if isinstance(e, list):
        return [_rename(x, ren) for x in e]
    return e
