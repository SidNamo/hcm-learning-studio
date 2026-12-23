"""OpenAI 호환 /v1. 모델 ID: hcm-auto, hcm:<전문 모델 id>[@체크포인트][+hybrid], llm:<공급자>::<모델 id>. 확장 필드는 body.hcm."""
from __future__ import annotations

import json
import time

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse, StreamingResponse

from hcm_common.errors import HcmError
from hcm_common.util import new_id

IGNORED = ("n", "presence_penalty", "frequency_penalty", "logit_bias", "logprobs", "top_logprobs", "user", "service_tier", "store", "metadata", "top_p", "seed", "stop")
REJECTED = ("tools", "tool_choice", "functions", "function_call", "response_format", "audio", "modalities", "prediction", "web_search_options")


def err(e: HcmError):
    t = {401: "authentication_error", 403: "permission_error", 404: "not_found_error", 429: "rate_limit_error"}.get(e.status, "invalid_request_error" if e.status < 500 else "server_error")
    return JSONResponse({"error": {"message": e.message, "type": t, "code": e.code, "param": e.details.get("param")}}, e.status)


def parse_model(m: str) -> dict:
    if m in ("hcm-auto", "auto"):
        return {"mode": "auto", "specialist_id": "auto", "llm_model": "auto"}
    if m.startswith("llm:"):
        return {"mode": "llm_only", "specialist_id": "none", "llm_model": m[4:] or "auto"}
    if m.startswith("hcm:"):
        x, _, mode = m[4:].partition("+")
        sid, _, cp = x.partition("@")
        if mode not in ("", "hybrid", "structure"):
            raise HcmError("model_not_found", f"알 수 없는 조합입니다: {m}", 404)
        return {"mode": "hybrid" if mode == "hybrid" else "structure_only", "specialist_id": sid, "checkpoint_id": cp or None, "llm_model": "auto"}
    raise HcmError("model_not_found", f"없는 모델입니다: {m}. /v1/models 를 확인하세요", 404)


def build(core) -> APIRouter:
    r = APIRouter(prefix="/v1")

    def who(req):
        return core.auth.check(req.headers.get("authorization"), req.client.host if req.client else "")

    @r.get("/models")
    def models(req: Request):
        try:
            who(req)
        except HcmError as e:
            return err(e)
        now = int(core.clock.time())
        out = [{"id": "hcm-auto", "object": "model", "created": now, "owned_by": "hcm", "description": "지원 범위와 실측 성능으로 자동 선택"}]
        for s in core.db.q("SELECT id,name FROM specialists WHERE status='active' ORDER BY created_at"):
            out += [{"id": f"hcm:{s['id']}", "object": "model", "created": now, "owned_by": "hcm", "description": f"{s['name']} (학습 모델 단독)"}, {"id": f"hcm:{s['id']}+hybrid", "object": "model", "created": now, "owned_by": "hcm", "description": f"{s['name']} + LLM 협력"}]
        out += [{"id": f"llm:{m['id']}", "object": "model", "created": now, "owned_by": m["owned_by"] or m["provider"]} for m in core.llm.models() if m["selectable"]]
        return {"object": "list", "data": out}

    @r.post("/chat/completions")
    def chat(req: Request, b: dict = Body()):
        try:
            p = who(req).need("user")
            for k in REJECTED:
                if b.get(k):
                    raise HcmError("unsupported_parameter", f"지원하지 않는 필드입니다: {k}", 400, param=k)
            if b.get("n") not in (None, 1):
                raise HcmError("unsupported_parameter", "n 은 1 만 지원합니다", 400, param="n")
            ms = b.get("messages")
            if not isinstance(ms, list) or not ms or ms[-1].get("role") != "user":
                raise HcmError("bad_request", "messages 의 마지막은 user 여야 합니다", 400, param="messages")

            def text(c):
                if isinstance(c, str):
                    return c
                if isinstance(c, list) and all(x.get("type") == "text" for x in c):
                    return "\n".join(x["text"] for x in c)
                raise HcmError("unsupported_parameter", "텍스트 내용만 지원합니다", 400, param="messages")
            x = b.get("hcm") if isinstance(b.get("hcm"), dict) else {}
            q = {**parse_model(str(b.get("model") or "hcm-auto")), **{k: x[k] for k in ("mode", "specialist_id", "checkpoint_id", "llm_model", "query", "context", "confirm_paid_risk") if x.get(k) is not None}}
            q.update(text=text(ms[-1]["content"]), history=[{"role": m["role"], "content": text(m["content"])} for m in ms[:-1]], request_id=new_id("req"), options={"max_tokens": b.get("max_completion_tokens") or b.get("max_tokens"), "temperature": b.get("temperature", 0.3)})
            core.infer.validate(q["mode"], q["specialist_id"], q["llm_model"], q.get("confirm_paid_risk") is True)
            ignored = [k for k in IGNORED if b.get(k) not in (None, 1)]
            cid, now, model = f"chatcmpl-{q['request_id']}", int(time.time()), b.get("model") or "hcm-auto"
            if not b.get("stream"):
                f = core.infer.once(q, p)
                if f["status"] == "error":
                    e = f["error"]
                    raise HcmError(e["code"], e.get("message") or e["code"], {"budget_exhausted": 429, "no_free_model": 409, "no_api_key": 503}.get(e["code"], 502))
                return {"id": cid, "object": "chat.completion", "created": now, "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": f["content"]}, "finish_reason": f.get("finish_reason") or "stop"}], "usage": usage(f), "hcm": ext(f, ignored)}
        except HcmError as e:
            return err(e)

        def gen():
            ch = lambda d, fin=None, **k: "data: " + json.dumps({"id": cid, "object": "chat.completion.chunk", "created": now, "model": model, "choices": [{"index": 0, "delta": d, "finish_reason": fin}], **k}, ensure_ascii=False) + "\n\n"
            yield ch({"role": "assistant", "content": ""})
            sent = False
            try:
                for e in core.infer.run(q, p):
                    if e["e"] == "token":
                        sent = True
                        yield ch({"content": e["t"]})
                    elif e["e"] == "final":
                        if e["status"] == "error":
                            yield "data: " + json.dumps({"error": {"message": e["error"].get("message"), "code": e["error"]["code"], "type": "server_error"}}, ensure_ascii=False) + "\n\n"
                        else:
                            if not sent and e["content"]:
                                yield ch({"content": e["content"]})
                            yield ch({}, e.get("finish_reason") or "stop", hcm=ext(e, ignored), **({"usage": usage(e)} if (b.get("stream_options") or {}).get("include_usage") else {}))
            except HcmError as x:
                yield "data: " + json.dumps({"error": {"message": x.message, "code": x.code, "type": "invalid_request_error"}}, ensure_ascii=False) + "\n\n"
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"})

    def usage(f):
        u = f.get("usage") or {}
        return {"prompt_tokens": u.get("prompt_tokens", 0), "completion_tokens": u.get("completion_tokens", 0), "total_tokens": u.get("total_tokens", 0)} if f["llm_calls"] else {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def ext(f, ignored):
        return {k: f.get(k) for k in ("route", "llm_calls", "tokens", "proof", "revision", "abstained", "specialist_id", "llm_model", "why", "status", "unverified")} | {"ignored_parameters": ignored}
    return r
