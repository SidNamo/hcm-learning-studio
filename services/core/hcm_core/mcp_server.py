"""MCP 도구(/mcp, Streamable HTTP). REST 와 같은 Core 를 부른다. 토큰은 호출마다 다시 확인한다."""
import functools
import json
import threading
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse

from hcm_common.errors import HcmError

from . import VERSION

J = dict[str, Any]


def build(core, chat):
    s = MCPServer("hcm-studio", version=VERSION, instructions="HCM Studio: 구조 학습 모델의 추론·학습·전문 모델 관리. 오래 걸리는 작업은 job id 를 돌려주며 hcm_get_job 으로 확인합니다.")
    local, selected = threading.local(), {}

    def tool(role="readonly"):
        def deco(f):
            @functools.wraps(f)
            def w(*a, **k):
                ctx = k["ctx"]
                try:
                    p = core.auth.check((ctx.headers or {}).get("authorization")).need(role)
                    local.p, local.key = p, (p.id, (ctx.headers or {}).get("mcp-session-id", ""))
                    return json.loads(json.dumps(f(*a, **k), ensure_ascii=False, default=str))
                except HcmError as e:
                    raise ToolError(json.dumps(e.to_dict()["error"], ensure_ascii=False))
            s.tool(name=f.__name__, description=(f.__doc__ or "").strip())(w)
            return f
        return deco

    def me():
        return local.p

    def job(type_, sid=None, payload=None, **k):
        p = me()
        j = core.jobs.create(type_, specialist_id=sid, payload={**(payload or {}), "actor": p.id, "role": p.role}, actor=p.id, **k)
        return {"job_id": j["id"], "status": j["status"], "type": type_}

    def sel():
        return selected.get(local.key, {})

    def sid_or(x):
        x = x or sel().get("specialist_id") or core.default_specialist()
        if not x or x in ("auto", "none"):
            x = core.default_specialist()
        core.store.spec(x)
        return x

    # ---- 추론·학습
    @tool("user")
    def hcm_infer(ctx: Context, text: str = "", query: J | None = None, context: J | None = None, mode: str = "", specialist_id: str = "", checkpoint_id: str = "", llm_model: str = "", confirm_paid_risk: bool = False) -> J:
        """질문을 푼다. mode: auto, structure_only(LLM 호출 0), llm_only, hybrid, compare. confirm_paid_risk 는 무료 확인이 안 된 모델을 사용자가 동의한 때만 true. route·proof·revision·llm_calls 를 함께 돌려준다."""
        d = sel()
        q = {"text": text, "query": query, "context": context, "mode": mode or "auto", "specialist_id": specialist_id or d.get("specialist_id") or "auto", "checkpoint_id": checkpoint_id or (d.get("checkpoint_id") if not specialist_id else None), "llm_model": llm_model or d.get("llm_model") or "auto", "confirm_paid_risk": confirm_paid_risk or not llm_model and d.get("confirm_paid_risk") is True}
        return core.infer.once({k: v for k, v in q.items() if v is not None}, me())

    @tool("user")
    def hcm_learn(ctx: Context, text: str = "", kind: str = "fact", body: J | None = None, specialist_id: str = "", consent: bool = False) -> J:
        """지식 후보를 제출한다. 독립 검증을 통과해야만 쓰이고, 확인할 수 없는 사실은 candidate 로 남는다. 관리자가 아니면 consent=true 가 필요하다."""
        if me().role != "admin" and not consent:
            raise HcmError("consent_required", "학습에 쓰려면 consent=true 로 동의해야 합니다", 409)
        return core.learning.teach(sid_or(specialist_id), {"kind": kind, "text": text or None, "body": body}, me())

    @tool("user")
    def hcm_verify(ctx: Context, kind: str, body: J, specialist_id: str = "", seed: int = 0) -> J:
        """후보를 저장하지 않고 독립 검증만 한다. kind: capability, rule, identity, fact, program."""
        from hcm_common.knowledge import Knowledge, normalize

        from .store import slim
        st = core.store.infer_state(sid_or(specialist_id))
        b = normalize(kind, body)
        return {"body": b, "evidence": core.learning.gate(kind, b, Knowledge(slim(st["records"])), seed, core.learning.train_views())}

    @tool()
    def hcm_search_knowledge(ctx: Context, query: str = "", kind: str = "", status: str = "", specialist_id: str = "", limit: int = 20, offset: int = 0) -> J:
        """지식·규칙·능력·후보를 찾는다."""
        return {"items": core.store.records(sid_or(specialist_id), kind or None, status or None, ["public", f"user:{me().id}"], min(max(limit, 1), 100), max(offset, 0), query or None)}

    @tool()
    def hcm_search_experience(ctx: Context, specialist_id: str = "", limit: int = 20) -> J:
        """학습 경험: 최근 학습 주기의 결과와 아직 풀지 못한 질의."""
        i = sid_or(specialist_id)
        return {"cycles": [{k: j[k] for k in ("id", "status", "result", "finished_at")} for j in core.jobs.list(i, type_="learning_cycle", limit=min(limit, 100))["items"]], "gaps": core.db.q("SELECT gap,reason,count,last_at,resolved_at FROM gaps WHERE specialist_id=? ORDER BY count DESC LIMIT ?", i, min(limit, 100))}

    @tool("user")
    def hcm_execute_skill(ctx: Context, expression: str = "", engine: str = "", op: str = "", params: J | None = None, artifact_id: str = "", specialist_id: str = "") -> J:
        """검증된 능력을 실행한다. expression 예: sort_asc([3,1,2]). 엔진 작업은 engine·op 를 주면 job id 를 돌려준다."""
        if op:
            e = engine or core.engines.find(op)
            why = core.engines.available(e, op) if e else f"{op} 을(를) 할 수 있는 엔진이 없습니다"
            if why:
                raise HcmError("engine_unavailable", why, 409)
            if artifact_id:
                core.engines.artifact(artifact_id, me())
            return job("engine_execute", None, {"engine": e, "op": op, "params": params, "artifact_id": artifact_id or None})
        return core.infer.structure(sid_or(specialist_id), {"query": {"kind": "call", "expr": expression}}, user=me().id)

    # ---- 모델 선택
    @tool()
    def hcm_list_models(ctx: Context) -> J:
        """LLM 목록(무료 확인 상태 포함)과 전문 모델, 학습 엔진."""
        return {"llm": [{k: m[k] for k in ("id", "provider", "provider_name", "model", "status", "selectable", "manual", "health", "revision", "evidence_url")} for m in core.llm.models()], "specialists": [{k: m[k] for k in ("id", "name", "engine", "status", "revision")} for m in core.db.q("SELECT id,name,engine,status,revision FROM specialists WHERE status<>'deleted'")],
                "engines": [{"id": m["id"], "status": m["status"], "capabilities": m["manifest"]["capabilities"]} for m in core.registry.list("learning")]}

    @tool()
    def hcm_list_providers(ctx: Context) -> J:
        """등록된 AI 공급자와 상태. 키는 나오지 않으며 등록·수정은 웹의 AI 공급자 화면에서 관리자만 한다."""
        return {"items": core.llm.providers.list(), "roles": core.llm.roles()}

    @tool()
    def hcm_get_model_info(ctx: Context, model_id: str) -> J:
        """전문 모델, 학습 엔진 또는 LLM 하나의 상세 정보."""
        if model_id.startswith("sp_"):
            return core.models.view(model_id)
        try:
            gid = core.llm.resolve(model_id)["id"]
        except HcmError as e:
            if e.code != "model_not_found":
                raise
            return core.registry.row(model_id)
        return next(m for m in core.llm.models() if m["id"] == gid)

    @tool("user")
    def hcm_select_llm(ctx: Context, model: str = "auto", session_id: str = "", set_global_default: bool = False, confirm_paid_risk: bool = False) -> J:
        """이 MCP 세션(또는 session_id 대화)에서 쓸 LLM 을 고른다. ID 는 <공급자>::<모델>. 무료 확인이 안 된 모델은 사용자에게 유료 가능성을 물어 동의받은 때만 confirm_paid_risk=true 로 고른다."""
        if set_global_default:
            raise HcmError("unsupported", "전역 LLM 고정은 지원하지 않습니다. 모델별 교사 설정이나 무료 모델 역할을 쓰세요")
        if model not in ("auto", "none"):
            model = core.llm.choose(model, "chat", lane="chat", paid_ok=confirm_paid_risk)[0]
        if session_id:
            return chat.update(session_id, {"llm_model": model, "confirm_paid_risk": confirm_paid_risk}, me())
        selected[local.key] = {**sel(), "llm_model": model, "confirm_paid_risk": confirm_paid_risk}
        return {"selected": selected[local.key], "scope": "MCP 세션"}

    @tool("user")
    def hcm_select_learning_model(ctx: Context, specialist_id: str = "auto", checkpoint_id: str = "", session_id: str = "", set_global_default: bool = False) -> J:
        """쓸 전문 모델과 체크포인트를 고른다. set_global_default 는 관리자만 쓸 수 있다."""
        if set_global_default:
            me().need("admin")
            return core.set_default(specialist_id, me().id)
        if specialist_id not in ("auto", "none"):
            core.store.spec(specialist_id)
            if checkpoint_id:
                core.checkpoint(specialist_id, checkpoint_id)
        if session_id:
            return chat.update(session_id, {"specialist_id": specialist_id, "checkpoint_id": checkpoint_id or None}, me())
        if len(selected) > 2000:
            selected.pop(next(iter(selected)))
        selected[local.key] = {**sel(), "specialist_id": specialist_id, "checkpoint_id": checkpoint_id or None}
        return {"selected": selected[local.key], "scope": "MCP 세션"}

    @tool("user")
    def hcm_compare_models(ctx: Context, text: str, specialist_id: str = "", llm_model: str = "auto") -> J:
        """같은 질문을 학습 모델 단독과 LLM 단독으로 동시에 풀어 비교한다."""
        return core.infer.once({"text": text, "mode": "compare", "specialist_id": sid_or(specialist_id), "llm_model": llm_model}, me())

    # ---- 학습 제어
    @tool()
    def hcm_get_learning_status(ctx: Context, specialist_id: str = "") -> J:
        """자동 학습 상태, 대기·실행 작업, 예산."""
        i = sid_or(specialist_id)
        return {"specialist_id": i, "state": core.scheduler.state(core.store.spec(i)), "jobs": core.jobs.list(i, limit=10), "budget": core.llm.budget_state(core.store.spec(i))}

    @tool("admin")
    def hcm_start_learning(ctx: Context, specialist_id: str = "", mode: str = "", once: bool = False, objective: str = "") -> J:
        """자동 학습을 켜거나(once=false) 한 주기만 실행한다(once=true)."""
        i = sid_or(specialist_id)
        return job("learning_cycle", i, {"objective": objective or None}, priority=1) if once else core.scheduler.start(i, me().id, **({"mode": mode} if mode else {}))

    @tool("admin")
    def hcm_pause_learning(ctx: Context, specialist_id: str = "") -> J:
        """자동 학습을 멈춘다. 진행 중인 작업은 안전하게 끝난다."""
        return core.scheduler.pause(sid_or(specialist_id), me().id)

    @tool("user")
    def hcm_cancel_job(ctx: Context, job_id: str) -> J:
        """작업을 취소한다."""
        if core.jobs.get(job_id)["actor"] != me().id:
            me().need("admin")
        return {"id": job_id, "status": core.jobs.cancel(job_id, me().id)["status"]}

    @tool()
    def hcm_get_job(ctx: Context, job_id: str) -> J:
        """작업 상태와 결과."""
        return core.jobs.visible(core.jobs.view(job_id), me())

    @tool("admin")
    def hcm_create_snapshot(ctx: Context, specialist_id: str = "", name: str = "MCP", protected: bool = False) -> J:
        """체크포인트를 만든다."""
        return core.store.checkpoint(sid_or(specialist_id), reason="manual", name=name[:80], protected=protected)

    @tool("admin")
    def hcm_restore_snapshot(ctx: Context, specialist_id: str, checkpoint_id: str, in_place: bool = False) -> J:
        """체크포인트를 새 분기로 복원한다. in_place=true 는 관리자 승인함에 올린다."""
        core.models.restore_preview(specialist_id, {"checkpoint_id": checkpoint_id})
        return job("restore", specialist_id, {"specialist_id": specialist_id, "checkpoint_id": checkpoint_id, "in_place": in_place})

    @tool()
    def hcm_get_statistics(ctx: Context) -> J:
        """전체 상태와 실측 통계."""
        return {"overview": core.overview(), "api": core.metrics.api(), "resources": core.metrics.resources(), "jobs": {r["status"]: r["n"] for r in core.db.q("SELECT status,COUNT(*) n FROM jobs GROUP BY status")}}

    @tool()
    def hcm_health_check(ctx: Context) -> J:
        """Core·모듈·엔진·LLM 상태."""
        return core.overview()

    # ---- 전문 모델
    @tool()
    def hcm_list_specialists(ctx: Context, limit: int = 50, offset: int = 0) -> J:
        """전문 모델 목록."""
        x = core.models.list(True)
        return {"total": len(x), "items": x[offset:offset + min(limit, 200)], "default": core.default_specialist()}

    @tool("admin")
    def hcm_create_specialist(ctx: Context, name: str, goal: str, category: str = "", exclusions: list[str] | None = None, engine: str = "", sharing: str = "none", objectives: list[J] | None = None) -> J:
        """자연어 학습 방향으로 전문 모델을 만든다. 예: goal='너는 C# 코딩에 특화된 모델이다'."""
        b = {"name": name, "goal": goal, "sharing": sharing}
        b.update({k: v for k, v in (("category", category), ("exclusions", exclusions), ("engine", engine), ("objectives", objectives)) if v})
        return core.models.create(b, me().id)

    @tool("admin")
    def hcm_update_specialist(ctx: Context, specialist_id: str, changes: J) -> J:
        """이름·목표·제외 범위·교사·엔진·예산·일정 등을 바꾼다. 목표를 바꾸면 새 커리큘럼 revision 이 생긴다."""
        return core.models.update(specialist_id, changes, me().id)

    @tool("admin")
    def hcm_delete_specialist(ctx: Context, specialist_id: str, confirm: str) -> J:
        """전문 모델을 지운다. confirm 에 모델 이름을 그대로 적어야 한다."""
        return core.models.delete(specialist_id, me().id, confirm)

    @tool()
    def hcm_get_learning_progress(ctx: Context, specialist_id: str) -> J:
        """현재 단계와 커리큘럼 진행률(통과 가중치/전체 가중치, 분모 0 은 null)."""
        c = core.curriculum.get(specialist_id)
        return {"progress": c["progress"], "stage": c["stage"], "revision": c["revision"], "learning": core.scheduler.state(core.store.spec(specialist_id)), "running": core.jobs.list(specialist_id, "running", limit=5)["items"]}

    @tool()
    def hcm_get_curriculum(ctx: Context, specialist_id: str) -> J:
        """커리큘럼 목표·선행 조건·상태와 우선순위 점수."""
        core.store.spec(specialist_id)
        return {**core.curriculum.get(specialist_id), "ranking": core.learning.rank(specialist_id)}

    @tool("admin")
    def hcm_edit_curriculum(ctx: Context, specialist_id: str, add: list[J] | None = None, update: J | None = None, remove: list[str] | None = None) -> J:
        """목표를 추가·수정·제외한다."""
        return core.curriculum.edit(specialist_id, {"add": add, "update": update, "remove": remove}, me().id)

    @tool()
    def hcm_get_model_size(ctx: Context, specialist_id: str) -> J:
        """모델 하나의 저장량(논리·고유·공유 바이트)."""
        return core.metrics.storage(specialist_id)

    @tool()
    def hcm_get_storage_usage(ctx: Context) -> J:
        """전체 저장량. 공유 blob 은 한 번만 센다."""
        return core.metrics.total()

    @tool()
    def hcm_get_learning_history(ctx: Context, specialist_id: str, since: str = "", until: str = "", limit: int = 50, before_revision: int = 0) -> J:
        """commit 이력."""
        core.store.spec(specialist_id)
        return {"items": core.db.q("SELECT revision,ts,engine,job_id,actor,reason,json_array_length(changes) changes FROM journal WHERE specialist_id=? AND (?='' OR ts>=?) AND (?='' OR ts<=?) AND (?=0 OR revision<?) ORDER BY revision DESC LIMIT ?", specialist_id, since, since, until, until, before_revision, before_revision, min(limit, 500))}

    @tool()
    def hcm_get_model_metrics(ctx: Context, specialist_id: str, since: str = "", until: str = "") -> J:
        """평가·검증·효율 지표."""
        return core.metrics.model(specialist_id, since or None, until or None)

    @tool()
    def hcm_get_model_growth(ctx: Context, specialist_id: str, since: str = "", until: str = "") -> J:
        """지식·용량·평가의 시계열."""
        return core.metrics.growth(specialist_id, since or None, until or None)

    @tool()
    def hcm_get_resource_usage(ctx: Context) -> J:
        """CPU·RAM·디스크·GPU 실측값."""
        return core.metrics.resources()

    @tool()
    def hcm_get_api_statistics(ctx: Context, specialist_id: str = "", since: str = "", until: str = "") -> J:
        """LLM 호출 통계."""
        return core.metrics.api(specialist_id or None, since or None, until or None)

    @tool("user")
    def hcm_compare_specialists(ctx: Context, specialist_ids: list[str], families: list[str] | None = None, n: int = 20) -> J:
        """같은 문제로 다시 평가해 비교한다."""
        return core.metrics.compare(specialist_ids, families, min(n, 100))

    @tool("user")
    def hcm_export_model_report(ctx: Context, specialist_id: str, format: str = "json") -> J:
        """보고서를 만들어 내려받을 산출물로 저장한다."""
        d, m = core.metrics.report(specialist_id, format)
        a = core.engines.save(d, f"report-{specialist_id}.{format}", m, owner=me().id, specialist_id=specialist_id, provenance={"type": "report"})
        return {"artifact_id": a["id"], "download": f"/api/artifacts/{a['id']}/download", "bytes": a["bytes"]}

    # ---- 이동·분기·병합·복원
    @tool("admin")
    def hcm_export_specialist(ctx: Context, specialist_id: str, checkpoint_id: str = "") -> J:
        """모델을 ZIP 으로 내보낸다(job). 끝나면 결과의 artifact_id 를 /api/artifacts/{id}/download 로 받는다."""
        core.store.spec(specialist_id)
        return job("export", specialist_id, {"specialist_id": specialist_id, "checkpoint_id": checkpoint_id or None})

    @tool("admin")
    def hcm_preview_import(ctx: Context, artifact_id: str) -> J:
        """올려 둔 ZIP 을 검사만 한다(dry-run)."""
        return core.port.preview(core.blobs.get(core.engines.artifact(artifact_id)["sha256"]))

    @tool("admin")
    def hcm_import_specialist(ctx: Context, artifact_id: str, name: str = "") -> J:
        """ZIP 을 새 모델로 가져온다(job). 지식은 모두 다시 검증한다."""
        core.engines.artifact(artifact_id)
        return job("import", None, {"artifact_id": artifact_id, "name": name or None})

    @tool("admin")
    def hcm_branch_specialist(ctx: Context, specialist_id: str, name: str = "", goal: str = "", checkpoint_id: str = "", engine: str = "") -> J:
        """체크포인트에서 새 전문 모델을 분기한다. 원본은 바뀌지 않는다."""
        return core.models.branch(specialist_id, {k: v for k, v in (("name", name), ("goal", goal), ("checkpoint_id", checkpoint_id), ("engine", engine)) if v}, me().id)

    @tool()
    def hcm_diff_specialists(ctx: Context, a: str, b: str) -> J:
        """두 모델의 지식 차이."""
        return core.models.diff(a, b)

    @tool()
    def hcm_preview_merge(ctx: Context, a: str, b: str, choices: J | None = None, exclude_outside: bool = False) -> J:
        """병합 미리보기: 추가·중복·충돌·삭제·미지원·예상 용량."""
        return core.models.preview(core.models.merge_plan(a, b, choices, exclude_outside))

    @tool("admin")
    def hcm_merge_specialists(ctx: Context, a: str, b: str, name: str = "", choices: J | None = None, revision_a: int = -1, revision_b: int = -1, exclude_outside: bool = False) -> J:
        """두 모델을 새 후보 모델로 병합한다(job). 관리자가 승인해야 활성화된다."""
        return job("merge", None, {"a": a, "b": b, "name": name or None, "choices": choices, "exclude_outside": exclude_outside, "revision_a": None if revision_a < 0 else revision_a, "revision_b": None if revision_b < 0 else revision_b})

    @tool()
    def hcm_get_lineage(ctx: Context, specialist_id: str = "") -> J:
        """분기·병합·복원·가져오기 계보."""
        return core.models.lineage(specialist_id or None)

    @tool("admin")
    def hcm_transfer_knowledge(ctx: Context, source: str, target: str) -> J:
        """검증된 지식을 다른 모델의 후보 분기로 전이한다(job)."""
        return job("transfer", target, {"source": source, "target": target})

    @tool()
    def hcm_list_restore_points(ctx: Context, specialist_id: str) -> J:
        """체크포인트와 실제로 복원할 수 있는 범위."""
        g = core.store.range(specialist_id)
        g.pop("_ok")
        return g

    @tool()
    def hcm_preview_restore(ctx: Context, specialist_id: str, time: str = "", checkpoint_id: str = "", revision: int = -1) -> J:
        """시점 복원 미리보기. time 은 UTC ISO-8601(예: 2026-12-23T00:00:00Z)."""
        return core.models.restore_preview(specialist_id, {"time": time or None, "checkpoint_id": checkpoint_id or None, "revision": None if revision < 0 else revision})

    @tool("admin")
    def hcm_restore_specialist(ctx: Context, specialist_id: str, time: str = "", checkpoint_id: str = "", revision: int = -1, in_place: bool = False, name: str = "") -> J:
        """시점 복원(job). 기본은 새 분기이고, in_place 는 승인을 거친다."""
        b = {"time": time or None, "checkpoint_id": checkpoint_id or None, "revision": None if revision < 0 else revision}
        core.models.restore_preview(specialist_id, b)
        return job("restore", specialist_id, {**b, "specialist_id": specialist_id, "in_place": in_place, "name": name or None})

    @tool()
    def hcm_compare_revisions(ctx: Context, specialist_id: str, a: int, b: int) -> J:
        """두 revision 의 지식 차이와 같은 문제에서의 성능."""
        return core.models.compare_revisions(specialist_id, a, b)

    # ---- 협력·엔진·승인
    @tool("user")
    def hcm_collaborate(ctx: Context, text: str = "", nodes: list[J] | None = None) -> J:
        """여러 전문 모델·엔진을 DAG 로 실행한다(job)."""
        if nodes:
            core.collab.check(nodes)
        elif not text.strip():
            raise HcmError("bad_request", "text 또는 nodes 가 필요합니다")
        return job("collab", None, {"text": text, "nodes": nodes})

    @tool()
    def hcm_list_engines(ctx: Context) -> J:
        """실행 엔진과 사용 가능 여부."""
        return {"items": core.engines.list()}

    @tool("admin")
    def hcm_decide_approval(ctx: Context, approval_id: str, approve: bool, note: str = "") -> J:
        """승인 요청을 처리한다."""
        return core.approvals.decide(approval_id, approve, me().id, note[:300])

    @tool()
    def hcm_list_approvals(ctx: Context, status: str = "pending") -> J:
        """승인 요청 목록."""
        return {"items": core.approvals.list(status or None)}

    origins = [o.strip() for o in core.cfg.env.get("HCM_PUBLIC_ORIGIN", "http://localhost:4000,http://127.0.0.1:4000").split(",") if o.strip()]
    inner = s.streamable_http_app(streamable_http_path="/mcp", max_request_body_size=16 << 20, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, validate_host=False, allowed_origins=origins))

    async def app(scope, receive, send):
        if scope["type"] == "http" and scope["path"].rstrip("/") == "/mcp":
            import anyio
            h = {k.decode().lower(): v.decode("latin-1") for k, v in scope["headers"]}
            try:
                await anyio.to_thread.run_sync(core.auth.check, h.get("authorization"))
            except HcmError as e:
                return await JSONResponse(e.to_dict(), e.status, headers={"WWW-Authenticate": "Bearer"} if e.status == 401 else None)(scope, receive, send)
            return await inner(scope, receive, send)
        if scope["type"] == "http":
            return await JSONResponse(HcmError("not_found", "없는 경로입니다", 404).to_dict(), 404)(scope, receive, send)
    return app, s.session_manager.run
