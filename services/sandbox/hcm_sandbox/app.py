import json
import os
import shutil
import threading
import time

from fastapi import Body

from hcm_common import INTERFACE_VERSION, capdsl
from hcm_common.errors import HcmError
from hcm_common.svc import make_app

from . import VERSION, isolate, langs

isolate.harden_self()
CODE = os.environ.get("HCM_SANDBOX_CODE_EXEC", "false").lower() == "true"
LANGS = [x for x in os.environ.get("HCM_SANDBOX_LANGS", "python").split(",") if x in langs.EXE]
SLOTS = threading.BoundedSemaphore(int(os.environ.get("HCM_SANDBOX_SLOTS", "2")))
app = make_app("sandbox", VERSION)
started = time.time()
_probe: dict = {}


def status():
    out = {}
    for l in LANGS:
        if not CODE:
            out[l] = {"available": False, "reason": "코드 실행이 꺼져 있습니다(HCM_SANDBOX_CODE_EXEC=false)"}
        elif not isolate.supported():
            out[l] = {"available": False, "reason": "이 플랫폼에는 seccomp 격리가 없어 코드 실행을 켤 수 없습니다"}
        else:
            if not _probe.get(l, {}).get("available"):
                _probe[l] = langs.probe(l)
            out[l] = _probe[l]
    return out


@app.get("/health")
def health():
    return {"status": "ok", "module": "sandbox", "version": VERSION, "interface_version": INTERFACE_VERSION, "uptime": round(time.time() - started, 1), "code_exec": CODE}


@app.get("/capabilities")
def capabilities():
    return {"capabilities": ["dsl"] + [f"code:{l}" for l, s in status().items() if s["available"]], "languages": status(), "isolation": {
        "no_new_privs": True, "seccomp": isolate.supported(), "network": "차단(seccomp" + (", 컨테이너 network none)" if os.environ.get("HCM_NETWORK_NONE") else ")"), "uid": os.getuid(),
        "gvisor": "gVisor" in open("/proc/version").read() or bool(shutil.which("runsc")), "note": "컨테이너·seccomp 격리는 완전한 보안 경계가 아닙니다"}}


@app.post("/dsl")
def dsl(req: dict = Body()):
    funcs = {}
    for s in req["sources"]:
        f = capdsl.parse_fn(s)
        funcs[f.name] = f
    for f in funcs.values():
        capdsl.check_fn(f, {k: v for k, v in funcs.items() if k != f.name})
    t0 = time.monotonic()
    v, steps = capdsl.run(req["name"], [capdsl.from_json(a) for a in req["args"]], funcs)
    return {"value": capdsl.to_json(v), "steps": steps, "ms": round((time.monotonic() - t0) * 1000, 3)}


@app.post("/exec")
def execute(req: dict = Body()):
    """{lang, source, cases:[[인자…]], seconds}. 줄마다 인자 JSON 을 넣고 결과 JSON 을 받는다."""
    l = req.get("lang")
    s = status().get(l)
    if not s or not s["available"]:
        raise HcmError("engine_unavailable", (s or {}).get("reason") or f"{l} 엔진이 없습니다", 409)
    if len(req["source"]) > 200_000 or len(req.get("cases") or []) > 1000:
        raise HcmError("too_large", "소스나 입력이 너무 큽니다", 413)
    stdin = req.get("stdin") if req.get("stdin") is not None else "".join(json.dumps(c, ensure_ascii=False) + "\n" for c in req.get("cases") or [])
    if not SLOTS.acquire(timeout=30):
        raise HcmError("busy", "실행 자리가 없습니다", 429)
    try:
        r = langs.execute(l, req["source"], stdin, min(float(req.get("seconds", 10)), 60))
    finally:
        SLOTS.release()
    if req.get("cases") is not None:
        vals = []
        for line in r["stdout"].splitlines():
            if line.strip():
                try:
                    vals.append({"ok": True, "value": json.loads(line)})
                except ValueError:
                    vals.append({"ok": False, "raw": line[:200]})
        r["results"] = vals
    return r
