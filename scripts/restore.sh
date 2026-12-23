#!/usr/bin/env bash
# 전체 복원. 백업을 검사한 뒤에만 교체하고, 지금 자료는 data/before-restore-<시각>/ 에 남긴다. 토큰은 바뀌지 않는다.
#   scripts/restore.sh backup/hcm-backup-….tar.gz --yes
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib.sh
f="${1:?백업 파일이 필요합니다}"; [ "${2:-}" = --yes ] || { echo "현재 자료를 백업 내용으로 바꿉니다. 확인했으면 --yes 를 붙이세요"; exit 1; }
[ ! -f "$f.sha256" ] || ( cd "$(dirname "$f")" && sha256sum -c "$(basename "$f").sha256" )
dc down
r=0; dc run --rm -T --no-deps init python -m hcm_core.admin_tools restore < "$f" || r=$?
dc up -d
wait_ready
[ "$r" = 0 ] && echo "복원했습니다" || { echo "복원하지 않았습니다. 이전 자료로 다시 시작했습니다"; exit 1; }
