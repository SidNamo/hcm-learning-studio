"""Datalog 부분집합: 파서, 안전성·층화 검사, 전방(semi-naive) 추론, 증명 트리.

문법: rel(a,b).  h(X,Z) :- p(X,Y), not q(Y,Z), D = X + 1, X < Y.  :- p(X,Y), q(X,Y).
함수 기호는 금지한다. 변수는 ASCII 대문자 또는 `_` 로 시작한다.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from fractions import Fraction

from .errors import HcmError, LimitExceeded
from .util import cjson, enc, norm_num, sha256

MAX_SOURCE = 20_000


class DatalogError(HcmError):
    def __init__(self, message, code="datalog_syntax", **d):
        super().__init__(code, message, 400, **d)


@dataclass(frozen=True)
class Var:
    name: str

    def __repr__(self):
        return self.name


@dataclass(frozen=True)
class Atom:
    pred: str
    args: tuple
    neg: bool = False


@dataclass(frozen=True)
class Cmp:
    op: str
    left: object
    right: object


@dataclass(frozen=True)
class Rule:
    head: Atom | None  # None 이면 금지 제약(denial)
    body: tuple
    id: str = ""


_TOK = re.compile(
    r"""\s*(?:(?P<comment>%[^\n]*)|(?P<num>\d+(?:\.\d+)?)|(?P<str>"(?:[^"\\]|\\.)*")|(?P<op>:-|\?-|!=|<=|>=|[<>=+\-*/(),.?])|(?P<id>[^\W\d][\w']*))""",
    re.X,
)


def tokenize(src: str):
    if len(src) > MAX_SOURCE:
        raise DatalogError("입력이 너무 깁니다", "too_long")
    out, i, src = [], 0, src.rstrip()
    while i < len(src):
        m = _TOK.match(src, i)
        if not m or m.end() == i:
            raise DatalogError(f"해석할 수 없는 문자: {src[i:i+12]!r}")
        i = m.end()
        k = m.lastgroup
        if k == "comment":
            continue
        out.append((k, m.group(k)))
    return out


def is_var(name: str) -> bool:
    return name[0] == "_" or ("A" <= name[0] <= "Z")


class _P:
    def __init__(self, src):
        self.t, self.i, self.anon = tokenize(src), 0, 0

    def peek(self, k=0):
        return self.t[self.i + k] if self.i + k < len(self.t) else (None, None)

    def take(self, v=None):
        k, x = self.peek()
        if k is None or (v is not None and x != v):
            raise DatalogError(f"{v or '토큰'} 이(가) 필요한 자리에 {x!r} 이(가) 있습니다")
        self.i += 1
        return k, x

    def at(self, v):
        k, x = self.peek()
        return k != "str" and x == v

    def term(self):
        k, x = self.peek()
        if x == "-" and self.peek(1)[0] == "num":
            self.take()
            return -self.term()
        self.take()
        if k == "num":
            return norm_num(Fraction(x))
        if k == "str":
            return re.sub(r"\\(.)", r"\1", x[1:-1])
        if k == "id":
            if self.at("("):
                raise DatalogError(f"함수 기호는 쓸 수 없습니다: {x}(…)", "function_symbol")
            if x == "_":
                self.anon += 1
                return Var(f"_{self.anon}")
            return Var(x) if is_var(x) else x
        raise DatalogError(f"항이 필요한 자리에 {x!r} 이(가) 있습니다")

    def arg(self):
        """원자 인자. 3/4 같은 유리수 상수를 허용한다."""
        v = self.term()
        if isinstance(v, (int, Fraction)) and self.at("/") and self.peek(1)[0] == "num":
            self.take()
            d = self.term()
            if d == 0:
                raise DatalogError("분모가 0 입니다")
            v = norm_num(Fraction(v) / d)
        return v

    def atom(self, neg=False):
        k, name = self.take()
        if k != "id" or is_var(name):
            raise DatalogError(f"술어 이름이 필요합니다: {name!r}")
        self.take("(")
        args = [self.arg()]
        while self.at(","):
            self.take()
            args.append(self.arg())
        self.take(")")
        return Atom(name, tuple(args), neg)

    def expr(self):
        v = self.mul()
        while self.at("+") or self.at("-"):
            _, op = self.take()
            v = (op, v, self.mul())
        return v

    def mul(self):
        v = self.fac()
        while self.at("*") or self.at("/") or self.at("mod"):
            _, op = self.take()
            v = (op, v, self.fac())
        return v

    def fac(self):
        if self.at("("):
            self.take()
            v = self.expr()
            self.take(")")
            return v
        return self.term()

    def literal(self):
        if self.at("not"):
            self.take()
            return self.atom(True)
        k, x = self.peek()
        if k == "id" and not is_var(x) and self.peek(1) == ("op", "("):
            return self.atom()
        left = self.expr()
        k, op = self.take()
        if op not in ("=", "!=", "<", "<=", ">", ">="):
            raise DatalogError(f"비교 연산자가 필요합니다: {op!r}")
        return Cmp(op, left, self.expr())

    def body(self):
        out = [self.literal()]
        while self.at(","):
            self.take()
            out.append(self.literal())
        return tuple(out)

    def clause(self):
        if self.at(":-"):
            self.take()
            r = Rule(None, self.body())
        else:
            h = self.atom()
            b = ()
            if self.at(":-"):
                self.take()
                b = self.body()
            r = Rule(h, b)
        self.take(".")
        return r


