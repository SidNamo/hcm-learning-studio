#!/usr/bin/env bash
# 처음 한 번 실행하는 준비 스크립트: .env(비밀 토큰, 실행 사용자)와 자료 폴더를 만든다. docker 는 실행하지 않는다.
# 이미 있는 .env 와 자료는 바꾸지 않는다. 이 스크립트 없이 docker compose up -d 만 해도 동작한다(토큰을 자동으로 만들고, 자료는 uid 10001 소유가 된다).
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
rnd() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }
if [ -e .env ]; then echo ".env 가 이미 있어 그대로 둡니다"; else
  u="$(id -u)" g="$(id -g)"; [ "$u" != 0 ] || { u=10001 g=10001; } # 컨테이너는 root 로 돌리지 않는다
  t=.env.new; cp .env.example "$t"
  set_kv() { sed -i.bak "s|^#\{0,1\}$1=.*|$1=$2|" "$t"; rm -f "$t.bak"; }
  set_kv HCM_UID "$u"; set_kv HCM_GID "$g"
  # 자료가 이미 있으면 그 안의 토큰(data/secrets)을 계속 쓰도록 비워 둔다
  if [ -e data/secrets ] || { [ -d data ] && [ ! -x data ]; }; then echo "기존 data/secrets 의 토큰을 계속 씁니다"
  else for k in HCM_ADMIN_TOKEN HCM_INTERNAL_TOKEN HCM_SANDBOX_TOKEN; do set_kv $k "$(rnd)"; done; fi
  mv "$t" .env; echo ".env 를 만들었습니다(권한 600)"
fi
d="$(sed -n 's/^HCM_DATA_DIR=//p' .env | tail -1)"; d="${d:-./data}"
( umask 022; mkdir -p "$d" )
for n in db blobs staging backups logs media-models secrets; do [ -e "$d/$n" ] || mkdir "$d/$n" 2>/dev/null || true; done # 못 만들면 init 컨테이너가 만든다
echo "이제 실행하세요: docker compose up -d"
echo "관리자 토큰 보기: docker compose exec core hcm admin-token"
