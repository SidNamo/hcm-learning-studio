#!/usr/bin/env python3
"""통제 비교 벤치마크(11, 23 C09). 실제로 실행한 결과만 benchmarks/results/<UTC>/ 에 저장한다.

  python benchmarks/run.py [--n 40] [--seed 2026] [--llm]

조건
  before / after   : 학습 전후 structure_only (엔진 1.0.0, 1.1.0)
  no_teacher       : 교사 없이 스스로 배운 것만(ablation)
  transfer         : 1.1.0 이 배운 것을 1.0.0 으로 전이(학생 협력 ablation)
  llm_only, rag, hybrid : --llm 과 NVIDIA_API_KEY 가 있을 때만. 없으면 '미검증'으로 기록
교사 후보는 기본적으로 저장소의 고정 후보(tests/fakes 의 답)를 쓴다. 실제 LLM 의 교사 품질을 재는 것이 아니다.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import pathlib
import platform
import re
import resource
import subprocess
import sys
import time
from collections import Counter

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests/fakes")]
import dev_stack  # noqa: E402

sys.path[:0] = [str(ROOT / p) for p in dev_stack.PATHS]
from hcm_common import datasets, tasks  # noqa: E402
from hcm_common.knowledge import Knowledge, normalize, record_id, record_key  # noqa: E402
from hcm_common.util import cjson, enc  # noqa: E402
from hcm_learning_1_0 import EngineV1_0  # noqa: E402
from hcm_learning_1_1 import EngineV1_1  # noqa: E402

FAMILIES = ["kinship", "graph", "graph_path", "unit_convert", "arithmetic", "list", "string", "expression", "rule_combo", "rule_wide", "compose", "synth"]


class BM25:
    """RAG 기준선 검색기(순수 파이썬)."""

    def __init__(self, docs, k1=1.5, b=0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.t = [Counter(self.tok(d)) for d in docs]
        self.len = [sum(c.values()) for c in self.t]
        self.avg = sum(self.len) / max(1, len(docs))
        self.df = Counter(w for c in self.t for w in c)

    @staticmethod
    def tok(s):
        return re.findall(r"\w+", s.lower())

    def top(self, q, k=5):
        def sc(i):
            s = 0.0
            for w in set(self.tok(q)):
                f = self.t[i].get(w, 0)
                if f:
                    idf = math.log(1 + (len(self.docs) - self.df[w] + 0.5) / (self.df[w] + 0.5))
                    s += idf * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
            return s
        r = sorted(((sc(i), i) for i in range(len(self.docs))), reverse=True)[:k]
        return [self.docs[i] for s, i in r if s > 0]


def rec(kind, body):
    b = normalize(kind, body)
    return {"id": record_id(kind, record_key(kind, b)), "kind": kind, "body": b, "status": "verified"}


def learn(engine, teacher: bool) -> tuple[list, dict]:
    """검증을 통과한 것만 상태에 넣는다. 학습 비용(시간·후보 수)을 함께 잰다."""
    from nvidia_fake import RULES, SOLUTIONS
    t0, st = time.monotonic(), {"proposed": 0, "verified": 0, "rejected": 0, "by": Counter()}
    recs = [rec("fact", {"pred": "unit_factor", "args": [a, b, enc(datasets.unit_ratio(a, b))]}) for a, b in datasets.UNIT_EDGES]

    def offer(cands, by):
        for c in cands:
            st["proposed"] += 1
            ev = engine.validate(Knowledge(recs), c["kind"], normalize(c["kind"], c["body"]), 11)
            if ev["verdict"] == "pass":
                r = rec(c["kind"], c["body"])
                if all(x["id"] != r["id"] for x in recs):
                    recs.append(r)
                    st["verified"] += 1
                    st["by"][by] += 1
            else:
                st["rejected"] += 1
    for rnd in range(2):  # 두 번째 바퀴는 먼저 배운 능력을 조합에 쓴다
        for w in datasets.WORLDS:
            offer(engine.propose(Knowledge(recs), {"evaluator": w, "seed": 1})["candidates"], "self")
            have = {normalize("rule", r["body"])["text"].split("(")[0] for r in recs if r["kind"] == "rule"}
            if teacher:
                for p in datasets.WORLDS[w].doc:
                    if p in RULES and p not in have:
                        offer([{"kind": "rule", "body": {"text": r}} for r in RULES[p]], "teacher")
        for t in tasks.TASKS:
            if any(r["kind"] == "capability" and r["body"].get("implements") == t for r in recs):
                continue
            c = engine.propose(Knowledge(recs), {"evaluator": f"task:{t}", "seed": 1, "max_seconds": 0.6})["candidates"]
            offer(c, "self")
            if teacher and not any(r["kind"] == "capability" and r["body"].get("implements") == t for r in recs):
                offer([{"kind": "capability", "body": {"source": SOLUTIONS[t], "implements": t}}], "teacher")
    st.update(by=dict(st["by"]), seconds=round(time.monotonic() - t0, 2), bytes=sum(len(cjson(r)) for r in recs))
    return recs, st


def summarize(cond, fam, items, results, raw, extra=None):
    sc = [datasets.score(i, r) for i, r in zip(items, results)]
    ms = sorted(r["stats"]["ms"] for r in results)
    n = len(items)
    for i, r, s in zip(items, results, sc):
        raw.append({"condition": cond, "id": i["id"], "score": s, "reason": r.get("reason"), "ms": r["stats"]["ms"], "expected": i["expected"], "got": r.get("value") if len(cjson(r.get("value"))) < 400 else "(생략)"})
    return {"condition": cond, "family": fam, "status": "ok", "n": n, "accuracy": round(sc.count("correct") / n, 4), "abstain_rate": round(sc.count("abstain") / n, 4), "error_rate": round(sc.count("wrong") / n, 4),
            "p50_ms": round(ms[n // 2], 3), "p95_ms": round(ms[min(n - 1, int(n * .95))], 3), "llm_calls": 0, "tokens": 0, **(extra or {})}


def llm_conditions(n, seed, recs, raw) -> list[dict]:
    """같은 모델·같은 입력으로 LLM only / RAG / hybrid. 무료로 확인한 모델과 키가 있을 때만."""
    import httpx
    key, model = os.environ.get("NVIDIA_API_KEY"), os.environ.get("HCM_BENCH_MODEL")
    base = os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")
    docs = [r["body"].get("source") or r["body"].get("text") or cjson(r["body"]) for r in recs]
    ix, rows, e = BM25(docs), [], EngineV1_1()
    kb = Knowledge(recs)
    from hcm_llm_nvidia.client import NvidiaClient
    c = NvidiaClient(base, key, http=httpx.Client(timeout=120))

    def ask(msgs):
        t0 = time.monotonic()
        ev = list(c.generate({"request_id": str(time.time_ns()), "model": model, "messages": msgs, "temperature": 0, "max_tokens": 400, "lane": "chat"}))[-1]
        u = ev.get("usage") or {}
        return ev.get("text", ""), ev.get("attempts", 1), u.get("total_tokens", 0), (time.monotonic() - t0) * 1000, ev["e"] == "done"

    def parse(txt, item):
        m = re.search(r"\{.*\}", txt, re.S)
        try:
            v = json.loads(m.group())["answer"]
        except (AttributeError, ValueError, KeyError, TypeError):
            return {"status": "abstain"}
        if v is None:
            return {"status": "abstain"}
        if "set" in item["expected"]:
            return {"status": "answered", "answers": [{"bindings": {"X": x}} for x in (v if isinstance(v, list) else [v])]}
        return {"status": "answered", item.get("field", "value"): v, "value": v}
    sysm = '문제를 풀고 JSON 하나로만 답하라: {"answer": 값}. 목록을 묻는 관계 질의는 X 값의 배열, 모르면 null. 분수는 {"$q":"a/b"}.'
    for fam in [f for f in FAMILIES if f != "rule_wide"]:
        items = datasets.generate(fam, "holdout", n, seed)
        for cond in ("llm_only", "rag", "hybrid"):
            rs, calls, tok, fail = [], 0, 0, 0
            for it in items:
                q = cjson({"query": it["query"], "context": it["context"]})
                if cond == "hybrid":
                    r = e.infer(kb, it)
                    if r["status"] in ("answered", "empty"):
                        rs.append(r)
                        continue
                ctx = "\n참고 지식:\n" + "\n".join(ix.top(q)) if cond == "rag" else ""
                t, k, u, ms, ok = ask([{"role": "system", "content": sysm + ctx}, {"role": "user", "content": q}])
                calls, tok, fail = calls + k, tok + u, fail + (not ok)
                rs.append({**parse(t, it), "stats": {"ms": ms}})
            rows.append(summarize(cond, fam, items, rs, raw, {"llm_calls": calls, "tokens": tok, "llm_failures": fail, "llm_model": model}))
    return rows


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--n", type=int, default=40)
    a.add_argument("--seed", type=int, default=2026)
    a.add_argument("--llm", action="store_true")
    a.add_argument("--out", default=str(ROOT / "benchmarks/results"))
    o = a.parse_args()
    raw, rows, learned = [], [], {}
    eng = {"1.0.0": EngineV1_0(), "1.1.0": EngineV1_1()}
    items = {f: datasets.generate(f, "holdout", o.n if f != "rule_wide" else max(5, o.n // 4), o.seed) for f in FAMILIES}
    states = {}
    for v, e in eng.items():
        states[f"structure_only {v} before"] = (e, [])
        for t in (True, False):
            r, st = learn(e, t)
            learned[f"{v} {'teacher' if t else 'no_teacher'}"] = st
            states[f"structure_only {v} {'after' if t else 'after(교사 없음)'}"] = (e, r)
    # 전이: 1.1.0 이 배운 레코드를 1.0.0 이 스스로 다시 검증해 받아들인다
    src, dst = states["structure_only 1.1.0 after(교사 없음)"][1], list(states["structure_only 1.0.0 after(교사 없음)"][1])
    t0, ok = time.monotonic(), 0
    for r in src:
        if all(x["id"] != r["id"] for x in dst) and (r["kind"] == "fact" or eng["1.0.0"].validate(Knowledge(dst), r["kind"], r["body"], 21)["verdict"] == "pass"):
            dst.append(r)
            ok += 1
    learned["1.0.0 transfer"] = {"accepted": ok, "seconds": round(time.monotonic() - t0, 2)}
    states["structure_only 1.0.0 after(교사 없음+전이)"] = (eng["1.0.0"], dst)
    for cond, (e, r) in states.items():
        kb = Knowledge(r)
        for f in FAMILIES:
            rows.append(summarize(cond, f, items[f], [e.infer(kb, i) for i in items[f]], raw))
    why = None if o.llm and os.environ.get("NVIDIA_API_KEY") and os.environ.get("HCM_BENCH_MODEL") else "미검증(키 없음)"
    if why:
        rows += [{"condition": c, "family": "(전체)", "status": "unverified", "reason": why} for c in ("llm_only", "rag", "hybrid")]
    else:
        rows += llm_conditions(min(o.n, 20), o.seed, states["structure_only 1.1.0 after"][1], raw)
    rows.append({"condition": "gpu similarity", "family": "(전체)", "status": "unverified", "reason": "미검증(GPU 없음)"})
    cpu = next((l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.startswith("model name")), platform.processor())
    g = lambda *x: subprocess.run(["git", *x], capture_output=True, text=True, cwd=ROOT).stdout.strip()
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    d = pathlib.Path(o.out) / ts
    d.mkdir(parents=True)
    env = {"cpu": cpu, "cores": os.cpu_count(), "arch": platform.machine(), "python": platform.python_version(), "commit": g("rev-parse", "HEAD"), "dirty": bool(g("status", "--porcelain")), "dataset_revision": datasets.DATASET_REVISION, "max_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024, "gpu": None}
    s = {"finished_at": ts, "command": f"python benchmarks/run.py --n {o.n} --seed {o.seed}" + (" --llm" if o.llm else ""), "n": o.n, "seed": o.seed, "split": "holdout", "env": env, "learning": learned, "fingerprints": {f: datasets.fingerprint(i) for f, i in items.items()}, "cost": {"llm_usd": 0, "note": "외부 API 를 부르지 않음"} if why else {"note": "제공자 화면에서 확인"},
         "notes": ["교사 후보는 저장소의 고정 후보다. 실제 LLM 교사의 품질을 뜻하지 않는다", "정답은 학습 엔진과 별개의 기준 구현이 만든다", "합성 문제 결과이며 범용 지능이나 LLM 대비 우위를 뜻하지 않는다"], "rows": rows}
    (d / "summary.json").write_text(json.dumps(s, ensure_ascii=False, indent=1))
    with open(d / "raw.jsonl", "w") as f:
        for r in raw:
            f.write(cjson(r) + "\n")
    print(d)
    for r in rows:
        print(f"{r['condition']:<42} {r['family']:<13} " + (f"정확 {r['accuracy']:.2f} 보류 {r['abstain_rate']:.2f} 오답 {r['error_rate']:.2f} p95 {r['p95_ms']}ms" if r["status"] == "ok" else r["reason"]))
    print(json.dumps(learned, ensure_ascii=False))


if __name__ == "__main__":
    main()
