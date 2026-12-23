# 내 서버에서 확인하기

개발은 클라우드 컨테이너(AMD64, GPU 없음, NVIDIA 사이트 차단)에서 했습니다. 아래 항목은 그곳에서 확인하지 못했으므로 서버에서 직접 실행해 주세요. 확인한 항목은 [추적표](TRACEABILITY.md)에 있습니다.

## 1. 원래 베이스 이미지로 전체 빌드 (모든 서버)

개발 환경에서 Debian 저장소가 막혀 `ffmpeg`·`espeak-ng`·`libatomic1` 을 설치하는 세 이미지(engines-cpu, media, sandbox-node)는 Ubuntu 24.04 기반으로 바꿔 빌드했습니다. 원래 Dockerfile(Debian 12) 그대로의 빌드는 확인하지 못했습니다.

```bash
scripts/install.sh                            # .env 와 data/ 준비(docker 는 실행하지 않음)
docker compose up -d                          # 이미지 자동 빌드
docker compose --profile code --profile media --profile gen --profile research build
docker compose ps -a
```

기대: 오류 없이 빌드되고 `core`, `web`, `llm-nvidia`, `learning-hcm-1-0`, `learning-hcm-1-1`, `sandbox`, `engines-cpu` 가 `healthy`, `learning-worker` 가 `Up`, `init` 이 `Exited (0)`. `docker compose exec core hcm admin-token` 으로 본 토큰으로 웹에 들어갈 수 있습니다. `ls data` 에 `db blobs logs secrets …` 가 보이고, `docker compose down --rmi all && docker compose up -d` 뒤에도 자료와 토큰이 그대로입니다.

## 2. 실제 NVIDIA API (A03)

```bash
# 웹: AI 공급자 → 공급자 추가 → NVIDIA → 키 입력 → 연결 시험 → 등록.  명령줄로 하려면:
scripts/hcm provider add nvidia               # 키를 물어봄. 기대: "status": "ok", 모델 수가 1 이상
scripts/hcm provider test nvidia              # 기대: "ok": true. key_checked 가 false 면 키는 첫 호출 때 확인됨
scripts/hcm llm refresh                       # 기대: "ok": true, models 가 1 이상
scripts/hcm llm list | grep '"id"' | head
# https://build.nvidia.com 에서 Free Endpoint 표시를 확인한 모델만:
scripts/hcm llm evidence "<모델 ID>" --url "https://build.nvidia.com/<…>" --by "<확인자>"
scripts/hcm llm probe "<모델 ID>"             # 기대: completed, "ok": true
scripts/hcm infer "안녕하세요. 한 문장으로 자기소개해 줘" --mode llm_only --llm "<모델 ID>"
```

기대: 실제 답변과 `"llm_calls": 1`. 모델 ID 는 `nvidia::제공자/모델` 꼴입니다. 이어서 교사 학습을 확인합니다.

```bash
M=$(scripts/hcm specialist create --name "교사 확인" --goal "리스트 정렬 알고리즘을 배운다" | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')
scripts/hcm learn once $M                     # 기대: 교사 후보 → 검증 → 새 문제 정확도 표시
```

교사 답이 틀리면 `rejected` 로 끝나는 것이 정상입니다. 503·429 는 LLM 화면과 모니터링에 실제 횟수로 나옵니다.

### 로컬 OpenAI 호환 서버(Ollama 등)

```bash
scripts/hcm provider add ollama --kind openai-compatible --base-url http://host.docker.internal:11434/v1 --allow-local
```

기대: `"status": "ok"`. 연결할 수 없다고 나오면 Ollama 가 Docker 에서 닿는 주소로 열려 있는지(`OLLAMA_HOST`) 확인하세요. 개발 환경에서는 가짜 OpenAI 호환 서버로만 확인했습니다.

## 3. LLM only / RAG / hybrid 비교 (A20)

```bash
python3.12 -m venv .venv && .venv/bin/pip install --require-hashes -r tests/requirements.lock
NVIDIA_API_KEY=… HCM_BENCH_MODEL="<무료 확인한 모델 ID, 공급자 이름 없이>" .venv/bin/python benchmarks/run.py --n 20 --llm
```

