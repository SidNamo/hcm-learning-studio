# 명세 보완 및 충돌 해소 (v3.1, 2026-12-23)
00~22를 검토한 결과 구현자가 임의로 정해야 하거나 서로 충돌하는 부분을 아래와 같이 확정한다. **이 문서는 00~22보다 우선**하며, 여기서 다루지 않은 내용은 기존 문서를 따른다. 보안·무료 정책·독립 검증 원칙은 완화하지 않는다.

## C01 기술 스택 고정
- 언어: Python 3.12(Core·모듈·워커·CLI). MCP는 공식 MCP Python SDK(Streamable HTTP `/mcp`, 선택 stdio 어댑터 `hcm-mcp-stdio`).
- 웹 서버: FastAPI + Uvicorn. 역방향 프록시: nginx(공식 멀티아키 이미지). 웹 UI: 빌드 단계 없는 정적 HTML/JS(ES 모듈)·CSS, 외부 CDN 금지(오프라인·ARM64에서 그대로 동작). 차트는 저장소에 포함한 소형 SVG 렌더러로 직접 그린다.
- DB: SQLite(WAL). Core 프로세스만 쓰기. 마이그레이션은 번호 붙은 SQL 파일 + `schema_version` 테이블.
- 의존성 잠금: `requirements.in` → 해시 포함 `requirements.lock`(pip-tools 또는 uv). 베이스 이미지는 태그와 함께 digest를 `docs/IMAGES.md`에 기록(빌드 시 확인한 값만, 추측 금지).
- CPU 이미지에 CUDA/PyTorch/대형 가중치 포함 금지. 이미지 분석은 `opencv-python-headless`, 영상은 `ffmpeg`(apt) 사용(AMD64·ARM64 휠/패키지 존재 확인 후 고정).

## C02 서비스·네트워크 구성 확정 (02 보완)
- 기본 profile: `web`(nginx, 호스트 3000 → 내부), `core`(API·MCP·OpenAI 호환·DB 단일 writer·스케줄러 리더 선출 포함), `llm-nvidia`(NVIDIA 어댑터, 유일하게 외부 egress 허용), `learning-hcm-1-0`·`learning-hcm-1-1`(두 학습 버전 동시 실행, A07), `learning-worker`(자율 학습 실행기), `sandbox`(제한 DSL·격리 코드 실행), `engines-cpu`(OpenCV·FFmpeg 분석 엔진).
- 02의 `learning-v1`은 위 두 서비스(1.0.0, 1.1.0)를 뜻한다. `learning-v2`는 이후 버전용 예약 이름이며 기본 profile에 없다.
- 선택 profile: `gpu`(gpu-worker), `research`, `media`(whisper.cpp STT·Piper TTS 등 실제 엔진 컨테이너, 가중치는 승인 명령으로만 다운로드), `gen`(ComfyUI 등 외부 생성 엔진 연결 어댑터).
- Docker 네트워크: `hcm_internal`(`internal: true`, egress 없음) + `hcm_egress`(llm-nvidia만 연결). 학습 모듈·sandbox·엔진은 egress 네트워크에 붙이지 않는다 → 독립 모드 네트워크 차단(A08)을 구조로 보장. 추가로 학습 모듈 프로세스 안에 소켓 차단 가드와 LLM 호출 카운터를 둔다.
- 학습 모듈 서비스는 **무상태 계산기**다. Core가 해당 specialist·revision의 읽기 전용 스냅샷(또는 SQLite 읽기 전용 연결)을 넘기고, 모듈은 추론 결과/변경 제안(change set)을 돌려준다. 실제 commit은 Core만 수행한다(02 단일 writer와 03 버전별 상태 분리의 충돌 해소). 버전별 인덱스·캐시는 모듈 전용 볼륨에 두되 언제든 재생성 가능해야 한다.
- 스케줄러는 core 안에서 DB lease(`leader_lease` 행, TTL 30초, heartbeat 10초)로 단일 리더를 보장한다. learning-worker를 여러 개 띄워도 job lease로 중복 실행을 막는다.

