"""논리 언어·능력 DSL·수학 (23 C07)."""
import pytest
from hcm_common import capdsl as c
from hcm_common import datalog as d
from hcm_common import mathx as m
from hcm_common.errors import HcmError, LimitExceeded
from hcm_learning_1_1 import backward

RULES = "anc(X,Y) :- parent(X,Y). anc(X,Z) :- parent(X,Y), anc(Y,Z)."


def chain(n):
    return [("parent", (f"n{i}", f"n{i+1}"), f"f{i}") for i in range(n)]


def both(facts, rules, goal, lim=None):
    rs, g = d.parse_program(rules), d.parse_query(goal)
    a, m1 = d.solve_forward(facts, rs, g, lim)
    b, s = backward.solve(facts, rs, g, lim)
    return a, m1, b, s


@pytest.mark.a("A08")
def test_forward_and_backward_agree_with_proofs():
    a, _, b, _ = both(chain(8), RULES, "anc(n2, X)?")
    assert [x["bindings"] for x in a] == [x["bindings"] for x in b] == [{"X": f"n{i}"} for i in range(3, 9)]
    ids = d.proof_ids(a[-1]["proof"][0])
    assert {f"f{i}" for i in range(2, 8)} <= ids  # 증명은 실제로 쓴 사실을 모두 담는다


def test_cycles_terminate():
    f = [("parent", t, str(t)) for t in (("a", "b"), ("b", "c"), ("c", "a"))]
    a, _, b, _ = both(f, RULES, "anc(a, X)?")
    assert len(a) == len(b) == 3


def test_left_recursion_and_mutual_recursion():
    a, _, b, _ = both(chain(6), "r(X,Y) :- parent(X,Y). r(X,Z) :- r(X,Y), r(Y,Z).", "r(n0, X)?")
    assert len(a) == len(b) == 6
    a, _, b, _ = both(chain(6), "ev(X,X2) :- parent(X,Y), od(Y,X2). od(X,Y) :- parent(X,Y). od(X,Z) :- parent(X,Y), ev(Y,Z).", "ev(n0, X)?")
    assert [x["bindings"]["X"] for x in a] == [x["bindings"]["X"] for x in b] == ["n2", "n4", "n6"]


def test_stratified_negation_same_answers():
    r = RULES + " person(X) :- parent(X,_). person(X) :- parent(_,X). unrelated(X,Y) :- person(X), person(Y), X != Y, not anc(X,Y), not anc(Y,X)."
    f = chain(3) + [("parent", ("z1", "z2"), "z")]
    a, _, b, _ = both(f, r, "unrelated(n0, X)?")
    assert [x["bindings"]["X"] for x in a] == [x["bindings"]["X"] for x in b] == ["z1", "z2"]


def test_unstratified_negation_rejected():
    with pytest.raises(d.DatalogError) as e:
        both([("p", ("a",), "1")], "q(X) :- p(X), not r(X). r(X) :- p(X), not q(X).", "q(X)?")
    assert e.value.code == "not_stratified"


@pytest.mark.parametrize("src,code", [("p(f(a)).", "function_symbol"), ("h(X,Y) :- p(X).", "unsafe_rule"), ("h(X) :- not p(X).", "unsafe_rule"), ("h(X) :- p(X), Y < 3.", "unsafe_rule"), ("h(X :- p(X).", "datalog_syntax"), ("p(a).;drop", "datalog_syntax")])
def test_bad_programs(src, code):
    with pytest.raises(d.DatalogError) as e:
        d.parse_program(src)
    assert e.value.code == code


def test_depth_limit_reports_truncation():
    _, m1, _, s = both(chain(50), RULES, "anc(n0, X)?")
    assert m1.truncated == s.truncated == "depth_limit"


def test_row_and_time_limits():
    with pytest.raises(LimitExceeded):
        both(chain(20), RULES, "anc(X, Y)?", d.Limits(max_rows=50))
    f = [("e", (i, j), "x") for i in range(60) for j in range(60)]
    with pytest.raises(LimitExceeded) as e:
        d.solve_forward(f, d.parse_program("t(A,D) :- e(A,B), e(B,C), e(C,D)."), d.parse_query("t(X,Y)?"), d.Limits(max_seconds=0.05))
    assert e.value.code == "time_limit"


def test_builtin_arithmetic_exact():
    a, _, b, _ = both([("w", ("a", 1), "1"), ("w", ("b", 3), "2")], "h(X, R) :- w(X, V), R = V / 3, R < 1.", "h(X, R)?")
    assert a[0]["bindings"] == b[0]["bindings"] == {"X": "a", "R": {"$q": "1/3"}}


