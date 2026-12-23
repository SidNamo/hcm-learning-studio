"""결정적 평가 데이터 생성기. train / validation / holdout 의 시드 공간이 분리된다.

학습 경로(learning_context 안)에서 holdout 을 만들려고 하면 HoldoutAccessError 가 난다.
"""
from __future__ import annotations

import contextvars
import hashlib
import math
import random
from contextlib import contextmanager
from fractions import Fraction

from . import capdsl
from .errors import HcmError
from .tasks import TASKS
from .util import cjson, dec, enc, norm_num, sha256

DATASET_REVISION = "2026.1"
SPLITS = ("train", "validation", "holdout")
_learning = contextvars.ContextVar("hcm_learning", default=False)


class HoldoutAccessError(HcmError):
    def __init__(self, what):
        super().__init__("holdout_access_denied", f"학습 경로에서 홀드아웃 데이터에 접근할 수 없습니다: {what}", 403)


@contextmanager
def learning_context():
    tok = _learning.set(True)
    try:
        yield
    finally:
        _learning.reset(tok)


def rng_for(family: str, split: str, seed: int, i: int) -> random.Random:
    if split not in SPLITS:
        raise HcmError("bad_split", f"알 수 없는 분할: {split}")
    if split == "holdout" and _learning.get():
        raise HoldoutAccessError(family)
    return random.Random(int.from_bytes(hashlib.sha256(f"{DATASET_REVISION}|{split}|{family}|{seed}|{i}".encode()).digest()[:8], "big"))


# ---------------------------------------------------------------- 세계(규칙 검증·평가용 정답 모형)

_SYL = ["ka", "ri", "mo", "se", "tu", "na", "li", "po", "ve", "do", "shi", "ra", "ben", "gu", "ha", "jo"]


def _names(r, n, prefix=""):
    out = set()
    while len(out) < n:
        out.add(prefix + "".join(r.choice(_SYL) for _ in range(3)))
    return sorted(out, key=lambda _: r.random())


class Kinship:
    base = {"parent": 2, "male": 1, "female": 1}
    doc = {
        "parent": "parent(X,Y): X 는 Y 의 부모", "male": "male(X): X 는 남성", "female": "female(X): X 는 여성",
        "father": "father(X,Y): X 는 Y 의 아버지", "mother": "mother(X,Y): X 는 Y 의 어머니", "child": "child(X,Y): X 는 Y 의 자녀",
        "grandparent": "grandparent(X,Y): X 는 Y 의 조부모", "grandchild": "grandchild(X,Y): X 는 Y 의 손주",
        "ancestor": "ancestor(X,Y): X 는 Y 의 조상", "descendant": "descendant(X,Y): X 는 Y 의 후손",
        "sibling": "sibling(X,Y): X 와 Y 는 부모가 하나 이상 같은 서로 다른 사람",
        "uncle": "uncle(X,Y): X 는 Y 의 부모의 남자 형제", "aunt": "aunt(X,Y): X 는 Y 의 부모의 여자 형제",
        "cousin": "cousin(X,Y): X 의 부모와 Y 의 부모가 형제자매",
    }
    labels = {"parent": "부모", "father": "아버지", "mother": "어머니", "child": "자녀", "grandparent": "조부모", "grandchild": "손주",
              "ancestor": "조상", "descendant": "후손", "sibling": "형제자매", "uncle": "삼촌", "aunt": "이모고모", "cousin": "사촌",
              "male": "남성", "female": "여성"}

    @staticmethod
    def make(r) -> dict:
        gens, sizes = [], [2, r.randint(2, 4), r.randint(3, 6), r.randint(2, 5)]
        names = _names(r, sum(sizes) + 3)
        it = iter(names)
        for s in sizes:
            gens.append([next(it) for _ in range(s)])
        sex = {n: r.random() < .5 for g in gens for n in g}
        parent = set()
        for up, down in zip(gens, gens[1:]):
            for c in down:
                for p in r.sample(up, min(len(up), r.choice((1, 2, 2)))):
                    parent.add((p, c))
        par = {}
        for p, c in parent:
            par.setdefault(c, set()).add(p)
        P = sorted(sex)
        anc = {}

        def up(n):
            if n not in anc:
                anc[n] = set().union(*[{p} | up(p) for p in par.get(n, ())]) if par.get(n) else set()
            return anc[n]
        t = {"parent": parent, "male": {(n,) for n in P if sex[n]}, "female": {(n,) for n in P if not sex[n]}}
        t["father"] = {(p, c) for p, c in parent if sex[p]}
        t["mother"] = {(p, c) for p, c in parent if not sex[p]}
        t["child"] = {(c, p) for p, c in parent}
        t["grandparent"] = {(g, c) for p, c in parent for g in par.get(p, ())}
        t["grandchild"] = {(c, g) for g, c in t["grandparent"]}
        t["ancestor"] = {(a, n) for n in P for a in up(n)}
        t["descendant"] = {(n, a) for a, n in t["ancestor"]}
        t["sibling"] = {(a, b) for a in P for b in P if a != b and par.get(a, set()) & par.get(b, set())}
        t["uncle"] = {(u, c) for p, c in parent for u in P if (u, p) in t["sibling"] and sex[u]}
        t["aunt"] = {(u, c) for p, c in parent for u in P if (u, p) in t["sibling"] and not sex[u]}
        t["cousin"] = {(a, b) for a in P for b in P if any((x, y) in t["sibling"] for x in par.get(a, ()) for y in par.get(b, ()))}
        return t


