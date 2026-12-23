# HCM Learning Studio

[한국어](README.md) | [English](README.en.md)

외부 LLM에서 얻은 답을 스스로 검증해 사실·규칙·실행 가능한 능력으로 쌓는 자체 호스팅 AI 학습·연구 플랫폼입니다.

## 프로젝트 목적

LLM은 같은 문제에도 매번 비용이 들고 답의 근거를 확인하기 어렵습니다. 이 프로젝트는 LLM의 답을 후보로만 보고, 시스템이 만든 입력과 기준으로 검증을 통과한 지식만 저장합니다. 배운 범위의 문제는 LLM을 부르지 않고 풀며 증명을 함께 보여 줍니다.

## 주요 기능

- 전문 모델 생성, 커리큘럼, 자동 학습
- 지식 검증, 모델 분기·병합, 특정 시점 복원
- NVIDIA와 OpenAI 호환 LLM 공급자 등록
- REST, OpenAI 호환 API, MCP 도구
- 네트워크를 차단한 코드 실행 샌드박스
- 백업·복원과 모듈 추가·교체 도구

## 기술 스택

Python, FastAPI, SQLite, MCP, Docker Compose, nginx, JavaScript

## 진행도

- [x] 핵심 학습·추론 엔진과 웹 화면
- [x] 공급자 등록, 백업·복원, 모듈 교체
- [x] 단위·통합 테스트
- [x] ARM64 에뮬레이션 환경 실행 확인

## TODO

- [ ] 실제 LLM 공급자를 사용한 학습 품질 평가
- [ ] LLM 단독, RAG, 혼합 방식의 벤치마크 비교
- [ ] 실제 ARM64·GPU 장비 검증
- [ ] 하루 이상 연속 운전 검증

항목별 구현 상태는 [요구사항 추적표](docs/TRACEABILITY.md)에 있습니다. 개발 과정에서 AI 코딩 도구를 활용했습니다.

## 시작하기

필요한 것: Docker Engine 과 Docker Compose, CPU 2코어·메모리 4GB 이상 권장. GPU 는 필요 없습니다.

```bash
git clone https://github.com/SidNamo/hcm-learning-studio && cd hcm-learning-studio
scripts/install.sh                                # 처음 한 번: .env(비밀 토큰)와 data/ 폴더 준비. docker 는 실행하지 않음
docker compose up -d                              # 처음에는 이미지를 빌드하느라 몇 분 걸립니다
docker compose exec core hcm admin-token          # 관리자 토큰 보기
```

준비 스크립트를 건너뛰어도 됩니다. 그러면 토큰을 자동으로 만들어 `data/secrets` 에 둡니다. **보존할 자료는 모두 `./data` 폴더에 있어** 컨테이너·이미지·볼륨을 지워도 남습니다. **코드를 갱신했을 때는** `docker compose up -d --build` 로 다시 빌드하세요. 옛 `docker-compose`(v1)를 쓴다면 [먼저 `down` 이 필요합니다](docs/OPERATIONS.md#설치와-업데이트).

1. 위 토큰으로 `http://<서버 주소>:4000`(같은 컴퓨터면 <http://127.0.0.1:4000>)에 들어갑니다. **기본은 모든 네트워크에 암호화 없이 열립니다.** VPN 안에서만 쓰고, 그 밖에서는 닿지 않게 방화벽으로 막거나 주소를 좁히세요([접속과 보안](docs/OPERATIONS.md#다른-기기에서-접속하기)).
2. LLM 을 쓰려면 **AI 공급자 → 공급자 추가** 에서 NVIDIA 나 OpenAI 호환 서버(Ollama, LM Studio 등)를 고르고 키나 주소를 넣어 연결을 시험한 뒤 등록합니다. `.env` 에 키를 적을 필요가 없습니다. 등록하지 않아도 학습 모델과 화면은 동작합니다.
3. 같은 화면의 모델 목록에서, 공식 페이지에서 무료임을 확인한 모델에 근거를 등록합니다. 자동 선택과 자율 학습은 근거가 있는 모델만 씁니다. 근거 없는 모델은 대화에서 직접 고르고 유료 가능성을 확인한 때만 쓸 수 있습니다.
4. **전문 모델 → 새 모델** 에서 학습 방향을 자연어로 적습니다.
5. **학습 현황** 에서 전역 자동 학습을 켜고, 모델의 **학습** 탭에서 시작합니다. 둘 다 기본은 꺼짐입니다.

## 문서

| 문서 | 내용 |
|---|---|
| [설치·운영·백업·이동·복원](docs/OPERATIONS.md) | 설정, 업데이트, 백업, 외부 공개, 문제 해결 |
| [API·MCP](docs/API.md) | REST, OpenAI 호환 API, MCP 도구 |
| [학습 모델 관리](docs/LEARNING_MODEL_GUIDE.md) | 전문 모델, 커리큘럼, 검증 기준, 데이터셋, 분기·병합·복원 |
| [모듈 개발](docs/MODULE_GUIDE.md) | 새 학습 엔진·실행 엔진 추가 |
| [보안·제약](docs/SECURITY_LIMITS.md) | 막는 것과 막지 못하는 것, 기술적 한계 |
| [실제 환경 검증](docs/VERIFY_ON_HOST.md) | 개발 환경에서 검증하지 못한 항목의 실행 명령 |
| [요구사항 추적표](docs/TRACEABILITY.md) | A01~A38 구현·검증 상태와 근거 |

## 구조

```
브라우저·MCP·OpenAI 클라이언트 ─▶ web(nginx, :4000) ─▶ core ─┬─▶ llm-nvidia ─▶ 등록한 AI 공급자 (유일한 외부 연결)
                                                    │     ├─▶ learning-hcm-1-0 / 1-1       (무상태 추론·학습 계산)
                              SQLite·blob ◀─ 단일 쓰기 ┘     ├─▶ engines-cpu                  (OpenCV·FFmpeg)
                                 learning-worker ◀─ 작업 lease └─▶ sandbox (유닉스 소켓, 네트워크 없음)
```

`HCM/` 은 설계 명세입니다. 개발용 실행은 `python scripts/dev_stack.py --help`, 시험은 `docs/VERIFY_ON_HOST.md` 를 보세요.
