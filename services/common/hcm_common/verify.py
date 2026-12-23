"""독립 검증기. 교사 답·다수결은 증거로 쓰지 않는다(23 C08).

결과 verdict: pass(활성화 가능) / fail(거부) / insufficient(후보 유지).
"""
from __future__ import annotations

import random
import time

from . import capdsl, datalog, datasets, mathx
from .datalog import Atom, Limits
from .errors import HcmError, LimitExceeded
from .knowledge import Knowledge, parse_signature
from .tasks import TASKS
from .util import cjson

VERSION = "1.0.0"
CAP_INPUTS, WORLD_RUNS, MIN_CHECKS = 120, 24, 5


def _ev(name, seed, t0, verdict, n=0, ok=0, bad=0, **kw):
    return {"verifier": name, "version": VERSION, "seed": seed, "inputs": n, "passed": ok, "failed": bad,
            "duration_ms": round((time.monotonic() - t0) * 1000, 2), "verdict": verdict, **kw}


# ---------------------------------------------------------------- 입력 생성

def random_value(t, r: random.Random, size=6):
    if t == "int":
        return r.choice((0, 1, -1, 2, r.randint(-10, 10), r.randint(-100, 100)))
    if t == "float":
        return r.choice((0.0, 1.0, round(r.uniform(-50, 50), 3)))
    if t == "bool":
        return r.random() < .5
    if t == "str":
        return "".join(r.choice("abcdexyz 01") for _ in range(r.randint(0, size)))
    if t[0] == "list":
        return [random_value(t[1], r, size) for _ in range(r.randint(0, size))]
    return {random_value(t[1], r, size): random_value(t[2], r, size) for _ in range(r.randint(0, size))}


# ---------------------------------------------------------------- 능력

def _types_match(f, params, ret):
    return [t for _, t in f.params] == [t for _, t in params] and f.ret == ret


