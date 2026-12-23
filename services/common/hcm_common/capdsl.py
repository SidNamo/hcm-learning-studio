"""능력 DSL: 타입 있는 순수 함수 언어의 파서·타입 검사기·해석기.

    fn sort_like(xs: list[int]) -> list[int] =
      fold(xs, [], (acc, x) => filter(acc, y => y <= x) + [x] + filter(acc, y => y > x))

부작용·입출력·import 가 없고, 걸음 수·재귀 깊이·크기·시간을 제한한다. 파이썬 eval/exec 를 쓰지 않는다.
"""
from __future__ import annotations

import math
import re
import sys
import time
from dataclasses import dataclass

from .errors import HcmError, LimitExceeded
from .util import sha256

MAX_SOURCE, MAX_NEST = 8000, 60
if sys.getrecursionlimit() < 20_000:
    sys.setrecursionlimit(20_000)


class DslError(HcmError):
    def __init__(self, message, code="dsl_syntax", **d):
        super().__init__(code, message, 400, **d)


class DslRuntimeError(HcmError):
    def __init__(self, message, **d):
        super().__init__("dsl_runtime", message, 422, **d)


# ---------------------------------------------------------------- 타입

INT, FLOAT, BOOL, STR = "int", "float", "bool", "str"


@dataclass(frozen=True)
class TV:
    n: int


def fmt_type(t) -> str:
    if isinstance(t, TV):
        return f"T{t.n}"
    if isinstance(t, tuple):
        return f"{t[0]}[{', '.join(fmt_type(x) for x in t[1:])}]"
    return t


def parse_type(s: str):
    p = _Parser(s)
    t = p.type_()
    p.end()
    return t


# ---------------------------------------------------------------- 파서

_TOK = re.compile(
    r"""\s*(?:(?P<comment>\#[^\n]*)|(?P<num>\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)|(?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(?P<op>=>|->|==|!=|<=|>=|//|[<>=+\-*/%()\[\]{},:])|(?P<id>[^\W\d]\w*))""",
    re.X,
)
KEYWORDS = {"fn", "let", "in", "if", "then", "else", "for", "with", "do", "and", "or", "not", "true", "false"}
_ESC = {"n": "\n", "t": "\t"}


