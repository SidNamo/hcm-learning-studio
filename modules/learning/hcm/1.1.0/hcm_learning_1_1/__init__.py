"""HCM 학습 엔진 1.1.0: 1.0.0 의 기능 + 후방 질의(SLD+탭링) + 검증된 능력의 조합 탐색·중첩 호출."""
from hcm_common import capdsl, datasets, tasks
from hcm_common.engine import Engine, abstain
from hcm_common.knowledge import parse_signature

from . import backward, synth


class EngineV1_1(Engine):
    version = "1.1.0"
    capabilities = ["graph_path", "unit_convert", "datalog_forward", "datalog_backward", "arith", "linear_solve", "identity", "capability_call",
                    "capability_nested_call", "capability_synthesis", "rule_induction"]
    default_options = {"join_order": "greedy", "mine_len": 3, "compose_depth": 3}

    def datalog(self, kb, facts, rules, goal, lim, opts):
        ans, s = backward.solve(facts, rules, goal, lim, opts["join_order"])
        return ans, {"method": "backward_tabling", "tables": len(s.tables), "rows": s.budget.rows, "ops": s.budget.n}, s.truncated

    def call(self, kb, e, q, lim):
        return self.run_expr(kb, e, q, lim)

    def _synth(self, kb, q, ctx, lim, opts):
        """예제에 맞는 검증된 능력의 조합을 찾아 새 입력에 적용한다. 예제 귀납이므로 증명이 아니라 근거로 표시한다."""
        ex = [([capdsl.from_json(x) for x in a], capdsl.from_json(o)) for a, o in q["examples"]]
        if len(ex) < 2:
            return abstain("too_few_examples", "예제가 2개 이상 필요합니다")
        r = synth.search(ex, None, None, kb.funcs, depth=opts["compose_depth"], max_seconds=lim.max_seconds, caps_only=True)
        if not r["found"]:
            return abstain("no_program", "예제에 맞는 능력 조합을 찾지 못했습니다", stats={"explored": r["explored"]})
        f = capdsl.parse_fn(r["source"])
        funcs = {**kb.funcs, f.name: f}
        v, steps = capdsl.run(f.name, [capdsl.from_json(x) for x in q["input"]], funcs)
        used = sorted({kb.caps[n]["id"] for n in capdsl.calls(f.body)})
        return {"status": "answered", "value": capdsl.to_json(v), "program": r["source"], "inductive": True, "used": used, "stats": {"explored": r["explored"], "steps": steps},
                "proof": [{"calc": r["source"], "method": f"예제 {len(ex)}개와 일치하는 조합(귀납 추정, 증명 아님)"}]}

    def propose_more(self, kb, goal, fam, sub, seed, out):
        """과제의 훈련 예제로 능력 후보를 합성한다. 채택 여부는 별도 검증 입력으로 정한다."""
        ids = [sub] if fam == "task" and sub in tasks.TASKS else [t.id for t in tasks.TASKS.values() if t.family == fam]
        known = {c["implements"] for c in kb.caps.values()} | set(kb.funcs)
        for tid in ids:
            if tid in known:
                continue
            t = tasks.TASKS[tid]
            params, ret = parse_signature(t.signature)
            ex = []
            for i in range(14):
                a = t.gen(datasets.rng_for(f"task:{tid}", "train", seed, i))
                ex.append((a, t.oracle(*a)))
            r = synth.search(ex, params, ret, kb.funcs, depth=self.options["compose_depth"], max_seconds=float(goal.get("max_seconds", 4)), name=tid)
            out["log"].append(f"{tid}: 프로그램 {r['explored']}개 탐색, {'후보 발견' if r['found'] else '후보 없음'}")
            if r["found"]:
                out["candidates"].append({"kind": "capability", "body": {"source": r["source"], "implements": tid, "description": t.title, "origin": "synthesis"}})