def verify_capability(body: dict, kb: Knowledge, seed: int, n: int = CAP_INPUTS) -> dict:
    """타입 검사 → HCM 이 만든 입력 → 독립 오라클 비교."""
    t0, name = time.monotonic(), "capability.property"
    try:
        f = capdsl.parse_fn(body["source"])
        funcs = {k: v for k, v in kb.funcs.items() if k != f.name}
        missing = sorted(capdsl.calls(f.body) - {f.name} - set(funcs))
        if missing:
            return _ev(name, seed, t0, "insufficient", reason="unverified_dependency", detail=f"검증되지 않은 의존 능력: {', '.join(missing)}")
        capdsl.check_fn(f, funcs)
    except HcmError as e:
        return _ev(name, seed, t0, "fail", reason=e.code, detail=e.message)
    funcs[f.name] = f
    r = datasets.rng_for(f"verify:{f.name}", "validation", seed, 0)
    impl, spec, orc = body.get("implements"), None, body.get("oracle") or {}
    pre = None
    if impl in TASKS:
        t = TASKS[impl]
        params, ret = parse_signature(t.signature)
        gen, spec = (lambda i: t.gen(r)), f"HCM 기준 구현 {impl}"
        check = lambda a, v: datasets.same(v, t.oracle(*a)) if not isinstance(v, dict) else v == t.oracle(*a)
    elif impl in kb.tasks:
        b = kb.tasks[impl]
        params, ret = parse_signature(b["signature"])
        post = capdsl.parse_fn(b["post"])
        pfn = {**kb.funcs, post.name: post}
        if b.get("pre"):
            pre = capdsl.parse_fn(b["pre"])
            pfn[pre.name] = pre
        gen, spec = (lambda i: [random_value(t, r) for _, t in params]), f"승인된 사후조건 {impl}"
        check = lambda a, v: capdsl.run(post.name, a + [v], pfn)[0] is True
        ok_pre = lambda a: pre is None or capdsl.run(pre.name, a, pfn)[0] is True
    elif orc.get("type") in ("equivalent", "inverse") and kb.resolve_cap(orc.get("capability", "")):
        o = kb.funcs[kb.resolve_cap(orc["capability"])]
        gen, spec = (lambda i: [random_value(t, r) for _, t in o.params]), f"{orc['type']}: 검증된 능력 {o.name}"
        if orc["type"] == "equivalent":
            params, ret = o.params, o.ret
            check = lambda a, v: datasets.same(v, capdsl.run(o.name, a, kb.funcs)[0]) if not isinstance(v, dict) else v == capdsl.run(o.name, a, kb.funcs)[0]
        else:
            if len(o.params) != 1:
                return _ev(name, seed, t0, "insufficient", reason="no_oracle", detail="역함수 검증은 인자 하나인 능력만 됩니다")
            params, ret = (("y", o.ret),), o.params[0][1]
            fwd = lambda a: [capdsl.run(o.name, a, kb.funcs)[0]]
            base = gen
            store = {}

            def gen(i):
                a = base(i)
                y = fwd(a)
                store["x"] = a[0]
                return y
            check = lambda a, v: datasets.same(v, store["x"])
    else:
        return _ev(name, seed, t0, "insufficient", reason="no_oracle",
                   detail="독립 오라클(HCM 과제·승인된 사후조건·검증된 능력)이 없어 후보로 둡니다. 교사 테스트만으로는 승인하지 않습니다")
    if not _types_match(f, params, ret):
        return _ev(name, seed, t0, "fail", reason="signature_mismatch",
                   detail=f"서명 {f.signature} 이(가) 명세와 다릅니다", oracle=spec)
    ok = bad = tried = 0
    counter = None
    for i in range(n * (4 if pre else 1)):
        if tried >= n:
            break
        try:
            a = gen(i)
            if pre and not ok_pre(a):
                continue
        except HcmError:
            continue
        tried += 1
        try:
            v, _ = capdsl.run(f.name, a, funcs)
            good, got = check(a, v), capdsl.to_json(v)
        except HcmError as e:
            good, got = False, e.code
        if good:
            ok += 1
        else:
            bad += 1
            counter = counter or {"input": capdsl.to_json(a), "got": got}
            if bad >= 5:
                break
    v = "fail" if bad else "pass" if ok >= min(n, 30) else "insufficient"
    return _ev(name, seed, t0, v, tried, ok, bad, oracle=spec, counterexample=counter,
               **({} if v != "insufficient" else {"reason": "too_few_inputs", "detail": "사전조건을 만족하는 입력이 부족합니다"}))


# ---------------------------------------------------------------- 규칙

def _step_eval(rule, rels: dict, limits=Limits(max_rows=200_000)):
    """규칙 하나를 정답 관계 위에서 한 번 적용한 머리 튜플 집합."""
    head = Atom("$h", rule.head.args)
    preds = {l.pred for l in rule.body if isinstance(l, Atom)}
    facts = [(p, t, "w") for p in preds for t in rels.get(p, ())]
    m = datalog.forward(facts, [datalog.Rule(head, rule.body, "c")], limits)
    return set(m.rels["$h"].rows) if "$h" in m.rels else set()


def dataset_rels(ds: dict) -> dict:
    from .util import dec
    rels = {p: set() for p in ds.get("closed", [])}
    for p, args in ds["facts"]:
        rels.setdefault(p, set()).add(tuple(dec(a) for a in args))
    return rels


