# 웹 및 외부 인터페이스
자체 웹 UI(빌드 없는 정적 UI, 인증·추론 모드 정의는 23 C03·C06): 채팅 목록/생성/삭제, 스트리밍, 취소, 오류 및 재시도 상태, 세션별 LLM/학습 모델/체크포인트 선택(AUTO/없음 포함), LLM only/structure only/hybrid/compare/AUTO, 모델 조합 표시, 실제 실행 경로 및 검증 근거. 잘못된 조합은 제출 전 검증. 두 모델 모두 없음은 금지. 채팅 간 설정 격리.
관리 탭: NVIDIA 목록/무료 근거/health/갱신, 학습 모델 버전/등록/활성화/롤백, 학습 모드/주기/분야/교사 역할/예산/작업 큐/진행 로그, CPU/GPU 추천 및 실제 사용 장치, 지식/규칙/능력/후보/출처 조회, 체크포인트/백업/복원, 벤치마크 결과 비교. 가상 진행률 금지; 실제 단계와 계측값 표시. API 키는 서버 secret, UI에는 마스킹 상태만.
MCP Python SDK, Streamable HTTP /mcp, 선택 stdio 어댑터. tools: hcm_infer, hcm_learn, hcm_verify, hcm_search_knowledge, hcm_search_experience, hcm_execute_skill, hcm_list_models, hcm_get_model_info, hcm_select_llm, hcm_select_learning_model, hcm_compare_models, hcm_get_learning_status, hcm_create_snapshot, hcm_restore_snapshot, hcm_get_statistics, hcm_health_check, hcm_start_learning, hcm_pause_learning, hcm_cancel_job. 장시간 작업은 job ID 반환. 모델 선택은 세션/요청 범위, 전역 변경은 관리자만. MCP Sampling은 지원 클라이언트에서 선택 확장, 기본 NVIDIA 사용.
OpenAI 호환 /v1/models, /v1/chat/completions (stream/nonstream), 조합 ID 또는 명시적 확장 필드 문서화. 미지원 필드는 명시. 웹과 MCP가 동일 Core 로직 사용. 인증/권한/입력 검증/요청 제한 적용.

v3: 전문 모델 생성/목표 편집/커리큘럼/학습 상세/용량 및 성장 차트/실행 산출물/모델 비교/ZIP export-import/분기·병합 preview/lineage/시점 복원 preview 및 승인 UI 필수. 13~21의 MCP 도구 및 대응 API 제공. 장시간 작업 job ID, 취소 및 상태 조회, 권한 있는 다운로드. 채팅에서 전문 모델과 checkpoint 선택, AUTO 협력 경로 표시.
