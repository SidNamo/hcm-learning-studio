"""목표 지향 추론: SLD 해소 + 호출 패턴 탭링. 층화 부정은 하위 목표를 먼저 끝까지 계산한다."""
from __future__ import annotations

from collections import deque

from hcm_common.datalog import (Atom, Budget, Cmp, Limits, Model, Rel, Rule, Var, collect, eval_cmp, match, order_body, rule_id, stratify, subst)


class Table:
    __slots__ = ("rel", "deps")

    def __init__(self):
        self.rel, self.deps = Rel(), {}


class Solver:
    def __init__(self, facts, rules, limits: Limits, join_order="greedy"):
        self.lim, self.budget, self.join_order = limits, Budget(limits), join_order
        self.base = Model()
        for p, t, i in facts:
            if self.base.rel(p).add(t):
                self.base.prov[(p, t)] = (i, [], 0)
        self.rules = {}
        for r in rules:
            if r.head:
                self.rules.setdefault(r.head.pred, []).append(Rule(r.head, r.body, r.id or rule_id(r)))
        stratify([r for rs in self.rules.values() for r in rs])
        self.tables, self.done, self.truncated = {}, set(), None

    def key(self, atom, b):
        """호출 패턴: 묶인 인자는 값, 아닌 인자는 None. 어떤 규칙도 없으면 기본 사실만 본다."""
        return atom.pred, tuple((b[a],) if isinstance(a, Var) and a in b else None if isinstance(a, Var) else (a,) for a in atom.args)

    def solve(self, key):
        """key 표를 고정점까지 채운다(작업 목록 방식)."""
        if key in self.done:
            return
        agenda, fresh = deque(), set()

        def call(k):
            if k not in self.tables:
                self.tables[k] = Table()
                fresh.add(k)
                agenda.append(k)
            return self.tables[k]
        call(key)
        pending = {key}
        while agenda:
            k = agenda.popleft()
            pending.discard(k)
            changed = self.expand(k, call)
            if changed:
                for d in list(self.tables[k].deps):
                    if d not in pending:
                        pending.add(d)
                        agenda.append(d)
        self.done |= fresh

    def expand(self, k, call):
        pred, pat = k
        tab, grew = self.tables[k], False
        for r in self.rules.get(pred, ()):
            if len(r.head.args) != len(pat):
                continue
            b = {}
            for a, p in zip(r.head.args, pat):
                if p is None:
                    continue
                if isinstance(a, Var):
                    if a in b and b[a] != p[0]:
                        b = None
                        break
                    b[a] = p[0]
                elif a != p[0]:
                    b = None
                    break
            if b is None:
                continue
            body = order_body(r.body, bound=b, join_order=self.join_order, size=lambda p: len(self.base.rels[p].rows) if p in self.base.rels else 0) if r.body else []
            for nb, used in list(self.run(body, 0, b, [], k, call)):
                t = subst(r.head.args, nb)
                kk = (pred, t)
                if kk not in self.base.prov or kk not in tab.rel.rows and t not in tab.rel.rows:
                    if t in tab.rel.rows:
                        continue
                    d = max((self.base.prov[u][2] for u in used if len(u) == 2), default=0) + 1
                    if d > self.lim.max_depth:
                        self.truncated = "depth_limit"
                        continue
                    self.budget.row()
                    self.base.prov.setdefault(kk, (r.id, used, d))
                    tab.rel.add(t)
                    grew = True
        return grew

    def run(self, body, i, b, used, caller, call):
        self.budget.tick()
        if i == len(body):
            yield b, used
            return
        l = body[i]
        if isinstance(l, Cmp):
            nb = eval_cmp(l, b)
            if nb is not None:
                yield from self.run(body, i + 1, nb, used, caller, call)
            return
        if l.neg:
            if not any(match(l.args, t, b) is not None for t in self.lookup(l, b, None, None)):
                yield from self.run(body, i + 1, b, used + [("not", l.pred, tuple(b.get(a, a) if isinstance(a, Var) else a for a in l.args))], caller, call)
            return
        for t in self.lookup(l, b, caller, call):
            nb = match(l.args, t, b)
            if nb is not None:
                yield from self.run(body, i + 1, nb, used + [(l.pred, t)], caller, call)

    def lookup(self, l, b, caller, call):
        rows = self.base.rels[l.pred].lookup(l.args, b) if l.pred in self.base.rels else []
        if l.pred in self.rules:
            k = self.key(l, b)
            if call is None:  # 부정: 하위 층을 먼저 완성한다
                self.solve(k)
                tab = self.tables[k]
            else:
                tab = self.tables.get(k) if k in self.done else call(k)
                if k not in self.done:
                    tab.deps[caller] = None
            seen = set(rows)
            rows = rows + [t for t in tab.rel.lookup(l.args, b) if t not in seen]
        return rows


def solve(facts, rules, goal, limits=None, join_order="greedy"):
    s = Solver(facts, rules, limits or Limits(), join_order)
    # 질의 자체를 규칙으로 보고 필요한 표만 채운 뒤, 표와 기본 사실로 답을 모은다.
    vs = []
    for l in goal:
        for a in (l.args if isinstance(l, Atom) else ()):
            if isinstance(a, Var) and a not in vs and not l.neg:
                vs.append(a)
    q = Rule(Atom("$goal", tuple(vs) or ("yes",)), tuple(goal), "$goal")
    s.rules["$goal"] = [q]
    s.solve(("$goal", (None,) * len(q.head.args)))
    m = Model(dict(s.base.rels), s.base.prov)
    for (p, _), t in s.tables.items():
        if p == "$goal":
            continue
        r = Rel()
        for x in m.rels[p].rows if p in m.rels else ():
            r.add(x)
        for x in t.rel.rows:
            r.add(x)
        m.rels[p] = r
    return collect(m, goal, Budget(s.lim), join_order), s
