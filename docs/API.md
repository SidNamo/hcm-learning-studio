# API 와 MCP

모든 경로는 같은 포트(기본 4000)를 쓰고 `Authorization: Bearer <토큰>` 이 필요합니다. 역할은 `admin` > `user` > `readonly`. 전체 스키마는 `GET /api/openapi.json`.

오류 형식: `{"error": {"code": "revision_conflict", "message": "…", "details": {…}}}`

## 추론

```bash
curl -s http://127.0.0.1:4000/api/infer -H "Authorization: Bearer $HCM_TOKEN" -H 'Content-Type: application/json' \
  -d '{"text": "2x+3=7 풀어줘", "mode": "structure_only"}'
```

| 필드 | 설명 |
|---|---|
| `mode` | `auto`(기본) `structure_only` `llm_only` `hybrid` `compare` |
| `text` / `query` | 자연어, 또는 질의 객체: `{"kind":"datalog","goal":"p(a,X)?"}` `call` `arith` `solve` `identity` `convert` `path` `synthesize` |
| `context` | 이 요청에만 쓰는 사실·규칙: `{"fact_text": ["edge(a,b)."], "rules": ["r(X,Y) :- edge(X,Y)."]}` |
| `specialist_id`, `checkpoint_id`, `revision`, `llm_model` | 선택 고정. 요청이 시작되면 revision 은 끝까지 바뀌지 않습니다 |

`llm_model` 은 `<공급자 ID>::<모델 ID>` 입니다. 무료 근거가 없는 모델을 직접 고르면 `paid_risk_unconfirmed`(409)를 돌려주며, 사용자가 유료 가능성을 확인했을 때 `confirm_paid_risk: true` 를 붙여 다시 보냅니다.

응답에는 항상 `route`, `llm_calls`(호출 기록에서 센 값), `proof`, `revision`, `abstained` 가 있습니다. `status` 는 `answered`, `abstain`(모름), `empty`(알지만 결과 없음), `error`, `cancelled`.

## OpenAI 호환 `/v1`

`GET /v1/models`, `POST /v1/chat/completions`(일반·스트리밍).

| 모델 ID | 뜻 |
|---|---|
| `hcm-auto` | 자동 선택 |
| `hcm:<모델 ID>` | 학습 모델 단독(LLM 호출 0) |
| `hcm:<모델 ID>+hybrid` | 협력 |
| `hcm:<모델 ID>@<체크포인트 ID>` | 과거 상태 |
| `llm:<공급자 ID>::<모델 ID>` | LLM 단독. 공급자를 뺀 옛 형식 `llm:<모델 ID>` 도 한 공급자로 정해지면 받습니다 |

- 확장 입력: `"hcm": {"mode", "specialist_id", "checkpoint_id", "llm_model", "query", "context", "confirm_paid_risk"}`. 확장 출력: 응답(스트리밍은 마지막 조각)의 `hcm`.
- 거부하는 필드(400): `tools` `functions` `response_format` `audio` `modalities` `n>1`, 텍스트가 아닌 내용. 무시하는 필드(`presence_penalty`, `top_p`, `seed`, `stop` 등)는 `hcm.ignored_parameters` 로 알려 줍니다.

```python
from openai import OpenAI
c = OpenAI(base_url="http://127.0.0.1:4000/v1", api_key="<토큰>")
c.chat.completions.create(model="hcm-auto", messages=[{"role": "user", "content": "12*12 계산"}])
```

## MCP

Streamable HTTP: `http://127.0.0.1:4000/mcp` + Bearer 토큰.

```bash
claude mcp add --transport http hcm http://127.0.0.1:4000/mcp --header "Authorization: Bearer <토큰>"
```

stdio 만 되는 클라이언트: `pip install mcp==2.4.1` 후 `HCM_URL=… HCM_TOKEN=… python scripts/hcm_mcp_stdio.py`.

- 오래 걸리는 도구는 `job_id` 를 돌려줍니다. `hcm_get_job` 으로 확인하고 `hcm_cancel_job` 으로 취소합니다.
- `hcm_select_llm`, `hcm_select_learning_model` 은 같은 토큰의 같은 MCP 세션에만 적용됩니다. 세션 ID 를 쓰지 않는 최신 프로토콜 클라이언트에서는 토큰 단위로 적용됩니다. 전역 기본 모델 변경은 관리자만 합니다.
- MCP Sampling 은 쓰지 않습니다(LLM 은 등록한 공급자만).