## C03 인증·권한 (08·09 보완)
- 역할: `admin`(전역 설정·모델 활성화·승격·삭제·복원 승인), `user`(채팅·조회·자기 세션 범위 선택·job 생성), `readonly`.
- 토큰: `.env`의 `HCM_ADMIN_TOKEN`(필수, 설치 스크립트가 무작위 생성), API 키는 웹 관리 화면/CLI로 발급, DB에는 해시만 저장. `/api`·`/v1`·`/mcp` 모두 `Authorization: Bearer` 사용.
- 기본 바인딩 `127.0.0.1:3000`. `HCM_BIND`가 루프백이 아니면 (a) 인증 비활성 불가, (b) TLS 인증서 설정 또는 `HCM_TLS_TERMINATED_UPSTREAM=true` 둘 중 하나가 없으면 **기동 거부**.
- 웹 UI는 토큰을 `sessionStorage`에 두고 헤더로 보낸다(쿠키 미사용 → CSRF 표면 없음). 쿠키를 쓰는 경우에는 CSRF 토큰 필수.
- SSRF: 외부 엔진/Provider URL은 관리자만 등록, 허용 목록(scheme·host) 검사, 사설 IP 차단은 엔진 등록 시 명시 허용한 주소만 예외.
- 감사 로그(audit)는 append-only 테이블, 복원으로 되돌리지 않는다(21).

## C04 NVIDIA 무료 모델 판정 (04 보완)
- API로 "무료 여부"를 확정할 수 없으므로 `config/nvidia_free_models.yaml`(운영자 관리 허용 목록: model_id, 근거 URL, 확인 일자, 확인자)과 `/v1/models` 실제 목록의 **교집합**만 `verified_free`로 사용한다. 저장소에는 근거를 확인한 항목만 넣고, 확인 못 한 항목은 비워 둔다(추측 금지).
- 허용 목록에 없지만 API에 보이는 모델은 `unverified`로 표시, 운영자가 근거를 입력해야 선택 가능. 유료 표시/과금 응답(402 등)을 받으면 즉시 `blocked_paid` 처리.
- 모델 health probe: 짧은 고정 프롬프트(토큰 상한 16), 하루 1회 + 수동, 예산 안에서만.
- 기본 예산(운영자가 바꿀 수 있는 보수적 초기값): 분당 요청 30, 일일 요청 500, 일일 토큰 300,000, 동시 요청 2(채팅 1 예약). 실제 제공자 한도가 더 낮으면 그 값을 따른다.

## C05 재시도 세부 (04 보완)
- 503: 1회차 즉시 재시도(Retry-After가 있으면 그 값 우선), 2회차부터 `subsequent_503_seconds`(기본 5초) 간격.
- 채팅: 총 대기 상한 `chat_retry_budget_seconds`(기본 60초) 후 오류 표시, 사용자가 다시 시도할 수 있게 함.
- 자율 학습: job은 유실되지 않는다. 연속 503이 `circuit_open_after`(기본 60회) 이상이면 해당 모델 회로를 `circuit_cooldown_seconds`(기본 300초) 동안 열어 두고(다른 job은 계속 진행), 쿨다운 뒤 5초 간격 재시도로 복귀. 모든 값은 설정 가능하며 대기 상태·다음 재시도 시각을 웹에 표시.
- 429: Retry-After 우선, 없으면 지수 backoff(1→2→4…, 상한 60초) + jitter. 401/403: 해당 Provider `auth_blocked`, 관련 job `blocked`. 400: 재시도 없음, 요청 수정 필요로 기록.
- SDK 내장 재시도는 끈다(`max_retries=0`). 재시도는 HCM 재시도기 한 곳에서만 한다.
- 가짜 NVIDIA HTTP 서버(`tests/fakes/nvidia_fake.py`)를 저장소에 포함해 503/429/스트림 끊김을 결정적으로 재현한다(A04). 시간 의존 테스트는 주입 가능한 시계로 검증.

