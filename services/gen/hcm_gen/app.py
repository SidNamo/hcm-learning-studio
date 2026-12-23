"""ComfyUI 연결. 워크플로(API 형식 JSON)의 {{prompt}} {{negative}} {{seed}} {{width}} {{height}} 자리에 값을 넣는다."""
import base64
import json
import os
import pathlib
import random
import time
import uuid
from urllib.parse import urlparse

import httpx
from fastapi import File, Form, UploadFile

from hcm_common import INTERFACE_VERSION
from hcm_common.errors import HcmError
from hcm_common.svc import make_app

from . import VERSION

app = make_app("gen", VERSION)
URL = os.environ.get("COMFYUI_URL", "").rstrip("/")
FLOWS = pathlib.Path(os.environ.get("HCM_WORKFLOWS", "/workflows"))
OPS = {"image.generate": "image.json", "video.generate": "video.json"}
MIME = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp", ".gif": "image/gif", ".mp4": "video/mp4", ".webm": "video/webm"}
MAX_OUT = 200 << 20


def client():
    if urlparse(URL).scheme not in ("http", "https"):
        raise HcmError("engine_unavailable", "COMFYUI_URL 이 설정되지 않았습니다", 409)
    return httpx.Client(base_url=URL, timeout=30, follow_redirects=False, trust_env=False)


def status():
    out = {}
    try:
        with client() as c:
            r = c.get("/system_stats")
            r.raise_for_status()
            nodes = set(c.get("/object_info").json())
        why = None
    except HcmError as e:
        why, nodes = e.message, set()
    except (httpx.HTTPError, ValueError) as e:
        why, nodes = f"ComfyUI 에 연결할 수 없습니다({type(e).__name__})", set()
    for op, f in OPS.items():
        reason = why
        if not reason:
            if not (FLOWS / f).exists():
                reason = f"워크플로가 없습니다: {f}"
            else:
                miss = {n["class_type"] for n in json.loads((FLOWS / f).read_text()).values()} - nodes
                reason = f"ComfyUI 에 없는 노드: {', '.join(sorted(miss))}" if miss else None
        out[op] = {"available": reason is None, "reason": reason}
    return out


@app.get("/health")
def health():
    return {"status": "ok", "module": "gen", "version": VERSION, "interface_version": INTERFACE_VERSION}


@app.get("/capabilities")
def capabilities():
    s = status()
    return {"capabilities": [k for k, v in s.items() if v["available"]], "operations": s, "devices": ["external"], "cost": "연결한 ComfyUI 에 따름"}


def fill(v, m):
    if isinstance(v, str):
        if v in m:
            return m[v]
        for k, x in m.items():
            v = v.replace(k, str(x))
        return v
    if isinstance(v, list):
        return [fill(x, m) for x in v]
    if isinstance(v, dict):
        return {k: fill(x, m) for k, x in v.items()}
    return v


@app.post("/execute")
def execute(op: str = Form(), params: str = Form("{}"), file: UploadFile | None = File(None)):
    s = status().get(op)
    if not s:
        raise HcmError("unsupported", f"지원하지 않는 작업: {op}", 422)
    if not s["available"]:
        raise HcmError("engine_unavailable", s["reason"], 409)
    p, t0 = json.loads(params), time.monotonic()
    text = str(p.get("text") or "")
    if not 0 < len(text) <= 4000:
        raise HcmError("bad_request", "text(프롬프트)는 1~4,000자여야 합니다")
    dim = lambda k: min(max(int(p.get(k, 512)), 64), 2048) // 8 * 8
    seed = int(p.get("seed", random.randrange(2 ** 31)))
    flow = fill(json.loads((FLOWS / OPS[op]).read_text()), {"{{prompt}}": text, "{{negative}}": str(p.get("negative") or ""), "{{seed}}": seed, "{{width}}": dim("width"), "{{height}}": dim("height")})
    with client() as c:
        r = c.post("/prompt", json={"prompt": flow, "client_id": uuid.uuid4().hex})
        if r.status_code != 200:
            raise HcmError("engine_error", f"ComfyUI 가 요청을 거부했습니다: {r.text[:300]}", 502)
        pid, end = r.json()["prompt_id"], time.monotonic() + min(float(p.get("timeout", 600)), 850)
        while True:
            h = c.get(f"/history/{pid}").json().get(pid)
            if h and h.get("status", {}).get("status_str") == "error":
                raise HcmError("engine_error", "ComfyUI 실행 오류: " + json.dumps(h["status"].get("messages", ""))[:300], 502)
            if h and h.get("outputs"):
                break
            if time.monotonic() > end:
                c.post("/interrupt")
                raise HcmError("timeout", "생성 시간이 초과됐습니다", 504)
            time.sleep(0.5)
        arts = []
        for o in h["outputs"].values():
            for f in [x for k in ("images", "gifs", "videos") for x in o.get(k, [])]:
                if f.get("type") == "temp":
                    continue
                m = MIME.get(pathlib.PurePosixPath(f["filename"]).suffix.lower())
                d = c.get("/view", params={k: f.get(k, "") for k in ("filename", "subfolder", "type")}).content
                if m and 0 < len(d) <= MAX_OUT:
                    arts.append({"name": pathlib.PurePosixPath(f["filename"]).name, "mime": m, "data": base64.b64encode(d).decode()})
    if not arts:
        raise HcmError("no_output", "ComfyUI 가 결과 파일을 만들지 않았습니다", 502)
    return {"result": {"seed": seed, "files": len(arts), "quality": None, "quality_note": "품질은 사람 평가가 필요합니다"}, "artifacts": arts, "ms": round((time.monotonic() - t0) * 1000, 1), "device": "external", "engine": "comfyui", "version": VERSION}
