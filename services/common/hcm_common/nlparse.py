"""제한 자연어 파서(한국어·영어 정형 패턴) → 질의 DSL. 패턴 밖이면 None (abstain 또는 hybrid)."""
from __future__ import annotations

import re

from . import capdsl, datalog, mathx
from .datalog import Atom, Var
from .errors import HcmError
from .tasks import TASKS
from .util import enc, norm_num

_END = r"(?:은|는|이|가|을|를)?\s*(?:누구|무엇|뭐|어디|얼마|몇)?(?:인가요|인가|입니까|이야|야|지|예요|에요|일까)?\s*\??\s*$"
_ASK = r"\s*(?:계산(?:해\s*줘|해줘|해|하면|하라|하기)?|구해(?:\s*줘|라)?|구하라|값은|얼마(?:야|인가|인가요)?|실행(?:해\s*줘|해)?)?\s*[.?]?\s*$"


def _obj(s):
    s = s.strip().strip("\"'")
    if re.fullmatch(r"-?\d+(?:\.\d+)?", s):
        return norm_num(mathx.Fraction(s))
    return s


def _goal(pred, args):
    return {"kind": "datalog", "goal": datalog.fmt_lit(Atom(pred, tuple(args))) + "?"}


def _strip_math(t):
    t = re.sub(r"^(?:계산해\s*줘|calculate|compute|evaluate|what\s+is|solve)[:\s]+", "", t.strip(), flags=re.I)
    t = re.sub(_ASK, "", t)
    t = re.sub(r"\s*(?:은|는|을|를|의|=)\s*$", "", t)
    return re.sub(r"\s*[=?]+\s*$", "", t)


def _arith(t):
    s = _strip_math(t)
    if not re.search(r"\d", s) or not re.fullmatch(r"[\d\s+\-*/^().,%!×÷−a-z]+", s):
        return None
    try:
        e = mathx.parse(s)
    except HcmError:
        return None
    if mathx.variables(e) or isinstance(e, mathx.Fraction):
        return None
    return {"kind": "arith", "expr": s}


def _call(t, kb):
    s = _strip_math(t)
    m = re.match(r"\s*([^\W\d]\w*)\s*\(", s)
    if not m:
        return None
    try:
        e = capdsl.parse_expr(s)
    except HcmError:
        return None
    if e[0] != "call" or any(x[0] == "var" for x in capdsl.walk(e)):
        return None
    return {"kind": "call", "expr": s}


_LIT = re.compile(r"\[[^\]]*\]|\"[^\"]*\"|'[^']*'|-?\d+")


def _titled(t, kb):
    """과제의 한국어 이름으로 부르는 호출: '[3,1,2] 오름차순 정렬', '84와 36의 최대공약수는?'"""
    best = None
    for tid, k in TASKS.items():
        if k.title in t and (best is None or len(k.title) > len(TASKS[best].title)):
            best = tid
    if not best:
        return None
    lits = _LIT.findall(t.replace(TASKS[best].title, " "))
    if len(lits) != TASKS[best].params.count(":"):
        return None
    return {"kind": "call", "expr": f"{best}({', '.join(lits)})"}


def _pred(name, kb):
    name = name.strip()
    for n in (name, re.sub(r"(?:은|는|이|가)$", "", name), name.lower(), name.lower().replace(" ", "_")):
        if n in kb.aliases:
            return kb.aliases[n]
        if n in kb.defined_preds():
            return n
    return None


def _poss(kb, pred, owner, other):
    return (other, owner) if kb.preds.get(pred, {}).get("possessor_arg", 0) == 1 else (owner, other)