class _Parser:
    def __init__(self, src: str):
        if len(src) > MAX_SOURCE:
            raise DslError("소스가 너무 깁니다", "too_long")
        self.t, self.i, self.d = [], 0, 0
        i, src = 0, src.rstrip()
        while i < len(src):
            m = _TOK.match(src, i)
            if not m or m.end() == i:
                raise DslError(f"해석할 수 없는 문자: {src[i:i+12]!r}")
            i = m.end()
            if m.lastgroup != "comment":
                self.t.append((m.lastgroup, m.group(m.lastgroup)))

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else (None, None)

    def at(self, v, k=0):
        a, b = self.peek(k)
        return a in ("op", "id") and b == v

    def take(self, v=None):
        k, x = self.peek()
        if k is None or (v is not None and (x != v or k == "str")):
            raise DslError(f"{v or '토큰'} 이(가) 필요한 자리에 {x!r} 이(가) 있습니다")
        self.i += 1
        return x

    def ident(self):
        k, x = self.peek()
        if k != "id" or x in KEYWORDS:
            raise DslError(f"이름이 필요합니다: {x!r}")
        self.i += 1
        return x

    def end(self):
        if self.peek()[0] is not None:
            raise DslError(f"뒤에 남은 입력: {self.peek()[1]!r}")

    def type_(self):
        n = self.ident()
        if n in (INT, FLOAT, BOOL, STR):
            return n
        if n == "list":
            self.take("[")
            t = self.type_()
            self.take("]")
            return ("list", t)
        if n == "map":
            self.take("[")
            k = self.type_()
            if k not in (INT, STR, BOOL):
                raise DslError("map 의 키는 int·str·bool 이어야 합니다", "dsl_type")
            self.take(",")
            v = self.type_()
            self.take("]")
            return ("map", k, v)
        raise DslError(f"알 수 없는 타입: {n}", "dsl_type")

    def fn(self):
        self.take("fn")
        name = self.ident()
        self.take("(")
        ps = []
        while not self.at(")"):
            if ps:
                self.take(",")
            p = self.ident()
            self.take(":")
            ps.append((p, self.type_()))
        self.take(")")
        self.take("->")
        rt = self.type_()
        self.take("=")
        if len({p for p, _ in ps}) != len(ps):
            raise DslError("매개변수 이름이 겹칩니다")
        return Fn(name, tuple(ps), rt, self.expr())

    def expr(self):
        self.d += 1
        if self.d > MAX_NEST:
            raise DslError("중첩이 너무 깊습니다", "too_deep")
        try:
            if self.at("let"):
                self.take()
                n = self.ident()
                self.take("=")
                e = self.expr()
                self.take("in")
                return ("let", n, e, self.expr())
            if self.at("if"):
                self.take()
                c = self.expr()
                self.take("then")
                a = self.expr()
                self.take("else")
                return ("if", c, a, self.expr())
            if self.at("for"):
                self.take()
                v = self.ident()
                self.take("in")
                self.take("range")
                self.take("(")
                lo, hi = ("lit", 0, INT), self.expr()
                if self.at(","):
                    self.take()
                    lo, hi = hi, self.expr()
                self.take(")")
                self.take("with")
                acc = self.ident()
                self.take("=")
                init = self.expr()
                self.take("do")
                return ("for", v, lo, hi, acc, init, self.expr())
            return self.or_()
        finally:
            self.d -= 1

    def _bin(self, sub, ops):
        e = sub()
        while self.peek()[0] in ("op", "id") and self.peek()[1] in ops:
            op = self.take()
            e = ("bin", op, e, sub())
        return e

    def or_(self):
        return self._bin(self.and_, ("or",))

    def and_(self):
        return self._bin(self.not_, ("and",))

    def not_(self):
        n = 0
        while self.at("not"):
            self.take()
            n += 1
        e = self.cmp()
        return ("not", e) if n % 2 else (("not", ("not", e)) if n else e)

    def cmp(self):
        e = self.add()
        if self.peek()[0] == "op" and self.peek()[1] in ("==", "!=", "<", "<=", ">", ">="):
            op = self.take()
            return ("bin", op, e, self.add())
        return e

    def add(self):
        return self._bin(self.mul, ("+", "-"))

    def mul(self):
        return self._bin(self.unary, ("*", "/", "//", "%"))

    def unary(self):
        n = 0
        while self.at("-"):
            self.take()
            n += 1
        e = self.postfix()
        return ("neg", e) if n % 2 else e

    def postfix(self):
        e = self.primary()
        while self.at("["):
            self.take()
            e = ("call", "get", [e, self.expr()])
            self.take("]")
        return e

    def arg(self):
        k, x = self.peek()
        if k == "id" and x not in KEYWORDS and self.at("=>", 1):
            self.i += 2
            return ("lam", (x,), self.expr())
        if self.at("(") and self.peek(1)[0] == "id":
            j, ps = 1, []
            while self.peek(j)[0] == "id" and self.peek(j)[1] not in KEYWORDS:
                ps.append(self.peek(j)[1])
                if self.at(",", j + 1):
                    j += 2
                    continue
                if self.at(")", j + 1) and self.at("=>", j + 2):
                    self.i += j + 3
                    return ("lam", tuple(ps), self.expr())
                break
        return self.expr()

    def primary(self):
        k, x = self.peek()
        if k == "num":
            self.i += 1
            if re.fullmatch(r"\d+", x):
                return ("lit", int(x), INT)
            return ("lit", float(x), FLOAT)
        if k == "str":
            self.i += 1
            return ("lit", re.sub(r"\\(.)", lambda m: _ESC.get(m.group(1), m.group(1)), x[1:-1]), STR)
        if x in ("true", "false") and k == "id":
            self.i += 1
            return ("lit", x == "true", BOOL)
        if self.at("("):
            self.take()
            e = self.expr()
            self.take(")")
            return e
        if self.at("["):
            self.take()
            xs = []
            while not self.at("]"):
                if xs:
                    self.take(",")
                xs.append(self.expr())
            self.take("]")
            return ("list", xs)
        if self.at("{"):
            self.take()
            kv = []
            while not self.at("}"):
                if kv:
                    self.take(",")
                a = self.expr()
                self.take(":")
                kv.append((a, self.expr()))
            self.take("}")
            return ("map", kv)
        n = self.ident()
        if self.at("("):
            self.take()
            args = []
            while not self.at(")"):
                if args:
                    self.take(",")
                args.append(self.arg())
            self.take(")")
            return ("call", n, args)
        return ("var", n)