## C06 추론 모드 정의 (08 보완)
- `llm_only`: NVIDIA 모델만. `structure_only`: 학습 모델만(LLM 호출 0, 네트워크 차단). `hybrid`(=협력): LLM이 자연어를 DSL 질의로 변환 → 학습 모델이 풀이·증명 → 증명이 있으면 LLM이 문장화, 결과는 증명으로 재검증. `compare`: 두 경로를 동시에 실행해 나란히 표시(결과·호출 수·지연). `auto`: 라우터가 지원 범위·최근 홀드아웃 성능·예산으로 선택하고 선택 이유를 표시.
- 응답에는 항상 `route`(실제 실행 경로), `llm_calls`, `proof`(있을 때), `revision`, `abstained` 필드를 포함한다.

## C07 구조 추론·DSL 확정 (05 보완)
- 질의/규칙 언어: Datalog 부분집합 — 사실 `rel(a,b).`, 규칙 `h(X,Z) :- p(X,Y), q(Y,Z).`, 내장 비교·산술(`=,!=,<,<=,+,-,*,/,mod`), **층화 부정**(`not`)만 허용, 재귀 허용(고정점), 함수 기호 금지.
- 제한: 깊이 32, 결과 10,000행, 시간 2초(설정 가능). 초과 시 abstain + 사유.
- 능력(capability) DSL: 타입 있는 순수 함수 언어(int·float·bool·str·list·map), `let`·`if`·`map/filter/fold`·유한 `for i in range(n)`(n 상한), 재귀 깊이 상한, 부작용·I/O·import 없음. 인터프리터는 Python으로 직접 구현(파이썬 `eval`/`exec` 금지).
- 제한 자연어 파서: 한국어·영어 정형 패턴(“A의 B는?”, “X는 Y인가?”, “f(3, 5) 계산”, 산술식, 관계 질의)을 DSL로 바꾼다. 패턴 밖은 abstain 또는 hybrid 경로.
- v1.0.0: 그래프 탐색 + 전방 추론(semi-naive). v1.1.0: + 후방 질의(SLD + 탭링), 검증된 능력의 타입 호환 조합 탐색(깊이 3). 두 버전은 같은 입력에서 실제로 다른 결과 범위를 가져야 하며 벤치마크로 차이를 보인다.

## C08 독립 검증 기준 (05·07 보완, 가장 중요)
교사 LLM의 답이나 다수결은 증거가 아니다. 활성화(verified)는 아래 검증기 중 하나를 통과해야 한다.
- **수학/산술**: HCM 자체 계산기(정수·유리수 정확 연산)로 재계산, 등식은 무작위 표본(시드 기록) 수치 검사 + 가능한 경우 기호 정규화 비교.
- **논리 규칙**: 기존 verified 사실에서 규칙이 만드는 결과가 verified 사실과 모순 없음 + 규칙이 교사가 제시한 예제가 아닌 **HCM이 생성한 반례 후보**에서도 성립. 모순 발생 시 reject.
- **능력(코드/DSL)**: (a) 타입 검사, (b) HCM 자체 속성 기반 테스트 생성기(시드 기록)로 입력 생성, (c) 오라클 = 이미 verified 된 다른 능력/수학 검증기/명세의 사후조건. 교사가 준 테스트는 보조로만 실행하고, 독립 테스트 없이 통과로 보지 않는다.
- **세계 사실**: 오프라인에서 독립 검증할 수 없다. 운영자가 승인한 데이터셋(`data/seed/` 서명·해시 기록) 또는 관리자 수동 승인이 있을 때만 verified. 교사 답만 있는 사실은 `candidate`로 보관하고 추론에는 쓰지 않는다(웹에 "미검증 사실"로 표시).
- 검증 결과 레코드: 검증기 이름·버전, 시드, 입력 수, 통과/실패 수, 소요 시간.

