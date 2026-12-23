"""새로 복제한 폴더에서 .env 없이 docker compose up -d 만으로 되는지. 이미지가 없으면 이 명령이 직접 빌드한다."""
import json
import os
import shutil
import subprocess
import time

import httpx
import pytest
from conftest_int import Http
from test_compose import ROOT, sh

A = pytest.mark.a
pytestmark = pytest.mark.e2e
PORT = int(os.environ.get("HCM_E2E_PORT", 3939)) + 1
NAME = "hcm-e2e-fresh"
V1 = os.environ.get("HCM_E2E_COMPOSE_V1")  # docker-compose 1.29 실행 파일 경로(선택)


@pytest.fixture(params=["v2", "v1"])
def run(request, tmp_path):
    if shutil.which("docker") is None or sh("docker", "info", ok=False).returncode:
        pytest.skip("Docker 데몬이 없습니다")
    if request.param == "v1" and not V1:
        pytest.skip("HCM_E2E_COMPOSE_V1 이 없습니다")
    d = tmp_path / "clone"
    sh("git", "clone", "-q", str(ROOT), str(d))
    cmd = [V1] if request.param == "v1" else ["docker", "compose"]
    # 운영 중인 HCM 과 겹치지 않게 이름과 포트만 바꾼다
    env = {k: v for k, v in os.environ.items() if not k.startswith("HCM_") and k != "NVIDIA_API_KEY"} | {"COMPOSE_PROJECT_NAME": NAME, "HCM_PORT": str(PORT)}

    def dc(*a, ok=True):
        r = subprocess.run([*cmd, *a], cwd=d, env=env, capture_output=True, text=True, timeout=1500)
        assert not ok or r.returncode == 0, r.stdout[-2000:] + r.stderr[-3000:]
        return r
    dc.dir, dc.env = d, env
    dc("down", "-v", ok=False)
    yield dc
    dc("down", "-v", ok=False)


def ready(dc):
    h, t = Http(f"http://127.0.0.1:{PORT}", None), time.time()
    while time.time() - t < 150:
        try:
            if h.code("GET", "/healthz")[0] == 200:
                return Http(h.url, dc("exec", "-T", "core", "hcm", "admin-token").stdout.strip())
        except (OSError, httpx.TransportError):
            pass
        time.sleep(1)
    raise AssertionError(dc("ps", "-a").stdout + dc("logs", "init", "core").stdout[-3000:])


@A("A01", "A18", "A19")
def test_up_without_env_then_down_up_keeps_data_and_token(run):
    dc = run
    assert not (dc.dir / ".env").exists()
    dc("up", "-d")
    h = ready(dc)
    tok = h.token
    assert len(tok) == 64 and h.get("/api/me")["role"] == "admin" and h.get("/api/overview")["core"]["status"] == "ok"
    assert h.post("/api/infer", {"text": "2x+3=7 풀어줘"})["content"] == "x = 2"
    assert b"hcm admin-token" in Http(h.url, None).get("/js/main.js")
    ch = h.post("/api/sessions", {"title": "남아야 함"})["id"]
    mode = lambda p: dc("run", "--rm", "--no-deps", "-T", "init", "stat", "-c", "%a %u", f"/data/{p}").stdout.split()
    assert mode("secrets/admin/token") == ["600", "10001"] and mode("db/hcm.sqlite3")[1] == mode("logs/core/service.log")[1] == "10001"
    assert sh("git", "-C", str(dc.dir), "status", "--porcelain").stdout == ""  # data/ 는 git 에 잡히지 않는다
    dc("down", "-v")  # 볼륨을 지워도 자료는 ./data 에 있다
    if not sh("docker", "ps", "-aq", "--filter", "ancestor=hcm-studio/core:3.2.1").stdout.strip():  # 다른 HCM 이 쓰는 이미지는 지우지 않는다
        dc("down", "--rmi", "all")
        assert sh("docker", "image", "inspect", "hcm-studio/core:3.2.1", ok=False).returncode
    dc("up", "-d")
    h = ready(dc)
    assert h.token == tok and any(x["id"] == ch for x in h.get("/api/sessions")["items"])
    logs = dc("logs").stdout
    assert "init" in logs and tok not in logs
    pub = sh("docker", "port", dc("ps", "-q", "web").stdout.strip()).stdout
    assert f"0.0.0.0:{PORT}" in pub and "4000}:8080" in (dc.dir / "docker-compose.yml").read_text()
    # .env 값이 우선한다
    mine = "my-own-admin-token-0123456789"
    (dc.dir / ".env").write_text(f"HCM_ADMIN_TOKEN={mine}\n")
    dc("down")  # v1 은 최신 Docker 에서 떠 있는 컨테이너를 교체하지 못한다
    dc("up", "-d")
    h = ready(dc)
    assert h.token == mine and any(x["id"] == ch for x in h.get("/api/sessions")["items"]) and Http(h.url, tok).code("GET", "/api/me")[0] == 401
    # 백업 → 변경 → 복원 스크립트
    s = lambda *a: subprocess.run(a, cwd=dc.dir, env=dc.env, capture_output=True, text=True, timeout=400)
    r = s("scripts/backup.sh", "backup")
    assert r.returncode == 0, r.stdout + r.stderr
    h.post("/api/sessions", {"title": "백업 뒤에 만든 것"})
    f = next((dc.dir / "backup").glob("*.tar.gz"))
    r = s("scripts/restore.sh", str(f.relative_to(dc.dir)), "--yes")
    assert r.returncode == 0, r.stdout + r.stderr
    h = ready(dc)
    assert [x["title"] for x in h.get("/api/sessions")["items"]] == ["남아야 함"]
    bad = dc.dir / "bad.tar.gz"
    bad.write_bytes(f.read_bytes()[:2000])
    assert s("scripts/restore.sh", "bad.tar.gz", "--yes").returncode != 0
    assert "before-restore-" in dc("run", "--rm", "--no-deps", "-T", "init", "ls", "/data").stdout
    assert [x["title"] for x in ready(dc).get("/api/sessions")["items"]] == ["남아야 함"]


