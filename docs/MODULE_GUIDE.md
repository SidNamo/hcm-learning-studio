# 모듈 개발

## 학습 엔진

학습 엔진은 **무상태 계산기**입니다. Core 가 상태 참조(`state_ref`)를 보내고, 모듈이 그 상태를 모르면 409 `need_state` 를 돌려줍니다. 그러면 Core 가 레코드를 함께 다시 보냅니다. 저장은 Core 만 합니다.

| 경로 | 역할 |
|---|---|
| `GET /health` `GET /capabilities` | 상태, 지원 기능·레코드 종류 |
| `POST /infer` `/infer_batch` | 추론. 결과 `status`: `answered` `abstain` `empty` |
| `POST /propose_learning` | LLM 없이 만든 후보 |
| `POST /validate` | 후보 하나의 검증 증거 |
| `POST /commit` | 저장하지 않고 변경 묶음만 만들어 돌려줌 |
| `POST /export_state` `/import_state` | 중립 레코드 변환 |

### 새 버전 만들기

1. `modules/learning/hcm/1.1.0` 을 `1.2.0` 으로 복사하고 패키지 이름을 `hcm_learning_1_2` 로 바꿉니다.
2. `hcm_common.engine.Engine` 을 상속해 `datalog()`, `call()`, `_synth()`, `propose_more()` 중 바꿀 것만 다시 씁니다. `version`, `capabilities`, `default_options` 를 지정합니다.
3. `manifest.json`: `id`, `version`, `service`(소문자·숫자·`-`), `endpoint`(`http://<service>:8000`), `capabilities`, `interface_version`, `schema_version` 등.
4. `requirements.in` → `scripts/lock.sh`.
5. 시험: `tests/unit/test_verify.py` 의 `test_versions_have_different_real_ranges` 처럼 기준 문제로 비교합니다.

### 설치·전환

```bash
scripts/hcm-module add modules/learning/hcm/1.2.0 --start   # docker-compose.override.yml 생성, 빌드, 등록, 계약 검사
scripts/hcm module experiment learning-hcm-1.2.0            # 활성 엔진과 같은 문제로 비교
scripts/hcm module approve learning-hcm-1.2.0
scripts/hcm module activate learning-hcm-1.2.0              # 새로 만드는 모델의 기본값이 됨
scripts/hcm module rollback                                 # 직전 엔진으로
```

이미 만든 모델의 엔진은 자동으로 바뀌지 않습니다. 모델 설정에서 바꾸거나(직전 체크포인트 자동 생성) `hcm_transfer_knowledge` 로 옮깁니다.

지켜야 할 것: 외부 네트워크를 쓰지 않는다(시작할 때 `netguard.install()`), 제한(`limits`)을 넘으면 `abstain` 과 이유를 준다, 홀드아웃 데이터를 만들지 않는다(`learning_context()` 안에서는 오류가 난다).

## 실행 엔진

HTTP 로 `GET /capabilities`, `POST /execute`(multipart: `op`, `params` JSON, 선택 `file`)를 제공합니다.

```json
{"capabilities": ["x.do"], "operations": {"x.do": {"available": true, "reason": null}}}
{"result": {…}, "artifacts": [{"name": "a.png", "mime": "image/png", "data": "<base64>"}], "version": "1.0"}
```

`available` 은 **실제로 시험해 본 결과**여야 합니다. 등록: `.env` 의 `HCM_ENGINE_ALLOWED_HOSTS` 에 호스트를 넣고 `POST /api/engines`. 사설 IP 는 `allow_private` 에 같은 주소를 적어야 합니다. Core 는 내부망에만 있으므로, 엔진 컨테이너를 `hcm_internal` 네트워크에 붙이거나 `services/gen` 처럼 어댑터를 두세요.

## 평가 계열·과제 추가

`services/common/hcm_common/tasks.py` 에 과제(기준 구현 + 입력 생성기)를, `datasets.py` 에 계열을 더합니다. 데이터가 바뀌면 `DATASET_REVISION` 을 올리세요. 다른 판의 점수는 비교하지 않습니다.

## AI 공급자 종류

`config/providers/<종류>.json` 파일을 넣으면 웹의 “공급자 추가”에 나타납니다. OpenAI 호환 API(`/models`, `/chat/completions`)라면 코드가 필요 없고 다시 시작할 필요도 없습니다.

```json
{"id": "acme", "title": "Acme AI", "description": "…", "protocol": "openai", "docs_url": "https://…",
 "evidence_hint": "무료임을 어디서 확인하는지",
 "fields": [{"name": "base_url", "label": "API 주소", "type": "url", "required": true, "default": "https://api.acme.example/v1", "advanced": true},
            {"name": "api_key", "label": "API 키", "type": "password", "secret": true, "required": true}]}
```

- `type` 은 `text`, `url`, `password`, `headers`. `password` 와 `headers` 는 `"secret": true` 여야 하며 암호화해 보관합니다. `base_url` 필드는 꼭 있어야 합니다. 모델 ID 는 적지 않습니다.
- 다른 프로토콜은 `"endpoint": "http://<서비스 이름>:8000"` 으로 어댑터 서비스를 가리킵니다. 어댑터는 `modules/llm/nvidia/1.1.0` 과 같은 계약(`GET /health`, `POST /models`, `/generate`(NDJSON 사건), `/cancel/{id}`, `/configure`)을 구현하고, 외부 주소 검사(`net.py`)도 직접 해야 합니다. 이 경로는 예제 어댑터로 시험하지 않았습니다.