def parse_program(src: str) -> list[Rule]:
    p, out = _P(src), []
    while p.peek()[0] is not None:
        out.append(p.clause())
    for r in out:
        check_safe(r)
    return out


def parse_rule(src: str) -> Rule:
    s = src.strip()
    rs = parse_program(s if s.endswith(".") else s + ".")
    if len(rs) != 1:
        raise DatalogError("규칙 하나만 입력하세요")
    return rs[0]


def parse_fact(src: str) -> Atom:
    r = parse_rule(src)
    if r.body or r.head is None or any(isinstance(a, Var) for a in r.head.args):
        raise DatalogError("변수 없는 사실이 필요합니다")
    return r.head


def parse_query(src: str) -> tuple:
    """`?- p(X,Y), q(Y).` 또는 `p(X,b)?` 형식의 질의를 본문 리터럴로."""
    s = src.strip()
    if s.startswith("?-"):
        s = s[2:]
    s = s.strip().rstrip("?.").strip()
    p = _P(s)
    b = p.body()
    if p.peek()[0] is not None:
        raise DatalogError(f"질의 뒤에 남은 입력: {p.peek()[1]!r}")
    check_safe(Rule(None, b))
    return b


def expr_vars(e):
    if isinstance(e, Var):
        return {e}
    if isinstance(e, tuple):
        return expr_vars(e[1]) | expr_vars(e[2])
    return set()


def lit_vars(l):
    if isinstance(l, Atom):
        return {a for a in l.args if isinstance(a, Var)}
    return expr_vars(l.left) | expr_vars(l.right)


def check_safe(r: Rule):
    """범위 제한: 머리·부정·비교의 변수는 양의 리터럴이나 `V = 식` 으로 묶여야 한다."""
    bound = set()
    for l in r.body:
        if isinstance(l, Atom) and not l.neg:
            bound |= lit_vars(l)
    changed = True
    while changed:
        changed = False
        for l in r.body:
            if isinstance(l, Cmp) and l.op == "=":
                for a, b in ((l.left, l.right), (l.right, l.left)):
                    if isinstance(a, Var) and a not in bound and expr_vars(b) <= bound:
                        bound.add(a)
                        changed = True
    need = set() if r.head is None else lit_vars(r.head)
    for l in r.body:
        if isinstance(l, Cmp):
            need |= lit_vars(l)
        elif l.neg:
            need |= {v for v in lit_vars(l) if not v.name.startswith("_")}
    if need - bound:
        raise DatalogError(f"묶이지 않은 변수: {', '.join(sorted(v.name for v in need - bound))}", "unsafe_rule")


def fmt_term(t) -> str:
    if isinstance(t, Var):
        return "_" if re.fullmatch(r"_\d+", t.name) else t.name
    if isinstance(t, tuple):
        return f"({fmt_term(t[1])} {t[0]} {fmt_term(t[2])})"
    if isinstance(t, Fraction):
        return f"({t.numerator} / {t.denominator})"
    if isinstance(t, int):
        return str(t)
    if re.fullmatch(r"[^\W\d][\w']*", t) and not is_var(t) and t not in ("not", "mod"):
        return t
    return '"' + t.replace("\\", "\\\\").replace('"', '\\"') + '"'


def fmt_lit(l) -> str:
    if isinstance(l, Cmp):
        def side(e):
            s = fmt_term(e)
            return s[1:-1] if isinstance(e, tuple) else s
        return f"{side(l.left)} {l.op} {side(l.right)}"
    return ("not " if l.neg else "") + f"{l.pred}({', '.join(fmt_arg(a) for a in l.args)})"


def fmt_arg(a) -> str:
    return f"{a.numerator}/{a.denominator}" if isinstance(a, Fraction) else fmt_term(a)