def parse(text: str, kb) -> dict | None:
    """질의 dict, 또는 None. 술어를 모르는 관계 질의는 kind=unknown_predicate 로 알려 학습 목표가 되게 한다."""
    t = " ".join(text.strip().split())
    if not t or len(t) > 2000:
        return None
    if t.startswith("?-") or re.fullmatch(r"[^?]*\)\s*[?.]", t):
        try:
            g = datalog.parse_query(t)
            if any(isinstance(l, Atom) for l in g) and not (len(g) == 1 and kb.resolve_cap(g[0].pred)):
                return {"kind": "datalog", "goal": t}
        except HcmError as e:
            if t.startswith("?-"):
                return {"kind": "invalid", "message": e.message}
    m = re.match(r"(?:solve\s+)?(.+?=.+?)\s*(?:를|을)?\s*(풀어\s*줘|풀어|풀이|solve|의\s*해는?)?\s*\??$", t)
    if m and (m.group(2) or t.lower().startswith("solve")):
        try:
            mathx.split_equation(m.group(1))
            return {"kind": "solve", "equation": m.group(1)}
        except HcmError:
            pass
    m = re.match(r"(?:prove\s+)?(.+?[^=]=[^=].+?)\s*(?:은|는|이|가)?\s*(항등식인가|항상 참인가|참인가|성립하는가|증명)\s*\??$", t)
    if m or t.lower().startswith("prove "):
        try:
            eq = m.group(1) if m else t[6:]
            mathx.split_equation(eq)
            return {"kind": "identity", "equation": eq}
        except HcmError:
            pass
    if q := _arith(t):
        return q
    U = r"([^\W\d]\w*?)"
    for p in (rf"^(-?\d+(?:\.\d+)?)\s*{U}\s*(?:를|을|은|는)?\s*{U}(?:로|으로)\s*(?:변환|바꿔|환산|나타내).*$",
              rf"^(-?\d+(?:\.\d+)?)\s*{U}(?:은|는)\s*몇\s*{U}(?:인가요|인가|이야|야|입니까)?\s*\??$",
              rf"^convert\s+(-?\d+(?:\.\d+)?)\s*{U}\s+(?:to|into)\s+{U}\.?$"):
        if m := re.match(p, t, re.I):
            return {"kind": "convert", "value": enc(_obj(m[1])), "from": kb.entity(m[2]), "to": kb.entity(m[3])}
    if m := re.match(rf"^how many\s+{U}\s+(?:are\s+)?in\s+(-?\d+(?:\.\d+)?)\s*{U}\s*\??$", t, re.I):
        return {"kind": "convert", "value": enc(_obj(m[2])), "from": kb.entity(m[3]), "to": kb.entity(m[1])}
    if q := _call(t, kb) or _titled(t, kb):
        return q
    for p in (r"^(.+?)에서\s+(.+?)까지(?:의|\s)*(?:가는\s*)?(?:최단\s*)?(?:경로|길|거리).*$", r"^(?:shortest\s+)?path\s+from\s+(\S+)\s+to\s+(\S+?)\s*\??$"):
        if m := re.match(p, t, re.I):
            return {"kind": "path", "from": kb.entity(_obj(m[1])), "to": kb.entity(_obj(m[2]))}

    E = lambda s: kb.entity(_obj(s))

    def rel(pred_name, *mk):
        p = _pred(pred_name, kb)
        return _goal(p, mk[0](p)) if p else {"kind": "unknown_predicate", "name": pred_name.strip()}
    X = Var("X")
    if m := re.match(r"^is\s+(\S+)\s+(?:the|an?)\s+(.+?)\s+of\s+(\S+?)\s*\?$", t, re.I):
        return rel(m[2], lambda p: _poss(kb, p, E(m[3]), E(m[1])))
    if m := re.match(r"^(?:who|what)\s+(?:is|are)\s+(?:the\s+)?(.+?)\s+of\s+(\S+?)\s*\?$", t, re.I) or None:
        return rel(m[1], lambda p: _poss(kb, p, E(m[2]), X))
    if m := re.match(r"^(?:who|what)\s+(?:is|are)\s+(\S+?)'s\s+(.+?)\s*\?$", t, re.I):
        return rel(m[2], lambda p: _poss(kb, p, E(m[1]), X))
    if m := re.match(r"^is\s+(\S+)\s+an?\s+(\S+?)\s*\?$", t, re.I):
        return _isa(kb, E(m[1]), m[2])
    if m := re.match(r"^(.+?)(?:은|는|이|가)\s+(.+?)의\s*(\S+?)(?:인가요|인가|입니까|이야|야|이니|니|일까)\s*\?$", t):
        return rel(m[3], lambda p: _poss(kb, p, E(m[2]), E(m[1])))
    if m := re.match(r"^(\S+?)(?:은|는)\s+(\S+?)(?:인가요|인가|입니까|이니|일까)\s*\?$", t):
        return _isa(kb, E(m[1]), m[2])
    if "의" in t and t.endswith("?"):
        body = re.sub(_END, "", t)
        parts = [x.strip() for x in re.split(r"의(?=\s|$)|의(?=[^\W\d_])", body)]
        if len(parts) >= 2 and all(parts) and len(parts) <= 5:
            lits, cur = [], E(parts[0])
            for i, pn in enumerate(parts[1:]):
                p = _pred(pn, kb)
                if not p:
                    return {"kind": "unknown_predicate", "name": pn}
                nx = Var("X") if i == len(parts) - 2 else Var(f"_Y{i+1}")
                lits.append(datalog.fmt_lit(Atom(p, _poss(kb, p, cur, nx))))
                cur = nx
            return {"kind": "datalog", "goal": "?- " + ", ".join(lits) + "."}
    return None


def _isa(kb, x, cls):
    p = _pred(cls, kb)
    if p and (kb.preds.get(p, {}).get("arity") == 1 or any(len(t) == 1 for t in kb.fact_index.get(p, {})) or any(
            r.head.pred == p and len(r.head.args) == 1 for r in kb.rules)):
        return _goal(p, (x,))
    if "isa" in kb.defined_preds():
        return _goal("isa", (x, kb.entity(cls)))
    return {"kind": "unknown_predicate", "name": cls}


def parse_statement(text: str, kb) -> dict | None:
    """학습용 진술 'A의 P는 B이다' / 'P(a,b).' → 사실 본문."""
    t = " ".join(text.strip().split())
    try:
        a = datalog.parse_fact(t)
        return {"pred": a.pred, "args": [enc(x) for x in a.args]}
    except HcmError:
        pass
    if m := re.match(r"^(.+?)의\s*(\S+?)(?:은|는|이|가)\s+(.+?)(?:이다|다|입니다|이야|야|임)\s*\.?$", t):
        p = _pred(m[2], kb) or m[2]
        try:
            datalog.parse_fact(datalog.fmt_lit(Atom(p, ("a",))))
        except HcmError:
            return None
        return {"pred": p, "args": [enc(x) for x in _poss(kb, p, _obj(m[1]), _obj(m[3]))]}
    return None
