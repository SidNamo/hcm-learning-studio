"""영상 분석: FFmpeg 메타데이터·프레임 추출·장면 전환 검출."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile

import numpy as np

from hcm_common.errors import HcmError

from . import image

FF = ["ffmpeg", "-hide_banner", "-nostdin", "-v", "error", "-threads", "2"]
SAFE = ["-protocol_whitelist", "file"]  # 재생목록을 통한 외부 접근 차단


def _run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise HcmError("timeout", "영상 처리 시간이 초과됐습니다", 422)
    if r.returncode:
        raise HcmError("bad_video", f"영상으로 해석할 수 없습니다: {r.stderr.decode(errors='replace')[-200:]}", 422)
    return r


def probe(path) -> dict:
    r = _run(["ffprobe", "-v", "error", *SAFE, "-show_format", "-show_streams", "-of", "json", path], 30)
    j = json.loads(r.stdout)
    v = next((s for s in j.get("streams", []) if s["codec_type"] == "video"), None)
    if not v:
        raise HcmError("bad_video", "영상 스트림이 없습니다", 422)
    a, b = (v.get("avg_frame_rate") or "0/1").split("/")
    dur = float(j["format"].get("duration") or v.get("duration") or 0)
    if dur > 3600:
        raise HcmError("too_large", "1시간보다 긴 영상은 처리하지 않습니다", 413)
    return {"format": j["format"].get("format_name"), "duration": round(dur, 3), "width": v["width"], "height": v["height"], "codec": v["codec_name"], "fps": round(float(a) / float(b or 1), 3) if float(b or 1) else None,
            "audio": any(s["codec_type"] == "audio" for s in j["streams"])}


def scenes(path, threshold=0.2) -> list[dict]:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-threads", "2", *SAFE, "-i", path, "-an", "-vf", f"scale=160:-2,format=rgb24,select='gt(scene,{threshold})',metadata=print:file=-", "-f", "null", "-"], capture_output=True, timeout=300)
    if r.returncode:
        raise HcmError("bad_video", "장면 전환을 분석할 수 없습니다", 422)
    out, t = [], None
    for l in r.stdout.decode(errors="replace").splitlines():
        if m := re.search(r"pts_time:([\d.]+)", l):
            t = float(m[1])
        elif (m := re.search(r"scene_score=([\d.]+)", l)) and t is not None:
            out.append({"time": round(t, 3), "score": float(m[1])})
    return out


def frame(path, t) -> bytes:
    r = _run([*FF, *SAFE, "-ss", str(max(0, t)), "-i", path, "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"], 60)
    if not r.stdout:
        raise HcmError("no_frame", "그 시각의 프레임이 없습니다", 422)
    return r.stdout


def analyze(data: bytes, frames=4) -> dict:
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "in")
        with open(p, "wb") as f:
            f.write(data)
        m = probe(p)
        sc = scenes(p)
        cuts = [0.0] + [s["time"] for s in sc] + [m["duration"]]
        seg = [{"start": a, "end": b} for a, b in zip(cuts, cuts[1:]) if b > a]
        for s in seg[:max(0, min(int(frames), 12))]:
            t = (s["start"] + s["end"]) / 2
            try:
                a = image.analyze(frame(p, t))
                s["frame"] = {"time": round(t, 3), "background": a["background"], "objects": [{k: o[k] for k in ("shape", "color", "bbox")} for o in a["objects"][:20]]}
            except HcmError as e:
                s["frame"] = {"error": e.message}
        return {**m, "scene_changes": sc, "segments": seg, "method": "FFmpeg scene 필터 + OpenCV 프레임 분석"}


def synth(rng) -> tuple[bytes, list[float]]:
    """단색 구간을 이어 붙인 영상과 정답 전환 시각."""
    fps, w, h = 10, 160, 120
    cols = list(image.COLORS)
    n, parts, cuts, t, last = rng.randint(2, 5), [], [], 0, None
    for i in range(n):
        c = rng.choice([x for x in cols if x != last and (last is None or np.abs(np.array(image.COLORS[x]) - np.array(image.COLORS[last])).sum() > 250)] or [x for x in cols if x != last])
        k = rng.randint(8, 25)
        parts.append(np.tile(np.array(image.COLORS[c], np.uint8), (k, h, w, 1)))
        t += k
        cuts.append(t / fps)
        last = c
    raw = np.concatenate(parts).tobytes()
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "o.mp4")
        subprocess.run([*FF, "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-c:v", "mpeg4", "-q:v", "3", p], input=raw, check=True, capture_output=True, timeout=60)
        with open(p, "rb") as f:
            return f.read(), cuts[:-1]


def score(pred: list[float], truth: list[float], tol=0.15) -> dict:
    left, tp = list(pred), 0
    for t in truth:
        m = min(left, key=lambda p: abs(p - t), default=None)
        if m is not None and abs(m - t) <= tol:
            left.remove(m)
            tp += 1
    p, r = tp / len(pred) if pred else 0.0, tp / len(truth) if truth else 0.0
    return {"f1": round(2 * p * r / (p + r), 4) if p + r else 0.0, "tolerance_s": tol}