class Graph:
    base = {"edge": 2}
    doc = {
        "edge": "edge(X,Y): X 에서 Y 로 가는 방향 간선", "reachable": "reachable(X,Y): X 에서 간선을 하나 이상 따라가 Y 에 닿는다",
        "two_step": "two_step(X,Y): 간선 두 개로 X 에서 Y 로 간다", "mutual": "mutual(X,Y): 서로 간선이 있다",
        "co_target": "co_target(X,Y): 서로 다른 X, Y 가 같은 노드로 간선을 보낸다",
    }
    labels = {"edge": "간선", "reachable": "도달가능", "two_step": "두걸음", "mutual": "상호연결", "co_target": "공동목표"}

    @staticmethod
    def make(r) -> dict:
        ns = _names(r, r.randint(5, 9), "g")
        e = set()
        for _ in range(r.randint(len(ns), 2 * len(ns))):
            a, b = r.sample(ns, 2)
            e.add((a, b))
            if r.random() < .2:
                e.add((b, a))
        succ = {}
        for a, b in e:
            succ.setdefault(a, set()).add(b)
        reach = set()
        for s in ns:
            todo, seen = list(succ.get(s, ())), set()
            while todo:
                x = todo.pop()
                if x not in seen:
                    seen.add(x)
                    todo += succ.get(x, ())
            reach |= {(s, x) for x in seen}
        return {"edge": e, "reachable": reach, "two_step": {(a, c) for a, b in e for c in succ.get(b, ())},
                "mutual": {(a, b) for a, b in e if (b, a) in e},
                "co_target": {(a, b) for a in succ for b in succ if a != b and succ[a] & succ[b]}}


WORLDS = {"kinship": Kinship, "graph": Graph}


def world_of(pred: str):
    for n, w in WORLDS.items():
        if pred in w.doc:
            return n
    return None


def make_world(name, split, seed, i) -> dict:
    return WORLDS[name].make(rng_for(f"world:{name}", split, seed, i))


def world_facts(w: dict, preds, prefix="w"):
    return [(p, t, f"{prefix}:{p}{i}") for p in preds for i, t in enumerate(sorted(w[p]))]


# ---------------------------------------------------------------- 단위 변환(승인 데이터셋과 같은 표)

UNITS = {
    "length": {"m": "1", "km": "1000", "cm": "1/100", "mm": "1/1000", "inch": "127/5000", "ft": "381/1250", "yd": "1143/1250", "mile": "201168/125"},
    "mass": {"kg": "1", "g": "1/1000", "mg": "1/1000000", "t": "1000", "lb": "45359237/100000000", "oz": "45359237/1600000000"},
    "time": {"s": "1", "min": "60", "h": "3600", "day": "86400", "week": "604800"},
    "data": {"byte": "1", "bit": "1/8", "kib": "1024", "mib": "1048576", "gib": "1073741824"},
}
# 사실로 배우는 것은 이웃 단위 사이의 계수뿐이다. 먼 변환은 경로 합성으로 푼다.
UNIT_EDGES = [("km", "m"), ("m", "cm"), ("cm", "mm"), ("ft", "inch"), ("yd", "ft"), ("mile", "yd"), ("inch", "cm"),
              ("t", "kg"), ("kg", "g"), ("g", "mg"), ("lb", "oz"), ("lb", "g"),
              ("week", "day"), ("day", "h"), ("h", "min"), ("min", "s"), ("gib", "mib"), ("mib", "kib"), ("kib", "byte"), ("byte", "bit")]


