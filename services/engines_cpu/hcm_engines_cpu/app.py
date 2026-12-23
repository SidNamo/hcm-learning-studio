"""실행·평가 엔진 계약: capabilities, health, validate_input, execute, cancel, artifact_manifest, evaluate."""
import base64
import json
import platform
import shutil
import time

import cv2
import numpy as np
from fastapi import Body, File, Form, UploadFile

from hcm_common import INTERFACE_VERSION, datasets
from hcm_common.errors import HcmError
from hcm_common.svc import make_app

from . import VERSION, image, video

app = make_app("engines-cpu", VERSION)
started = time.time()
OPS = {"image.analyze": ["image/png", "image/jpeg", "image/webp", "image/bmp"], "video.analyze": ["video/mp4", "video/webm", "video/x-matroska", "video/quicktime", "video/x-msvideo"], "video.frame": ["video/mp4", "video/webm", "video/x-matroska", "video/quicktime", "video/x-msvideo"]}


def probe():
    """실제로 돌려 본 기능만 사용 가능으로 표시한다."""
    r = {}
    try:
        png, truth = image.synth(datasets.rng_for("probe:image", "validation", 0, 0))
        r["image.analyze"] = {"available": image.analyze(png)["count"] == len(truth), "reason": None}
    except Exception as e:
        r["image.analyze"] = {"available": False, "reason": str(e)[:200]}
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        r["video.analyze"] = r["video.frame"] = {"available": False, "reason": "ffmpeg 가 없습니다"}
    else:
        try:
            v, _ = video.synth(datasets.rng_for("probe:video", "validation", 0, 0))
            r["video.analyze"] = r["video.frame"] = {"available": video.analyze(v, 1)["duration"] > 0, "reason": None}
        except Exception as e:
            r["video.analyze"] = r["video.frame"] = {"available": False, "reason": str(e)[:200]}
    return r


PROBED = probe()


@app.get("/health")
def health():
    return {"status": "ok", "module": "engines-cpu", "version": VERSION, "interface_version": INTERFACE_VERSION, "uptime": round(time.time() - started, 1)}


@app.get("/capabilities")
def capabilities():
    return {"capabilities": [k for k, v in PROBED.items() if v["available"]] + ["similarity", "evaluate"], "operations": {k: {**PROBED[k], "input_mime": m} for k, m in OPS.items()}, "devices": ["cpu"],
            "versions": {"opencv": cv2.__version__, "numpy": np.__version__, "arch": platform.machine()}, "license": {"opencv": "Apache-2.0", "ffmpeg": "LGPL/GPL(배포판 빌드)"}, "cost": "무료(로컬)"}


def sniff(data: bytes) -> str | None:
    h = data[:16]
    if h.startswith(b"\x89PNG"):
        return "image/png"
    if h.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if h[:4] == b"RIFF":
        return {b"WEBP": "image/webp", b"AVI ": "video/x-msvideo", b"WAVE": "audio/wav"}.get(h[8:12])
    if h.startswith(b"BM"):
        return "image/bmp"
    if h[4:8] == b"ftyp":
        return "video/quicktime" if h[8:10] == b"qt" else "video/mp4"
    if h.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    return None


@app.post("/validate_input")
def validate_input(op: str = Form(), file: UploadFile = File()):
    data = file.file.read()
    m = sniff(data)
    if op not in OPS:
        raise HcmError("unsupported", f"지원하지 않는 작업: {op}", 422)
    if m not in OPS[op] and not (m == "video/webm" and "video/x-matroska" in OPS[op]):
        raise HcmError("bad_mime", f"실제 파일 형식이 맞지 않습니다: {m}", 415)
    image.decode(data) if op.startswith("image") else None
    return {"ok": True, "mime": m, "bytes": len(data)}


