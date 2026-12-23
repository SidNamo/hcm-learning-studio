import os
import random
import time

import httpx
from fastapi import Body

from hcm_common import INTERFACE_VERSION, datasets
from hcm_common.errors import HcmError
from hcm_common.svc import internal_token, make_app

from . import VERSION

app = make_app("research", VERSION)
URLS = dict(x.split("=", 1) for x in os.environ.get("HCM_MODULE_URLS", "learning-hcm-1.0.0=http://learning-hcm-1-0:8000,learning-hcm-1.1.0=http://learning-hcm-1-1:8000").split(",") if "=" in x)
SPACE = {"join_order": ["greedy", "textual"], "mine_len": [1, 2, 3], "compose_depth": [1, 2, 3]}
EMPTY = {"ref": {"specialist_id": "research", "revision": 0, "state_hash": "empty"}, "records": []}


@app.get("/health")
def health():
    return {"status": "ok", "module": "research", "version": VERSION, "interface_version": INTERFACE_VERSION}


def post(url, path, body):
    r = httpx.post(url + path, json={**body, "state_ref": EMPTY["ref"], "records": []}, headers={"x-hcm-internal": internal_token()}, timeout=120, trust_env=False)
    if r.status_code != 200:
        raise HcmError("module_error", f"학습 모듈 오류 {r.status_code}", 502)
    return r.json()


def measure(url, opts, seed) -> dict:
    """추론(정확도·지연)과 학습(규칙 유도·합성 성공) 을 검증용 자료로 잰다. 홀드아웃은 쓰지 않는다."""
    out, ms = {}, 0.0
    with datasets.learning_context():
        for f, n in (("rule_combo", 16), ("rule_wide", 4)):
            it = datasets.generate(f, "validation", n, seed)
            rs = post(url, "/infer_batch", {"requests": [{k: i[k] for k in ("query", "context")} for i in it], "engine_options": opts})["results"]
            out[f] = sum(datasets.score(i, r) == "correct" for i, r in zip(it, rs)) / n
            ms += sum(r["stats"]["ms"] for r in rs)
        for g in ("kinship:cousin", "graph:two_step", "task:triangular", "task:squares"):
            t0 = time.monotonic()
            c = post(url, "/propose_learning", {"goal": {"evaluator": g, "seed": seed, "max_seconds": 1.5}, "engine_options": opts})["candidates"]
            ok = False
            for x in c:
                v = post(url, "/validate", {"kind": x["kind"], "body": x["body"], "seed": seed + 1})
                ok = ok or v["evidence"]["verdict"] == "pass"
            out[f"learn:{g}"] = float(ok)
            ms += (time.monotonic() - t0) * 1000
    return {"options": opts, "scores": out, "mean": round(sum(out.values()) / len(out), 4), "total_ms": round(ms, 1)}


@app.post("/study")
def study(req: dict = Body()):
    m = req["module"]
    url = URLS.get(m["id"].split("+")[0])
    if not url:
        raise HcmError("unknown_module", f"연구할 수 없는 모듈: {m['id']}", 404)
    rng, seed = random.Random(int(req.get("seed", 0))), int(req.get("seed", 0))
    cur = httpx.get(url + "/capabilities", headers={"x-hcm-internal": internal_token()}, timeout=10, trust_env=False).json()["options"]
    cur = {**cur, **(req.get("options") or {})}
    base = measure(url, cur, seed)
    hyp = []
    # 약한 곳에서 가설을 세운다
    if any(v < 1 for k, v in base["scores"].items() if k.startswith("learn:kinship")):
        hyp.append({"text": "사슬 길이가 짧아 먼 관계를 유도하지 못한다", "options": {**cur, "mine_len": min(3, cur["mine_len"] + 1)}})
    if any(v < 1 for k, v in base["scores"].items() if k.startswith("learn:task")):
        hyp.append({"text": "조합 깊이가 얕아 능력을 합성하지 못한다", "options": {**cur, "compose_depth": min(3, cur["compose_depth"] + 1)}})
    hyp.append({"text": "결합 순서를 바꾸면 추론이 빨라진다", "options": {**cur, "join_order": "textual" if cur["join_order"] == "greedy" else "greedy"}})
    while len(hyp) < min(int(req.get("trials", 6)), 12):
        o = {k: rng.choice(v) for k, v in SPACE.items()}
        if o != cur and all(o != h["options"] for h in hyp):
            hyp.append({"text": "무작위 탐색", "options": o})
    trials = [{**measure(url, h["options"], seed), "hypothesis": h["text"]} for h in hyp[:int(req.get("trials", 6))]]
    better = [t for t in trials if t["mean"] > base["mean"] or t["mean"] == base["mean"] and t["total_ms"] < base["total_ms"] * 0.8]
    # 고른 후보는 다른 시드로 한 번 더 확인한다
    best = None
    for t in sorted(better, key=lambda t: (-t["mean"], t["total_ms"])):
        a, b = measure(url, cur, seed + 1000), measure(url, t["options"], seed + 1000)
        if b["mean"] > a["mean"] or b["mean"] == a["mean"] and b["total_ms"] < a["total_ms"] * 0.8:
            best = {**t, "confirm": {"baseline": a, "candidate": b}}
            break
    return {"hypotheses": [h["text"] for h in hyp], "baseline": base, "trials": trials, "best": best, "gaps_seen": len(req.get("gaps") or []), "split": "validation"}
