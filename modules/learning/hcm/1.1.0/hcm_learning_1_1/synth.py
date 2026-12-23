"""예제에서 프로그램을 찾는 상향식 열거 탐색. 관측 결과가 같은 식은 하나만 남긴다.

검증된 능력 호출, 기본 연산, map/filter/fold 틀을 타입에 맞게 깊이 3까지 조합한다.
"""
from __future__ import annotations

import time

from hcm_common import capdsl
from hcm_common.capdsl import BOOL, INT, STR, fmt_type
from hcm_common.errors import HcmError
from hcm_common.util import cjson

LI, LS = ("list", INT), ("list", STR)


def type_of(v):
    if isinstance(v, bool):
        return BOOL
    if isinstance(v, int):
        return INT
    if isinstance(v, float):
        return "float"
    if isinstance(v, str):
        return STR
    if isinstance(v, dict):
        return ("map", type_of(next(iter(v))) if v else INT, type_of(next(iter(v.values()))) if v else INT)
    return ("list", type_of(v[0]) if v else INT)


def _guess(values):
    for v in values:
        if v != [] and v != {}:
            return type_of(v)
    return type_of(values[0])


def _sig(vals):
    return cjson([capdsl.to_json(v) for v in vals])


BIN = [("+", (INT, INT), INT), ("-", (INT, INT), INT), ("*", (INT, INT), INT), ("//", (INT, INT), INT), ("%", (INT, INT), INT),
       ("==", (INT, INT), BOOL), ("<=", (INT, INT), BOOL), ("==", (STR, STR), BOOL), ("==", (LI, LI), BOOL), ("+", (LI, LI), LI), ("+", (STR, STR), STR)]
OPS = {"+": lambda a, b: a + b, "-": lambda a, b: a - b, "*": lambda a, b: a * b, "//": lambda a, b: a // b, "%": lambda a, b: a % b,
       "==": lambda a, b: a == b, "<=": lambda a, b: a <= b}
# 고차 함수 틀: (결과 타입, 입력 타입, 소스). 과제별 풀이가 아니라 일반 연산만 둔다.
# 정렬·중복 제거처럼 조건부 누적이 필요한 알고리즘은 여기 없으므로 스스로 찾지 못하고 교사 후보가 필요하다.
TEMPLATES = (
    [(INT, LI, f"fold({{x}}, {i}, (a, x) => {b})") for i in ("0", "1", "{x}[0]") for b in ("a + x", "a * x", "max(a, x)", "min(a, x)", "a + 1", "a + x * x")]
    + [(LI, LI, f"fold({{x}}, [], (a, x) => {b})") for b in ("a + [x]", "[x] + a")]
    + [(STR, LS, f'fold({{x}}, "", (a, x) => {b})') for b in ("a + x", "x + a")]
    + [(LI, LI, f"map({{x}}, x => {b})") for b in ("x * x", "x + x", "-x", "x + 1", "abs(x)")]
    + [(LI, LI, f"filter({{x}}, x => {b})") for b in ("x % 2 == 0", "x % 2 == 1", "x > 0", "x < 0", "x != 0")]
    + [(LI, LS, "map({x}, x => to_int(x))"), (LS, STR, "chars({x})"), (STR, INT, "to_str({x})"), (INT, STR, "len({x})"), (INT, LI, "len({x})"), (LI, INT, "range({x} + 1)")]
)


def search(examples, params, ret, funcs, depth=3, max_seconds=2.0, caps_only=False, name="found", max_terms=6000):
    """examples: [(인자 목록, 출력)]. 반환 {found, source, explored}."""
    t0 = time.monotonic()
    n = len(examples[0][0])
    if params is None:
        params = tuple((f"a{i}", _guess([e[0][i] for e in examples])) for i in range(n))
        ret = _guess([o for _, o in examples])
    goal = _sig([o for _, o in examples])
    explored = 0
    levels, seen, by = [[]], set(), {}

    def add(src, ty, vals, lvl, simple):
        nonlocal explored
        explored += 1
        k = (ty, _sig(vals))
        if k in seen:
            return None
        seen.add(k)
        lvl.append((src, ty, vals, simple))
        if ty == ret and k[1] == goal and not simple:
            return src
        return None

    def found(src):
        f = f"fn {name}({', '.join(f'{p}: {fmt_type(t)}' for p, t in params)}) -> {fmt_type(ret)} = {src}"
        try:
            capdsl.check_fn(capdsl.parse_fn(f), {k: v for k, v in funcs.items() if k != name})
        except HcmError:
            return None
        return {"found": True, "source": f, "explored": explored, "seconds": round(time.monotonic() - t0, 3)}
    for i, (p, t) in enumerate(params):
        add(p, t, [e[0][i] for e in examples], levels[0], True)
    if not caps_only:
        for c in (0, 1, 2):
            add(str(c), INT, [c] * len(examples), levels[0], True)
    lim = capdsl.ExecLimits(max_steps=20_000, max_seconds=0.3)

    def over():
        return time.monotonic() - t0 > max_seconds or explored > 60_000
    for d in range(1, depth + 1):
        prev, new = [t for l in levels for t in l], []
        last = {id(t) for t in levels[-1]}
        by = {}
        for t in prev:
            by.setdefault(t[1], []).append(t)
        # 1) 검증된 능력
        for fn in sorted(funcs):
            f = funcs[fn]
            if fn == name:
                continue
            pools = [by.get(t, []) for _, t in f.params]
            combos = [()]
            for pool in pools:
                combos = [c + (t,) for c in combos for t in pool][:3000]
            for c in combos:
                if over() or len(new) > max_terms:
                    break
                if not any(id(t) in last for t in c):
                    continue
                try:
                    vals = [capdsl.run(fn, [t[2][i] for t in c], funcs, lim)[0] for i in range(len(examples))]
                except HcmError:
                    explored += 1
                    continue
                if (s := add(f"{fn}({', '.join(t[0] for t in c)})", f.ret, vals, new, False)) and (r := found(s)):
                    return r
        if not caps_only:
            # 2) 고차 함수 틀
            for rt, at, tpl in TEMPLATES:
                for t in by.get(at, ()):
                    if over() or id(t) not in last or "{x}[0]" in tpl and not t[3]:
                        continue
                    src = tpl.format(x=t[0])
                    fn = capdsl.parse_fn(f"fn _t(v: {fmt_type(at)}) -> {fmt_type(rt)} = " + tpl.format(x="v"))
                    try:
                        vals = [capdsl.run("_t", [v], {"_t": fn}, lim)[0] for v in t[2]]
                    except HcmError:
                        explored += 1
                        continue
                    if (s := add(src, rt, vals, new, False)) and (r := found(s)):
                        return r
            # 3) 이항 연산
            for op, (at, bt), rt in BIN:
                for a in by.get(at, ()):
                    for b in by.get(bt, ()):
                        if over() or len(new) > max_terms:
                            break
                        if id(a) not in last and id(b) not in last:
                            continue
                        try:
                            vals = [OPS[op](x, y) for x, y in zip(a[2], b[2])]
                        except ZeroDivisionError:
                            explored += 1
                            continue
                        if any(type(v) is int and v.bit_length() > 200 for v in vals):
                            continue
                        if (s := add(f"({a[0]} {op} {b[0]})", rt, vals, new, False)) and (r := found(s)):
                            return r
        levels.append(new)
        if over() or not new:
            break
    return {"found": False, "source": None, "explored": explored, "seconds": round(time.monotonic() - t0, 3)}
