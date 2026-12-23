"""연산 장치 감지·짧은 실측·추천(09). 추론·논리·SQLite 는 CPU 전용이고, 텐서 작업(similarity)만 GPU 후보다."""
from __future__ import annotations

import json
import os
import platform

from hcm_common import datasets
from hcm_common.errors import HcmError
from hcm_common.util import new_id

from .clients import Service

TASKS = {
    "learning": {"title": "구조 추론·학습", "devices": ["cpu"], "why": "그래프·Datalog·DSL 은 GPU 구현이 없습니다"},
    "similarity": {"title": "벡터 유사도(텐서)", "devices": ["cpu", "gpu", "hybrid"], "why": "행렬 곱이라 GPU 로 나눌 수 있습니다"},
    "image": {"title": "이미지·영상 분석", "devices": ["cpu"], "why": "OpenCV·FFmpeg CPU 구현만 있습니다"},
}


class Compute:
    def __init__(self, core, gpu_url=None):
        self.c, self.db = core, core.db
        self.gpu_svc = Service(gpu_url, core.token, "GPU worker", 60) if gpu_url else None

    def gpu(self) -> dict:
        if not self.gpu_svc:
            return {"available": False, "reason": "gpu-worker 가 연결되지 않았습니다(docker compose --profile gpu)"}
        h = self.gpu_svc.health(2)
        if h.get("status") != "ok":
            return {"available": False, "reason": h.get("reason") or "gpu-worker 에서 GPU 를 쓸 수 없습니다"}
        return {"available": True, **{k: h.get(k) for k in ("name", "vram_total", "vram_used", "utilization", "runtime")}}

    def detect(self) -> dict:
        cpu = {"arch": platform.machine(), "logical_cores": os.cpu_count(), "usable_cores": len(os.sched_getaffinity(0)), "model": None}
        try:
            cpu["model"] = next((l.split(":", 1)[1].strip() for l in open("/proc/cpuinfo") if l.lower().startswith(("model name", "cpu part"))), None)
            ram = next(int(l.split()[1]) * 1024 for l in open("/proc/meminfo") if l.startswith("MemTotal"))
        except (OSError, StopIteration):
            ram = None
        g = self.gpu()
        return {"cpu": cpu, "ram_bytes": ram, "gpu": g, "remote": "LLM 공급자는 원격 추론이라 이 장치 목록과 별개입니다", "tasks": {k: {**v, "available": [d for d in v["devices"] if d == "cpu" or g["available"]]} for k, v in TASKS.items()}, "setting": self.c.cfg("compute.device")}

    def require(self, task, device) -> str:
        """강제 지정이 불가능하면 오류, auto 면 CPU 로 대체하고 이유를 남긴다. 실제 쓸 장치를 돌려준다."""
        t = TASKS[task]
        if device == "auto":
            return self.recommend(task)["device"]
        if device not in t["devices"]:
            raise HcmError("device_unsupported", f"{t['title']} 은(는) {device} 를 지원하지 않습니다: {t['why']}", 409)
        if device != "cpu" and not (g := self.gpu())["available"]:
            raise HcmError("device_unavailable", f"{device} 를 쓸 수 없습니다: {g['reason']}. CPU 또는 AUTO 를 고르세요", 409)
        return device

    def record(self, task, device, status, ms=None, mem=None, acc=None, detail=None):
        self.db.insert("compute_runs", id=new_id("cmp"), ts=self.c.clock.iso(), task=task, device=device, status=status, latency_ms=ms, memory_bytes=mem, accuracy=acc, detail=detail or {})

    def benchmark(self) -> list[dict]:
        """짧은 대표 작업을 실제로 돌린다."""
        items = datasets.generate("rule_combo", "validation", 10, 3)
        for m in self.c.registry.list("learning"):
            if m["status"] in ("removed", "rejected"):
                continue
            try:
                rs = self.c.registry.engine(m["id"]).infer_batch({"ref": {"specialist_id": "bench", "revision": 0, "state_hash": "empty"}, "records": []}, items)
                ok = sum(datasets.score(i, r) == "correct" for i, r in zip(items, rs)) / len(items)
                self.record("learning", "cpu", "ok", sum(r["stats"]["ms"] for r in rs) / len(rs), None, ok, {"module": m["id"], "unit": "ms/query"})
            except HcmError as e:
                self.record("learning", "cpu", "error", detail={"module": m["id"], "error": e.message})
        base = None
        for d in ("cpu", "gpu", "hybrid"):
            try:
                r = self.similarity({"bench": {"n": 20000, "d": 128, "q": 32, "seed": 1}, "k": 10}, d)
                ids = [{j for _, j in row} for row in r["top"]]
                base = base or ids
                acc = sum(len(a & b) / max(1, len(b)) for a, b in zip(ids, base)) / len(base)  # CPU 결과와의 상위 k 일치율
                self.record("similarity", d, "ok", r["compute_ms"], r.get("bytes"), round(acc, 4), {"split": r.get("split")})
            except HcmError as e:
                self.record("similarity", d, "unavailable", detail={"reason": e.message})
        return self.runs()

    def runs(self, limit=50):
        rs = self.db.q("SELECT * FROM compute_runs ORDER BY ts DESC, rowid DESC LIMIT ?", limit)
        for r in rs:
            r["detail"] = json.loads(r["detail"] or "{}")
        return rs

    def recommend(self, task) -> dict:
        t, g = TASKS[task], self.gpu()
        can = [d for d in t["devices"] if d == "cpu" or g["available"]]
        if can == ["cpu"]:
            why = t["why"] if t["devices"] == ["cpu"] else f"GPU 를 쓸 수 없어 CPU 로 대체합니다: {g['reason']}"
            return {"task": task, "device": "cpu", "reason": why, "fallback": t["devices"] != ["cpu"], "measured": None}
        ms = {}
        for d in can:
            r = self.db.one("SELECT latency_ms,accuracy FROM compute_runs WHERE task=? AND device=? AND status='ok' ORDER BY ts DESC LIMIT 1", task, d)
            if r and (r["accuracy"] is None or r["accuracy"] >= 0.99):
                ms[d] = r["latency_ms"]
        if len(ms) < 2:
            return {"task": task, "device": "cpu", "reason": "비교할 실측이 부족해 CPU 를 씁니다. 장치 벤치마크를 실행하세요", "fallback": False, "measured": ms or None}
        b = min(ms, key=ms.get)
        return {"task": task, "device": b, "reason": f"실측 지연이 가장 짧습니다: {', '.join(f'{k} {v:.2f}ms' for k, v in sorted(ms.items(), key=lambda x: x[1]))}", "fallback": False, "measured": ms}

    def similarity(self, req, device="auto") -> dict:
        """텐서 작업 실행. hybrid 는 문서 행렬을 실제로 나눠 CPU·GPU 에서 동시에 계산해 합친다."""
        d = self.require("similarity", device)
        cpu = Service(self.c.engines.row("engines-cpu")["url"], self.c.token, "CPU 분석 엔진", 60)
        if d == "cpu":
            return {**cpu.post("/similarity", req), "requested": device}
        try:
            if d == "gpu":
                return {**self.gpu_svc.post("/similarity", req), "requested": device}
            from concurrent.futures import ThreadPoolExecutor
            n = req["bench"]["n"] if "bench" in req else len(req["docs"])
            cut = n // 4
            with ThreadPoolExecutor(2) as ex:
                a, b = ex.submit(cpu.post, "/similarity", {**req, "slice": [0, cut]}), ex.submit(self.gpu_svc.post, "/similarity", {**req, "slice": [cut, n]})
                a, b = a.result(), b.result()
            k = int(req.get("k", 10))
            return {"top": [sorted(x + y, key=lambda t: (-t[0], t[1]))[:k] for x, y in zip(a["top"], b["top"])], "compute_ms": max(a["compute_ms"], b["compute_ms"]), "device": "hybrid", "split": {"cpu": cut, "gpu": n - cut}, "requested": device, "bytes": a["bytes"] + b["bytes"]}
        except HcmError as e:
            if device != "auto":
                raise
            self.c.event("compute.fallback", f"GPU 작업이 실패해 CPU 로 다시 계산합니다: {e.message}")
            return {**cpu.post("/similarity", req), "requested": device, "fallback": e.code}