@dataclass(frozen=True)
class Fn:
    name: str
    params: tuple
    ret: object
    body: tuple

    @property
    def signature(self):
        return f"({', '.join(fmt_type(t) for _, t in self.params)}) -> {fmt_type(self.ret)}"


def parse_fn(src: str) -> Fn:
    p = _Parser(src)
    f = p.fn()
    p.end()
    return f


def parse_expr(src: str):
    p = _Parser(src)
    e = p.expr()
    p.end()
    return e


# ---------------------------------------------------------------- 정적 분석

def walk(e):
    yield e
    k = e[0]
    subs = {"let": lambda: [e[2], e[3]], "if": lambda: list(e[1:]), "for": lambda: [e[2], e[3], e[5], e[6]],
            "bin": lambda: [e[2], e[3]], "not": lambda: [e[1]], "neg": lambda: [e[1]], "call": lambda: e[2],
            "lam": lambda: [e[2]], "list": lambda: e[1], "map": lambda: [x for kv in e[1] for x in kv]}.get(k, lambda: [])()
    for s in subs:
        yield from walk(s)


def calls(e) -> set:
    return {x[1] for x in walk(e) if x[0] == "call" and x[1] not in BUILTINS}


def canonical(f: Fn) -> str:
    """이름과 무관한 정규형(중복 판별용)."""
    def go(e, env):
        k = e[0]
        if k == "var":
            return f"${env.get(e[1], e[1])}"
        if k == "lit":
            return f"{e[2]}:{e[1]!r}"
        if k == "let":
            return f"let({go(e[2], env)},{go(e[3], {**env, e[1]: len(env)})})"
        if k == "lam":
            n = dict(env)
            for p in e[1]:
                n[p] = f"{len(n)}_{len(env)}"
            return f"lam{len(e[1])}({go(e[2], n)})"
        if k == "for":
            n = {**env, e[1]: f"i{len(env)}", e[4]: f"a{len(env)}"}
            return f"for({go(e[2], env)},{go(e[3], env)},{go(e[5], env)},{go(e[6], n)})"
        if k == "bin":
            a, b = go(e[2], env), go(e[3], env)
            return f"({a}{e[1]}{b})"
        if k == "call":
            return f"{'@self' if e[1] == f.name else e[1]}({','.join(go(a, env) for a in e[2])})"
        if k == "list":
            return "[" + ",".join(go(a, env) for a in e[1]) + "]"
        if k == "map":
            return "{" + ",".join(go(a, env) + ":" + go(b, env) for a, b in e[1]) + "}"
        return f"{k}({','.join(go(a, env) for a in e[1:])})"
    return f.signature + "=" + go(f.body, {p: f"p{i}" for i, (p, _) in enumerate(f.params)})


def fn_hash(f: Fn) -> str:
    return sha256(canonical(f))[:16]