def fmt_rule(r: Rule) -> str:
    h = fmt_lit(r.head) if r.head else ""
    if not r.body:
        return h + "."
    return (h + " " if h else "") + ":- " + ", ".join(fmt_lit(l) for l in r.body) + "."


def canonical_rule(r: Rule) -> str:
    """변수 이름과 본문 순서에 무관한 정규형(중복 판별용)."""
    def rename(body):
        m = {}

        def go(t):
            if isinstance(t, Var):
                return Var(m.setdefault(t, f"V{len(m)}"))
            if isinstance(t, tuple):
                return (t[0], go(t[1]), go(t[2]))
            return t
        h = Atom(r.head.pred, tuple(go(a) for a in r.head.args)) if r.head else None
        nb = [Atom(l.pred, tuple(go(a) for a in l.args), l.neg) if isinstance(l, Atom)
              else Cmp(l.op, go(l.left), go(l.right)) for l in body]
        return (fmt_lit(h) if h else "") + ":-" + ",".join(fmt_lit(x) for x in nb)
    from itertools import permutations
    if len(r.body) <= 5:
        return min(rename(p) for p in permutations(r.body))
    return rename(sorted(r.body, key=lambda l: re.sub(r"\b[A-Z_]\w*", "V", fmt_lit(l))))


def rule_id(r: Rule) -> str:
    return "r" + sha256(canonical_rule(r))[:12]


def stratify(rules) -> dict:
    """술어→층 번호. 부정이 재귀에 걸리면 오류."""
    preds = {r.head.pred for r in rules if r.head}
    s = {p: 0 for p in preds}
    for _ in range(len(preds) + 1):
        changed = False
        for r in rules:
            if not r.head:
                continue
            for l in r.body:
                if isinstance(l, Atom) and l.pred in s:
                    need = s[l.pred] + (1 if l.neg else 0)
                    if s[r.head.pred] < need:
                        s[r.head.pred] = need
                        changed = True
        if not changed:
            return s
    raise DatalogError("층화되지 않은 부정(부정을 거친 순환)이 있습니다", "not_stratified")


def relevant_rules(rules, preds) -> list:
    """질의 술어에서 도달 가능한 규칙만 고른다."""
    by = {}
    for r in rules:
        if r.head:
            by.setdefault(r.head.pred, []).append(r)
    seen, todo, out = set(), list(preds), []
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.add(p)
        for r in by.get(p, ()):
            out.append(r)
            todo += [l.pred for l in r.body if isinstance(l, Atom)]
    return out


# ---------------------------------------------------------------- 평가 공통

@dataclass
class Limits:
    max_depth: int = 32
    max_rows: int = 10_000
    max_seconds: float = 2.0


class Budget:
    def __init__(self, lim: Limits):
        self.lim, self.t0, self.n, self.rows = lim, time.monotonic(), 0, 0

    def tick(self):
        self.n += 1
        if self.n & 0xFF == 0 and time.monotonic() - self.t0 > self.lim.max_seconds:
            raise LimitExceeded("time_limit", f"시간 제한 {self.lim.max_seconds}초를 넘었습니다")

    def row(self):
        self.rows += 1
        if self.rows > self.lim.max_rows:
            raise LimitExceeded("row_limit", f"결과 행 제한 {self.lim.max_rows}을 넘었습니다")


def ev(e, b):
    if isinstance(e, Var):
        return b[e]
    if not isinstance(e, tuple):
        return e
    x, y = ev(e[1], b), ev(e[2], b)
    if isinstance(x, str) or isinstance(y, str):
        raise TypeError("문자열 산술")
    op = e[0]
    if op == "+":
        v = x + y
    elif op == "-":
        v = x - y
    elif op == "*":
        v = x * y
    elif op == "/":
        v = Fraction(x) / Fraction(y)
    else:
        v = x % y
    v = norm_num(v)
    if max(abs(v.numerator), v.denominator).bit_length() > 4096:
        raise LimitExceeded("number_limit", "수의 크기 제한을 넘었습니다")
    return v


def eval_cmp(l: Cmp, b: dict):
    """새 바인딩 dict 또는 None. 산술 불능(0 나눗셈·형 불일치)은 거짓으로 본다."""
    if l.op == "=":
        for a, e in ((l.left, l.right), (l.right, l.left)):
            if isinstance(a, Var) and a not in b:
                try:
                    return {**b, a: ev(e, b)}
                except (TypeError, ZeroDivisionError):
                    return None
    try:
        x, y = ev(l.left, b), ev(l.right, b)
        if l.op == "=":
            ok = x == y
        elif l.op == "!=":
            ok = x != y
        else:
            ok = {"<": lambda: x < y, "<=": lambda: x <= y, ">": lambda: x > y, ">=": lambda: x >= y}[l.op]()
    except (TypeError, ZeroDivisionError):
        return None
    return b if ok else None