def verify_rule(body: dict, kb: Knowledge, seed: int, datasets_=(), runs: int = WORLD_RUNS) -> dict:
    """머리 술어의 정답 확장이 있는 곳(생성 세계·승인된 닫힌 데이터셋)에서 반례를 찾고, 기존 지식과의 모순을 본다."""
    t0, name = time.monotonic(), "rule.counterexample"
    try:
        rule = datalog.parse_rule(body["text"])
        others = [r for r in kb.rules if datalog.canonical_rule(r) != datalog.canonical_rule(rule)]
        datalog.stratify(others + [rule])
    except HcmError as e:
        return _ev(name, seed, t0, "fail", reason=e.code, detail=e.message)
    preds = {l.pred for l in rule.body if isinstance(l, Atom)} | {rule.head.pred}
    n = ok = bad = 0
    counter, truth_total, covered, src = None, 0, set(), []
    worlds = []
    for wn, w in datasets.WORLDS.items():
        if preds <= set(w.doc) and rule.head.pred not in w.base:
            worlds += [(f"생성 세계 {wn} #{i}", datasets.make_world(wn, "validation", seed, i)) for i in range(runs)]
    for ds in datasets_:
        rels = dataset_rels(ds)
        if rule.head.pred in ds.get("closed", []) and preds <= set(rels):
            worlds.append((f"승인 데이터셋 {ds['name']}", rels))
    for wname, rels in worlds:
        try:
            got = _step_eval(rule, rels)
        except LimitExceeded as e:
            return _ev(name, seed, t0, "insufficient", n, ok, bad, reason=e.code, detail=e.message)
        truth = rels[rule.head.pred]
        n += 1
        truth_total += len(truth)
        wrong = got - truth
        ok += len(got & truth)
        bad += len(wrong)
        if wrong and counter is None:
            counter = {"where": wname, "derived": datalog.fmt_lit(Atom(rule.head.pred, sorted(wrong, key=str)[0])), "expected": "거짓"}
        covered.add(wname)
    con = consistency(kb, [rule])
    if bad or con:
        return _ev(name, seed, t0, "fail", n, ok, bad + len(con), reason="contradiction", counterexample=counter or con[0], checked_tuples=ok + bad)
    src = sorted({w.rsplit(" #", 1)[0] for w in covered})
    if ok < MIN_CHECKS:
        return _ev(name, seed, t0, "insufficient", n, ok, bad, reason="no_closed_evidence", checked_tuples=ok,
                   detail="머리 술어의 정답 확장(생성 세계나 승인된 닫힌 데이터셋)이 없거나 확인된 사례가 부족해 후보로 둡니다")
    return _ev(name, seed, t0, "pass", n, ok, 0, oracle=", ".join(src), checked_tuples=ok, coverage=round(ok / truth_total, 4) if truth_total else None)


def consistency(kb: Knowledge, new_rules=(), new_facts=()) -> list[dict]:
    """새 지식을 더했을 때 생기는 모순(부정 사실·함수형 술어·금지 제약) 목록. 이미 있던 모순은 뺀다."""
    if not (kb.neg or kb.constraints or any(p.get("functional") for p in kb.preds.values())):
        return []

    def bad(facts, rules):
        heads = {p for p, _ in kb.neg} | {p for p, d in kb.preds.items() if d.get("functional")} | {
            l.pred for c in kb.constraints for l in c.body if isinstance(l, Atom)}
        rel = datalog.relevant_rules(rules, heads)
        need = heads | {l.pred for r in rel for l in r.body if isinstance(l, Atom)}
        try:
            m = datalog.forward([f for f in facts if f[0] in need], rel, Limits(max_rows=50_000, max_seconds=5))
        except LimitExceeded as e:
            return {("limit",): {"where": "일관성 검사", "derived": e.message}}
        out = {}
        for (p, t), rid in kb.neg.items():
            if p in m.rels and t in m.rels[p].rows:
                out[(p, t)] = {"where": f"검증된 부정 사실 {rid}", "derived": datalog.fmt_lit(Atom(p, t))}
        for p, d in kb.preds.items():
            if d.get("functional") and p in m.rels:
                by = {}
                for t in m.rels[p].rows:
                    if by.setdefault(t[:-1], t) != t:
                        out[(p, t[:-1])] = {"where": f"함수형 술어 {p}", "derived": datalog.fmt_lit(Atom(p, t)), "conflicts": datalog.fmt_lit(Atom(p, by[t[:-1]]))}
        for c in kb.constraints:
            for b, _ in datalog.join(datalog.order_body(c.body), m, datalog.Budget(Limits(max_seconds=5))):
                out[(c.id, cjson(sorted(f"{k}={v}" for k, v in b.items())))] = {"where": f"금지 제약 {c.id}", "derived": ", ".join(f"{k}={v}" for k, v in b.items())}
                break
        return out
    before = bad(kb.facts, kb.rules)
    after = bad(kb.facts + list(new_facts), kb.rules + list(new_rules))
    return [v for k, v in after.items() if k not in before]


