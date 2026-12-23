# 설치·운영·백업·이동·복원

## 설치와 업데이트

| 하고 싶은 일 | 명령 |
|---|---|
| 처음 설치 | `scripts/install.sh`(선택) → `docker compose up -d` (이미지가 없으면 자동으로 빌드) |
| 관리자 토큰 보기 | `docker compose exec core hcm admin-token` |
| 시작 / 상태 / 로그 / 중지 | `docker compose up -d` / `docker compose ps` / `docker compose logs -f core` / `docker compose down` |
| 업데이트 | `scripts/backup.sh` → `git pull` → `docker compose up -d --build` |
| 모든 자료 삭제 | `scripts/reset_data.sh` (문구 입력 확인) |

`docker compose up -d` 는 이미지가 **이미 있으면 다시 빌드하지 않습니다.** 코드를 받은 뒤에는 꼭 `--build` 를 붙이세요. `scripts/install.sh` 는 `.env`(비밀 토큰, 실행한 사용자의 UID·GID)와 자료 폴더만 만들고 docker 는 실행하지 않습니다. 이미 있는 값은 바꾸지 않습니다.

### 자료 폴더

보존할 자료는 모두 저장소의 `./data` 에 있습니다(`.env` 의 `HCM_DATA_DIR` 로 변경). `docker compose down -v` 를 하거나 이미지를 지워도 남습니다. 반대로 **`data` 폴더를 지우면 모두 사라집니다.** git 과 배포 ZIP 에는 들어가지 않습니다.

| 폴더 | 내용 |
|---|---|
| `data/db` | SQLite DB: 전문 모델, 지식, 변경 이력, 대화, 설정 |
| `data/blobs` | 체크포인트, 내보낸 모델 ZIP, 올린 파일, 생성물(내용 해시가 파일 이름) |
| `data/backups`, `data/staging` | DB 일관 사본, 가져오기 임시 파일 |
| `data/logs/<서비스>` | 서비스 로그(10MB × 최대 6개). `web`·sandbox 는 `docker compose logs` 로만 봄 |
| `data/media-models` | 음성 모델 가중치 |
| `data/secrets` | 비밀 토큰과 공급자 키를 암호화하는 마스터 키(파일 600, 폴더 700). 서비스마다 필요한 것만 읽기 전용으로 연결 |

학습 엔진 모듈(`learning-hcm-…`)은 상태를 저장하지 않습니다. 만든 결과는 모두 Core 가 `db`·`blobs` 에 씁니다.

파일 소유자는 `.env` 의 `HCM_UID`·`HCM_GID` 입니다. `scripts/install.sh` 는 실행한 사용자의 값을 적고, root 로 실행했거나 `.env` 가 없으면 10001 을 씁니다. 시작할 때마다 `init` 이 소유자를 맞추므로 값을 바꾼 뒤에는 `down` → `up -d` 만 하면 됩니다.

`init` 컨테이너는 토큰과 폴더 권한을 준비하고 끝나므로 `docker compose ps -a` 에 `Exited (0)` 으로 보이는 것이 정상입니다. 한 컴퓨터에 여러 벌을 띄우려면 폴더 이름과 `HCM_PORT` 를 다르게 하세요.

**옛 `docker-compose`(v1)**: 같은 파일로 `docker-compose up -d`, `down` 이 됩니다(1.29.2 로 확인). 다만 v1 은 최신 Docker 에서 떠 있는 컨테이너를 교체하다가 `KeyError: 'ContainerConfig'` 로 멈추는 결함이 있습니다. 설정이나 코드를 바꿨으면 **먼저 `docker-compose down`** 을 하고 `docker-compose up -d --build` 하세요. v1 은 지원이 끝났으므로 `docker compose`(v2) 를 권합니다.

**3.1.0 에서 올릴 때**: 기존 `.env` 는 그대로 두세요. 그 안의 토큰과 `HCM_DATA_DIR=./data` 를 계속 씁니다. 프로젝트 이름은 이제 폴더 이름을 따르므로, 저장소 폴더가 `hcm-studio` 가 아니면 갱신하기 **전에** `docker compose down` 을 먼저 하세요. 자료 위치는 같습니다.

