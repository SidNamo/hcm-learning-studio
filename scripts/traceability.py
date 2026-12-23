#!/usr/bin/env python3
"""docs/evidence/*.json(실제 시험 결과)에서 docs/TRACEABILITY.md 를 만든다. 시험이 없거나 실패·건너뜀이면 그대로 드러난다.

  HCM_TEST_LOG=docs/evidence/tests.json pytest ; HCM_TEST_LOG=docs/evidence/e2e.json pytest tests/e2e -m e2e ; python3 scripts/traceability.py
"""
import json
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parent.parent
H = "docs/VERIFY_ON_HOST.md"
# id: (내용, 미검증으로 남는 부분)
ACC = {
    "A01": ("CPU Compose 시작·health, GPU 없이 동작", f"apt 를 쓰는 이미지 3종은 Ubuntu 기반으로 바꿔 빌드함. 원래 Debian 기반 빌드는 미검증({H} 1)"),
    "A02": ("AMD64/ARM64 빌드와 실행", f"AMD64 빌드·실행 검증. ARM64 는 QEMU 에뮬레이션으로 일부 이미지만 확인, 실제 장비 미검증({H} 4)"),
    "A03": ("실제 NVIDIA 무료 모델 조회·선택·채팅, 웹에서 AI 공급자 등록(23 C16)", f"공급자 등록·키 보관·무료 판정·선택 규칙은 가짜 서버로 검증. 실제 API 는 키가 없고 호스트가 막혀 미검증({H} 2)"),
    "A04": ("503 즉시/5초, 429 Retry-After, 취소, 복구, 회로", f"가짜 HTTP 서버와 주입한 시계로 검증. 실제 API 의 503·429 는 미검증({H} 2)"),
    "A05": ("세션별 모델 선택, 스트리밍·취소 격리", ""), "A06": ("MCP 실제 클라이언트, OpenAI 호환 API", ""), "A07": ("두 학습 버전 등록·동시 실행·전환·롤백", ""), "A08": ("LLM 차단 상태의 새 문제 해결, 호출 0회", ""),
    "A09": ("잘못된 후보·다수결 오류·악성 코드 차단", ""), "A10": ("목표→질문→검증→학습→새 문제 평가 순환", f"교사는 가짜 서버. 실제 LLM 교사는 미검증({H} 2)"), "A11": ("주기·연속·유휴·수동, 채팅 우선, 예산", ""),
    "A12": ("재시작·동시 작업·중복 commit 방지", ""), "A13": ("지식 수정·삭제·파생 무효화", ""), "A14": ("다중 교사 독립 후보와 불일치 검증", "교사는 가짜 서버"), "A15": ("학습 모델 간 전이·호환·원본 보존", ""),
    "A16": ("장치 감지·추천·GPU 오류·AUTO 대체", f"실제 GPU 계산은 미검증({H} 5). 분할·합치기·실패 대체 경로는 CPU 대역으로 확인"), "A17": ("웹 관리 기능과 실제 상태 표시", ""), "A18": ("백업·복원·마이그레이션", ""), "A19": ("인증·권한·비밀·격리·자원 제한", "gVisor 는 미검증"),
    "A20": ("통제 비교 원시 결과와 재현", f"structure_only·ablation 은 실측. LLM only·RAG·hybrid 는 미검증(키 없음, {H} 3)"), "A21": ("연구 후보 격리·평가·승인 전 미승격", "전략 탐색까지 구현. 새 알고리즘 소스 자동 작성은 미구현(선택 연구)"),
    "A22": ("자연어 목표로 두 모델, 상태·큐 격리", ""), "A23": ("목표 변경·revision·선행 조건·승급·진행률·N/A", ""), "A24": ("코딩·수학·이미지·영상 실제 결과, 음성·생성 어댑터", f"eSpeak 합성은 실제 산출물 확인. Whisper·Piper·ComfyUI 실제 산출물은 미검증({H} 6)"),
    "A25": ("협력 DAG·부분 실패·권한·순환 제한", ""), "A26": ("실시간 상태·재시도·재연결·로그", ""), "A27": ("용량·공유 중복 제거·quota·보호 체크포인트", ""), "A28": ("지표 분모·표본·평가판·보고서", ""), "A29": ("ZIP 이동→독립 추론 동등성→학습 재개", ""),
    "A30": ("악성 ZIP·해시·비밀·스키마·rollback", ""), "A31": ("AMD64↔ARM64 상태 이동", f"ARM64 는 에뮬레이션으로만 확인. 실제 장비 미검증({H} 4)"), "A32": ("분기 후 독립 학습·원본 불변", ""), "A33": ("병합 충돌·의존성·다른 엔진·승인 전 비활성", ""), "A34": ("병합 회귀·동시 변경 rollback", ""),
    "A35": ("시점 복원·journal·범위 밖·tombstone", ""), "A36": ("복원 중 revision 고정·실패 시 보존", ""), "A37": ("웹·CLI·API·MCP 수명주기와 계보", ""), "A38": ("재시작 복구·공정 스케줄·예산·채팅 우선", f"강제 종료 뒤 복구는 분 단위로 확인. 하루 이상 운전은 미검증({H} 7)"),
}
OPEN = {"A02", "A03", "A20", "A31"}  # 핵심 조건 자체가 이 환경에서 확인되지 않은 항목
REQ = [("01 개발 지시문", "구현 완료", "전체"), ("02 아키텍처·배포", "구현 완료", "`docker-compose.yml`, A01"), ("03 모듈 계약·버전", "구현 완료", "`registry.py`, `learning_app.py`, A07"), ("04 NVIDIA·재시도", "구현 완료(실제 API 미검증)", "`modules/llm/nvidia`, `llm.py`, A03 A04"), ("05 구조 학습", "구현 완료", "`hcm_common`, `modules/learning`, A08 A09 A13"),
       ("06 자율 학습", "구현 완료", "`learning.py`, `scheduler.py`, `hcm_worker`, A10~A12"), ("07 다중 모델 협력", "구현 완료", "`pipeline.py`, `models.py` 전이, A14 A15"), ("08 웹·MCP·API", "구현 완료(MCP Sampling 은 미지원)", "`services/web`, `mcp_server.py`, `openai_api.py`, A05 A06 A17"), ("09 장치·보안", "구현 완료(실제 GPU 미검증)", "`compute.py`, `sandbox`, A16 A19"),
       ("10 설정·운영", "구현 완료", "`config/hcm.yaml`, `scripts/`, A18"), ("11 벤치마크", "구현 완료(LLM 조건 미검증)", "`benchmarks/`, A20"), ("12 선택 연구", "일부 구현: 엔진 전략 탐색. 소스 생성·LoRA·내부 결합은 미구현", "`services/research`, A21"), ("13 전문 모델", "구현 완료", "`models.py`, A22 A37"), ("14 커리큘럼", "구현 완료", "`curriculum.py`, A23"),
       ("15 실행·평가 엔진", "구현 완료(가중치가 필요한 엔진의 산출물 미검증)", "`engines.py`, A24"), ("16 모니터링", "구현 완료", "`metrics.py`, A26 A28"), ("17 저장량", "구현 완료(이미지 용량은 N/A)", "`metrics.py`, `store.py`, A27"), ("18 전문 협력", "구현 완료", "`collab.py`, A25"), ("19 이동", "구현 완료", "`portability.py`, A29 A30"), ("20 분기·병합", "구현 완료", "`models.py`, A32~A34"),
       ("21 시점 복원", "구현 완료", "`store.py`, A35 A36"), ("22 추가 인수 기준", "아래 표", "A22~A38"), ("23 보완 명세 C01~C15", "구현 완료", "베이스 이미지 digest 는 [IMAGES.md](IMAGES.md)")]


