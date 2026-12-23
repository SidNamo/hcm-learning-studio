"""독립 검증기·데이터 분리·규칙 유도·합성 (23 C08, C09)."""
import pytest
from hcm_common import datasets as D
from hcm_common import mining, tasks, verify
from hcm_common.errors import HcmError
from hcm_common.knowledge import Knowledge, normalize, record_id, record_key
from hcm_learning_1_0 import EngineV1_0
from hcm_learning_1_1 import EngineV1_1
from nvidia_fake import RULES, SOLUTIONS, WRONG, WRONG_RULES


def rec(kind, body, status="verified"):
    b = normalize(kind, body)
    return {"id": record_id(kind, record_key(kind, b)), "kind": kind, "body": b, "status": status}


def cap(src, impl, kb=None, **k):
    return verify.verify("capability", normalize("capability", {"source": src, "implements": impl, **k}), kb or Knowledge(), 5)


@pytest.mark.parametrize("t", sorted(SOLUTIONS))
def test_correct_capability_passes(t):
    e = cap(SOLUTIONS[t], t)
    assert e["verdict"] == "pass" and e["inputs"] >= 30 and e["seed"] == 5


@pytest.mark.a("A09")
def test_wrong_candidates_rejected_with_counterexample():
    for t, s in WRONG.items():
        e = cap(s, t)
        assert e["verdict"] == "fail" and e["counterexample"]
    for t, rs in WRONG_RULES.items():
        e = verify.verify("rule", {"text": rs[0]}, Knowledge(), 5)
        assert e["verdict"] == "fail" and e["counterexample"]


def test_rules_pass_and_unknown_heads_stay_candidates():
    for rs in RULES.values():
        for r in rs:
            assert verify.verify("rule", {"text": r}, Knowledge(), 5)["verdict"] == "pass", r
    assert verify.verify("rule", {"text": "foo(X,Y) :- parent(X,Y)."}, Knowledge(), 5)["verdict"] == "insufficient"


@pytest.mark.a("A09")
def test_no_oracle_or_teacher_tests_only_is_not_enough():
    e = cap("fn f(x: int) -> int = x + 1", None, tests=[[[1], 2]])
    assert e["verdict"] == "insufficient" and e["reason"] == "no_oracle"


def test_unverified_dependency_blocks():
    e = cap("fn sort_desc(xs: list[int]) -> list[int] = rev(xs)", "sort_desc")
    assert e["verdict"] == "insufficient" and e["reason"] == "unverified_dependency"


def test_signature_must_match_spec():
    assert cap("fn gcd(a: int) -> int = a", "gcd")["reason"] == "signature_mismatch"


def test_equivalent_and_inverse_oracles():
    kb = Knowledge([rec("capability", {"source": SOLUTIONS["reverse_list"], "implements": "reverse_list"}), rec("capability", {"source": SOLUTIONS["sum_list"], "implements": "sum_list"})])
    assert cap("fn s2(xs: list[int]) -> int = fold(xs, 0, (a, x) => x + a)", None, kb, oracle={"type": "equivalent", "capability": "sum_list"})["verdict"] == "pass"
    assert cap("fn s3(xs: list[int]) -> int = len(xs)", None, kb, oracle={"type": "equivalent", "capability": "sum_list"})["verdict"] == "fail"
    assert cap("fn un(xs: list[int]) -> list[int] = reverse_list(xs)", None, kb, oracle={"type": "inverse", "capability": "reverse_list"})["verdict"] == "pass"


def test_custom_task_postcondition():
    t = rec("task", {"name": "half", "signature": "(n: int) -> int", "pre": "fn pre(n: int) -> bool = n >= 0", "post": "fn post(n: int, r: int) -> bool = r * 2 <= n and n < r * 2 + 2"})
    kb = Knowledge([t])
    assert cap("fn half(n: int) -> int = n // 2", "half", kb)["verdict"] == "pass"
    assert cap("fn half(n: int) -> int = n - 1", "half", kb)["verdict"] == "fail"


def test_facts_need_approved_dataset():
    f = {"pred": "capital", "args": ["france", "paris"], "neg": False}
    assert verify.verify("fact", f, Knowledge(), 1)["verdict"] == "insufficient"
    ds = [{"name": "geo", "facts": [["capital", ["france", "paris"]]], "closed": ["capital"], "sha256": "x"}]
    assert verify.verify("fact", f, Knowledge(), 1, ds)["verdict"] == "pass"
    assert verify.verify("fact", {**f, "args": ["france", "lyon"]}, Knowledge(), 1, ds)["verdict"] == "fail"


def test_contradiction_with_negative_fact_functional_and_constraint():
    base = [rec("fact", {"text": "p(a, b)."}), rec("fact", {"text": "not q(a, b)."})]
    from hcm_common.datalog import parse_rule
    assert verify.consistency(Knowledge(base), [parse_rule("q(X,Y) :- p(X,Y).")])
    fn = [rec("predicate", {"name": "q", "functional": True}), rec("fact", {"text": "q(a, c)."}), rec("fact", {"text": "p(a, b)."})]
    assert verify.consistency(Knowledge(fn), [parse_rule("q(X,Y) :- p(X,Y).")])
    k = [rec("constraint", {"text": ":- p(X,Y), p(Y,X)."}), rec("fact", {"text": "p(a, b)."})]
    assert verify.consistency(Knowledge(k), [], [("p", ("b", "a"), "new")])
    assert not verify.consistency(Knowledge(k), [], [("p", ("b", "c"), "new")])


def test_identity_verdicts():
    v = lambda e: verify.verify("identity", {"equation": e}, Knowledge(), 1)["verdict"]
    assert v("(a+b)^2 = a^2+2*a*b+b^2") == "pass"
    assert v("a+b = a*b") == "fail"
    assert v("floor(x) + 1 = floor(x + 1)") == "insufficient"  # 표본만으로는 증명이 아니다


