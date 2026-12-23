# 운영 기본값 및 설정
초기 목표: CPU 2코어/RAM 2GB 최소, 4코어/8GB 권장(실측 전 목표치). ARM64 및 AMD64 서버에서 실행 가능하도록 빌드. 실제 무료 인스턴스 제공 여부는 보장하지 않는다. CPU 모드에 CUDA/PyTorch 필수 설치 금지.
```yaml
compute: {device: auto, fallback: cpu, benchmark_on_startup: true}
llm: {provider: nvidia, free_endpoint_only: true, model: auto}
learning: {enabled: false, mode: continuous, interval_minutes: 5, workers: 1, chat_priority: true, verification_required: true}
retry: {first_503_immediate: true, subsequent_503_seconds: 5, respect_retry_after: true, chat_retry_budget_seconds: 60, circuit_open_after: 60, circuit_cooldown_seconds: 300}
budget: {rpm: 30, daily_requests: 500, daily_tokens: 300000, concurrency: 2, chat_reserved: 1}
server: {bind: 127.0.0.1, port: 3000, display_tz: Asia/Seoul}
research: {enabled: false, automatic_candidate_registration: true, automatic_promotion: false}
```
자동 학습 기본 OFF는 초기 API 키/예산/데이터 정책 확인을 위한 결정이며 웹에서 활성화 가능. 활성화 후 영구 설정 저장. 요청/토큰 예산은 보수적 기본값(23 C04)으로 시작하고 운영자가 실제 제공자 제한에 맞춰 조정. API 키 없이도 구조 단독 및 UI 시작 가능; NVIDIA 연결은 명시적 degraded 상태.
명령: docker compose up -d --build; docker compose --profile gpu up -d --build; docker compose --profile research up -d --build; docker compose ps; docker compose logs; docker compose down. 모듈 설치/등록/백업/복원/벤치마크 CLI 및 사용법 제공. 데이터 삭제는 별도 확인 명령. ARM64/AMD64 빌드 및 실제 실행 여부 분리 보고.

v3: 전문 모델별 자동 학습 기본 OFF, 전역 worker 기본 1, 모델별 설정 가능. storage warning 80%, model quota 기본 10GB(설정 가능), checkpoint retention 10(보호 항목 제외). export/import/branch/merge/restore CLI 및 dry-run/승인 절차 제공. 시점 복원 보존 기간 설정 및 실제 가능 범위 표시.