@A("A19")
def test_external_bind_without_tls_starts_with_warning_and_still_needs_token(run):
    """.env 에 HCM_BIND=0.0.0.0 만 적은 서버가 뜨고, 루프백이 아닌 주소로 접속된다(23 C17)."""
    dc = run
    (dc.dir / ".env").write_text("HCM_BIND=0.0.0.0\n")
    dc("up", "-d")
    tok = ready(dc).token
    ip = sh("docker", "network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}").stdout.strip()  # 이 컴퓨터의 다른 주소
    out = Http(f"http://{ip}:{PORT}", None)
    assert out.code("GET", "/api/me")[0] == 401 and Http(out.url, tok).get("/api/me")["role"] == "admin"
    logs = dc("logs", "core").stdout
    assert logs.count("TLS 없이 외부 주소로 열림") == 1 and tok not in logs
    dc("down")
    (dc.dir / ".env").write_text("HCM_BIND=127.0.0.1\n")  # 좁히면 그 주소로만 열리고 경고도 없다
    dc("up", "-d")
    ready(dc)
    with pytest.raises(httpx.TransportError):
        out.code("GET", "/healthz")
    assert "TLS 없이" not in dc("logs", "core").stdout


@A("A01", "A18")
def test_prepare_script_then_plain_up(run):
    """준비 스크립트를 쓴 경우: 자료가 실행한 사용자(root 면 10001) 소유가 되고, 자동 생성 때 만든 토큰과 소켓에서 넘어와도 동작한다."""
    dc = run
    dc("up", "-d")
    tok = ready(dc).token
    dc("down")
    r = subprocess.run(["scripts/install.sh"], cwd=dc.dir, env=dc.env, capture_output=True, text=True)
    assert r.returncode == 0 and tok not in r.stdout, r.stderr
    e = dc.dir / ".env"
    e.write_text(e.read_text().replace("HCM_UID=10001", "HCM_UID=12345").replace("HCM_GID=10001", "HCM_GID=12345"))  # 사용자를 바꾼 상황
    uid = next(l.split("=")[1] for l in e.read_text().splitlines() if l.startswith("HCM_UID="))
    dc("up", "-d")
    h = ready(dc)
    assert h.token == tok and h.post("/api/engines/engines-cpu/probe")["status"] == "available"
    assert dc("run", "--rm", "--no-deps", "-T", "init", "stat", "-c", "%u", "/data/db/hcm.sqlite3").stdout.strip() == uid
    t = time.time()
    while dc("exec", "-T", "sandbox", "python", "-m", "hcm_common.healthcheck", "unix:///run/sock/sandbox.sock", ok=False).returncode:
        assert time.time() - t < 60, dc("logs", "sandbox").stdout[-2000:]
        time.sleep(1)