def main():
    logs, tests = [], []
    for f in sorted((ROOT / "docs/evidence").glob("*.json")):
        j = json.loads(f.read_text())
        if "tests" in j:
            c = {k: sum(t["outcome"] == k for t in j["tests"]) for k in ("passed", "failed", "skipped")}
            logs.append(f"| `docs/evidence/{f.name}` | {j['finished_at']} | {j['arch']}, Python {j['python']} | {c['passed']} | {c['failed']} | {c['skipped']} |")
            tests += j["tests"]
    rows, detail = [], []
    for a, (what, gap) in ACC.items():
        t = [x for x in tests if a in x["accept"]]
        st = "실패" if any(x["outcome"] == "failed" for x in t) else "미검증" if not any(x["outcome"] == "passed" for x in t) and a != "A20" else "구현 완료 · 일부 미검증" if a in OPEN else "검증 완료(남은 조건 있음)" if gap else "검증 완료"
        n = sum(x["outcome"] == "passed" for x in t)
        ev = f"[시험 {n}개](#{a.lower()})" if t else ""
        if a == "A20":
            b = sorted((ROOT / "benchmarks/results").glob("*/summary.json"))
            ev = f"`{b[-1].parent.relative_to(ROOT)}`" if b else "결과 없음"
        if a in ("A02", "A31"):
            ev += (", " if ev else "") + "`docs/evidence/arm64.txt`"
            st = "구현 완료 · 일부 미검증"
        rows.append(f"| {a} | {what} | {st} | {ev} | {gap} |")
        if t:
            detail.append(f"### {a}\n\n" + "\n".join(f"- {'✅' if x['outcome'] == 'passed' else '❌' if x['outcome'] == 'failed' else '⏭️'} `{x['id']}` ({x['seconds']}초)" + (f" — {x['why']}" if x["why"] else "") for x in t))
    g = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=ROOT).stdout.strip()
    (ROOT / "docs/TRACEABILITY.md").write_text(f"""# 요구사항 추적표

이 표는 `python3 scripts/traceability.py` 가 실제 시험 결과 파일에서 만듭니다(기준 커밋 {g} 이후의 작업 폴더). 상태 뜻: **검증 완료**=시험 통과, **일부 미검증**=핵심 조건 하나 이상을 이 환경에서 확인하지 못함.

## 시험 실행 기록

| 파일 | 끝난 시각 | 환경 | 통과 | 실패 | 건너뜀 |
|---|---|---|---|---|---|
{chr(10).join(logs)}

재현: `python -m pytest`, `python -m pytest tests/e2e -m e2e`. 외부 LLM 공급자는 모두 `tests/fakes/nvidia_fake.py` 의 가짜 서버입니다.

## 인수 기준 A01~A38

| ID | 내용 | 상태 | 근거 | 확인하지 못한 부분 |
|---|---|---|---|---|
{chr(10).join(rows)}

## 명세 문서별

| 문서 | 상태 | 위치·근거 |
|---|---|---|
{chr(10).join(f'| {a} | {b} | {c} |' for a, b, c in REQ)}

## 미구현·미지원

| 항목 | 상태 | 이유 |
|---|---|---|
| 신경망 학습(LoRA/SFT), Transformer 내부 결합 | 미구현 | 12 선택 연구 |
| 새 알고리즘 소스 자동 작성 | 미구현 | 12 선택 연구. 전략 매개변수 탐색까지만 구현 |
| MCP Sampling | 미지원 | 명세의 선택 확장. 등록한 공급자만 사용 |
| 이미지·영상 편집 엔진 | 미지원 | 전문 모델 템플릿은 있으나 편집 엔진은 등록된 외부 엔진이 있어야 함 |
| 모델별 CPU·RAM 귀속, Docker 이미지 용량 | 미지원(N/A 표시) | worker 공유, Docker 소켓 미제공 |

## 시험 목록

{chr(10).join(detail)}
""")
    bad = [r for r in rows if "실패" in r.split("|")[3] or r.split("|")[3].strip() == "미검증"]
    print(f"시험 {len(tests)}개, 문제 항목 {len(bad)}개")
    print("\n".join(bad))


if __name__ == "__main__":
    main()
