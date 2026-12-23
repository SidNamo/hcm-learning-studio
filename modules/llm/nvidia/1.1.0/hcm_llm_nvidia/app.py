"""LLM provider 계약: list_models, generate(stream/nonstream), health, capabilities, cancel.

공급자(주소·키·헤더)는 Core 가 요청마다 보낸다. 여기서는 저장하지도 기록하지도 않는다."""
import json
import pathlib
import time

from fastapi import Body
from fastapi.responses import StreamingResponse

from hcm_common import INTERFACE_VERSION
from hcm_common.errors import HcmError
from hcm_common.netcheck import check_url
from hcm_common.svc import make_app
from hcm_common.util import Clock

from . import VERSION
from .client import NvidiaClient
from .net import Clients
from .retry import Gate

MANIFEST = json.loads((pathlib.Path(__file__).parent / "manifest.json").read_text())
clock = Clock()
gate, clients = Gate(clock), Clients()  # 요청 한도와 채팅 예약 슬롯은 모든 공급자가 함께 쓴다
root = NvidiaClient("http://unused", None, clock, gate, http=clients.get("https://", False))
app = make_app(MANIFEST["id"], VERSION)
started = time.time()


def of(p: dict | None) -> NvidiaClient:
    if not isinstance(p, dict) or not p.get("base_url"):
        raise HcmError("bad_request", "provider 가 필요합니다")
    local = bool(p.get("allow_local"))
    base = check_url(p["base_url"], local)
    return NvidiaClient(base, p.get("api_key") or None, clock, gate, http=clients.get(base, local), headers=p.get("headers") or {}, need_key=False, shared=root)


@app.get("/health")
def health():
    return {"status": "ok", "reason": None, "module": MANIFEST["id"], "version": VERSION, "interface_version": INTERFACE_VERSION, "uptime": round(time.time() - started, 1), "gate": gate.snapshot()}


@app.get("/capabilities")
def capabilities():
    return {"manifest": MANIFEST, "capabilities": MANIFEST["capabilities"], "protocols": ["openai"]}


@app.post("/models")
def models(b: dict = Body()):
    return of(b.get("provider")).list_models(bool(b.get("verify_key")))


@app.post("/configure")
def configure(b: dict = Body()):
    gate.configure(b.get("rpm", 30), b.get("concurrency", 2), b.get("chat_reserved", 1))
    return gate.snapshot()


@app.post("/generate")
def generate(req: dict = Body()):
    for k in ("request_id", "model", "messages"):
        if not req.get(k):
            raise HcmError("bad_request", f"{k} 가 필요합니다")
    c = of(req.pop("provider", None))
    return StreamingResponse((json.dumps(x, ensure_ascii=False) + "\n" for x in c.generate(req)), media_type="application/x-ndjson")


@app.post("/cancel/{rid}")
def cancel(rid: str):
    return {"cancelled": root.cancel(rid)}