def unit_ratio(a, b) -> Fraction:
    for d in UNITS.values():
        if a in d and b in d:
            return Fraction(d[a]) / Fraction(d[b])
    raise HcmError("unit_mismatch", f"차원이 다른 단위: {a}, {b}")


# ---------------------------------------------------------------- 문제 생성

def _set_item(goal, rows, var="X", ctx=None):
    return {"query": {"kind": "datalog", "goal": goal}, "context": ctx or {}, "expected": {"set": sorted(rows)}, "var": var}


def _world_item(world, rel, r):
    w = WORLDS[world].make(r)
    ctx = {"facts": [[p, [enc(x) for x in t]] for p in WORLDS[world].base for t in sorted(w[p])]}
    ext = w[rel]
    dom = sorted({x for t in w[next(iter(WORLDS[world].base))] for x in t})
    if r.random() < .5 or not ext:
        b = r.choice(sorted({t[1] for t in ext}) or dom) if r.random() < .85 else r.choice(dom)
        return _set_item(f"{rel}(X, {b})", [t[0] for t in ext if t[1] == b], ctx=ctx)
    a = r.choice(sorted({t[0] for t in ext}))
    return _set_item(f"{rel}({a}, X)", [t[1] for t in ext if t[0] == a], ctx=ctx)


def _path(r):
    w = Graph.make(r)
    ns = sorted({x for t in w["edge"] for x in t})
    a, b = r.sample(ns, 2)
    dist, todo = {a: 0}, [a]
    for x in todo:
        for s, d in sorted(w["edge"]):
            if s == x and d not in dist:
                dist[d] = dist[x] + 1
                todo.append(d)
    return {"query": {"kind": "path", "from": a, "to": b, "via": ["edge"]}, "context": {"facts": [["edge", list(t)] for t in sorted(w["edge"])]},
            "expected": {"value": dist.get(b)}, "field": "length"}


def _unit(r):
    d = UNITS[r.choice(sorted(UNITS))]
    a, b = r.sample(sorted(d), 2)
    v = Fraction(r.randint(1, 400), r.choice((1, 1, 2, 4, 5)))
    return {"query": {"kind": "convert", "value": enc(v), "from": a, "to": b}, "context": {}, "expected": {"value": enc(v * unit_ratio(a, b))}}


def _task(t, r):
    a = t.gen(r)
    return {"query": {"kind": "call", "expr": f"{t.id}({', '.join(capdsl.fmt_value(x) for x in a)})"}, "context": {},
            "expected": {"value": capdsl.to_json(t.oracle(*a))}}


def _rule_combo(r):
    """무작위 술어 이름의 규칙 2~4 단계 조합. 정답은 관계 대수로 따로 계산한다."""
    dom = _names(r, r.randint(5, 8), "e")
    pn = iter(_names(r, 12, "p"))
    rel, facts, rules = {}, [], []
    for _ in range(2):
        p = next(pn)
        rel[p] = {(r.choice(dom), r.choice(dom)) for _ in range(r.randint(6, 11))}
        facts += [[p, list(t)] for t in sorted(rel[p])]
    val = next(pn)
    vals = {(d, r.randint(0, 30)) for d in dom}
    vals = {(d, dict(vals)[d]) for d in dom}
    facts += [[val, list(t)] for t in sorted(vals)]
    vd = dict(vals)
    last = None
    for _ in range(r.randint(2, 4)):
        a, b, h = r.choice(sorted(rel)), last or r.choice(sorted(rel)), next(pn)
        A, B = rel[a], rel[b]
        k = r.randrange(4)
        if k == 0:
            rules.append(f"{h}(X,Z) :- {a}(X,Y), {b}(Y,Z).")
            rel[h] = {(x, z) for x, y in A for y2, z in B if y == y2}
        elif k == 1:
            rules.append(f"{h}(X,Y) :- {b}(X,Y), not {a}(Y,X).")
            rel[h] = {(x, y) for x, y in B if (y, x) not in A}
        elif k == 2:
            c = r.randint(5, 40)
            rules.append(f"{h}(X,Y) :- {b}(X,Y), {val}(X,V), {val}(Y,W), S = V + W, S > {c}.")
            rel[h] = {(x, y) for x, y in B if vd[x] + vd[y] > c}
        else:
            rules.append(f"{h}(X,Y) :- {a}(X,Y).")
            rules.append(f"{h}(X,Y) :- {b}(Y,X).")
            rel[h] = A | {(y, x) for x, y in B}
        last = h
    s = r.choice(dom)
    return _set_item(f"{last}({s}, X)", [y for x, y in rel[last] if x == s], ctx={"facts": facts, "rules": rules})