def ready(l, bound: set) -> bool:
    if isinstance(l, Atom):
        return not l.neg or all(v in bound for v in lit_vars(l) if not v.name.startswith("_"))
    lv, rv = expr_vars(l.left), expr_vars(l.right)
    if lv | rv <= bound:
        return True
    return l.op == "=" and ((isinstance(l.left, Var) and rv <= bound) or (isinstance(l.right, Var) and lv <= bound))


def order_body(body, bound=(), first=None, join_order="greedy", size=lambda p: 0):
    """결합 순서. greedy: 비교·부정 우선, 그다음 묶인 인자가 많은 원자. textual: 적힌 순서."""
    bound, rest, out = set(bound), list(body), []
    if first is not None:
        rest.remove(first)
        out.append(first)
        bound |= lit_vars(first)
    while rest:
        cand = [l for l in rest if ready(l, bound)]
        if not cand:
            raise DatalogError("평가할 수 없는 본문입니다", "unsafe_rule")
        filt = [l for l in cand if not (isinstance(l, Atom) and not l.neg)]
        if filt:
            l = filt[0]
        elif join_order == "textual":
            l = cand[0]
        else:
            l = max(cand, key=lambda a: (sum(1 for x in a.args if not isinstance(x, Var) or x in bound), -size(a.pred)))
        rest.remove(l)
        out.append(l)
        bound |= lit_vars(l)
    return out


def match(args, tup, b):
    """원자 인자와 튜플의 단일화."""
    if len(args) != len(tup):
        return None
    nb = None
    for a, v in zip(args, tup):
        if isinstance(a, Var):
            cur = (nb or b).get(a, None)
            if cur is None:
                if nb is None:
                    nb = dict(b)
                nb[a] = v
            elif cur != v or type(cur) is not type(v) and isinstance(cur, str) != isinstance(v, str):
                return None
        elif a != v:
            return None
    return nb if nb is not None else b


class Rel:
    """튜플 집합 + 필요할 때 만드는 해시 색인."""

    def __init__(self):
        self.rows, self.idx = {}, {}

    def add(self, t):
        if t in self.rows:
            return False
        self.rows[t] = None
        for pos, ix in self.idx.items():
            if len(t) > pos[-1]:
                ix.setdefault(tuple(t[p] for p in pos), []).append(t)
        return True

    def lookup(self, args, b):
        pos, key = [], []
        for i, a in enumerate(args):
            if isinstance(a, Var):
                if a in b:
                    pos.append(i)
                    key.append(b[a])
            else:
                pos.append(i)
                key.append(a)
        if not pos:
            return list(self.rows)
        pos = tuple(pos)
        if len(pos) == len(args):
            t = tuple(key)
            return [t] if t in self.rows else []
        ix = self.idx.get(pos)
        if ix is None:
            ix = self.idx[pos] = {}
            for t in self.rows:
                if len(t) > pos[-1]:
                    ix.setdefault(tuple(t[p] for p in pos), []).append(t)
        return list(ix.get(tuple(key), ()))


@dataclass
class Model:
    """평가 결과. prov[(pred,t)] = (근거 id, [자식 사실], 깊이)."""
    rels: dict = field(default_factory=dict)
    prov: dict = field(default_factory=dict)
    truncated: str | None = None
    rounds: int = 0
    ops: int = 0

    def rel(self, p) -> Rel:
        r = self.rels.get(p)
        if r is None:
            r = self.rels[p] = Rel()
        return r


def join(body, model: Model, budget: Budget, b=None, delta=None):
    """정렬된 본문을 결합해 (바인딩, 사용한 사실 목록)을 만든다. delta 는 첫 리터럴의 튜플 목록."""
    def go(i, b, used):
        budget.tick()
        if i == len(body):
            yield b, used
            return
        l = body[i]
        if isinstance(l, Cmp):
            nb = eval_cmp(l, b)
            if nb is not None:
                yield from go(i + 1, nb, used)
        elif l.neg:
            rel = model.rels.get(l.pred)
            if rel is None or not any(match(l.args, t, b) is not None for t in rel.lookup(l.args, b)):
                yield from go(i + 1, b, used + [("not", l.pred, tuple(b.get(a, a) if isinstance(a, Var) else a for a in l.args))])
        else:
            rows = delta if i == 0 and delta is not None else (
                model.rels[l.pred].lookup(l.args, b) if l.pred in model.rels else ())
            for t in rows:
                nb = match(l.args, t, b)
                if nb is not None:
                    yield from go(i + 1, nb, used + [(l.pred, t)])
    yield from go(0, b or {}, [])