**3.2.0 이하에서 3.2.1 로 올릴 때**: 기본 접속 주소가 `127.0.0.1:3000` 에서 `0.0.0.0:4000` 으로 바뀝니다. `.env` 에 `HCM_BIND`·`HCM_PORT`·`HCM_PUBLIC_ORIGIN` 이 적혀 있으면(3.1.0 의 `install.sh` 가 만든 파일은 적혀 있음) 그 값이 계속 쓰이므로, 새 기본값을 쓰려면 그 줄들을 지우세요.

**3.1.x 에서 3.2.x 로 올릴 때**: 다른 준비 없이 업데이트하면 됩니다. DB 를 백업한 뒤 스키마 2판으로 바꾸고, 기존 모델·대화·교사 설정은 공급자 `nvidia` 아래로 옮깁니다. `.env` 의 NVIDIA 키는 자동으로 가져옵니다. 바뀔 내용을 미리 보려면 `docker compose run --rm --no-deps core python -m hcm_core.migrate_check` 를 실행하세요(자료를 바꾸지 않음). 3.1.x 로 되돌리려면 업데이트 전에 만든 `scripts/backup.sh` 백업을 옛 버전에서 복원해야 합니다.

**자료가 이름 있는 볼륨(`hcm-studio_data`)에 있을 때**(3.1.1 초기 커밋을 쓴 경우만 해당): 새 코드를 받은 뒤 `./data` 가 비어 있는 상태에서 한 번 실행합니다. 원래 볼륨은 지우지 않습니다.

```bash
docker compose down && docker compose build init
docker run --rm -u 0 -v hcm-studio_data:/v/data:ro -v hcm-studio_media_models:/v/media-models:ro \
  -v hcm-studio_secret_admin:/v/secrets/admin:ro -v hcm-studio_secret_internal:/v/secrets/internal:ro -v hcm-studio_secret_sandbox:/v/secrets/sandbox:ro \
  -v "$PWD/data:/to" hcm-studio/init:3.2.1 sh -c '[ ! -e /to/db/hcm.sqlite3 ] && cp -a /v/data/. /to/ && cp -a /v/media-models /v/secrets /to/'
docker compose up -d --build
```

DB 스키마가 바뀌면 시작할 때 `data/db/*.pre-v<번호>.bak` 사본을 만든 뒤 적용하고, 실패하면 그 단계를 되돌리고 기동을 멈춥니다.

### 선택 profile

| profile | 내용 | 명령 |
|---|---|---|
| `code` | Node·Java·C# 격리 실행 | `.env` 에 `HCM_SANDBOX_CODE_EXEC=true` 후 `docker compose --profile code up -d --build` |
| `media` | 음성 합성(eSpeak NG, Piper), 음성 인식(whisper.cpp) | `docker compose --profile media up -d --build` 후 필요하면 `scripts/download_media_models.sh whisper base` |
| `gen` | ComfyUI 연결 | `.env` 에 `COMFYUI_URL=http://host.docker.internal:8188`, `config/workflows/image.json` 의 체크포인트 이름 수정 후 `docker compose --profile gen up -d --build` |
| `research` | 학습 엔진 전략 연구 | 설정에서 `research.enabled` 켬, `docker compose --profile research up -d --build` |
| `gpu` | 텐서 작업용 GPU worker | nvidia-container-toolkit 설치 후 `docker compose --profile gpu up -d --build`. GPU 런타임이 없으면 Docker 가 오류를 내며, CPU 기능은 profile 없이 그대로 동작합니다 |

매번 적지 않으려면 `.env` 의 `COMPOSE_PROFILES=code,media` 처럼 저장합니다. 저장하지 않았다면 중지할 때도 같은 `--profile` 을 붙여야 그 컨테이너까지 내려갑니다.

## 설정

- `.env`(선택): 접속 주소, 자료 위치. 쓸 수 있는 항목은 `.env.example` 에 있습니다. 바꾼 뒤 `docker compose down && docker compose up -d`.
- 토큰을 직접 정하려면 `.env` 에 `HCM_ADMIN_TOKEN`(24자 이상) 등을 적습니다. `.env` 값이 `data/secrets` 의 값보다 우선하며, 위와 같이 `down` 한 뒤 다시 띄워야 적용됩니다.
- 웹 **시스템 관리 → 설정**: 예산, 재시도, 학습 방식, 저장 한도 등. 바로 적용되고 DB 에 남습니다. 기본값은 `config/hcm.yaml` 입니다.
- `config/nvidia_free_models.yaml`: 무료로 확인한 모델 목록. 웹의 “근거 등록”과 합쳐서 쓰며, 실제 `/v1/models` 목록에도 있어야 고를 수 있습니다.

