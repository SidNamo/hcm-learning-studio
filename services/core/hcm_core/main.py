"""Core 서버 조립."""
from __future__ import annotations

import contextlib
import json
import logging
import os
import pathlib
import sys
import tempfile

import anyio
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from hcm_common.errors import HcmError
from hcm_common.logs import file_log
from hcm_common.svc import add_errors, internal_token
from hcm_common.util import redact

from . import VERSION, api, mcp_server, openai_api
from .chat import Chat
from .config import Config, check_bind
from .core import Core

DEFAULT_MODULES = "llm-nvidia=http://llm-nvidia:8000,learning-hcm-1.0.0=http://learning-hcm-1-0:8000,learning-hcm-1.1.0=http://learning-hcm-1-1:8000"
DEFAULT_ENGINES = "engines-cpu=http://engines-cpu:8000,code-python=unix:///run/hcm-sandbox/sandbox.sock,code-node=unix:///run/hcm-sandbox-node/sandbox.sock,code-java=unix:///run/hcm-sandbox-java/sandbox.sock,code-csharp=unix:///run/hcm-sandbox-csharp/sandbox.sock,stt-whisper=http://media:8000,tts-piper=http://media:8000,tts-espeak=http://media:8000,gen-comfyui=http://gen:8000"


class RedactFilter(logging.Filter):
    def filter(self, r):
        r.msg, r.args = redact(r.getMessage()), ()
        return True


def pairs(s):
    return dict(x.split("=", 1) for x in s.split(",") if "=" in x)


def build_core(env=None, clock=None) -> Core:
    env = dict(os.environ if env is None else env)
    for k in ("HCM_ADMIN_TOKEN", "HCM_INTERNAL_TOKEN", "HCM_SANDBOX_TOKEN"):  # Compose 는 비밀을 파일로 준다
        f = env.get(k + "_FILE")
        if f and os.path.isfile(f):
            env[k] = pathlib.Path(f).read_text().strip()
    check_bind(env)
    cfg = Config(env.get("HCM_CONFIG"), env)
    urls = pairs(env.get("HCM_MODULES", DEFAULT_MODULES))
    mdir = pathlib.Path(env.get("HCM_MANIFESTS", str(cfg.dir.parent / "modules")))
    mans = {}
    for p in sorted(mdir.rglob("manifest.json")):
        m = json.loads(p.read_text())
        mans[m["id"]] = m
    mods = [{"manifest": mans[i], "url": u} for i, u in urls.items() if i in mans and mans[i]["type"] == "learning"]
    seed = env.get("HCM_SEED_DIR", str(cfg.dir / "seed"))
    return Core(data=env.get("HCM_DATA", "/data"), config=cfg, admin_token=env["HCM_ADMIN_TOKEN"], internal_token=env.get("HCM_INTERNAL_TOKEN") or internal_token(), llm_url=urls["llm-nvidia"], modules=mods,
                engine_urls=pairs(env.get("HCM_ENGINES", DEFAULT_ENGINES)), gpu_url=env.get("HCM_GPU_URL") or None, seed_dir=seed if os.path.isdir(seed) else None, clock=clock)


def create_app(core: Core, start=True) -> FastAPI:
    chat = Chat(core)
    mcp_app, mcp_run = mcp_server.build(core, chat)

    @contextlib.asynccontextmanager
    async def life(app):
        anyio.to_thread.current_default_thread_limiter().total_tokens = 120
        if start:
            core.start()
        async with mcp_run():
            yield
        core.close()
    app = FastAPI(title="HCM Studio", version=VERSION, lifespan=life, docs_url=None, redoc_url=None, openapi_url="/api/openapi.json")
    add_errors(app)
    app.include_router(api.build(core, chat))
    app.include_router(openai_api.build(core))
    app.include_router(api.build_internal(core))

    @app.middleware("http")
    async def limits(req: Request, call_next):
        n = int(req.headers.get("content-length") or 0)
        big = req.url.path in ("/api/files", "/api/import/upload")
        cap = max(core.cfg("limits.video_bytes"), core.cfg("limits.import_total_bytes")) + (1 << 20) if big else 16 << 20
        if n > cap:
            return JSONResponse(HcmError("too_large", "요청이 너무 큽니다", 413).to_dict(), 413)
        if req.method in ("POST", "PATCH", "PUT") and "content-length" not in req.headers and not req.url.path.startswith("/mcp"):
            if req.headers.get("transfer-encoding"):
                return JSONResponse(HcmError("length_required", "Content-Length 가 필요합니다", 411).to_dict(), 411)
        res = await call_next(req)
        res.headers.setdefault("X-Content-Type-Options", "nosniff")
        return res

    @app.get("/health")
    def health():
        h = core.health()
        return JSONResponse(h, 200 if h["status"] == "ok" else 503)

    @app.get("/ready")
    def ready():
        h = core.health()
        return JSONResponse({**h, "ready": h["db"]}, 200 if h["db"] else 503)
    app.mount("/", mcp_app)
    app.state.core, app.state.chat = core, chat
    return app


def check_writable(data):
    """자료 폴더에 실제로 써 본다. 안 되면 SQLite 오류 대신 무엇을 고칠지 알려 주고 멈춘다."""
    for n in ("db", "blobs", "staging", "backups"):
        d = os.path.join(data, n)
        try:
            os.makedirs(d, exist_ok=True)
            with tempfile.TemporaryFile(dir=d):
                pass
        except OSError as e:
            sys.exit(f"자료 폴더 data/{n} 에 쓸 수 없습니다({e.strerror}). 컨테이너 사용자는 {os.getuid()}:{os.getgid()} 입니다. 호스트에서 sudo chown -R {os.getuid()}:{os.getgid()} data 를 하거나 .env 의 HCM_UID·HCM_GID 를 폴더 소유자에 맞추세요")


def run():
    import uvicorn
    logging.basicConfig(level=os.environ.get("HCM_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    for h in logging.getLogger().handlers:
        h.addFilter(RedactFilter())
    logging.getLogger("httpx").setLevel("WARNING")
    file_log([RedactFilter()])
    check_writable(os.environ.get("HCM_DATA", "/data"))
    app = create_app(build_core())
    uvicorn.run(app, host=os.environ.get("HCM_LISTEN", "0.0.0.0"), port=int(os.environ.get("HCM_PORT", "8000")), log_level="warning", timeout_graceful_shutdown=20, proxy_headers=False)


if __name__ == "__main__":
    run()