L = lambda t: ("list", t)
A, B = TV(-1), TV(-2)
# 이름: (인자 타입들, 결과 타입). ("fn", 인자들, 결과) 는 람다.
BUILTINS = {
    "len": None, "min": None, "max": None, "abs": None,
    "get": None, "map": ([L(A), ("fn", (A,), B)], L(B)), "filter": ([L(A), ("fn", (A,), BOOL)], L(A)),
    "fold": ([L(A), B, ("fn", (B, A), B)], B), "range": None,
    "append": ([L(A), A], L(A)), "slice": None,
    "chars": ([STR], L(STR)), "join": ([L(STR), STR], STR), "split": ([STR, STR], L(STR)),
    "upper": ([STR], STR), "lower": ([STR], STR), "ord": ([STR], INT), "chr": ([INT], STR),
    "to_str": None, "to_int": None, "to_float": None, "floor": ([FLOAT], INT), "isqrt": ([INT], INT),
    "has": ([("map", A, B), A], BOOL), "lookup": ([("map", A, B), A, B], B), "put": ([("map", A, B), A, B], ("map", A, B)),
    "keys": ([("map", A, B)], L(A)), "values": ([("map", A, B)], L(B)),
}


class _Types:
    def __init__(self):
        self.s, self.n = {}, 0

    def new(self):
        self.n += 1
        return TV(self.n)

    def res(self, t):
        while isinstance(t, TV) and t in self.s:
            t = self.s[t]
        if isinstance(t, tuple):
            return (t[0],) + tuple(self.res(x) for x in t[1:])
        return t

    def occurs(self, v, t):
        t = self.res(t)
        return t == v or isinstance(t, tuple) and any(self.occurs(v, x) for x in t[1:])

    def unify(self, a, b, where=""):
        """b(실제)를 a(기대)에 맞춘다. int 는 float 자리에 쓸 수 있다. 맞춘 뒤의 타입을 돌려준다."""
        a, b = self.res(a), self.res(b)
        if a == b:
            return a
        if isinstance(a, TV) or isinstance(b, TV):
            v, t = (a, b) if isinstance(a, TV) else (b, a)
            if self.occurs(v, t):
                raise DslError("순환 타입", "dsl_type")
            self.s[v] = t
            return t
        if a == FLOAT and b == INT:
            return FLOAT
        if isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] and len(a) == len(b):
            return (a[0],) + tuple(self.unify(x, y, where) for x, y in zip(a[1:], b[1:]))
        raise DslError(f"타입 불일치{where}: {fmt_type(a)} 자리에 {fmt_type(b)}", "dsl_type")

    def inst(self, t, m):
        if isinstance(t, TV):
            return m.setdefault(t, self.new())
        if isinstance(t, tuple) and t[0] == "fn":
            return ("fn", tuple(self.inst(x, m) for x in t[1]), self.inst(t[2], m))
        if isinstance(t, tuple):
            return (t[0],) + tuple(self.inst(x, m) for x in t[1:])
        return t


def check_fn(f: Fn, funcs: dict) -> None:
    """funcs: 이름→Fn(의존 능력). 재귀 호출은 자기 서명으로 검사한다."""
    ty = _Types()
    t = infer(f.body, dict(f.params), {**funcs, f.name: f}, ty)
    ty.unify(f.ret, t, " (결과)")


