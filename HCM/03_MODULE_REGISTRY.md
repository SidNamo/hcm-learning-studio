# 모듈 계약 및 버전
LLM provider와 실제 원격 model ID/revision을 분리. 학습 알고리즘 버전, 인터페이스 버전, 스키마 버전, 이미지 digest, 체크포인트 ID를 각각 기록한다. manifest: id,type,version,interface_version,schema_version,endpoint,capabilities,devices,dependencies,compatibility,image_digest. 원격 모델 revision 미공개 시 unknown으로 기록.
LLM 계약: list_models, generate(stream/nonstream), health, capabilities, cancel. Learning 계약: infer, propose_learning, validate, commit, export_state, import_state, health, capabilities. 공통 JSON schema, 오류 코드, deadline, request_id, idempotency_key, provenance 정의. 내부 API 버전 고정 및 계약 테스트.
등록→호환성/health 검증→실험→승인→활성화. 요청 시작 시 모델 조합과 상태 revision 고정; 진행 중 변경 영향 없음. 새 버전 병렬 실행, drain 후 전환, 롤백. 버전별 내부 상태/인덱스/체크포인트 분리, 공통 검증 지식은 명시적 import/export로 공유. 이전 버전이 이해 못하는 데이터는 보존하고 미지원 표시. 마이그레이션 dry-run, 백업, 실패 시 원복. 삭제는 참조 검사 및 확인 필요.

v3: execution/evaluation 모듈 계약은 15, specialist 인스턴스와 엔진 버전 분리는 13, lineage 및 호환성은 19~21 적용.
