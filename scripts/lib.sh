# 스크립트 공용: docker compose(v2) 가 없으면 docker-compose 를 쓴다
if docker compose version >/dev/null 2>&1; then dc() { docker compose "$@"; }
elif command -v docker-compose >/dev/null; then dc() { docker-compose "$@"; }
else echo "Docker Compose 가 필요합니다: https://docs.docker.com/engine/install/" >&2; exit 1; fi
wait_ready() { # core·web 이 응답할 때까지(최대 3분)
  local i; for i in $(seq 90); do dc exec -T web wget -q -O /dev/null http://127.0.0.1:8080/healthz 2>/dev/null || dc exec -T web wget -q --no-check-certificate -O /dev/null https://127.0.0.1:8080/healthz 2>/dev/null && return 0; sleep 2; done
  echo "제시간에 준비되지 않았습니다. docker compose ps 와 logs core 를 확인하세요" >&2; return 1; }