기본 예산은 분당 30회, 하루 500회·300,000토큰, 동시 2회(1회는 채팅 전용)입니다. 예산을 다 쓰면 학습 작업은 UTC 자정까지 큐에서 기다립니다.

## AI 공급자

웹 **AI 공급자 → 공급자 추가** 에서 등록합니다(관리자만).

1. 종류를 고릅니다. NVIDIA 는 API 키만, OpenAI 호환 서버는 주소(보통 `/v1` 로 끝남)와 필요하면 키·추가 헤더를 넣습니다. 같은 종류를 여러 개 등록할 수 있습니다.
2. **연결 시험** 으로 모델 목록을 받아 봅니다. 실패하면 이유(401, 403, 연결 불가, 막은 주소)를 보여 줍니다.
3. **등록** 하면 모델 목록이 채워집니다. 무료 근거를 모델이나 공급자 단위로 등록하고, 필요하면 역할별 모델을 정합니다.

| 하고 싶은 일 | 방법 |
|---|---|
| 이 컴퓨터의 Ollama·LM Studio 연결 | 주소 `http://host.docker.internal:11434/v1`, **로컬 공급자 허용** 켜기. 서버가 127.0.0.1 에서만 듣고 있으면 컨테이너에서 닿지 않으므로 Docker 에서 닿는 주소로 열어야 합니다(Ollama 는 `OLLAMA_HOST`). 외부에 노출되지 않게 방화벽을 확인하세요 |
| 키 교체 | **수정·키 교체** 에 새 키 입력. 주소를 바꿀 때는 키와 추가 헤더를 다시 입력해야 합니다 |
| 잠시 중지 / 삭제 | **끄기** / **삭제**. 쓰는 대화·모델·역할이 있으면 “자동”으로 바꾸는 데 동의해야 지워집니다 |
| 명령줄 | `scripts/hcm provider add home --kind openai-compatible --base-url http://host.docker.internal:11434/v1 --allow-local`, `… provider set nvidia --key`(키는 물어봄), `… provider test nvidia` |
| 새 종류 추가 | `config/providers/` 에 manifest 를 넣습니다([모듈 개발](MODULE_GUIDE.md#ai-공급자-종류)) |

키는 암호화해 DB 에 두고 화면에는 끝 4자리만 보입니다. 예전처럼 `.env` 에 `NVIDIA_API_KEY` 를 적어 두면 첫 실행 때 **한 번만** `nvidia` 공급자로 가져옵니다. 그 뒤로는 웹의 값이 기준이고, `.env` 의 값은 지워도 됩니다(남겨 두면 `docker inspect` 로 보입니다).

## 다른 기기에서 접속하기

기본값은 `0.0.0.0:4000`, 즉 서버의 **모든 네트워크에 HTTP(평문)로** 엽니다. VPN 으로만 접속하는 서버를 전제로 한 값입니다. VPN 기기에서 `http://<서버의 VPN 주소>:4000` 으로 들어가면 됩니다. TLS 없이 외부 주소로 열리면 시작할 때 `docker compose logs core` 에 경고가 한 줄 남습니다. 토큰 인증은 끌 수 없습니다.

서버에 공인 IP 가 있거나 믿지 않는 네트워크에도 연결돼 있으면 다음 가운데 하나를 꼭 하세요. **Docker 가 연 포트는 `ufw` 규칙을 거치지 않는 경우가 많으므로**, 클라우드 방화벽을 쓰거나 VPN 밖의 기기에서 접속이 안 되는지 직접 확인하세요.

```bash
# 방법 1: VPN 주소에만 열기(권장). 이 컴퓨터에서만 쓰려면 127.0.0.1
HCM_BIND=<서버의 VPN 주소>

# 방법 2: 인증서를 지정해 HTTPS 로 열기
HCM_TLS_CERT=/절대경로/fullchain.pem
HCM_TLS_KEY=/절대경로/privkey.pem          # 컨테이너 uid 101 이 읽을 수 있어야 함

# 방법 3: 앞단 프록시(Caddy, Cloudflare Tunnel 등)가 TLS 를 맡음. 경고도 끔
HCM_BIND=<프록시만 접근할 수 있는 내부 주소>
HCM_TLS_TERMINATED_UPSTREAM=true
```

방법 1 에서 VPN 이 Docker 보다 늦게 연결되면 그 주소가 아직 없어 `web` 이 시작하지 못할 수 있습니다. 그때는 VPN 연결 뒤 `docker compose up -d` 를 다시 실행하세요.

브라우저에서 도는 MCP 클라이언트를 쓴다면 접속 주소를 `HCM_PUBLIC_ORIGIN=http://<서버 주소>:4000` 처럼 적어야 합니다. 웹 화면과 명령줄 MCP 클라이언트에는 필요 없습니다. 다른 사람에게는 관리자 토큰 대신 **시스템 관리 → API 키** 에서 `user` 나 `readonly` 키를 발급하세요.

## 백업과 복원

```bash
scripts/backup.sh ./backup                         # 실행 중에 가능. DB 일관 사본 + 파일 + config
scripts/restore.sh backup/hcm-backup-….tar.gz --yes # 해시·무결성 확인 후 교체. 기존 자료는 data/before-restore-<시각>/ 에 남김
```

- 비밀 토큰, 마스터 키, `.env` 는 백업에 넣지 않습니다. 그래서 **다른 서버에 복원하면 AI 공급자의 키를 다시 입력**해야 합니다(화면에 “키를 다시 입력”으로 표시). 같은 서버에서 복원하면 그대로 씁니다. 새 서버에서는 토큰이 새로 만들어지므로 그 서버에서 다시 확인하세요. 웹에서 발급한 API 키는 DB 에 있어 그대로 옮겨집니다.
- 복원 전 자료(`before-restore-…`)는 저절로 지워지지 않습니다. 확인한 뒤 `sudo rm -r data/before-restore-<시각>` 으로 지우세요.
- cron 예: `17 3 * * * cd /경로/hcm-studio && scripts/backup.sh /백업위치 >> /var/log/hcm-backup.log 2>&1`

## 다른 서버로 옮기기

- **전체 이동**: 새 서버에서 같은 버전을 `docker compose up -d` 로 띄우고 백업 파일(`.env` 를 썼다면 그것도)을 옮긴 뒤 `scripts/restore.sh`. 또는 `docker compose down` 한 뒤 `data` 폴더와 `.env` 를 통째로 옮겨도 됩니다(`sudo tar` 로 소유자 유지). 자료 형식은 AMD64·ARM64 에서 같고, 이미지는 새 서버에서 다시 빌드합니다.
- **모델 하나만 이동**: `scripts/hcm export <모델 ID> -o model.zip` → 새 서버에서 `scripts/hcm import model.zip --dry-run` 으로 확인 → `scripts/hcm import model.zip`. 지식은 새 서버에서 모두 다시 검증하며, 자동 학습은 꺼진 상태로 들어옵니다. 관리자가 직접 승인했던 사실은 새 서버에서 다시 승인해야 합니다.

## 문제 해결

| 증상 | 확인할 것 |
|---|---|
| 화면이 안 열림 | `docker compose ps` 에서 `core`·`web` 이 healthy 인지, `docker compose logs core` |
| 4000 으로 접속이 안 됨 | 예전 `.env` 에 `HCM_BIND=127.0.0.1`, `HCM_PORT=3000` 이 남아 있는지. 지우거나 바꾼 뒤 `down` → `up -d` |
| 토큰을 모르겠음 | `docker compose exec core hcm admin-token` |
| `자료 폴더 … 에 쓸 수 없습니다`, `… 준비하지 못했습니다` | 메시지에 나온 `chown` 명령, `.env` 의 `HCM_UID`·`HCM_GID` |
| 아무 서비스도 시작하지 않음 | `docker compose logs init`(토큰 준비 실패 이유) |
| 자동 학습이 시작하지 않음 | 모델 화면의 “자동 학습” 옆에 이유가 나옵니다(전역 꺼짐, 예산, 한도 초과 등) |
| 작업이 “막힘” | 대부분 API 키 문제입니다. **AI 공급자** 화면에서 이유를 보고 키를 교체하면 이어서 합니다 |
| `재시도 대기` | 제공자의 503·429 입니다. 다음 시각에 저절로 이어집니다 |
| 디스크가 참 | 모니터링 → 저장량 → 정리 예상 보기 |

## 명령줄 도구

`scripts/hcm` 은 Python 3.9 이상만 있으면 되고 저장소 폴더에서 실행하면 떠 있는 Core 에서 토큰을 읽습니다. 다른 곳에서는 `HCM_URL`, `HCM_TOKEN` 을 지정하세요. 전체 목록은 `scripts/hcm --help`.
