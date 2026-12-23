"""규칙 유도: 정답 확장이 있는 술어의 규칙을 예제(train)에서 찾는다. LLM 을 쓰지 않는다.

본문은 X→…→Y 사슬(각 리터럴은 정방향·역방향), 단항 조건, X != Y 로 이뤄진 틀을 제한 탐색한다.
찾은 규칙은 verify_rule 의 별도 데이터(validation)로 다시 검증해야 한다.
"""
from __future__ import annotations

import time
from itertools import product

from . import datasets
from .datalog import Atom, Cmp, Rule, Var, fmt_rule

X, Y = Var("X"), Var("Y")


def _compose(a, b):
    ix = {}
    for y, z in b:
        ix.setdefault(y, []).append(z)
    return {(x, z) for x, y in a for z in ix.get(y, ())}


def induce(target: str, worlds: list[dict], body_preds, max_len=2, max_seconds=5.0, min_support=3) -> dict:
    """worlds: [{술어: 확장}]. 반례 0 인 사슬 규칙을 탐욕적으로 골라 target 확장을 덮는다."""
    t0 = time.monotonic()
    un = [p for p in body_preds if all(all(len(t) == 1 for t in w.get(p, ())) for w in worlds) and any(w.get(p) for w in worlds)]
    bi = [p for p in body_preds if p not in un and p != target]
    truth = [w.get(target, set()) for w in worlds]
    if any(len(t) != 2 for tr in truth for t in tr) or not any(truth):
        return {"rules": [], "explored": 0, "reason": "이항 술어이면서 사례가 있어야 합니다"}
    steps = [(p, d) for p in bi for d in (0, 1)]
    ext = {(p, d): [{(t if d == 0 else t[::-1]) for t in w.get(p, ())} for w in worlds] for p, d in steps}
    ext[(target, 0)] = truth
    found, explored, stopped = [], 0, False
    cache = {}

    def chain(path):
        if len(path) == 1:
            return ext[path[0]]
        if path not in cache:
            cache[path] = [_compose(a, b) for a, b in zip(chain(path[:-1]), ext[path[-1]])]
        return cache[path]
    for n in range(1, max_len + 1):
        if stopped:
            break
        paths = [p for p in product(steps, repeat=n)]
        if n >= 2:
            paths += [p + ((target, 0),) for p in product(steps, repeat=n - 1)]
        for path in paths:
            if time.monotonic() - t0 > max_seconds:
                stopped = True
                break
            rows = chain(path)
            for neq in (False, True):
                r1 = [{t for t in e if t[0] != t[1]} for e in rows] if neq else rows
                if neq and r1 == rows:
                    continue
                for u in [None] + [(p, v) for p in un for v in (0, 1)]:
                    explored += 1
                    r2 = r1 if u is None else [{t for t in e if (t[u[1]],) in w.get(u[0], ())} for e, w in zip(r1, worlds)]
                    sup = sum(len(e) for e in r2)
                    if sup >= min_support and all(e <= tr for e, tr in zip(r2, truth)):
                        found.append((path, neq, u, r2))
    # 비재귀 규칙을 먼저, 짧고 많이 덮는 것부터 고른다.
    chosen, left = [], [set(t) for t in truth]
    rec = lambda f: any(p == target for p, _ in f[0])
    for want_rec in (False, True):
        cands = [f for f in found if rec(f) == want_rec]
        if want_rec and not chosen:
            break
        while cands and any(left):
            gain = lambda f: sum(len(e & l) for e, l in zip(f[3], left))
            best = max(cands, key=lambda f: (gain(f), -len(f[0]), f[2] is None, not f[1], str(f[0])))
            if gain(best) == 0:
                break
            chosen.append(best)
            left = [l - e for l, e in zip(left, best[3])]
            cands.remove(best)
    total = sum(len(t) for t in truth)
    return {"rules": [fmt_rule(_to_rule(target, f)) for f in chosen], "explored": explored, "consistent": len(found), "timed_out": stopped,
            "train_coverage": round(1 - sum(len(l) for l in left) / total, 4), "seconds": round(time.monotonic() - t0, 3)}


def _to_rule(target, f):
    path, neq, u, _ = f
    vs = [X] + [Var(f"Z{i+1}") for i in range(len(path) - 1)] + [Y]
    body = [Atom(p, (a, b) if d == 0 else (b, a)) for (p, d), a, b in zip(path, vs, vs[1:])]
    if u:
        body.append(Atom(u[0], ((X, Y)[u[1]],)))
    if neq:
        body.append(Cmp("!=", X, Y))
    return Rule(Atom(target, (X, Y)), tuple(body))


def train_worlds(name: str, seed: int, n: int = 12):
    return [datasets.make_world(name, "train", seed, i) for i in range(n)]