def _rule_wide(r):
    """전체 전방 추론은 행 제한을 넘지만 묶인 질의는 작은 문제. 목표 지향 추론의 범위를 본다."""
    n, k = 100, 16
    facts, nodes = [], []
    for c in range(n):
        ch = [f"w{c}x{i}q{r.randrange(1000)}" for i in range(k)]
        nodes.append(ch)
        facts += [["next", [a, b]] for a, b in zip(ch, ch[1:])]
    r.shuffle(facts)
    c, i = r.randrange(n), r.randrange(k - 4)
    return _set_item(f"after({nodes[c][i]}, X)", nodes[c][i + 1:],
                     ctx={"facts": facts, "rules": ["after(X,Y) :- next(X,Y).", "after(X,Z) :- next(X,Y), after(Y,Z)."]})


_LL = ["sort_asc", "sort_desc", "reverse_list", "dedupe", "evens", "squares", "running_sum"]
_LI = ["sum_list", "max_list", "min_list"]


def _pipeline(r, depth):
    names = [r.choice(_LL) for _ in range(depth - 1)]
    names.append(r.choice(_LL + _LI[:1]))
    return names


def _apply(names, xs):
    for n in names:
        xs = TASKS[n].oracle(xs)
    return xs


def _compose(r):
    names = _pipeline(r, r.randint(2, 3))
    xs = [r.randint(-9, 9) for _ in range(r.randint(1, 8))]
    e = capdsl.fmt_value(xs)
    for n in names:
        e = f"{n}({e})"
    return {"query": {"kind": "call", "expr": e}, "context": {}, "expected": {"value": _apply(names, xs)}, "requires": names}


def _synth(r):
    names = _pipeline(r, 2)
    mk = lambda: [r.randint(-9, 9) for _ in range(r.randint(3, 8))]
    ex = [[[x], _apply(names, x)] for x in (mk() for _ in range(8))]
    xs = mk()
    return {"query": {"kind": "synthesize", "examples": ex, "input": [xs]}, "context": {}, "expected": {"value": _apply(names, xs)}, "requires": names}


def _factor_expr(r):
    def e(d):
        if d == 0:
            return str(r.randint(0, 30))
        op = r.choice("+-*/")
        return f"({e(d-1)} {op} {e(r.randint(0, d-1))})"
    from . import mathx
    while True:
        s = e(r.randint(1, 3))
        try:
            return {"query": {"kind": "arith", "expr": s}, "context": {}, "expected": {"value": enc(norm_num(mathx.evaluate(mathx.parse(s))))}}
        except HcmError:
            continue


FAMILY_INFO = {
    "kinship": "가족관계 추론(다단계). kinship:<관계> 로 하나만 고를 수 있음", "graph": "그래프 관계 추론. graph:<관계>",
    "graph_path": "그래프 최단 경로", "unit_convert": "단위 변환(계수 합성)", "arithmetic": "정수 산술·수열 능력",
    "list": "리스트 알고리즘 능력", "string": "문자열 처리 능력", "task": "task:<과제 id> 하나", "expression": "정확한 산술식",
    "rule_combo": "처음 보는 규칙의 다단계 조합", "rule_wide": "큰 지식에서 묶인 질의", "compose": "능력 중첩 호출", "synth": "예제에서 능력 조합 찾기",
}


def known_family(f: str) -> bool:
    h, _, s = f.partition(":")
    if h in WORLDS:
        return not s or s in WORLDS[h].doc and s not in WORLDS[h].base
    if h == "task":
        return s in TASKS
    return h in FAMILY_INFO and not s


