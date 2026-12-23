"""중립 상태(레코드 목록)를 추론용 색인으로 바꾼다. 상태 revision 이 같으면 결과도 같다."""
from __future__ import annotations

from . import capdsl, datalog
from .errors import HcmError
from .util import cjson, dec, sha256

ID_PREFIX = {"fact": "f", "rule": "r", "capability": "c", "predicate": "p", "concept": "n", "identity": "i", "constraint": "k",
             "experience": "x", "task": "t", "objective": "o", "curriculum": "u", "evaluation": "e", "program": "g"}
KINDS = tuple(ID_PREFIX)
INFER_KINDS = ("fact", "rule", "capability", "predicate", "concept", "identity", "constraint", "task")


def record_key(kind: str, body: dict) -> str:
    """정규화 내용에서 만든 안정 키. 모델이 달라도 같은 내용이면 같은 키다."""
    if kind == "fact":
        return ("not " if body.get("neg") else "") + datalog.fmt_lit(datalog.Atom(body["pred"], tuple(dec(a) for a in body["args"]))) + (
            f" @{body.get('valid_from') or ''}..{body.get('valid_to') or ''}" if body.get("valid_from") or body.get("valid_to") else "")
    if kind in ("rule", "constraint"):
        return datalog.canonical_rule(datalog.parse_rule(body["text"]))
    if kind == "identity":
        return "".join(body["equation"].split())
    if kind in ("capability", "predicate", "concept", "task", "program"):
        return body["name"]
    return body["key"]


def record_id(kind: str, key: str) -> str:
    return ID_PREFIX[kind] + sha256(kind + "|" + key)[:15]


def normalize(kind: str, body: dict) -> dict:
    """스키마 검사와 정규화. 잘못된 본문은 HcmError."""
    if kind not in KINDS:
        raise HcmError("bad_kind", f"알 수 없는 레코드 종류: {kind}")
    if not isinstance(body, dict):
        raise HcmError("bad_record", "본문은 객체여야 합니다")
    b = dict(body)

    def need(k, t):
        if not isinstance(b.get(k), t) or b[k] == "":
            raise HcmError("bad_record", f"{kind}: {k} 필드가 필요합니다")
    if kind == "fact":
        if "text" in b:
            t = b.pop("text").strip()
            if t.startswith("not "):
                b["neg"], t = True, t[4:]
            a = datalog.parse_fact(t)
            from .util import enc
            b["pred"], b["args"] = a.pred, [enc(x) for x in a.args]
        need("pred", str), need("args", list)
        if not 1 <= len(b["args"]) <= 8 or any(not isinstance(dec(a), (int, str)) and type(dec(a)).__name__ != "Fraction" or isinstance(a, bool) for a in b["args"]):
            raise HcmError("bad_record", "사실의 인자는 1~8개의 문자열·수여야 합니다")
        datalog.parse_fact(datalog.fmt_lit(datalog.Atom(b["pred"], tuple(dec(a) for a in b["args"]))))
        b["neg"] = bool(b.get("neg"))
    elif kind in ("rule", "constraint"):
        need("text", str)
        r = datalog.parse_rule(b["text"])
        if (r.head is None) != (kind == "constraint") or not r.body:
            raise HcmError("bad_record", "규칙은 머리와 본문이, 제약은 본문만 있어야 합니다")
        if r.head and any(isinstance(l, datalog.Atom) and l == r.head for l in r.body):
            raise HcmError("bad_record", "머리와 같은 원자를 본문에 쓴 규칙은 의미가 없습니다")
        b["text"] = datalog.fmt_rule(r)
    elif kind == "capability":
        need("source", str)
        f = capdsl.parse_fn(b["source"])
        if f.name in capdsl.BUILTINS:
            raise HcmError("bad_record", f"내장 함수 이름은 쓸 수 없습니다: {f.name}")
        b["name"], b["signature"] = f.name, f.signature
        b["deps"], b["hash"] = sorted(capdsl.calls(f.body) - {f.name}), capdsl.fn_hash(f)
    elif kind == "program":
        need("lang", str), need("source", str), need("implements", str)
        if b["lang"] not in ("python", "node", "java", "csharp"):
            raise HcmError("bad_record", f"지원하지 않는 언어: {b['lang']}")
        b["name"] = f"{b['lang']}:{b['implements']}"
    elif kind == "identity":
        need("equation", str)
        from . import mathx
        mathx.split_equation(b["equation"])
    elif kind == "predicate":
        need("name", str)
        b["arity"] = int(b.get("arity") or 2)
        b["aliases"] = [str(a) for a in b.get("aliases") or []]
    elif kind == "concept":
        need("name", str)
        b["aliases"] = [str(a) for a in b.get("aliases") or []]
    elif kind == "task":
        need("name", str), need("signature", str), need("post", str)
        parse_signature(b["signature"]), capdsl.parse_fn(b["post"])
        if b.get("pre"):
            capdsl.parse_fn(b["pre"])
    else:
        need("key", str)
    if len(cjson(b)) > 256_000:
        raise HcmError("bad_record", "레코드가 너무 큽니다")
    return b


