"""LLM provider 계약: list_models, generate(stream/nonstream), health, capabilities, cancel."""
import json
import os
import pathlib
import time
from urllib.parse import urlparse

from fastapi import Body
from fastapi.responses import StreamingResponse

from hcm_common import INTERFACE_VERSION
from hcm_common.errors import HcmError
from hcm_common.svc import make_app
from hcm_common.util import Clock

from . import VERSION
from .client import NvidiaClient
from .retry import Gate

MANIFEST = json.loads((pathlib.Path(__file__).parent / "manifest.json").read_text())


def read_key():
    p = os.environ.get("NVIDIA_API_KEY_FILE")
    if p and os.path.isfile(p):
        return open(p).read().strip() or None
    return os.environ.get("NVIDIA_API_KEY", "").strip() or None


def check_url(u: str) -> str:
    p = urlparse(u)
    if p.scheme != "https" and os.environ.get("HCM_ALLOW_INSECURE_LLM_URL") != "true":
        raise SystemExit("NVIDIA_BASE_URL 은 https 여야 합니다(시험용 http 는 HCM_ALLOW_INSECURE_LLM_URL=true)")
    if p.username or p.password or not p.hostname:
        raise SystemExit("NVIDIA_BASE_URL 이 올바르지 않습니다")
    return u


clock = Clock()
client = NvidiaClient(check_url(os.environ.get("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")), read_key(), clock, Gate(clock))
app = make_app(MANIFEST["id"], VERSION)
started = time.time()


@app.get("/health")
def health():
    return {"status": "ok" if client.key else "degraded", "reason": None if client.key else "no_api_key", "module": MANIFEST["id"], "version": VERSION,
            "interface_version": INTERFACE_VERSION, "uptime": round(time.time() - started, 1), "key_configured": bool(client.key), "gate": client.gate.snapshot()}


@app.get("/capabilities")
def capabilities():
    return {"manifest": MANIFEST, "capabilities": MANIFEST["capabilities"], "base_url": client.base}


@app.get("/models")
def models():
    return client.list_models()


@app.post("/configure")
def configure(b: dict = Body()):
    client.gate.configure(b.get("rpm", 30), b.get("concurrency", 2), b.get("chat_reserved", 1))
    return client.gate.snapshot()


@app.post("/generate")
def generate(req: dict = Body()):
    for k in ("request_id", "model", "messages"):
        if not req.get(k):
            raise HcmError("bad_request", f"{k} 가 필요합니다")
    return StreamingResponse((json.dumps(x, ensure_ascii=False) + "\n" for x in client.generate(req)), media_type="application/x-ndjson")


@app.post("/cancel/{rid}")
def cancel(rid: str):
    return {"cancelled": client.cancel(rid)}
