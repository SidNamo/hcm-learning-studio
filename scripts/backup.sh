#!/usr/bin/env bash
# 전체 백업: 실행 중인 Core 에서 DB 일관 사본을 만들고, 파일(blob)·설정과 함께 묶는다. 비밀 토큰과 .env 는 넣지 않는다.
#   scripts/backup.sh [저장할 폴더=./backup]
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib.sh
out="${1:-./backup}"; mkdir -p "$out"; chmod 700 "$out"
name="$(dc exec -T core hcm backup create | dc exec -T core python -c 'import json,sys; r=json.load(sys.stdin); assert r["ok"], r; print(r["name"])' | tr -d '\r')"
[[ "$name" =~ ^hcm-[0-9A-Za-z-]+\.sqlite3$ ]] || { echo "백업을 만들지 못했습니다"; exit 1; }
t="$out/hcm-backup-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
# DB 사본을 먼저 만들었으므로 그 사본이 가리키는 blob 은 모두 이미 있다(blob 은 내용이 바뀌지 않는다)
( umask 077; dc exec -T core tar -czf - --transform "s|^backups/$name|db/hcm.sqlite3|" -C /data "backups/$name" blobs -C /app config > "$t.part" )
gzip -t "$t.part"
mv "$t.part" "$t"
( cd "$out" && sha256sum "$(basename "$t")" > "$(basename "$t").sha256" )
echo "백업: $t"
