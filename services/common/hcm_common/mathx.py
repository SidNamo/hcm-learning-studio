"""정확한 유리수 계산, 유리식 정규화(등식 증명), 일차방정식 풀이."""
from __future__ import annotations

import math
import random
import re
from fractions import Fraction

from .errors import HcmError, LimitExceeded
from .util import norm_num


class MathError(HcmError):
    def __init__(self, message, code="math_syntax", **d):
        super().__init__(code, message, 400, **d)


_TOK = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|([A-Za-z_]\w*)|(\*\*|//|[+\-*/^(),%!×÷−]))")
# gcd·lcm 처럼 학습 과제인 함수는 넣지 않는다. 배우지 않은 능력을 계산기가 대신 답하면 안 된다.
FUNCS = {
    "abs": abs, "min": min, "max": max, "floor": lambda a: math.floor(a), "ceil": lambda a: math.ceil(a),
}


def _int(v):
    if Fraction(v).denominator != 1:
        raise MathError("정수가 필요합니다", "math_domain")
    return int(v)


def parse(src: str):
    if len(src) > 2000:
        raise MathError("식이 너무 깁니다", "too_long")
    t, i, src = [], 0, src.rstrip()
    while i < len(src):
        m = _TOK.match(src, i)
        if not m or m.end() == i:
            raise MathError(f"식을 해석할 수 없습니다: {src[i:i+10]!r}")
        i = m.end()
        op = m.group(3)
        t.append(("n", m.group(1)) if m.group(1) else ("v", m.group(2)) if m.group(2) else
                 ("o", {"×": "*", "÷": "/", "−": "-", "**": "^"}.get(op, op)))
    pos = 0
    depth = 0

    def at(*ops):
        return pos < len(t) and (t[pos] == ("v", "mod") and "mod" in ops or t[pos][0] == "o" and t[pos][1] in ops)

    def take():
        nonlocal pos
        if pos >= len(t):
            raise MathError("식이 끝나지 않았습니다")
        pos += 1
        return t[pos - 1]

    def expr():
        nonlocal depth
        depth += 1
        if depth > 60:
            raise MathError("중첩이 너무 깊습니다", "too_deep")
        e = term()
        while at("+", "-"):
            e = (take()[1], e, term())
        depth -= 1
        return e

    def term():
        e = unary()
        while True:
            if at("*", "/", "//", "%", "mod"):
                op = take()[1]
                e = ("mod" if op in ("%", "mod") else op, e, unary())
            elif pos < len(t) and (t[pos][0] == "v" or t[pos] == ("o", "(")):
                e = ("*", e, power())  # 2x, 3(a+b)
            else:
                return e

    def unary():
        if at("-"):
            take()
            return ("neg", unary())
        if at("+"):
            take()
            return unary()
        return power()

    def power():
        b = post()
        if at("^"):
            take()
            return ("^", b, unary())
        return b

    def post():
        e = prim()
        while at("!"):
            take()
            e = ("fact", e)
        return e

    def prim():
        k, x = take()
        if k == "n":
            return Fraction(x)
        if k == "v":
            if x in FUNCS and at("("):
                take()
                a = [expr()]
                while at(","):
                    take()
                    a.append(expr())
                if not at(")"):
                    raise MathError(") 가 필요합니다")
                take()
                return ("call", x, a)
            return ("var", x)
        if x == "(":
            e = expr()
            if not at(")"):
                raise MathError(") 가 필요합니다")
            take()
            return e
        raise MathError(f"예상하지 못한 {x!r}")

    e = expr()
    if pos != len(t):
        raise MathError(f"뒤에 남은 입력: {t[pos][1]!r}")
    return e


def variables(e) -> set:
    if isinstance(e, Fraction):
        return set()
    if e[0] == "var":
        return {e[1]}
    if e[0] == "call":
        return set().union(*(variables(a) for a in e[2]))
    return set().union(*(variables(a) for a in e[1:]))


def _guard(v):
    v = Fraction(v)
    if max(abs(v.numerator), v.denominator).bit_length() > 12_000:
        raise LimitExceeded("number_limit", "수의 크기 제한을 넘었습니다")
    return v


def evaluate(e, env=None):
    """정확한 유리수 값."""
    env = env or {}
    if isinstance(e, Fraction):
        return e
    k = e[0]
    if k == "var":
        if e[1] not in env:
            raise MathError(f"값이 없는 변수: {e[1]}", "math_unbound")
        return Fraction(env[e[1]])
    if k == "neg":
        return -evaluate(e[1], env)
    if k == "call":
        try:
            return _guard(FUNCS[e[1]](*(evaluate(a, env) for a in e[2])))
        except TypeError:
            raise MathError(f"{e[1]}: 인자 수가 맞지 않습니다")
    if k == "fact":
        n = _int(evaluate(e[1], env))
        if not 0 <= n <= 1000:
            raise MathError("팩토리얼은 0~1000 만 지원합니다", "math_domain")
        return _guard(math.factorial(n))
    a, b = evaluate(e[1], env), evaluate(e[2], env)
    try:
        if k == "+":
            return _guard(a + b)
        if k == "-":
            return _guard(a - b)
        if k == "*":
            return _guard(a * b)
        if k == "/":
            return _guard(a / b)
        if k == "//":
            return Fraction(a // b)
        if k == "mod":
            return a % b
        if b.denominator != 1:
            raise MathError("지수는 정수여야 합니다(근사 계산은 하지 않습니다)", "math_domain")
        if abs(b) > 10_000 or abs(b) * max(a.numerator.bit_length(), a.denominator.bit_length()) > 12_000:
            raise LimitExceeded("number_limit", "거듭제곱이 너무 큽니다")
        return a ** int(b)
    except ZeroDivisionError:
        raise MathError("0 으로 나눌 수 없습니다", "math_domain")


# 유리식: (분자 다항식, 분모 다항식). 다항식 = {((변수, 지수), ...): 계수}
def _padd(p, q, s=1):
    r = dict(p)
    for m, c in q.items():
        r[m] = r.get(m, 0) + s * c
        if r[m] == 0:
            del r[m]
    return r


def _pmul(p, q):
    if len(p) * len(q) > 20_000:
        raise LimitExceeded("polynomial_limit", "다항식이 너무 큽니다")
    r = {}
    for m1, c1 in p.items():
        for m2, c2 in q.items():
            d = dict(m1)
            for v, k in m2:
                d[v] = d.get(v, 0) + k
            m = tuple(sorted(d.items()))
            r[m] = r.get(m, 0) + c1 * c2
            if r[m] == 0:
                del r[m]
    return r


ONE = {(): Fraction(1)}


def rational_form(e):
    """유리식으로 정규화. 다항식·유리식 밖(함수·정수 나눗셈 등)이면 None."""
    if isinstance(e, Fraction):
        return ({(): e} if e else {}), ONE
    k = e[0]
    if k == "var":
        return {((e[1], 1),): Fraction(1)}, ONE
    if k in ("call", "fact", "//", "mod"):
        return None
    a = rational_form(e[1])
    if a is None:
        return None
    if k == "neg":
        return _padd({}, a[0], -1), a[1]
    if k == "^":
        if variables(e[2]):
            return None
        n = evaluate(e[2])
        if n.denominator != 1 or abs(n) > 40:
            return None
        n = int(n)
        if n < 0:
            if not a[0]:
                raise MathError("0 으로 나눌 수 없습니다", "math_domain")
            a, n = (a[1], a[0]), -n
        r = (ONE, ONE)
        for _ in range(n):
            r = (_pmul(r[0], a[0]), _pmul(r[1], a[1]))
        return r
    b = rational_form(e[2])
    if b is None:
        return None
    if k in "+-":
        s = 1 if k == "+" else -1
        return _padd(_pmul(a[0], b[1]), _pmul(b[0], a[1]), s), _pmul(a[1], b[1])
    if k == "*":
        return _pmul(a[0], b[0]), _pmul(a[1], b[1])
    if not b[0]:
        raise MathError("0 으로 나눌 수 없습니다", "math_domain")
    return _pmul(a[0], b[1]), _pmul(a[1], b[0])


def split_equation(src: str):
    parts = re.split(r"(?<![<>!=])==?(?!=)", src)
    if len(parts) != 2:
        raise MathError("등식은 = 하나로 써야 합니다")
    return parse(parts[0]), parse(parts[1])


def check_identity(src: str, seed: int = 0, samples: int = 64) -> dict:
    """등식이 모든 변수 값에서 성립하는지. 기호 정규화(증명) + 무작위 표본 수치 검사."""
    l, r = split_equation(src)
    vs = sorted(variables(l) | variables(r))
    rng = random.Random(seed)
    tried = failed = 0
    counter = None
    for i in range(samples if vs else 1):
        env = {v: Fraction(rng.randint(-50, 50), rng.choice((1, 1, 1, 2, 3, 7))) for v in vs}
        if i % 2 and vs:
            env = {v: Fraction(rng.randint(0, 30)) for v in vs}
        try:
            a, b = evaluate(l, env), evaluate(r, env)
        except (MathError, LimitExceeded):
            continue
        tried += 1
        if a != b:
            failed += 1
            counter = counter or {k: str(norm_num(v)) for k, v in env.items()}
    fl, fr = rational_form(l), rational_form(r)
    symbolic = None
    if fl and fr:
        symbolic = _pmul(fl[0], fr[1]) == _pmul(fr[0], fl[1])
    return {"symbolic": symbolic, "samples": tried, "failed": failed, "counterexample": counter, "variables": vs,
            "holds": failed == 0 and tried > 0 and symbolic is not False}


def solve_linear(src: str) -> dict:
    """미지수 하나인 일차방정식의 정확한 해."""
    l, r = split_equation(src)
    vs = sorted(variables(l) | variables(r))
    if len(vs) != 1:
        raise MathError("미지수가 하나인 방정식만 풉니다", "math_unsupported")
    fl, fr = rational_form(l), rational_form(r)
    if not fl or not fr:
        raise MathError("다항식·유리식 방정식만 풉니다", "math_unsupported")
    p = _padd(_pmul(fl[0], fr[1]), _pmul(fr[0], fl[1]), -1)
    x = vs[0]
    if any(m and m[0][1] > 1 for m in p):
        raise MathError("일차방정식만 풉니다", "math_unsupported")
    a, b = p.get(((x, 1),), Fraction(0)), p.get((), Fraction(0))
    if a == 0:
        return {"variable": x, "solution": None, "kind": "all" if b == 0 else "none"}
    s = -b / a
    try:
        ok = evaluate(l, {x: s}) == evaluate(r, {x: s})
    except MathError:
        ok = False
    if not ok:
        return {"variable": x, "solution": None, "kind": "none"}
    return {"variable": x, "solution": norm_num(s), "kind": "unique", "check": "대입 검산 통과"}