| 묶음 | 도구 |
|---|---|
| 추론·지식 | `hcm_infer` `hcm_learn` `hcm_verify` `hcm_search_knowledge` `hcm_search_experience` `hcm_execute_skill` `hcm_compare_models` |
| 선택·상태 | `hcm_list_providers` `hcm_list_models` `hcm_get_model_info` `hcm_select_llm` `hcm_select_learning_model` `hcm_get_statistics` `hcm_health_check` |
| 학습 | `hcm_get_learning_status` `hcm_start_learning` `hcm_pause_learning` `hcm_get_job` `hcm_cancel_job` |
| 전문 모델 | `hcm_list_specialists` `hcm_create_specialist` `hcm_update_specialist` `hcm_delete_specialist` `hcm_get_curriculum` `hcm_edit_curriculum` `hcm_get_learning_progress` `hcm_get_learning_history` |
| 지표 | `hcm_get_model_metrics` `hcm_get_model_growth` `hcm_get_model_size` `hcm_get_storage_usage` `hcm_get_resource_usage` `hcm_get_api_statistics` `hcm_compare_specialists` `hcm_export_model_report` |
| 이동·계보 | `hcm_export_specialist` `hcm_preview_import` `hcm_import_specialist` `hcm_branch_specialist` `hcm_diff_specialists` `hcm_preview_merge` `hcm_merge_specialists` `hcm_get_lineage` `hcm_transfer_knowledge` |
| 복원 | `hcm_create_snapshot` `hcm_restore_snapshot` `hcm_list_restore_points` `hcm_preview_restore` `hcm_restore_specialist` `hcm_compare_revisions` |
| 협력·승인 | `hcm_collaborate` `hcm_list_engines` `hcm_list_approvals` `hcm_decide_approval` |

## 주요 REST 경로

| 경로 | 설명 |
|---|---|
| `/api/sessions`, `/api/sessions/{id}/messages` | 대화. 메시지를 보내면 `run_id` 를 주고, `/api/runs/{id}/events?cursor=n` (SSE)로 이어 받습니다 |
| `/api/specialists…` | 모델 CRUD, `/curriculum` `/learning/start·pause·run` `/records` `/teach` `/evaluate` `/checkpoints` `/restore` `/branch` `/export` `/metrics` `/growth` `/storage` `/report` |
| `/api/merge(/preview)`, `/api/transfer`, `/api/diff`, `/api/lineage`, `/api/import(/upload)` | 병합·전이·비교·이동 |
| `/api/jobs`, `/api/events/stream` | 작업과 실시간 기록(`Last-Event-ID` 로 이어 받기) |
| `/api/collab` | 협력 DAG. `{"text": "gcd(84,36) 계산 → gcd(그 결과, 18) 계산"}` 또는 `{"nodes": […]}` |
| `/api/engines`, `/api/files`, `/api/artifacts` | 엔진 실행, 업로드, 산출물 |
| `/api/providers/kinds`, `/api/providers` | 공급자 종류(입력 필드)와 등록된 공급자. 등록 `POST {"id","kind","name","allow_local","fields":{…}}`, 수정 `PATCH /{id}`, 삭제 `DELETE /{id}?reassign=auto`. 연결에 실패하면 `connection_failed`(저장하려면 `save_anyway`). 키는 돌려주지 않습니다 |
| `/api/providers/test` | 저장하지 않고 연결 시험. 등록된 것은 `{"provider_id"}` |
| `/api/providers/{id}/evidence`, `/api/llm/evidence` | 무료 근거(공급자 전체 / 모델 하나) |
| `/api/llm`, `/api/llm/refresh`, `/api/llm/roles` | 모델 목록·상태, 갱신(`{"provider"}` 선택), 역할 배정(`PUT {"chat","planner","teacher","critic"}`) |
| `/api/modules`, `/api/compute`, `/api/approvals`, `/api/settings`, `/api/keys`, `/api/audit`, `/api/backups`, `/api/datasets` | 관리 |

협력 노드 형식: `{"id":"a","kind":"infer","text":"…","specialist_id":"auto"}` 또는 `{"id":"b","kind":"engine","op":"image.analyze","input":"a"}`. 앞 결과는 `{{a}}` 로 넣습니다.