def infer(e, env, funcs, ty: _Types):
    k = e[0]
    go = lambda x, en=env: infer(x, en, funcs, ty)
    if k == "lit":
        return e[2]
    if k == "var":
        if e[1] not in env:
            raise DslError(f"정의되지 않은 이름: {e[1]}", "dsl_type")
        return env[e[1]]
    if k == "let":
        return go(e[3], {**env, e[1]: go(e[2])})
    if k == "if":
        ty.unify(BOOL, go(e[1]), " (if 조건)")
        a, b = ty.res(go(e[2])), ty.res(go(e[3]))
        return ty.unify(b, a, " (if 갈래)") if b == FLOAT else ty.unify(a, b, " (if 갈래)")
    if k == "for":
        ty.unify(INT, go(e[2]), " (range)")
        ty.unify(INT, go(e[3]), " (range)")
        at = go(e[5])
        t = go(e[6], {**env, e[1]: INT, e[4]: at})
        if ty.res(at) == INT and ty.res(t) == FLOAT:
            at = FLOAT
            t = go(e[6], {**env, e[1]: INT, e[4]: at})
        return ty.unify(at, t, " (for 누적)")
    if k == "not":
        ty.unify(BOOL, go(e[1]), " (not)")
        return BOOL
    if k == "neg":
        return _num(ty, go(e[1]), "-")
    if k == "list":
        t = ty.new()
        for x in e[1]:
            xt = go(x)
            t = xt if ty.res(t) == INT and ty.res(xt) == FLOAT else ty.unify(t, xt, " (목록 원소)")
        return ("list", t)
    if k == "map":
        kt, vt = ty.new(), ty.new()
        for a, b in e[1]:
            ty.unify(kt, go(a), " (map 키)")
            vt = ty.unify(vt, go(b), " (map 값)")
        if isinstance(ty.res(kt), tuple) or ty.res(kt) == FLOAT:
            raise DslError("map 키는 int·str·bool 이어야 합니다", "dsl_type")
        return ("map", kt, vt)
    if k == "bin":
        op, a, b = e[1], ty.res(go(e[2])), ty.res(go(e[3]))
        if op in ("and", "or"):
            ty.unify(BOOL, a, f" ({op})")
            ty.unify(BOOL, b, f" ({op})")
            return BOOL
        if op in ("==", "!="):
            if FLOAT in (a, b):
                _num(ty, a, op), _num(ty, b, op)
            else:
                ty.unify(a, b, f" ({op})")
            return BOOL
        if op in ("<", "<=", ">", ">="):
            if STR in (a, b):
                ty.unify(STR, a), ty.unify(STR, b)
            else:
                _num(ty, a, op), _num(ty, b, op)
            return BOOL
        if op == "+" and (STR in (a, b) or isinstance(a, tuple) or isinstance(b, tuple)):
            t = ty.unify(a, b, " (+)")
            if isinstance(t, tuple) and t[0] == "map":
                raise DslError("map 은 + 로 합칠 수 없습니다", "dsl_type")
            return t
        a, b = _num(ty, a, op), _num(ty, b, op)
        if op == "/":
            return FLOAT
        if op in ("//", "%"):
            ty.unify(INT, a, f" ({op})"), ty.unify(INT, b, f" ({op})")
            return INT
        return FLOAT if FLOAT in (a, b) else INT
    if k == "lam":
        raise DslError("람다는 map·filter·fold 의 인자로만 쓸 수 있습니다", "dsl_type")
    # call
    name, args = e[1], e[2]
    if name in BUILTINS:
        spec = BUILTINS[name]
        if spec is None:
            return _special(name, [go(a) if a[0] != "lam" else ("fn",) for a in args], ty)
        pts, rt = spec
        m = {}
        pts, rt = [ty.inst(p, m) for p in pts], ty.inst(rt, m)
    elif name in funcs:
        f = funcs[name]
        pts, rt = [t for _, t in f.params], f.ret
    else:
        raise DslError(f"알 수 없는 함수: {name}", "dsl_unknown_function", name=name)
    if len(args) != len(pts):
        raise DslError(f"{name}: 인자 {len(pts)}개가 필요합니다({len(args)}개 받음)", "dsl_type")
    for i, (a, p) in enumerate(zip(args, pts)):
        if isinstance(p, tuple) and p[0] == "fn":
            if a[0] != "lam" or len(a[1]) != len(p[1]):
                raise DslError(f"{name}: {i+1}번째 인자는 {len(p[1])}개 인자를 받는 람다여야 합니다", "dsl_type")
            got = go(a[2], {**env, **dict(zip(a[1], p[1]))})
            if name == "fold" and ty.res(p[2]) == INT and ty.res(got) == FLOAT:
                # 정수 초깃값에 실수를 누적: 누적 타입을 실수로 넓혀 다시 검사
                got = go(a[2], {**env, a[1][0]: FLOAT, a[1][1]: p[1][1]})
                ty.unify(FLOAT, got, " (fold)")
                return FLOAT
            ty.unify(p[2], got, f" ({name} 람다)")
        elif a[0] == "lam":
            raise DslError(f"{name}: {i+1}번째 인자에 람다를 쓸 수 없습니다", "dsl_type")
        else:
            ty.unify(p, go(a), f" ({name} {i+1}번째 인자)")
    return rt