## C09 평가 데이터셋 (11·14 보완)
- 저장소에 결정적 생성기를 포함: 가족관계 추론(다단계), 그래프 경로, 단위 변환, 정수 산술·수열, 리스트 알고리즘(정렬·집계 등) 능력, 규칙 조합 문제. 각 생성기는 `train/validation/holdout` 시드 공간을 분리하고, 학습 경로에서 holdout 시드 접근을 코드로 차단(테스트로 확인).
- 이미지 분석 평가: 생성기로 만든 합성 도형 이미지 + 정답 라벨(개수·색·bbox) → F1/IoU. 영상: 합성 프레임 영상(ffmpeg 생성)으로 장면 전환 시각 정답 비교.
- RAG 기준선: verified 지식 + 교사 원문을 BM25(직접 구현 또는 순수 파이썬 라이브러리)로 검색해 LLM 문맥에 넣는 방식. LLM 키가 없으면 RAG·LLM·hybrid 결과는 "미검증(키 없음)"으로 기록하고 structure_only 결과만 실측.

## C10 실행 엔진 범위 확정 (15 보완)
- 항상 제공(기본 profile, 실제 동작): 능력 DSL 실행, 수학 검증기, Python 코드 실행(sandbox 컨테이너: read-only rootfs, 비루트, `cap_drop: ALL`, `no-new-privileges`, 네트워크 없음, pids·CPU·메모리·시간·출력 제한, 기본 seccomp). 단 "Docker 격리만으로 완전한 보안"이라고 주장하지 않으며, 일반 코드 실행은 `HCM_SANDBOX_CODE_EXEC=true`로 켤 때만(기본 false, 끄면 DSL만). gVisor(`runsc`)가 있으면 사용 가능 표시.
- 기본 CPU 분석: 이미지(OpenCV: 크기·색 히스토그램·윤곽/도형 검출·간단 객체 계수), 영상(FFmpeg: 메타데이터·프레임 추출·장면 전환 검출).
- 선택 엔진(설치·연결돼야 available): C#(dotnet SDK)·Java(JDK)·Node 실행 엔진 profile, STT(whisper.cpp 서버), TTS(Piper), 이미지/영상 생성(ComfyUI HTTP API). 어댑터 계약·연결 검사·결과 파일 처리는 기본 구현하되, 엔진이 없으면 `unavailable(사유)`로 표시한다. C# 전문 모델은 엔진이 없어도 텍스트 지식·규칙은 학습할 수 있으나 "C# 코드 실행 능력"은 unavailable이다.
- 업로드 제한 기본값: 이미지 20MB, 음성 50MB, 영상 200MB, MIME 및 실제 디코딩 검사.

## C11 채팅 우선 처리 (06 보완)
- NVIDIA 동시 슬롯 중 1개는 채팅 전용. 채팅 요청이 대기 중이면 learning-worker는 새 LLM 호출을 시작하지 않고(진행 중 호출은 끝까지) 다음 안전 지점에서 양보한다. CPU 학습 연산도 채팅 대기 시 단계 경계에서 양보.
- 유휴(idle) 모드 판정: 최근 `idle_after_seconds`(기본 300초) 동안 채팅·API 요청 없음.

## C12 이동·저장 포맷 (19·21 보완)
- export ZIP 구조: `manifest.json`, `checksums.sha256`, `records/*.jsonl`(테이블별), `blobs/<sha256>`, `curriculum/`, `evaluations/`, `checkpoints/<id>.json`. SQLite 파일을 통째로 넣지 않는다(아키텍처·스키마 중립).
- import 제한 기본값: 압축 해제 총량 2GB, 파일 수 100,000, 압축률 100:1 초과 거부, 경로 정규화 후 traversal/절대경로/symlink/중복 거부. 능력 코드는 텍스트로만 들어오며 import 중 실행하지 않고 `candidate`로 두고 재검증 job을 만든다.
- 시점 복원: 모든 commit을 journal(append-only, 레코드 단위 before/after)과 주기 snapshot(기본 commit 100회 또는 1시간마다)으로 보관, 보존 기간 기본 30일.

## C13 시간·표시
- 저장은 UTC ISO-8601, 화면 표시는 `HCM_DISPLAY_TZ`(기본 `Asia/Seoul`)와 UTC를 함께 표시.
- 진행률: 분모가 있는 경우만 %로, 분모 0은 N/A. 열린 자율 학습은 단계·경과 시간·누적 통계만 표시.