def parse_signature(sig: str):
    f = capdsl.parse_fn(f"fn _s{sig.strip()} = 0")
    return f.params, f.ret


def depends(kind: str, body: dict) -> dict:
    """이 레코드가 기대는 술어·능력 이름(삭제 영향 분석용)."""
    if kind == "rule":
        r = datalog.parse_rule(body["text"])
        return {"preds": sorted({l.pred for l in r.body if isinstance(l, datalog.Atom)} - {r.head.pred}), "caps": []}
    if kind == "capability":
        return {"preds": [], "caps": body.get("deps", [])}
    return {"preds": [], "caps": []}


class Knowledge:
    """추론에 쓰는 검증된 지식. 후보(candidate)는 들어오지 않는다."""

    def __init__(self, records=(), revision=0, now: str | None = None, include_unverified=False):
        self.revision, self.now = revision, now
        self.facts, self.neg, self.rules, self.funcs, self.caps = [], {}, [], {}, {}
        self.preds, self.aliases, self.identities, self.constraints, self.tasks = {}, {}, [], [], {}
        self.unsupported = []
        for r in records:
            if r.get("status") != "verified" and not include_unverified:
                continue
            try:
                self._add(r["id"], r["kind"], r["body"])
            except HcmError as e:
                self.unsupported.append({"id": r.get("id"), "reason": e.message})
        self.fact_index = {}
        for p, t, i in self.facts:
            self.fact_index.setdefault(p, {})[t] = i

    def _add(self, rid, kind, b):
        if kind == "fact":
            if self.now and ((b.get("valid_from") or "") > self.now or (b.get("valid_to") or "9") <= self.now):
                return
            t = tuple(dec(a) for a in b["args"])
            if b.get("neg"):
                self.neg[(b["pred"], t)] = rid
            else:
                self.facts.append((b["pred"], t, rid))
        elif kind in ("rule", "constraint"):
            r = datalog.parse_rule(b["text"])
            (self.rules if kind == "rule" else self.constraints).append(datalog.Rule(r.head, r.body, rid))
        elif kind == "capability":
            self.funcs[b["name"]] = capdsl.parse_fn(b["source"])
            self.caps[b["name"]] = {"id": rid, "implements": b.get("implements"), "signature": b["signature"]}
        elif kind == "predicate":
            self.preds[b["name"]] = b
            for a in [b["name"], b.get("label")] + b["aliases"]:
                if a:
                    self.aliases[a] = b["name"]
        elif kind == "concept":
            for a in b["aliases"]:
                self.aliases["=" + a] = b["name"]
        elif kind == "identity":
            self.identities.append((rid, b["equation"]))
        elif kind == "task":
            self.tasks[b["name"]] = b

    def resolve_cap(self, name: str):
        """이름 또는 구현하는 과제 id 로 능력을 찾는다."""
        if name in self.funcs:
            return name
        for n, c in sorted(self.caps.items()):
            if c["implements"] == name:
                return n
        return None

    def entity(self, name):
        return self.aliases.get("=" + name, name) if isinstance(name, str) else name

    def defined_preds(self):
        return {p for p, _, _ in self.facts} | {r.head.pred for r in self.rules}

    def functional_conflicts(self, pred, t):
        """함수형 술어(마지막 인자가 하나로 정해짐)에서 값이 다른 기존 사실."""
        if not self.preds.get(pred, {}).get("functional"):
            return []
        return [(u, i) for u, i in self.fact_index.get(pred, {}).items() if u[:-1] == t[:-1] and u[-1] != t[-1]]

    def with_context(self, ctx: dict | None):
        """요청에 딸린 임시 사실·규칙을 합친 (facts, rules). 저장 상태는 바꾸지 않는다."""
        if not ctx:
            return self.facts, self.rules
        if len(ctx.get("facts") or ()) > 20_000 or len(ctx.get("rules") or ()) > 200:
            raise HcmError("context_too_large", "임시 문맥이 너무 큽니다")
        fs = [(f[0], tuple(dec(a) for a in f[1]), f"ctx{i+1}") for i, f in enumerate(ctx.get("facts") or ())]
        for t in ctx.get("fact_text") or ():
            a = datalog.parse_fact(t)
            fs.append((a.pred, a.args, f"ctx{len(fs)+1}"))
        rs = []
        for i, t in enumerate(ctx.get("rules") or ()):
            r = datalog.parse_rule(t)
            rs.append(datalog.Rule(r.head, r.body, f"ctxr{i+1}"))
        return self.facts + fs, self.rules + rs
