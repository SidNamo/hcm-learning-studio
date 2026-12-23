"""내부 서비스 공통: 토큰 검사, 오류 형식, 상태 확인."""
from __future__ import annotations

import hmac
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .errors import HcmError
from .logs import file_log
from .util import redact

MAX_BODY = int(os.environ.get("HCM_INTERNAL_MAX_BODY", 260 * 1024 * 1024))


def internal_token() -> str:
    p = os.environ.get("HCM_INTERNAL_TOKEN_FILE")
    if p and os.path.exists(p):
        return open(p).read().strip()
    return os.environ.get("HCM_INTERNAL_TOKEN", "")


def make_app(title: str, version: str, token: str | None = None) -> FastAPI:
    file_log()
    app = FastAPI(title=title, version=version, docs_url=None, redoc_url=None, openapi_url=None)
    tok = internal_token() if token is None else token

    @app.middleware("http")
    async def guard(req: Request, call_next):
        if req.url.path != "/health":
            if not tok or not hmac.compare_digest(req.headers.get("x-hcm-internal", "").encode(), tok.encode()):
                return JSONResponse(HcmError("unauthorized", "내부 토큰이 필요합니다", 401).to_dict(), 401)
            if int(req.headers.get("content-length") or 0) > MAX_BODY:
                return JSONResponse(HcmError("too_large", "요청이 너무 큽니다", 413).to_dict(), 413)
        return await call_next(req)
    add_errors(app)
    return app


def add_errors(app: FastAPI):
    @app.exception_handler(HcmError)
    async def _h(_, e: HcmError):
        return JSONResponse(e.to_dict(), e.status)

    @app.exception_handler(Exception)
    async def _x(_, e: Exception):
        import logging
        logging.getLogger("hcm").exception("처리하지 못한 오류")
        return JSONResponse({"error": {"code": "internal", "message": redact(f"{type(e).__name__}: {e}")[:300], "details": {}}}, 500)