요청이 최대 660회라 분당 30회 제한에서 20분 넘게 걸립니다. 하루 한도를 먼저 확인하세요. 기대: `benchmarks/results/<시각>/summary.json` 의 `llm_only`·`rag`·`hybrid` 행이 `ok`.

## 4. ARM64 (A02, A31)

Oracle ARM64 같은 실제 장비에서:

```bash
uname -m                                       # aarch64
docker compose up -d && docker compose ps
scripts/hcm infer "2x+3=7 풀어줘"               # 기대: "content": "x = 2"
scripts/hcm import model-from-amd64.zip        # AMD64 에서 scripts/hcm export <ID> -o 로 만든 파일
```

기대: 가져온 모델의 재검증이 통과하고 같은 질문에 같은 답이 나옵니다. 반대 방향도 같은 명령입니다.

## 5. GPU (A16)

NVIDIA 드라이버와 nvidia-container-toolkit 이 있는 AMD64 또는 ARM64 서버에서:

```bash
docker run --rm --gpus all ubuntu nvidia-smi
docker compose --profile gpu up -d --build
scripts/hcm benchmark-devices                  # 기대: similarity 의 gpu·hybrid 가 "ok"
```

기대: **시스템 관리 → 연산 장치** 에 GPU 이름과 실측 지연, 추천 이유가 나옵니다. GPU 가 없는 서버에서는 이 명령이 Docker 오류로 끝나고, profile 없이 실행하면 CPU 로 동작합니다.

## 6. 음성 인식·Piper·이미지 생성 (A24)

```bash
docker compose --profile media up -d --build
scripts/download_media_models.sh whisper base
scripts/download_media_models.sh piper en/en_US/lessac/medium/en_US-lessac-medium
# ComfyUI: .env 의 COMFYUI_URL, config/workflows/image.json 의 ckpt_name 을 맞춘 뒤
docker compose --profile gen up -d --build
```

웹 **엔진·협력** 에서 “검사” → “실행”. 기대: 상태가 사용 가능으로 바뀌고, 음성은 텍스트로, 프롬프트는 이미지 파일로 나옵니다. eSpeak NG 합성은 개발 환경에서 확인했습니다.

## 7. 장시간 운전과 재부팅 (A38)

자동 학습을 켜고 하루 이상 둔 뒤 서버를 재부팅합니다.

```bash
scripts/hcm set learning.enabled true && scripts/hcm learn start <모델 ID>
sudo reboot
docker compose ps && scripts/hcm learn status <모델 ID>
```

기대: 부팅 뒤 저절로 다시 뜨고(`restart: unless-stopped`), 큐의 작업이 이어지며, 변경 이력 revision 에 빠지거나 겹치는 번호가 없습니다. 개발 환경에서는 강제 종료 뒤 복구를 분 단위로만 확인했습니다.

## 전체 시험 다시 돌리기

```bash
python3.12 -m venv .venv && .venv/bin/pip install --require-hashes -r tests/requirements.lock
.venv/bin/python -m pytest                      # unit + integration (Docker 불필요, 약 3분)
docker compose build && .venv/bin/python -m pytest tests/e2e -m e2e   # 별도 프로젝트 hcm-e2e, 포트 3939
```

pytest 는 한 번에 하나만 실행하세요. `ffmpeg` 가 없으면 영상 시험이 실패합니다. 브라우저 시험은 Node 와 Playwright 가 있을 때만 돌고, 없으면 건너뜁니다. e2e 는 끝나면 자기 컨테이너와 자료를 지우며 운영 중인 `hcm-studio` 의 컨테이너와 자료는 건드리지 않습니다. `test_fresh_clone.py` 는 저장소를 새 폴더에 복제해 `.env` 없이 `docker compose up -d` → `down` → (이미지 삭제) → `up -d` 를 확인합니다. 다른 HCM 이 같은 이미지를 쓰고 있으면 이미지 삭제 단계는 건너뜁니다.
