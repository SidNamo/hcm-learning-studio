"""학습 모듈 HTTP 계약(03): infer, propose_learning, validate, commit(변경 제안만), export/import_state, health, capabilities."""
from __future__ import annotations

import threading
import time
from collections import OrderedDict

from fastapi import Body

from . import INTERFACE_VERSION, SCHEMA_VERSION, netguard
from .errors import HcmError
from .knowledge import INFER_KINDS, Knowledge, normalize, record_id, record_key
from .svc import make_app
from .util import sha256, cjson


def create(engine, manifest: dict, guard=True, cache_size=24):
    if guard:
        netguard.install()
    app = make_app(manifest["id"], engine.version)
    cache: OrderedDict = OrderedDict()
    lock = threading.Lock()
    started, counters = time.time(), {"infer": 0, "validate": 0, "propose": 0, "llm_calls": 0}

    def kb_for(req) -> Knowledge:
        ref = req.get("state_ref") or {}
        key = (ref.get("specialist_id"), ref.get("revision"), ref.get("state_hash"))
        with lock:
            kb = cache.get(key)
            if kb is not None:
                cache.move_to_end(key)
        if kb is None:
            if "records" not in req:
                raise HcmError("need_state", "상태 스냅샷이 필요합니다", 409)
            kb = Knowledge(req["records"], ref.get("revision", 0))
            with lock:
                cache[key] = kb
                while len(cache) > cache_size:
                    cache.popitem(last=False)
        return kb

    @app.get("/health")
    def health():
        return {"status": "ok", "module": manifest["id"], "version": engine.version, "interface_version": INTERFACE_VERSION, "uptime": round(time.time() - started, 1),
                "network_guard": netguard.status(), "counters": dict(counters), "cached_states": len(cache)}

    @app.get("/capabilities")
    def capabilities():
        return {**engine.info(), "manifest": manifest}

    @app.post("/infer")
    def infer(req: dict = Body()):
        counters["infer"] += 1
        kb = kb_for(req)
        e = engine if not req.get("engine_options") else type(engine)(req["engine_options"])
        return {**e.infer(kb, req), "llm_calls": counters["llm_calls"], "network_blocked": netguard.status()["on"]}

    @app.post("/infer_batch")
    def infer_batch(req: dict = Body()):
        kb = kb_for(req)
        e = engine if not req.get("engine_options") else type(engine)(req["engine_options"])
        counters["infer"] += len(req["requests"])
        return {"results": [e.infer(kb, r) for r in req["requests"]]}

    @app.post("/propose_learning")
    def propose(req: dict = Body()):
        counters["propose"] += 1
        e = engine if not req.get("engine_options") else type(engine)(req["engine_options"])
        return e.propose(kb_for(req), req["goal"])

    @app.post("/validate")
    def validate(req: dict = Body()):
        counters["validate"] += 1
        body = normalize(req["kind"], req["body"])
        return {"body": body, "evidence": engine.validate(kb_for(req), req["kind"], body, int(req.get("seed", 0)), req.get("datasets") or ())}

    @app.post("/commit")
    def commit(req: dict = Body()):
        """무상태 계산기이므로 저장하지 않고, Core 가 commit 할 변경 묶음만 만든다."""
        out = []
        for c in req["changes"]:
            b = normalize(c["kind"], c["body"])
            k = record_key(c["kind"], b)
            out.append({"op": "put", "kind": c["kind"], "key": k, "id": record_id(c["kind"], k), "body": b, "supported": c["kind"] in engine.record_kinds})
        return {"change_set": out, "committed": False, "note": "commit 은 Core 만 수행합니다"}

    @app.post("/export_state")
    def export_state(req: dict = Body()):
        """엔진 상태를 중립 레코드로. 이 엔진은 중립 레코드를 그대로 쓴다."""
        kb_for(req)
        rs = [r for r in req.get("records") or [] if r["kind"] in INFER_KINDS]
        return {"format": "hcm-neutral-records", "schema_version": SCHEMA_VERSION, "engine_version": engine.version, "records": rs, "sha256": sha256(cjson(rs))}

    @app.post("/import_state")
    def import_state(req: dict = Body()):
        """다른 엔진의 중립 레코드를 읽어 지원 여부를 판정한다. 받은 상태는 검증 전이므로 candidate 로 바꾼다."""
        if str(req.get("schema_version")) != SCHEMA_VERSION:
            raise HcmError("schema_mismatch", f"지원하지 않는 스키마: {req.get('schema_version')}", 422)
        ok, bad = [], []
        for r in req["records"]:
            try:
                if r["kind"] not in engine.record_kinds:
                    raise HcmError("unsupported_kind", f"이 엔진이 모르는 종류: {r['kind']}")
                b = normalize(r["kind"], r["body"])
                ok.append({"kind": r["kind"], "id": record_id(r["kind"], record_key(r["kind"], b)), "body": b, "status": "candidate"})
            except HcmError as e:
                bad.append({"id": r.get("id"), "kind": r.get("kind"), "reason": e.message, "preserved": True})
        return {"records": ok, "unsupported": bad}
    app.state.kb_for = kb_for
    return app