def _num(ty, t, op):
    t = ty.res(t)
    if isinstance(t, TV):
        ty.unify(INT, t)
        return INT
    if t not in (INT, FLOAT):
        raise DslError(f"{op}: 수가 필요한데 {fmt_type(t)} 입니다", "dsl_type")
    return t


def _special(name, ts, ty):
    ts = [ty.res(t) for t in ts]
    if ("fn",) in ts:
        raise DslError(f"{name}: 람다를 쓸 수 없습니다", "dsl_type")

    def n(*allowed):
        if len(ts) not in allowed:
            raise DslError(f"{name}: 인자 수가 맞지 않습니다", "dsl_type")
    if name == "len":
        n(1)
        if ts[0] != STR and not isinstance(ts[0], tuple):
            ty.unify(("list", ty.new()), ts[0], " (len)")
        return INT
    if name in ("min", "max"):
        n(2)
        a, b = _num(ty, ts[0], name), _num(ty, ts[1], name)
        return FLOAT if FLOAT in (a, b) else INT
    if name == "abs":
        n(1)
        return _num(ty, ts[0], name)
    if name == "get":
        n(2)
        if isinstance(ts[0], tuple) and ts[0][0] == "map":
            ty.unify(ts[0][1], ts[1], " (map 키)")
            return ts[0][2]
        ty.unify(INT, ts[1], " (색인)")
        if ts[0] == STR:
            return STR
        t = ty.new()
        ty.unify(("list", t), ts[0], " (색인)")
        return t
    if name == "slice":
        n(3)
        ty.unify(INT, ts[1], " (slice)"), ty.unify(INT, ts[2], " (slice)")
        if ts[0] != STR:
            ty.unify(("list", ty.new()), ts[0], " (slice)")
        return ts[0]
    if name == "range":
        n(1, 2)
        for t in ts:
            ty.unify(INT, t, " (range)")
        return ("list", INT)
    n(1)
    if name == "to_str":
        if isinstance(ts[0], tuple):
            raise DslError("to_str: 목록·map 은 바꿀 수 없습니다", "dsl_type")
        return STR
    if name == "to_float":
        _num(ty, ts[0], name)
        return FLOAT
    if ts[0] != STR:  # to_int
        _num(ty, ts[0], name)
    return INT


# ---------------------------------------------------------------- 해석기

@dataclass
class ExecLimits:
    max_steps: int = 200_000
    max_depth: int = 128
    max_size: int = 100_000
    max_loop: int = 100_000
    max_seconds: float = 2.0


