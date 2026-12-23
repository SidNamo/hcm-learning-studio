import threading
import time

import numpy as np
from fastapi import Body

from hcm_common import INTERFACE_VERSION
from hcm_common.errors import HcmError
from hcm_common.svc import make_app

from . import VERSION

app = make_app("gpu-worker", VERSION)
LOCK = threading.Lock()  # GPU 작업 예약: 한 번에 하나
try:
    import cupy as cp
    N, WHY = cp.cuda.runtime.getDeviceCount(), None
    if not N:
        WHY = "CUDA 장치가 없습니다"
except Exception as e:  # 드라이버·런타임이 없으면 어떤 예외든 날 수 있다
    cp, N, WHY = None, 0, f"CUDA 를 쓸 수 없습니다: {type(e).__name__}: {str(e)[:150]}"


@app.get("/health")
def health():
    b = {"module": "gpu-worker", "version": VERSION, "interface_version": INTERFACE_VERSION}
    if not N:
        return {**b, "status": "unavailable", "reason": WHY}
    free, tot = cp.cuda.runtime.memGetInfo()
    return {**b, "status": "ok", "name": cp.cuda.runtime.getDeviceProperties(0)["name"].decode(), "vram_total": tot, "vram_used": tot - free, "utilization": None, "runtime": f"CUDA {cp.cuda.runtime.runtimeGetVersion()}"}


@app.get("/capabilities")
def capabilities():
    return {"capabilities": ["similarity"] if N else [], "devices": ["gpu"] if N else [], "reason": WHY}


@app.post("/similarity")
def similarity(req: dict = Body()):
    if not N:
        raise HcmError("device_unavailable", WHY, 409)
    if "bench" in req:
        g = np.random.default_rng(int(req["bench"].get("seed", 0)))
        n, d, q = (int(req["bench"][k]) for k in ("n", "d", "q"))
        D, Q = g.standard_normal((n, d), np.float32), g.standard_normal((q, d), np.float32)
    else:
        D, Q = np.asarray(req["docs"], np.float32), np.asarray(req["queries"], np.float32)
    lo, hi = req.get("slice") or (0, len(D))
    D, k = D[lo:hi], int(req.get("k", 10))
    with LOCK:
        t0, step, out = time.monotonic(), len(D), []
        while True:
            try:
                q = cp.asarray(Q)
                q /= cp.maximum(cp.linalg.norm(q, axis=1, keepdims=True), 1e-9)
                parts, used = [], 0
                for i in range(0, len(D), step):
                    x = cp.asarray(D[i:i + step])
                    x /= cp.maximum(cp.linalg.norm(x, axis=1, keepdims=True), 1e-9)
                    s = q @ x.T
                    kk = min(k, s.shape[1])
                    ix = cp.argpartition(-s, kk - 1, axis=1)[:, :kk]
                    parts.append((cp.asnumpy(cp.take_along_axis(s, ix, 1)), cp.asnumpy(ix) + i + lo))
                    used = max(used, int(x.nbytes + s.nbytes))
                break
            except cp.cuda.memory.OutOfMemoryError:  # 나눠서 다시, 그래도 안 되면 오류
                cp.get_default_memory_pool().free_all_blocks()
                step //= 2
                if step < 256:
                    raise HcmError("gpu_oom", "GPU 메모리가 부족합니다", 507)
        for r in range(len(Q)):
            c = [(round(float(v), 5), int(j)) for s, ix in parts for v, j in zip(s[r], ix[r])]
            out.append(sorted(c, key=lambda t: (-t[0], t[1]))[:k])
        cp.cuda.Stream.null.synchronize()
        ms = (time.monotonic() - t0) * 1000
    return {"top": out, "compute_ms": round(ms, 3), "device": "gpu", "bytes": used, "chunks": len(parts)}