def test_splits_are_disjoint_and_deterministic():
    for f in ("list", "kinship", "rule_combo", "expression", "unit_convert"):
        x = {s: {D.cjson([i["query"], i["context"]]) for i in D.generate(f, s, 60)} for s in D.SPLITS}
        assert D.fingerprint(D.generate(f, "holdout", 5)) == D.fingerprint(D.generate(f, "holdout", 5))
        if f in ("kinship", "rule_combo"):
            assert not x["holdout"] & (x["train"] | x["validation"])


def test_holdout_blocked_inside_learning():
    with D.learning_context():
        D.generate("list", "train", 1)
        with pytest.raises(HcmError) as e:
            D.generate("list", "holdout", 1)
        assert e.value.code == "holdout_access_denied"
        with pytest.raises(HcmError):
            D.dataset_items({"name": "x", "facts": [], "closed": ["p"]}, "p", 1)
    D.generate("list", "holdout", 1)


def test_dataset_train_view_hides_holdout_entities():
    ds = {"name": "x", "closed": ["p"], "facts": [["p", [f"e{i}", f"e{i+1}"]] for i in range(80)]}
    v, it = D.dataset_train_view(ds), D.dataset_items(ds, "p", 10)
    seen = {a for f in v["facts"] for a in f[1]}
    assert it and all(i["query"]["goal"].split("(")[1].split(",")[0] not in seen for i in it)


def test_rule_induction_is_reverified_on_other_data():
    r = mining.induce("grandparent", mining.train_worlds("kinship", 1), ["parent", "male", "female"])
    assert r["rules"] and r["train_coverage"] == 1
    assert all(verify.verify("rule", {"text": x}, Knowledge(), 99)["verdict"] == "pass" for x in r["rules"])


@pytest.mark.a("A07", "A08")
def test_versions_have_different_real_ranges():
    recs = [rec("capability", {"source": SOLUTIONS[t], "implements": t}) for t in ("sort_asc", "sort_desc", "reverse_list", "dedupe", "evens", "squares", "running_sum", "sum_list")]
    kb, out = Knowledge(recs), {}
    for E in (EngineV1_0(), EngineV1_1()):
        for f in ("rule_wide", "compose", "rule_combo", "list"):
            out[E.version, f] = [D.score(i, E.infer(kb, i)) for i in D.generate(f, "validation", 8)]
    assert set(out["1.0.0", "rule_wide"]) == set(out["1.0.0", "compose"]) == {"abstain"}
    assert set(out["1.1.0", "rule_wide"]) == set(out["1.1.0", "compose"]) == {"correct"}
    assert set(out["1.0.0", "rule_combo"]) == set(out["1.1.0", "rule_combo"]) == {"correct"}


def test_synthesis_learns_new_composition_from_verified_parts():
    e = EngineV1_1()
    none = e.propose(Knowledge(), {"evaluator": "task:sort_desc", "max_seconds": 0.5})
    assert not none["candidates"]  # 정렬 자체는 스스로 찾지 못한다
    kb = Knowledge([rec("capability", {"source": SOLUTIONS["sort_asc"], "implements": "sort_asc"})])
    c = e.propose(kb, {"evaluator": "task:sort_desc", "max_seconds": 3})["candidates"]
    assert c and "sort_asc(" in c[0]["body"]["source"]
    assert verify.verify("capability", normalize("capability", c[0]["body"]), kb, 77)["verdict"] == "pass"


def test_abstain_counts_as_abstain_even_if_answer_is_empty():
    it = {"query": {}, "expected": {"set": []}, "var": "X"}
    assert D.score(it, {"status": "abstain"}) == "abstain"
    assert D.score(it, {"status": "empty", "answers": []}) == "correct"


@pytest.mark.parametrize("text,kind", [("철수의 부모는?", "datalog"), ("철수의 부모의 부모는 누구인가?", "datalog"), ("영희는 철수의 부모인가?", "datalog"), ("who is the parent of 철수?", "datalog"), ("5 km를 m로 변환", "convert"), ("how many m in 3 km?", "convert"),
                                       ("3+5*2는?", "arith"), ("2x+3=7 풀어줘", "solve"), ("gcd(84, 36) 계산", "call"), ("[3,1,2] 오름차순 정렬", "call"), ("a에서 c까지 최단 경로", "path"), ("철수의 사돈은?", "unknown_predicate"), ("오늘 날씨 어때?", None), ("", None)])
def test_natural_language_patterns(text, kind):
    from hcm_common import nlparse
    kb = Knowledge([rec("predicate", {"name": "parent", "label": "부모", "possessor_arg": 1}), rec("fact", {"text": "parent(영희, 철수)."}), rec("capability", {"source": SOLUTIONS["gcd"], "implements": "gcd"})])
    q = nlparse.parse(text, kb)
    assert (q or {}).get("kind") == kind


def test_task_catalog_is_consistent():
    from hcm_common.knowledge import parse_signature
    import random
    for t in tasks.TASKS.values():
        ps, rt = parse_signature(t.signature)
        for i in range(20):
            a = t.gen(random.Random(i))
            assert len(a) == len(ps)
            from hcm_common import capdsl
            assert all(capdsl.value_ok(x, y[1]) for x, y in zip(a, ps)) and capdsl.value_ok(t.oracle(*a), rt), t.id


def test_unlearned_function_is_not_answered_by_calculator():
    for e in (EngineV1_0(), EngineV1_1()):
        assert e.infer(Knowledge(), {"text": "gcd(84, 36) 계산"})["reason"] == "unknown_capability"