## C14 개발·검증 환경 보고 (01·11·22 보완)
- 개발 환경(클라우드 세션)에서 Docker를 못 쓰면 Compose 기동·이미지 빌드·ARM64 실행은 **미검증**으로 기록하고, 사용자 서버에서 실행할 정확한 명령과 기대 결과를 `docs/VERIFY_ON_HOST.md`에 적는다.
- 테스트는 세 단계로 나눈다: `unit`(순수), `integration`(Core를 프로세스 안에서 띄우고 가짜 NVIDIA 서버 사용), `e2e`(Compose 필요). 각 인수 테스트 A01~A38을 하나 이상의 테스트 ID에 연결하고 `docs/TRACEABILITY.md`에 상태(구현 완료/검증 완료/실패/미검증/미구현/미지원)·근거(테스트 ID·로그 경로)·재현 명령을 적는다.
- 벤치마크 원시 결과는 `benchmarks/results/<UTC시각>/`에 JSON으로 저장하고 환경(CPU·아키텍처·커밋 SHA·시드)을 같이 남긴다. 실제 실행하지 않은 수치를 문서에 쓰지 않는다.
- 최종 산출물 ZIP은 `dist/hcm-studio-<version>.zip`(소스·문서·테스트·벤치마크 결과 포함, `.env`·`data/`·비밀 제외).

## C15 범위 경계 (명확화)
- "외부 LLM 없이 새 문제 해결"은 **학습된 사실·규칙·능력으로 표현 가능한 지원 범위**에 한정한다. 범용 자연어 대화·창작은 지원 범위 밖이며 abstain 하거나 LLM 경로를 쓴다. 이를 숨기지 않고 UI·문서에 표시한다.
- 구조 학습은 신경망 가중치 학습이 아니다. 로컬 신경망 학습/내부 통합(12)은 선택 연구이며 구현하지 않으면 "미구현"으로 표시한다.

