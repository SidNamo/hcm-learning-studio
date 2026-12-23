"""REST API(/api), 내부 API(/internal). 모든 업무 로직은 Core 객체에 있다."""
from __future__ import annotations

import asyncio
import json
import pathlib

from fastapi import APIRouter, Body, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import Response, StreamingResponse

from hcm_common import datasets, tasks
from hcm_common.errors import HcmError

from . import VERSION
from .auth import Principal
from .models import TEMPLATES


def sse(gen):
    return StreamingResponse(gen, media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


def pack(x, i=None):
    return (f"id: {i}\n" if i is not None else "") + f"data: {json.dumps(x, ensure_ascii=False)}\n\n"


def build(core, chat) -> APIRouter:
    r = APIRouter(prefix="/api")

    def who(req: Request) -> Principal:
        return core.auth.check(req.headers.get("authorization"), req.client.host if req.client else "")

    def user(p: Principal = Depends(who)):
        return p.need("user")

    def admin(p: Principal = Depends(who)):
        return p.need("admin")
    ANY, USER, ADMIN = Depends(who), Depends(user), Depends(admin)

    def job(type_, p, sid=None, payload=None, **k):
        return core.jobs.view(core.jobs.create(type_, specialist_id=sid, payload={**(payload or {}), "actor": p.id, "role": p.role}, actor=p.id, **k)["id"])

    # ---- 공통
    @r.get("/me")
    def me(p=ANY):
        return {"id": p.id, "name": p.name, "role": p.role, "version": VERSION, "display_tz": core.cfg("server.display_tz")}

    @r.get("/overview")
    def overview(p=ANY):
        return core.overview()

    @r.get("/events")
    def events(p=ANY, after: int = 0, specialist_id: str | None = None, job_id: str | None = None, type: str | None = None, limit: int = 200):
        return {"items": core.events(after, specialist_id, job_id, limit, type)}

    @r.get("/events/stream")
    async def events_stream(req: Request, p=ANY, after: int = 0, specialist_id: str | None = None):
        cur = int(req.headers.get("last-event-id") or after)

        async def gen():
            nonlocal cur
            idle = 0
            while not await req.is_disconnected() and not core.stop_ev.is_set():
                ev = await asyncio.to_thread(core.events, cur, specialist_id, None, 200)
                for e in ev if cur else ev[-50:]:
                    yield pack(e, e["seq"])
                if ev:
                    cur, idle = ev[-1]["seq"], 0
                else:
                    idle += 1
                    if idle % 15 == 0:
                        yield ": keepalive\n\n"
                await asyncio.sleep(1)
        return sse(gen())

    # ---- 대화
    @r.get("/sessions")
    def sessions(p=ANY):
        return {"items": chat.list(p)}

    @r.post("/sessions")
    def session_new(b: dict = Body(default={}), p=USER):
        return chat.create(b, p)

    @r.patch("/sessions/{i}")
    def session_set(i, b: dict = Body(), p=USER):
        return chat.update(i, b, p)

    @r.delete("/sessions/{i}")
    def session_del(i, p=USER):
        chat.delete(i, p)
        return {"deleted": i}

    @r.get("/sessions/{i}/messages")
    def session_msgs(i, p=ANY):
        return {"session": chat.session(i, p), "items": chat.messages(i, p)}

    @r.post("/sessions/{i}/messages")
    def session_send(i, b: dict = Body(), p=USER):
        return chat.send(i, b.get("text"), p, context=b.get("context"), query=b.get("query"))

    @r.get("/runs/{i}/events")
    async def run_events(i, req: Request, p=ANY, cursor: int = 0):
        run = chat.run_of(i, p)
        cur = int(req.headers.get("last-event-id") or cursor)

        async def gen():
            nonlocal cur
            n = 0
            while True:
                while cur < len(run["events"]):
                    cur += 1
                    yield pack(run["events"][cur - 1], cur)
                if run["done"] and cur >= len(run["events"]):
                    return
                n += 1
                if n % 400 == 0:
                    yield ": keepalive\n\n"
                    if await req.is_disconnected():
                        return
                await asyncio.sleep(0.03)
        return sse(gen())

    @r.post("/runs/{i}/cancel")
    def run_cancel(i, p=USER):
        return chat.cancel(i, p)

    @r.post("/infer")
    def infer(b: dict = Body(), p=USER):
        return core.infer.once({k: b[k] for k in ("text", "query", "context", "mode", "specialist_id", "checkpoint_id", "revision", "llm_model", "limits", "options", "history", "confirm_paid_risk") if b.get(k) is not None}, p)

    # ---- 전문 모델
    @r.get("/specialists")
    def sp_list(p=ANY, archived: bool = False):
        return {"items": core.models.list(archived), "default": core.default_specialist(), "templates": TEMPLATES}

    @r.post("/specialists")
    def sp_new(b: dict = Body(), p=ADMIN):
        return core.models.create(b, p.id)

    @r.get("/specialists/{i}")
    def sp_get(i, p=ANY):
        return {**core.models.view(i), "references": core.models.references(i)}

    @r.patch("/specialists/{i}")
    def sp_set(i, b: dict = Body(), p=ADMIN):
        return core.models.update(i, b, p.id)

    @r.delete("/specialists/{i}")
    def sp_del(i, confirm: str | None = None, p=ADMIN):
        return core.models.delete(i, p.id, confirm)

    @r.get("/specialists/{i}/history")
    def sp_hist(i, p=ANY):
        core.store.spec(i)
        return {"items": [{**x, "config": json.loads(x["config"])} for x in core.db.q("SELECT config_rev,ts,actor,config FROM config_history WHERE specialist_id=? ORDER BY config_rev DESC", i)]}

    @r.post("/specialists/{i}/default")
    def sp_default(i, p=ADMIN):
        return core.set_default(i, p.id)

    @r.post("/specialists/{i}/archive")
    def sp_archive(i, p=ADMIN):
        if core.default_specialist() == i:
            raise HcmError("in_use", "기본 모델은 보관할 수 없습니다", 409)
        core.scheduler.pause(i, p.id)
        core.db.update("specialists", {"id": i}, status="archived")
        core.audit(p.id, "specialist.archive", i)
        return {"specialist_id": i, "status": "archived"}

    @r.post("/specialists/{i}/activate")
    def sp_activate(i, p=ADMIN):
        ap = core.db.val("SELECT id FROM approvals WHERE type='activate_specialist' AND target=? AND status='pending'", i)
        return core.approvals.decide(ap, True, p.id) if ap else core.models.activate(i, p.id)

    # ---- 커리큘럼·학습
    @r.get("/evaluators")
    def evaluators(p=ANY):
        return {"items": core.curriculum.evaluators(), "tasks": tasks.catalog(), "dataset_revision": datasets.DATASET_REVISION}

    @r.get("/specialists/{i}/curriculum")
    def cur(i, p=ANY):
        core.store.spec(i)
        return {**core.curriculum.get(i), "ranking": core.learning.rank(i)}

    @r.patch("/specialists/{i}/curriculum")
    def cur_edit(i, b: dict = Body(), p=ADMIN):
        return core.curriculum.edit(i, b, p.id)

    @r.post("/specialists/{i}/curriculum/plan")
    def cur_plan(i, p=ADMIN):
        return job("curriculum_plan", p, i)

    @r.post("/specialists/{i}/learning/start")
    def l_start(i, b: dict = Body(default={}), p=ADMIN):
        return core.scheduler.start(i, p.id, **{k: b[k] for k in ("mode", "interval_minutes", "idle_after_seconds") if b.get(k) is not None})

    @r.post("/specialists/{i}/learning/pause")
    def l_pause(i, p=ADMIN):
        return core.scheduler.pause(i, p.id)

    @r.post("/specialists/{i}/learning/run")
    def l_run(i, b: dict = Body(default={}), p=ADMIN):
        if core.store.spec(i)["status"] != "active":
            raise HcmError("bad_status", "활성 상태의 모델만 학습할 수 있습니다", 409)
        return job("learning_cycle", p, i, {"objective": b.get("objective")}, priority=1)

    @r.get("/specialists/{i}/learning")
    def l_status(i, p=ANY):
        sp = core.store.spec(i)
        return {"state": core.scheduler.state(sp), "jobs": core.jobs.list(i, limit=30), "gaps": core.db.q("SELECT gap,reason,count,last_at,resolved_at FROM gaps WHERE specialist_id=? ORDER BY resolved_at IS NOT NULL, count DESC LIMIT 50", i), "strategy": sp["meta"].get("strategy", {}), "budget": core.llm.budget_state(sp)}

    @r.post("/specialists/{i}/teach")
    def teach(i, b: dict = Body(), p=USER):
        if p.role != "admin" and not b.get("consent"):
            raise HcmError("consent_required", "학습에 쓰려면 consent=true 로 동의해야 합니다", 409)
        return core.learning.teach(i, b, p)

    @r.post("/specialists/{i}/evaluate")
    def evaluate(i, b: dict = Body(default={}), p=USER):
        core.store.spec(i)
        return job("evaluate", p, i, b)

    @r.post("/specialists/{i}/reevaluate")
    def reevaluate(i, p=ADMIN):
        return job("reevaluate", p, i)

    @r.post("/specialists/{i}/compress")
    def compress(i, b: dict = Body(default={}), p=ADMIN):
        return job("compress", p, i, b)

    # ---- 지식
    @r.get("/specialists/{i}/records")
    def recs(i, p=ANY, kind: str | None = None, status: str | None = None, q: str | None = None, limit: int = Query(50, ge=1, le=500), offset: int = Query(0, ge=0)):
        core.store.spec(i)
        rs = core.store.records(i, kind, status, None if p.role == "admin" else ["public", f"user:{p.id}"], limit, offset, q)
        return {"items": rs, "counts": core.store.counts(i), "limit": limit, "offset": offset}

    @r.get("/specialists/{i}/records/{rid}")
    def rec(i, rid, p=ANY):
        x = core.store.rec(i, rid)
        if not x or x["scope"] != "public" and p.role != "admin" and x["scope"] != f"user:{p.id}":
            raise HcmError("not_found", "레코드가 없습니다", 404)
        return {**x, "dependents": [{"id": d["id"], "kind": d["kind"], "key": d["key"]} for d in core.store.dependents(i, rid)]}

    @r.post("/specialists/{i}/records/{rid}/decide")
    def rec_decide(i, rid, b: dict = Body(), p=ADMIN):
        return core.learning.decide(i, rid, bool(b.get("approve")), p.id, b.get("note") or "")

    @r.delete("/specialists/{i}/records/{rid}")
    def rec_del(i, rid, erase: bool = False, reason: str = "", p=USER):
        x = core.store.rec(i, rid)
        if not x:
            raise HcmError("not_found", "레코드가 없습니다", 404)
        if x["scope"] != f"user:{p.id}":
            p.need("admin")
        f = core.store.erase if erase else core.store.remove
        core.audit(p.id, "record.erase" if erase else "record.delete", f"{i}/{rid}")
        return f(i, rid, actor=p.id, reason=reason)

    @r.post("/specialists/{i}/records")
    def rec_add(i, b: dict = Body(), p=ADMIN):
        return core.learning.teach(i, b, p)

    @r.get("/datasets")
    def ds(p=ANY):
        return {"items": core.db.q("SELECT id,name,sha256,status,facts,closed,source,approved_by,approved_at,created_at FROM datasets ORDER BY created_at DESC")}

    @r.post("/datasets")
    def ds_add(b: dict = Body(), p=ADMIN):
        return core.learning.add_dataset(b, p.id, approve=bool(b.get("approve")))

    # ---- 체크포인트·복원·분기·병합
    @r.get("/specialists/{i}/checkpoints")
    def cps(i, p=ANY):
        g = core.store.range(i)
        g.pop("_ok")
        return g

    @r.post("/specialists/{i}/checkpoints")
    def cp_new(i, b: dict = Body(default={}), p=ADMIN):
        x = core.store.checkpoint(i, reason="manual", name=str(b.get("name") or "수동")[:80], protected=bool(b.get("protected")))
        core.audit(p.id, "checkpoint.create", x["id"])
        return x

    @r.patch("/specialists/{i}/checkpoints/{cid}")
    def cp_set(i, cid, b: dict = Body(), p=ADMIN):
        core.checkpoint(i, cid)
        core.db.update("checkpoints", {"id": cid}, protected=int(bool(b.get("protected"))))
        return core.checkpoint(i, cid)

    @r.delete("/specialists/{i}/checkpoints/{cid}")
    def cp_del(i, cid, p=ADMIN):
        if core.checkpoint(i, cid)["protected"]:
            raise HcmError("protected", "보호된 체크포인트는 지울 수 없습니다", 409)
        if core.db.val("SELECT 1 FROM sessions WHERE checkpoint_id=?", cid):
            raise HcmError("in_use", "대화에서 쓰는 체크포인트입니다", 409)
        core.db.run("DELETE FROM checkpoints WHERE id=?", cid)
        core.blobs.unref("checkpoint", cid)
        core.audit(p.id, "checkpoint.delete", cid)
        return {"deleted": cid}

    @r.get("/specialists/{i}/journal")
    def journal(i, p=ANY, limit: int = Query(50, ge=1, le=500), before: int | None = None):
        rs = core.db.q("SELECT revision,parent,ts,engine,curriculum_rev,job_id,actor,reason,json_array_length(changes) changes FROM journal WHERE specialist_id=? AND (? IS NULL OR revision<?) ORDER BY revision DESC LIMIT ?", i, before, before, limit)
        return {"items": rs}

    @r.post("/specialists/{i}/restore/preview")
    def rs_prev(i, b: dict = Body(), p=ANY):
        return core.models.restore_preview(i, b)

    @r.post("/specialists/{i}/restore")
    def rs(i, b: dict = Body(), p=ADMIN):
        core.models.restore_preview(i, b)
        return job("restore", p, i, {**b, "specialist_id": i})

    @r.get("/specialists/{i}/compare-revisions")
    def cmp_rev(i, a: int, b: int, p=ANY):
        return core.models.compare_revisions(i, a, b)

    @r.post("/specialists/{i}/branch")
    def branch(i, b: dict = Body(default={}), p=ADMIN):
        return core.models.branch(i, b, p.id, "clone" if b.get("clone") else "branch")

    @r.get("/lineage")
    def lineage(p=ANY, specialist_id: str | None = None):
        return core.models.lineage(specialist_id)

    @r.get("/diff")
    def diff(a: str, b: str, p=ANY, rev_a: int | None = None, rev_b: int | None = None):
        return core.models.diff(a, b, rev_a, rev_b)

    @r.post("/merge/preview")
    def m_prev(b: dict = Body(), p=ANY):
        return core.models.preview(core.models.merge_plan(b["a"], b["b"], b.get("choices"), bool(b.get("exclude_outside"))))

    @r.post("/merge")
    def merge(b: dict = Body(), p=ADMIN):
        core.store.spec(b["a"]), core.store.spec(b["b"])
        return job("merge", p, None, b)

    @r.post("/transfer")
    def transfer(b: dict = Body(), p=ADMIN):
        core.store.spec(b["source"]), core.store.spec(b["target"])
        return job("transfer", p, b["target"], b)

    # ---- 이동
    @r.post("/specialists/{i}/export")
    def export(i, b: dict = Body(default={}), p=ADMIN):
        core.store.spec(i)
        return job("export", p, i, {**b, "specialist_id": i})

    @r.post("/import/upload")
    def imp_up(file: UploadFile = File(), p=ADMIN):
        a = core.port.stage(file.file.read(core.cfg("limits.import_total_bytes") + 1), file.filename, p)
        return {"artifact_id": a["id"], "preview": core.port.preview(core.blobs.get(a["sha256"]))}

    @r.post("/import/preview")
    def imp_prev(b: dict = Body(), p=ADMIN):
        return core.port.preview(core.blobs.get(core.engines.artifact(b["artifact_id"])["sha256"]))

    @r.post("/import")
    def imp(b: dict = Body(), p=ADMIN):
        core.engines.artifact(b["artifact_id"])
        return job("import", p, None, b)

    # ---- 작업
    @r.get("/jobs")
    def jobs(p=ANY, specialist_id: str | None = None, status: str | None = None, type: str | None = None, limit: int = 50, offset: int = 0):
        return core.jobs.list(specialist_id, status, type, limit, offset, viewer=p)

    @r.get("/jobs/{i}")
    def job_get(i, p=ANY):
        core.jobs.visible(core.jobs.get(i), p)
        return {**core.jobs.view(i), "events": core.events(0, None, i, 200), "llm_calls": [{**x, "log": json.loads(x["log"])} for x in core.db.q("SELECT id,ts,role,model,status,attempts,n503,n429,prompt_tokens,completion_tokens,latency_ms,log,error FROM llm_calls WHERE job_id=? ORDER BY ts", i)]}

    @r.post("/jobs/{i}/cancel")
    def job_cancel(i, p=USER):
        j = core.jobs.get(i)
        if j["actor"] != p.id:
            p.need("admin")
        return core.jobs.cancel(i, p.id)

    @r.post("/jobs/{i}/retry")
    def job_retry(i, p=ADMIN):
        return core.jobs.retry(i, p.id)

    # ---- LLM
    @r.get("/llm")
    def llm(p=ANY):
        return {"status": core.llm.status(), "models": core.llm.models(), "allowlist_file": sorted(core.llm.allowlist()), "roles": core.llm.roles(), "providers": core.llm.providers.list()}

    @r.post("/llm/refresh")
    def llm_refresh(b: dict = Body(default={}), p=ADMIN):
        return core.llm.refresh(p.id, b.get("provider"))

    @r.put("/llm/roles")
    def llm_roles(b: dict = Body(), p=ADMIN):
        return {"roles": core.llm.set_roles(b, p.id)}

    # ---- AI 공급자. 키 원문은 받기만 하고 돌려주지 않는다
    prov = core.llm.providers

    @r.get("/providers/kinds")
    def pv_kinds(p=ANY):
        return {"items": list(prov.kinds().values())}

    @r.get("/providers")
    def pv_list(p=ANY):
        return {"items": prov.list(p.role == "admin")}

    @r.post("/providers/test")
    def pv_test(b: dict = Body(), p=ADMIN):
        return prov.test(b)

    @r.post("/providers")
    def pv_new(b: dict = Body(), p=ADMIN):
        return prov.create(b, p.id)

    @r.patch("/providers/{i}")
    def pv_set(i, b: dict = Body(), p=ADMIN):
        return prov.update(i, b, p.id)

    @r.delete("/providers/{i}")
    def pv_del(i, reassign: str | None = None, p=ADMIN):
        return prov.delete(i, p.id, reassign)

    @r.post("/providers/{i}/evidence")
    def pv_ev(i, b: dict = Body(), p=ADMIN):
        return prov.set_evidence(i, b.get("evidence_url"), str(b.get("checked_by") or p.name)[:80], p.id)

    @r.post("/llm/evidence")
    def llm_ev(b: dict = Body(), p=ADMIN):
        core.llm.set_evidence(b.get("model_id") or "", b.get("evidence_url") or "", b.get("checked_by") or p.name, p.id, b.get("roles") or [])
        return {"ok": True}

    @r.post("/llm/probe")
    def llm_probe(b: dict = Body(default={}), p=ADMIN):
        return job("llm_probe", p, None, {"model": b.get("model_id")})

    # ---- 모듈
    @r.get("/modules")
    def modules(p=ANY):
        return {"items": core.registry.list()}

    @r.post("/modules")
    def mod_reg(b: dict = Body(), p=ADMIN):
        return core.registry.register(b["manifest"], b.get("url") or b["manifest"].get("endpoint") or "", p.id)

    @r.post("/modules/{i}/{act}")
    def mod_act(i, act, b: dict = Body(default={}), p=ADMIN):
        g = core.registry
        f = {"check": lambda: g.check(i), "experiment": lambda: g.experiment(i), "approve": lambda: g.approve(i, p.id), "activate": lambda: g.activate(i, p.id), "remove": lambda: g.remove(i, p.id) or {"removed": i}}.get(act)
        if not f:
            raise HcmError("not_found", "없는 동작입니다", 404)
        return f()

    @r.post("/module-rollback")
    def mod_rb(b: dict = Body(default={}), p=ADMIN):
        return core.registry.rollback(b.get("type") or "learning", p.id)

    # ---- 엔진·파일·협력
    @r.get("/engines")
    def engines(p=ANY):
        return {"items": core.engines.list()}

    @r.post("/engines")
    def eng_add(b: dict = Body(), p=ADMIN):
        return core.engines.register(b, p.id)

    @r.post("/engines/{i}/probe")
    def eng_probe(i, p=USER):
        return core.engines.probe(i)

    @r.patch("/engines/{i}")
    def eng_set(i, b: dict = Body(), p=ADMIN):
        core.engines.row(i)
        core.db.update("engines", {"id": i}, enabled=int(bool(b.get("enabled"))))
        core.audit(p.id, "engine.enable", i, b)
        return core.engines.probe(i)

    @r.post("/engines/{i}/execute")
    def eng_exec(i, b: dict = Body(), p=USER):
        why = core.engines.available(i, b.get("op"))
        if why:
            raise HcmError("engine_unavailable", why, 409, engine=i)
        if b.get("artifact_id"):
            core.engines.artifact(b["artifact_id"], p)
        return job("engine_execute", p, b.get("specialist_id"), {"engine": i, "op": b["op"], "params": b.get("params"), "artifact_id": b.get("artifact_id")})

    @r.post("/files")
    def upload(file: UploadFile = File(), consent_external: bool = Form(False), p=USER):
        return core.engines.upload(file.file.read(max(core.cfg("limits.video_bytes"), core.cfg("limits.audio_bytes")) + 1), file.filename, p)

    @r.get("/artifacts")
    def arts(p=ANY, limit: int = 100):
        w, a = ("", []) if p.role == "admin" else ("WHERE owner=?", [p.id])
        return {"items": core.db.q(f"SELECT * FROM artifacts {w} ORDER BY created_at DESC LIMIT ?", *a, min(limit, 500))}

    @r.get("/artifacts/{i}/download")
    def art_dl(i, p=ANY):
        a = core.engines.artifact(i, p)
        from urllib.parse import quote
        return Response(core.blobs.get(a["sha256"]), media_type=a["mime"], headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(a['name'])}", "X-Content-Type-Options": "nosniff", "X-Content-SHA256": a["sha256"]})

    @r.post("/collab/check")
    def co_check(b: dict = Body(), p=ANY):
        return {"nodes": core.collab.check(b.get("nodes"))}

    @r.post("/collab")
    def co_run(b: dict = Body(), p=USER):
        if b.get("nodes"):
            core.collab.check(b["nodes"])
        elif not str(b.get("text") or "").strip():
            raise HcmError("bad_request", "text 또는 nodes 가 필요합니다")
        for n in b.get("nodes") or []:
            if n.get("artifact_id"):
                core.engines.artifact(n["artifact_id"], p)
        return job("collab", p, None, {"text": b.get("text"), "nodes": b.get("nodes")})

    # ---- 지표
    @r.get("/metrics/resources")
    def m_res(p=ANY):
        return core.metrics.resources()

    @r.get("/metrics/series")
    def m_series(name: str, p=ANY, specialist_id: str = "", since: str | None = None, until: str | None = None, limit: int = 2000):
        return {"name": name, "items": core.metrics.series(name, specialist_id, since, until, limit)}

    @r.get("/metrics/api")
    def m_api(p=ANY, specialist_id: str | None = None, since: str | None = None, until: str | None = None):
        return core.metrics.api(specialist_id, since, until)

    @r.get("/metrics/storage")
    def m_storage(p=ANY):
        return core.metrics.total()

    @r.post("/metrics/cleanup")
    def m_clean(b: dict = Body(default={}), p=ADMIN):
        return core.metrics.cleanup(p.id, dry_run=b.get("dry_run", True))

    @r.post("/metrics/compare")
    def m_cmp(b: dict = Body(), p=USER):
        return core.metrics.compare(b.get("ids") or [], b.get("families"), min(int(b.get("n", 20)), 100))

    @r.get("/specialists/{i}/metrics")
    def m_model(i, p=ANY, since: str | None = None, until: str | None = None):
        return core.metrics.model(i, since, until)

    @r.get("/specialists/{i}/growth")
    def m_growth(i, p=ANY, since: str | None = None, until: str | None = None):
        return core.metrics.growth(i, since, until)

    @r.get("/specialists/{i}/storage")
    def m_st(i, p=ANY):
        return core.metrics.storage(i)

    @r.get("/specialists/{i}/report")
    def m_report(i, p=ANY, format: str = "json"):
        d, m = core.metrics.report(i, format)
        return Response(d, media_type=m, headers={"Content-Disposition": f"attachment; filename=report-{i}.{format}"})

    # ---- 장치
    @r.get("/compute")
    def compute(p=ANY):
        return {**core.compute.detect(), "recommendations": {k: core.compute.recommend(k) for k in ("learning", "similarity", "image")}, "runs": core.compute.runs(20)}

    @r.post("/compute/benchmark")
    def cmp_bench(p=ADMIN):
        return job("compute_benchmark", p)

    @r.post("/compute/check")
    def cmp_check(b: dict = Body(), p=ANY):
        return {"task": b.get("task", "learning"), "requested": b.get("device", "auto"), "device": core.compute.require(b.get("task", "learning"), b.get("device", "auto"))}

    # ---- 승인·설정·키·감사·백업
    @r.get("/approvals")
    def apv(p=ANY, status: str | None = None):
        return {"items": core.approvals.list(status)}

    @r.post("/approvals/{i}")
    def apv_do(i, b: dict = Body(), p=ADMIN):
        return core.approvals.decide(i, bool(b.get("approve")), p.id, str(b.get("note") or "")[:300])

    @r.post("/proposals")
    def propose(b: dict = Body(), p=USER):
        core.models.clean(b)
        return core.approvals.create("new_specialist", None if not b.get("name") else f"new:{b['name']}", f"새 전문 모델 제안: {b.get('name')}", b, p.id)

    @r.get("/settings")
    def sets(p=ANY):
        from .config import RULES
        return {"values": core.cfg.all(), "editable": sorted(RULES), "overridden": sorted(core.cfg.over)}

    @r.patch("/settings")
    def sets_set(b: dict = Body(), p=ADMIN):
        with core.db.tx():
            for k, v in b.items():
                core.cfg.set(core.db, k, v, p.id)
        core.audit(p.id, "settings.update", None, b)
        if any(k.startswith("budget.") for k in b):
            core.llm.configure()
        return core.cfg.all()

    @r.get("/keys")
    def keys(p=ADMIN):
        return {"items": core.auth.list()}

    @r.post("/keys")
    def key_new(b: dict = Body(), p=ADMIN):
        return core.auth.create(b.get("name"), b.get("role") or "user", p.id)

    @r.delete("/keys/{i}")
    def key_del(i, p=ADMIN):
        core.auth.revoke(i, p.id)
        return {"revoked": i}

    @r.get("/audit")
    def audit(p=ADMIN, limit: int = 200, before: int | None = None):
        return {"items": core.db.q("SELECT * FROM audit WHERE (? IS NULL OR seq<?) ORDER BY seq DESC LIMIT ?", before, before, min(limit, 1000))}

    @r.get("/backups")
    def backups(p=ADMIN):
        return {"items": core.backups()}

    @r.post("/backups")
    def backup(p=ADMIN):
        return core.backup(p.id)

    @r.post("/backups/{n}/verify")
    def backup_v(n, p=ADMIN):
        return core.verify_backup(n)

    @r.post("/research")
    def research(b: dict = Body(default={}), p=ADMIN):
        if not core.cfg("research.enabled"):
            raise HcmError("research_disabled", "연구 기능이 꺼져 있습니다(research.enabled)", 409)
        return job("research", p, None, b)

    @r.get("/benchmarks")
    def benches(p=ANY):
        out = []
        for f in sorted(pathlib.Path(core.cfg.env.get("HCM_BENCH_DIR", "/app/benchmarks/results")).glob("*/summary.json"), reverse=True)[:30]:
            try:
                out.append({"id": f.parent.name, **json.loads(f.read_text())})
            except ValueError:
                continue
        return {"items": out}
    return r


def build_internal(core) -> APIRouter:
    """learning-worker 전용. 외부 프록시에는 이 경로가 없다."""
    import hmac

    def tok(req: Request):
        if not hmac.compare_digest(req.headers.get("x-hcm-internal", "").encode(), core.token.encode()):
            raise HcmError("unauthorized", "내부 토큰이 필요합니다", 401)
    r = APIRouter(prefix="/internal", dependencies=[Depends(tok)])

    def owned(i, b):
        return core.jobs.owned(i, b["owner"])

    @r.post("/lease")
    def lease(b: dict = Body()):
        core.put_setting("#worker_seen", {"t": core.clock.time(), "owner": b["owner"]})
        return {"job": core.jobs.lease("worker", b["owner"]), "modules": {m["id"]: {"url": m["url"], "options": m["options"]} for m in core.registry.list("learning")} if b.get("modules") else None}

    @r.post("/jobs/{i}/heartbeat")
    def beat(i, b: dict = Body()):
        return core.jobs.heartbeat(i, b["owner"], b.get("status"), b.get("checkpoint"))

    @r.post("/jobs/{i}/event")
    def event(i, b: dict = Body()):
        j = owned(i, b)
        core.event(b.get("type") or "job.progress", b.get("message"), j["specialist_id"], i, b.get("data"))
        return {}

    @r.post("/jobs/{i}/release")
    def release(i, b: dict = Body()):
        core.jobs.release(i, b["owner"], b["status"], retry_at=b.get("retry_at"), result=b.get("result"), error=b.get("error"))
        return {}

    @r.post("/jobs/{i}/plan")
    def plan(i, b: dict = Body()):
        return core.learning.plan(owned(i, b))

    @r.post("/jobs/{i}/state")
    def state(i, b: dict = Body()):
        from .store import slim
        st = core.store.infer_state(owned(i, b)["specialist_id"])
        return {"ref": st["ref"], "records": slim(st["records"]) if b.get("records", True) else None, "datasets": core.learning.train_views()}

    @r.post("/jobs/{i}/generate")
    def generate(i, b: dict = Body()):
        j = owned(i, b)
        sp = core.store.spec(j["specialist_id"])
        return core.llm.complete(b["messages"], role=b.get("role", "teacher"), lane="background", model=b.get("model") or "auto", max_tokens=int(b.get("max_tokens", 2500)), temperature=float(b.get("temperature", 0.3)), specialist_id=sp["id"], job_id=i, budget_sp=sp)

    @r.post("/jobs/{i}/submit")
    def submit(i, b: dict = Body()):
        return core.learning.submit(owned(i, b), b["candidates"], b["plan"])

    @r.post("/jobs/{i}/finish")
    def finish(i, b: dict = Body()):
        return core.learning.finish(owned(i, b), b["plan"])

    @r.post("/jobs/{i}/reverify")
    def reverify(i, b: dict = Body()):
        return core.learning.reverify(owned(i, b), b["ids"])
    return r