def generate(family: str, split: str, n: int, seed: int = 0) -> list[dict]:
    if not known_family(family):
        raise HcmError("unknown_family", f"알 수 없는 평가 계열: {family}")
    h, _, s = family.partition(":")
    out = []
    for i in range(n):
        r = rng_for(family, split, seed, i)
        if h in WORLDS:
            rels = [s] if s else [p for p in WORLDS[h].doc if p not in WORLDS[h].base]
            it = _world_item(h, rels[i % len(rels)], r)
            it["requires"] = [rels[i % len(rels)]]
        elif h == "task":
            it = _task(TASKS[s], r)
        elif h in ("arithmetic", "list", "string"):
            ts = [t for t in TASKS.values() if t.family == h]
            it = _task(ts[i % len(ts)], r)
        else:
            it = {"graph_path": _path, "unit_convert": _unit, "rule_combo": _rule_combo, "rule_wide": _rule_wide,
                  "compose": _compose, "synth": _synth, "expression": _factor_expr}[h](r)
        it.update(id=f"{family}/{split}/{seed}/{i}", family=family)
        out.append(it)
    return out


def same(a, b) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (float, Fraction)) or isinstance(b, (float, Fraction)):
        return isinstance(a, (int, float, Fraction)) and isinstance(b, (int, float, Fraction)) and math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
    return type(a) is type(b) and a == b


def score(item: dict, res: dict) -> str:
    """correct / wrong / abstain.

    status "empty" 는 술어를 알지만 결과가 없다는 뜻이라 빈 정답과 비교하고,
    "abstain" 은 몰라서 답하지 않은 것이라 정답이 비어 있어도 맞힌 것으로 치지 않는다.
    """
    if res.get("status") == "abstain":
        return "abstain"
    if "set" in item["expected"]:
        got = sorted({cjson(a["bindings"].get(item.get("var", "X"))) for a in res.get("answers", [])})
        return "correct" if got == sorted({cjson(x) for x in item["expected"]["set"]}) else "wrong"
    got = res.get(item.get("field", "value"))
    exp = item["expected"]["value"]
    if isinstance(got, dict) and "$map" in got or isinstance(exp, dict) and "$map" in exp:
        return "correct" if capdsl.from_json(got) == capdsl.from_json(exp) else "wrong"
    return "correct" if same(dec(got), dec(exp)) else "wrong"


# ---------------------------------------------------------------- 운영자가 승인한 데이터셋

def _held(x) -> bool:
    """개체 이름으로 정하는 홀드아웃 여부(약 1/4). 학습·검증에는 이 개체가 나오는 사실을 주지 않는다."""
    return isinstance(x, str) and sha256("holdout|" + x)[0] in "0123"


def dataset_train_view(ds: dict) -> dict:
    """학습·검증에 넘기는 사본. 닫힌 술어가 있으면 홀드아웃 개체를 모두 뺀다."""
    if not ds.get("closed"):
        return ds
    return {**ds, "facts": [f for f in ds["facts"] if not any(_held(a) for a in f[1])]}


def dataset_items(ds: dict, pred: str, n: int, seed: int = 0, split: str = "holdout") -> list[dict]:
    """닫힌 술어 pred 에 대해 홀드아웃 개체로 묻는 문제. pred 자신의 사실은 문맥에 넣지 않는다."""
    if split == "holdout" and _learning.get():
        raise HoldoutAccessError(ds["name"])
    base = [f for f in ds["facts"] if f[0] != pred]
    ext = [tuple(f[1]) for f in ds["facts"] if f[0] == pred and len(f[1]) == 2]
    ents = sorted({a for f in ds["facts"] for a in f[1] if isinstance(a, str) and _held(a) == (split == "holdout")})
    r = random.Random(f"{ds['name']}|{pred}|{split}|{seed}")
    r.shuffle(ents)
    subj = {t[0] for t in ext}
    ents.sort(key=lambda e: e not in subj)
    out = []
    from .datalog import fmt_arg
    for e in ents[:n]:
        it = _set_item(f"{pred}({fmt_arg(e)}, X)", [b for a, b in ext if a == e], ctx={"facts": base})
        it.update(id=f"dataset:{ds['name']}:{pred}/{split}/{e}", family=f"dataset:{ds['name']}:{pred}")
        out.append(it)
    return out


def fingerprint(items) -> str:
    return sha256(cjson(items))[:16]