## C16 공급자 등록(웹) (v3.2, 04·08·10·C02·C03·C04 보완)
- **대체 범위**: 04 의 "서버 환경변수/secret으로 키 관리", 08 의 "API 키는 서버 secret", 10 의 "초기 API 키 확인·NVIDIA 연결" 가운데 **키를 환경변수로 넣는 부분은 이 절로 대체**한다. LLM 연결은 관리자가 웹 "AI 공급자" 화면에서 등록한다. UI 에 마스킹 상태만 보이는 원칙, 무료 정책, 재시도·예산 규칙은 그대로다. `.env` 의 `NVIDIA_API_KEY` 는 선택이며, 있으면 첫 실행 때 한 번 `nvidia` 공급자로 가져온다. 그 뒤에는 웹의 값이 기준이고 `.env` 값은 다시 읽지 않는다.
- **흐름**: 공급자 종류 선택 → 정보 입력 → 연결 시험(모델 목록 조회) → 등록 → 모델 목록 조회 → 무료 근거 등록·모델 선택.
- **공급자 종류**: `config/providers/<종류>.json` manifest 로 정의한다(필드 이름·형식·필수·비밀 여부·설명, 기본 endpoint, 프로토콜). 모델 ID 는 적지 않는다. 기본 제공은 `nvidia`(기본 `https://integrate.api.nvidia.com/v1`)와 `openai-compatible`(사용자 정의). OpenAI 호환 프로토콜이면 manifest 추가만으로, 다른 프로토콜이면 같은 계약(`/models`, `/generate`, `/cancel`)의 어댑터 서비스와 `endpoint` 를 더해 Core 수정 없이 늘린다.
- **ID**: 등록할 때 정한 공급자 ID(소문자·숫자·`-`)는 바꾸지 않는다. 같은 종류를 여러 개 등록할 수 있다. 모델의 전역 ID 는 `<공급자 ID>::<제공자가 준 모델 ID>`, OpenAI 호환 API 에서는 `llm:<공급자 ID>::<모델 ID>` 이다. 공급자 없는 옛 ID 는 해당 모델이 한 공급자에만 있으면(여러 곳이면 `nvidia` 가 있을 때 그것으로) 해석하고, 아니면 `ambiguous_model` 로 거부한다.
- **키 보관**: 비밀 필드는 AES-256-GCM 암호문만 DB 에 둔다(공급자 ID·필드 이름을 인증 데이터로 묶음). 마스터 키는 `data/secrets/master/key`(600, 자동 생성)이며 Core 만 읽는다. 백업에는 마스터 키를 넣지 않으므로 다른 서버에 복원하면 키를 다시 입력한다. 화면·API·로그·이벤트·감사·export·백업에 원문을 남기지 않고 끝 4자리만 보인다(12자보다 짧으면 그것도 숨김). 어댑터에는 요청마다 전달하고 저장하지 않는다.
- **수정·삭제**: 관리자만. 주소를 바꾸면 비밀 값을 다시 입력해야 한다(저장된 키가 새 주소로 새는 것 방지). 대화·전문 모델·역할 배정이 쓰는 공급자는 삭제를 거부하고, 참조를 `auto` 로 바꾸도록 명시했을 때만 삭제한다. 비활성화하면 새 호출에 쓰지 않는다.
- **무료 정책(C04 확장)**: 근거(URL·확인일·확인자)는 모델 또는 공급자 단위로 등록한다. AUTO·자율 학습·역할 배정·교사는 근거가 있는 `verified_free` 만 쓴다. 근거 없는 모델은 채팅·질의에서 사람이 직접 고르고 **유료일 수 있다는 경고를 확인한 요청**에서만 쓴다. 402 등 과금 응답은 즉시 `blocked_paid` 이며 근거를 새로 등록해도 풀리지 않는다.
- **SSRF(C03 확장)**: 관리자 등록 + scheme 검사. 기본은 https 와 공인 IP 만 허용한다. 사설·loopback 주소와 http 는 "로컬 공급자 허용"을 켠 공급자에만 허용하고, http 는 그때도 사설 주소로만 보낸다. link-local(클라우드 메타데이터)·멀티캐스트·미지정 주소와 HCM 내부 서비스는 항상 막는다. 검사는 어댑터가 접속 직전에 해석한 IP 로 하고 그 IP 에 접속한다(DNS rebinding 방지). 리다이렉트는 따라가지 않는다.
- **네트워크(C02 보완)**: 외부로 나가는 서비스는 계속 LLM 어댑터 하나다. 서비스 이름 `llm-nvidia` 는 호환을 위해 유지하지만 모든 OpenAI 호환 공급자를 맡는다. 호스트의 로컬 서버에는 `host.docker.internal` 로 접속한다.

## C17 사용자 결정: 기본 0.0.0.0:4000, TLS 강제 제거(VPN 전제) (v3.2.1, 2026-12-23)
- **대체 범위**: C03 의 "기본 바인딩 `127.0.0.1:3000`"과 "`HCM_BIND`가 루프백이 아닐 때 TLS 설정이 없으면 기동 거부", C02 의 호스트 포트 3000, 02 의 "외부 기본 포트 3000·기본 localhost 바인딩", 10 의 `server: {bind: 127.0.0.1, port: 3000}` 을 이 절로 대체한다. 나머지 규칙은 그대로다.
- **전제**: 사용자는 VPN 으로만 서버에 접속한다. 전송 구간 보호와 외부 차단은 VPN·방화벽이 맡는다.
- **기본값**: `HCM_BIND=0.0.0.0`, `HCM_PORT=4000`. `.env` 에 적은 값이 우선한다.
- **TLS**: 강제하지 않는다. 루프백이 아닌 주소에 TLS 없이 열리면 시작 로그에 경고 한 줄만 남기고 기동한다. 인증서(`HCM_TLS_CERT`·`HCM_TLS_KEY`)를 주면 HTTPS 로 동작하는 선택 기능은 유지한다.
- **인증**: 완화하지 않는다. 관리자 토큰·API 키는 항상 필수이고 끌 수 없으며, 관리자 토큰이 없거나 24자보다 짧으면 기동을 거부한다.
- **문서**: 평문 전송과 VPN 밖 노출 시 토큰 노출 위험, 방화벽·VPN 주소 제한·선택 TLS 권장을 `docs/SECURITY_LIMITS.md` 에 적는다.
