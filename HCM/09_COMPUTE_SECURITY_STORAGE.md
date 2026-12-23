# 연산 장치 및 보안
CPU/GPU/Hybrid/AUTO를 모델/작업별 설정. NVIDIA 원격 추론과 로컬 장치를 구분. CPU 아키텍처, 코어, RAM, GPU 종류/VRAM/런타임/컨테이너 접근 가능 여부, 모듈 지원 장치 감지. 짧은 대표 작업 benchmark로 지연/메모리/정확도 비교 후 추천 이유 표시. 그래프/SQLite/논리는 CPU 기본, 실제 GPU 구현이 있는 텐서 연산만 GPU 후보. GPU 강제 선택 미지원 시 오류, AUTO는 CPU fallback 기록. Hybrid는 실제 작업 분할 가능한 경우만 제공. GPU 작업 예약 및 OOM 복구, CPU/RAM 제한. GPU 없는 환경 기본 기능 완전 동작.
Core 단일 DB writer, WAL/transaction, revision 및 audit log, snapshot 일관성, 백업 검증 및 복원 테스트. 파일 atomic rename, checksum, 보존 정책. 모델별 상태 분리, 공유 데이터는 검증된 중립 레코드. 민감 데이터/회사 코드 외부 전송 및 학습 기본 금지. 사용자 동의/영역 격리/삭제 지원. API 키 및 비밀은 로그/프롬프트/학습에서 제외.
생성 코드 실행은 기본 제한 DSL; 일반 코드가 필요하면 격리된 일회성 실행 환경, 네트워크 차단, 읽기 전용 rootfs, 비루트, capabilities 제거, seccomp, CPU/RAM/PID/시간/출력 제한, 호스트 파일/secret/socket 접근 금지. 단순 subprocess나 Docker만으로 완전한 보안 주장 금지. 적절한 격리 런타임이 없으면 일반 코드 실행 비활성화하고 DSL 유지. 프롬프트 인젝션 및 악성 학습 후보 검증. 원격 접근 인증/TLS, 관리자 권한 분리, CSRF 및 SSRF 방어, 감사 기록. 회사 PC는 사내 정책 승인 전 업무 데이터 사용 금지.

v3: 17~21의 quota/공유 blob 참조/안전한 ZIP 처리/원본 보존/시점 복원/삭제 tombstone 적용. 모델별 자원 귀속 불가 시 추정 또는 N/A 표시.