def test_rule_canonical_form_ignores_names_and_order():
    k = lambda s: d.canonical_rule(d.parse_rule(s))
    assert k("g(X,Z) :- p(X,Y), p(Y,Z).") == k("g(A,B) :- p(C,B), p(A,C).")
    assert k("g(X,Z) :- p(X,Y), p(Y,Z).") != k("g(X,Z) :- p(Z,Y), p(Y,X).")


def run(src, *a, **lim):
    f = c.parse_fn(src)
    c.check_fn(f, {})
    return c.run(f.name, list(a), {f.name: f}, c.ExecLimits(**lim))[0]


def test_dsl_features():
    assert run("fn f(n: int) -> int = for i in range(1, n + 1) with a = 1 do a * i", 5) == 120
    assert run('fn f(s: str) -> map[str, int] = fold(chars(s), {}, (m, c) => put(m, c, lookup(m, c, 0) + 1))', "abca") == {"a": 2, "b": 1, "c": 1}
    assert run("fn f(x: float) -> float = let y = x * 2 in if y > 3 then y else 0.0", 2.0) == 4.0
    assert run("fn f(n: int) -> int = if n < 2 then n else f(n - 1) + f(n - 2)", 12) == 144


@pytest.mark.parametrize("src", ["fn f(x: int) -> str = x", "fn f(x: int) -> int = x + \"a\"", "fn f(x: int) -> int = y", "fn f(x: int) -> int = open(x)", "fn f(x: list[int]) -> int = map(x, y => y)", "fn f(x: int) -> bool = if x then true else false", "fn f(x: int) -> int = [1, \"a\"]", "fn f(a: int, a: int) -> int = a"])
def test_dsl_type_errors(src):
    with pytest.raises(c.DslError):
        c.check_fn(c.parse_fn(src), {})


@pytest.mark.a("A09", "A19")
@pytest.mark.parametrize("src", ["fn f(x: int) -> int = __import__(\"os\").system(\"id\")", "fn f(x: int) -> int = eval(\"1\")", "import os", "fn f(x: int) -> int = x.__class__", "fn f(x: int) -> int = (lambda: 1)()"])
def test_dsl_has_no_escape_to_python(src):
    with pytest.raises(HcmError):
        c.check_fn(c.parse_fn(src), {})


@pytest.mark.a("A19")
def test_dsl_limits():
    for src, a, code in (("fn f(x: int) -> int = f(x)", 1, "recursion_limit"), ("fn f(n: int) -> int = for i in range(n) with a = 0 do a + i", 10 ** 9, "loop_limit"), ("fn f(n: int) -> int = for i in range(n) with a = 0 do a + i", 90_000, "step_limit"),
                         ("fn f(n: int) -> int = for i in range(n) with a = 3 do a * a", 60, "number_limit"), ("fn f(n: int) -> list[int] = for i in range(n) with a = [1] do a + a", 40, "size_limit")):
        with pytest.raises(LimitExceeded) as e:
            run(src, a)
        assert e.value.code == code


def test_dsl_hash_ignores_names():
    h = lambda s: c.fn_hash(c.parse_fn(s))
    assert h("fn f(a: int) -> int = a + 1") == h("fn g(zz: int) -> int = zz + 1") != h("fn f(a: int) -> int = 1 + a")


def test_deep_nesting_rejected_not_crash():
    with pytest.raises(HcmError):
        c.parse_expr("(" * 3000 + "1" + ")" * 3000)
    with pytest.raises(HcmError):
        m.parse("(" * 900 + "1" + ")" * 900)


def test_math_identity_and_solve():
    assert m.check_identity("(a+b)^3 = a^3 + 3*a^2*b + 3*a*b^2 + b^3")["symbolic"] is True
    bad = m.check_identity("(a+b)^2 = a^2+b^2")
    assert not bad["holds"] and bad["counterexample"]
    assert m.check_identity("(x^2-1)/(x-1) = x+1")["holds"]
    assert m.solve_linear("3*(x - 2) = 2*x + 5")["solution"] == 11
    assert m.solve_linear("1/(x-1) = 1/(x-1)")["kind"] == "all"
    assert str(m.evaluate(m.parse("1/3 + 1/6"))) == "1/2"


def test_math_limits():
    with pytest.raises(LimitExceeded):
        m.evaluate(m.parse("9^9^9"))
    with pytest.raises(HcmError):
        m.evaluate(m.parse("1/0"))