def subst(args, b):
    return tuple(b[a] if isinstance(a, Var) else a for a in args)


def child_depth(model, used):
    return max((model.prov[u][2] for u in used if len(u) == 2), default=0)


def forward(facts, rules, limits: Limits | None = None, join_order="greedy") -> Model:
    """facts: (pred, tuple, fact_id) 목록. 층별 semi-naive 고정점."""
    lim = limits or Limits()
    m, bud = Model(), Budget(lim)
    for pred, t, fid in facts:
        if m.rel(pred).add(t):
            m.prov[(pred, t)] = (fid, [], 0)
    size = lambda p: len(m.rels[p].rows) if p in m.rels else 0
    rules = [r for r in rules if r.head]
    strata = stratify(rules)
    for r in rules:
        if not r.body and m.rel(r.head.pred).add(r.head.args):
            m.prov[(r.head.pred, r.head.args)] = (r.id or rule_id(r), [], 0)

    def derive(r, b, used, out):
        t = subst(r.head.args, b)
        key = (r.head.pred, t)
        if key in m.prov or key in out:
            return
        d = child_depth(m, used) + 1
        if d > lim.max_depth:
            m.truncated = "depth_limit"
            return
        bud.row()
        out[key] = (r.id or rule_id(r), used, d)

    for level in sorted(set(strata.values())):
        rs = [r for r in rules if r.body and strata[r.head.pred] == level]
        new: dict = {}
        for r in rs:
            for b, used in join(order_body(r.body, join_order=join_order, size=size), m, bud):
                derive(r, b, used, new)
        while new:
            m.rounds += 1
            delta = {}
            for (p, t), pv in new.items():
                m.rel(p).add(t)
                m.prov[(p, t)] = pv
                delta.setdefault(p, []).append(t)
            new = {}
            for r in rs:
                for l in r.body:
                    if isinstance(l, Atom) and not l.neg and l.pred in delta:
                        for b, used in join(order_body(r.body, first=l, join_order=join_order, size=size), m, bud, delta=delta[l.pred]):
                            derive(r, b, used, new)
    m.ops = bud.n
    return m


def proof_tree(m: Model, key, _depth=0):
    """증명 트리(JSON). 공유 부분증명도 펼치되 깊이 제한이 있어 유한하다."""
    if key[0] == "not":
        return {"absent": f"{key[1]}({', '.join(fmt_arg(a) for a in key[2])})", "assumption": f"닫힌 세계: {key[1]}"}
    rid, kids, _ = m.prov[key]
    n = {"fact": f"{key[0]}({', '.join(fmt_arg(a) for a in key[1])})"}
    if kids:
        n["rule"] = rid
        n["because"] = [proof_tree(m, k, _depth + 1) for k in kids]
    else:
        n["source"] = rid
    return n


def proof_ids(node, out=None) -> set:
    out = set() if out is None else out
    for k in ("rule", "source"):
        if node.get(k):
            out.add(node[k])
    for c in node.get("because", ()):
        proof_ids(c, out)
    return out


def solve_forward(facts, rules, goal, limits=None, join_order="greedy"):
    """질의에 관련된 규칙만 전방 추론하고 답과 증명을 돌려준다."""
    preds = {l.pred for l in goal if isinstance(l, Atom)}
    rel = relevant_rules(rules, preds)
    need = preds | {l.pred for r in rel for l in r.body if isinstance(l, Atom)}
    m = forward([f for f in facts if f[0] in need], rel, limits, join_order)
    bud = Budget(limits or Limits())
    return collect(m, goal, bud, join_order), m


def goal_vars(goal):
    out = []
    for l in goal:
        for v in (l.args if isinstance(l, Atom) else sorted(lit_vars(l), key=lambda v: v.name)):
            if isinstance(v, Var) and v not in out and not v.name.startswith("_"):
                out.append(v)
    return out


def collect(m: Model, goal, bud, join_order="greedy", max_proofs=20):
    vs, seen, answers = goal_vars(goal), set(), []
    for b, used in join(order_body(goal, join_order=join_order), m, bud):
        key = tuple(b.get(v) for v in vs)
        if key in seen:
            continue
        seen.add(key)
        bud.row()
        a = {"bindings": {v.name: enc(b[v]) for v in vs if v in b}}
        if len(answers) < max_proofs:
            a["proof"] = [proof_tree(m, u) for u in used]
        answers.append(a)
    answers.sort(key=lambda a: cjson(a["bindings"]))
    return answers