@app.post("/execute")
def execute(op: str = Form(), params: str = Form("{}"), file: UploadFile = File()):
    p = json.loads(params)
    if op not in OPS:
        raise HcmError("unsupported", f"지원하지 않는 작업: {op}", 422)
    if not PROBED[op]["available"]:
        raise HcmError("engine_unavailable", PROBED[op]["reason"] or "사용할 수 없습니다", 409)
    validate_input(op, file)
    file.file.seek(0)
    data, t0 = file.file.read(), time.monotonic()
    arts = []
    if op == "image.analyze":
        r = image.analyze(data)
    elif op == "video.analyze":
        r = video.analyze(data, p.get("frames", 4))
    else:
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "in")
            open(f, "wb").write(data)
            png = video.frame(f, float(p.get("time", 0)))
        r = {"time": float(p.get("time", 0)), "bytes": len(png)}
        arts = [{"name": "frame.png", "mime": "image/png", "data": base64.b64encode(png).decode()}]
    return {"result": r, "artifacts": arts, "ms": round((time.monotonic() - t0) * 1000, 1), "device": "cpu", "engine": "engines-cpu", "version": VERSION}


@app.post("/evaluate")
def evaluate(req: dict = Body()):
    """합성 자료로 실제 분석기를 채점한다. 항목마다 F1 이 0.99 이상이면 정답으로 센다."""
    fam, n, split, seed = req["family"], int(req["n"]), req["split"], int(req.get("seed", 0))
    f1, extra, ms = [], [], []
    for i in range(n):
        r = datasets.rng_for(fam, split, seed, i)
        if fam == "image_shapes":
            data, truth = image.synth(r)
            t0 = time.monotonic()
            s = image.score(image.analyze(data)["objects"], truth)
            extra.append(s["mean_iou"])
        elif fam == "video_scenes":
            data, truth = video.synth(r)
            t0 = time.monotonic()
            s = video.score([x["time"] for x in video.analyze(data, 0)["scene_changes"]], truth)
        else:
            raise HcmError("unsupported", fam, 422)
        ms.append((time.monotonic() - t0) * 1000)
        f1.append(s["f1"])
    ok = sum(x >= 0.99 for x in f1)
    ms.sort()
    return {"n": n, "correct": ok, "wrong": n - ok, "abstain": 0, "p50_ms": round(ms[n // 2], 2), "p95_ms": round(ms[min(n - 1, int(n * .95))], 2),
            "detail": {"mean_f1": round(sum(f1) / n, 4), "mean_iou": round(sum(extra) / n, 4) if extra else None, "metric": "모양·색·위치 F1 (IoU≥0.5)" if extra else "전환 시각 F1 (±0.15초)"}}


@app.post("/similarity")
def similarity(req: dict = Body()):
    """텐서 연산 대표 작업: 질의·문서 벡터의 코사인 유사도 상위 k. 장치 비교 시험에도 쓴다."""
    return similarity_cpu(req)


def similarity_cpu(req):
    t0 = time.monotonic()
    if "bench" in req:
        g = np.random.default_rng(int(req["bench"].get("seed", 0)))
        n, d, q = (int(req["bench"][k]) for k in ("n", "d", "q"))
        if n * d > 50_000_000:
            raise HcmError("too_large", "시험 크기가 너무 큽니다", 413)
        D, Q = g.standard_normal((n, d), np.float32), g.standard_normal((q, d), np.float32)
    else:
        D, Q = np.asarray(req["docs"], np.float32), np.asarray(req["queries"], np.float32)
    lo, hi = req.get("slice") or (0, len(D))
    D = D[lo:hi]
    t1 = time.monotonic()
    D = D / np.maximum(np.linalg.norm(D, axis=1, keepdims=True), 1e-9)
    Q = Q / np.maximum(np.linalg.norm(Q, axis=1, keepdims=True), 1e-9)
    S = Q @ D.T
    k = min(int(req.get("k", 10)), S.shape[1])
    ix = np.argpartition(-S, k - 1, axis=1)[:, :k]
    top = [sorted(((round(float(S[i, j]), 5), int(j) + lo) for j in row), key=lambda x: (-x[0], x[1])) for i, row in enumerate(ix)]
    return {"top": top, "compute_ms": round((time.monotonic() - t1) * 1000, 3), "total_ms": round((time.monotonic() - t0) * 1000, 3), "device": "cpu", "bytes": int(D.nbytes + Q.nbytes + S.nbytes)}
