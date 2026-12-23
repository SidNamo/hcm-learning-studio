#!/usr/bin/env bash
# 모든 학습 자료·대화를 지운다(토큰은 유지). 되돌릴 수 없으므로 문구를 그대로 입력해야 한다.
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib.sh
read -r -p "HCM Studio 의 학습 자료와 대화를 모두 지웁니다. 계속하려면 '모두 삭제' 를 입력하세요: " a
[ "$a" = "모두 삭제" ] || { echo "취소했습니다"; exit 1; }
dc down
dc run --rm -T --no-deps init python -m hcm_core.admin_tools reset