class Interp:
    def __init__(self, funcs: dict, limits: ExecLimits | None = None):
        self.f, self.lim = funcs, limits or ExecLimits()
        self.steps, self.depth, self.t0 = 0, 0, time.monotonic()

    def call(self, name, args):
        f = self.f.get(name)
        if f is None:
            raise DslError(f"알 수 없는 함수: {name}", "dsl_unknown_function", name=name)
        if len(args) != len(f.params):
            raise DslError(f"{name}: 인자 {len(f.params)}개가 필요합니다", "dsl_type")
        self.depth += 1
        if self.depth > self.lim.max_depth:
            raise LimitExceeded("recursion_limit", "재귀 깊이 제한을 넘었습니다")
        try:
            v = self.ev(f.body, {p: a for (p, _), a in zip(f.params, args)})
            return float(v) if f.ret == FLOAT and type(v) is int else v
        finally:
            self.depth -= 1

    def tick(self, n=1):
        self.steps += n
        if self.steps > self.lim.max_steps:
            raise LimitExceeded("step_limit", "실행 걸음 수 제한을 넘었습니다")
        if self.steps & 0x3FF < n and time.monotonic() - self.t0 > self.lim.max_seconds:
            raise LimitExceeded("time_limit", "실행 시간 제한을 넘었습니다")

    def size(self, v):
        if isinstance(v, (list, str, dict)) and len(v) > self.lim.max_size:
            raise LimitExceeded("size_limit", "값의 크기 제한을 넘었습니다")
        if type(v) is int and v.bit_length() > 12_000:
            raise LimitExceeded("number_limit", "수의 크기 제한을 넘었습니다")
        return v

    def ev(self, e, env):
        self.tick()
        k = e[0]
        if k == "lit":
            return e[1]
        if k == "var":
            if e[1] not in env:
                raise DslError(f"정의되지 않은 이름: {e[1]}", "dsl_type")
            return env[e[1]]
        if k == "bin":
            return self.bin(e, env)
        if k == "call":
            return self.builtin(e[1], e[2], env) if e[1] in BUILTINS else self.call(e[1], [self.ev(a, env) for a in e[2]])
        if k == "if":
            return self.ev(e[2] if self.ev(e[1], env) else e[3], env)
        if k == "let":
            return self.ev(e[3], {**env, e[1]: self.ev(e[2], env)})
        if k == "for":
            lo, hi, acc = self.ev(e[2], env), self.ev(e[3], env), self.ev(e[5], env)
            if hi - lo > self.lim.max_loop:
                raise LimitExceeded("loop_limit", "반복 횟수 제한을 넘었습니다")
            for i in range(lo, hi):
                acc = self.ev(e[6], {**env, e[1]: i, e[4]: acc})
            return acc
        if k == "list":
            return [self.ev(x, env) for x in e[1]]
        if k == "map":
            return {self.ev(a, env): self.ev(b, env) for a, b in e[1]}
        if k == "not":
            return not self.ev(e[1], env)
        if k == "neg":
            return -self.ev(e[1], env)
        raise DslError("람다를 여기서 쓸 수 없습니다", "dsl_type")

    def bin(self, e, env):
        op = e[1]
        a = self.ev(e[2], env)
        if op == "and":
            return bool(a) and bool(self.ev(e[3], env))
        if op == "or":
            return bool(a) or bool(self.ev(e[3], env))
        b = self.ev(e[3], env)
        try:
            if op == "+":
                if isinstance(a, (list, str)):
                    self.tick((len(a) + len(b)) // 16)
                return self.size(a + b)
            if op == "-":
                return a - b
            if op == "*":
                if not isinstance(a, (int, float)) or not isinstance(b, (int, float)):
                    raise TypeError("*")
                return self.size(a * b)
            if op == "/":
                return a / b
            if op == "//":
                return a // b
            if op == "%":
                return a % b
            if op == "==":
                return a == b
            if op == "!=":
                return a != b
            return {"<": a.__lt__, "<=": a.__le__, ">": a.__gt__, ">=": a.__ge__}[op](b) if type(a) is type(b) else {
                "<": lambda: a < b, "<=": lambda: a <= b, ">": lambda: a > b, ">=": lambda: a >= b}[op]()
        except ZeroDivisionError:
            raise DslRuntimeError("0 으로 나눌 수 없습니다")
        except OverflowError:
            raise DslRuntimeError("수가 너무 큽니다")
        except TypeError:
            raise DslRuntimeError(f"{op}: 타입이 맞지 않습니다")

    def lam(self, l, env):
        if l[0] != "lam":
            raise DslError("람다가 필요합니다", "dsl_type")
        ps, body = l[1], l[2]
        return lambda *a: self.ev(body, {**env, **dict(zip(ps, a))})

    def builtin(self, n, args, env):
        if n in ("map", "filter", "fold"):
            xs = self.ev(args[0], env)
            if n == "fold":
                acc, f = self.ev(args[1], env), self.lam(args[2], env)
                for x in xs:
                    acc = f(acc, x)
                return acc
            f = self.lam(args[1], env)
            return [f(x) for x in xs] if n == "map" else [x for x in xs if f(x)]
        a = [self.ev(x, env) for x in args]
        try:
            return self.size(self._bi(n, a))
        except (IndexError, KeyError):
            raise DslRuntimeError(f"{n}: 범위를 벗어난 접근")
        except (ValueError, TypeError, OverflowError) as x:
            raise DslRuntimeError(f"{n}: {x}")

    def _bi(self, n, a):
        x = a[0]
        if n == "len":
            return len(x)
        if n == "min":
            return x if x <= a[1] else a[1]
        if n == "max":
            return x if x >= a[1] else a[1]
        if n == "abs":
            return abs(x)
        if n == "get":
            if not isinstance(x, dict) and a[1] < 0:
                raise IndexError
            return x[a[1]]
        if n == "append":
            self.tick(len(x) // 16)
            return x + [a[1]]
        if n == "slice":
            return x[max(0, a[1]):max(0, a[2])]
        if n == "range":
            lo, hi = (0, x) if len(a) == 1 else (x, a[1])
            if hi - lo > self.lim.max_size:
                raise LimitExceeded("size_limit", "range 크기 제한을 넘었습니다")
            self.tick(max(0, hi - lo) // 16)
            return list(range(lo, hi))
        if n == "chars":
            return list(x)
        if n == "join":
            return a[1].join(x)
        if n == "split":
            return x.split(a[1]) if a[1] else list(x)
        if n in ("upper", "lower"):
            return getattr(x, n)()
        if n in ("ord", "chr"):
            return ord(x) if n == "ord" else chr(x)
        if n == "to_str":
            return ("true" if x else "false") if isinstance(x, bool) else str(x)
        if n == "to_int":
            return int(x)
        if n == "to_float":
            return float(x)
        if n == "floor":
            return math.floor(x)
        if n == "isqrt":
            return math.isqrt(x)
        if n == "has":
            return a[1] in x
        if n == "lookup":
            return x.get(a[1], a[2])
        if n == "put":
            self.tick(len(x) // 16)
            return {**x, a[1]: a[2]}
        if n == "keys":
            return list(x)
        return list(x.values())


def value_ok(v, t) -> bool:
    """JSON 값이 DSL 타입에 맞는지."""
    if t == INT:
        return type(v) is int
    if t == FLOAT:
        return type(v) in (int, float) and math.isfinite(v)
    if t == BOOL:
        return type(v) is bool
    if t == STR:
        return isinstance(v, str)
    if isinstance(t, TV):
        return True
    if t[0] == "list":
        return isinstance(v, list) and all(value_ok(x, t[1]) for x in v)
    return isinstance(v, dict) and all(value_ok(k, t[1]) and value_ok(x, t[2]) for k, x in v.items())


def to_json(v):
    """map 의 비문자열 키를 JSON 에서 표현할 수 있게 쌍 목록으로 바꾼다."""
    if isinstance(v, dict):
        if all(isinstance(k, str) for k in v):
            return {k: to_json(x) for k, x in v.items()}
        return {"$map": [[k, to_json(x)] for k, x in v.items()]}
    if isinstance(v, list):
        return [to_json(x) for x in v]
    return v


def from_json(v):
    if isinstance(v, dict):
        if set(v) == {"$map"}:
            return {k: from_json(x) for k, x in v["$map"]}
        return {k: from_json(x) for k, x in v.items()}
    if isinstance(v, list):
        return [from_json(x) for x in v]
    return v


def fmt_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    if isinstance(v, list):
        return "[" + ", ".join(fmt_value(x) for x in v) + "]"
    if isinstance(v, dict):
        return "{" + ", ".join(f"{fmt_value(k)}: {fmt_value(x)}" for k, x in v.items()) + "}"
    return str(v)


def run(fn_name: str, args: list, funcs: dict, limits=None):
    """능력 실행. (결과, 걸음 수)."""
    f = funcs.get(fn_name)
    if f is None:
        raise DslError(f"알 수 없는 함수: {fn_name}", "dsl_unknown_function", name=fn_name)
    if len(args) != len(f.params) or not all(value_ok(a, t) for a, (_, t) in zip(args, f.params)):
        raise DslError(f"{fn_name}{f.signature}: 입력이 타입에 맞지 않습니다", "dsl_type")
    it = Interp(funcs, limits)
    return it.call(fn_name, args), it.steps


def run_expr(src_or_ast, funcs: dict, limits=None):
    e = parse_expr(src_or_ast) if isinstance(src_or_ast, str) else src_or_ast
    ty = _Types()
    t = infer(e, {}, funcs, ty)
    it = Interp(funcs, limits)
    return it.ev(e, {}), it.steps, fmt_type(ty.res(t))