# ---------------------------------------------------------------- 등식·사실

def verify_identity(body: dict, seed: int) -> dict:
    t0 = time.monotonic()
    try:
        c = mathx.check_identity(body["equation"], seed)
    except HcmError as e:
        return _ev("math.identity", seed, t0, "fail", reason=e.code, detail=e.message)
    ok = c["samples"] - c["failed"]
    if not c["holds"]:
        v = "fail" if c["failed"] or c["symbolic"] is False else "insufficient"
    else:  # 기호 증명이 없으면 표본만으로는 증명이 아니므로 변수가 있는 등식은 후보로 둔다
        v = "pass" if c["symbolic"] or not c["variables"] else "insufficient"
    return _ev("math.identity", seed, t0, v, c["samples"], ok, c["failed"], counterexample=c["counterexample"],
               method="기호 정규화 증명 + 표본 검사" if c["symbolic"] else "정확 계산" if not c["variables"] else "표본 검사(증명 아님)")


def verify_fact(body: dict, kb: Knowledge, seed: int, datasets_=()) -> dict:
    """세계 사실은 승인된 데이터셋에 있을 때만 통과. 파생 가능한 사실은 추론으로 증명한다."""
    from .util import dec
    t0 = time.monotonic()
    p, t = body["pred"], tuple(dec(a) for a in body["args"])
    neg = bool(body.get("neg"))
    if (p, t) in kb.neg and not neg or neg and t in kb.fact_index.get(p, {}):
        return _ev("fact.dataset", seed, t0, "fail", 1, 0, 1, reason="contradiction", detail="검증된 사실과 모순됩니다")
    if not neg and (c := kb.functional_conflicts(p, t)):
        return _ev("fact.dataset", seed, t0, "insufficient", 1, 0, 1, reason="conflict", detail=f"기존 값과 충돌: {datalog.fmt_lit(Atom(p, c[0][0]))}")
    for ds in datasets_:
        hit = t in dataset_rels(ds).get(p, ())
        if hit != neg and (hit or p in ds.get("closed", [])):
            return _ev("fact.dataset", seed, t0, "pass", 1, 1, 0, oracle=f"승인 데이터셋 {ds['name']} (sha256 {ds.get('sha256', '')[:12]})")
        if hit == neg and (hit or p in ds.get("closed", [])):
            return _ev("fact.dataset", seed, t0, "fail", 1, 0, 1, reason="contradiction", oracle=f"승인 데이터셋 {ds['name']}")
    if not neg:
        try:
            a, _ = datalog.solve_forward(kb.facts, kb.rules, (Atom(p, t),))
            if a:
                return _ev("fact.derivation", seed, t0, "pass", 1, 1, 0, oracle="검증된 사실·규칙에서 증명됨", proof=a[0]["proof"])
        except HcmError:
            pass
    return _ev("fact.dataset", seed, t0, "insufficient", reason="unverifiable_world_fact",
               detail="오프라인에서 독립 검증할 수 없습니다. 승인된 데이터셋이나 관리자 승인이 필요합니다")


def verify(kind: str, body: dict, kb: Knowledge, seed: int, datasets_=()) -> dict:
    with datasets.learning_context():
        if kind == "capability":
            return verify_capability(body, kb, seed)
        if kind == "rule":
            return verify_rule(body, kb, seed, datasets_)
        if kind == "identity":
            return verify_identity(body, seed)
        if kind == "fact":
            return verify_fact(body, kb, seed, datasets_)
        return _ev(f"{kind}.manual", seed, time.monotonic(), "insufficient", reason="needs_approval", detail="이 종류는 관리자 승인이 필요합니다")
