import gzip
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[2]
A = pytest.mark.a


@pytest.fixture
def run(tmp_path):
    def f(cmd, stdin=b"", **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith("HCM_")} | {"PYTHONPATH": f"{ROOT}/services/core:{ROOT}/services/common", "HCM_DATA": str(tmp_path / "d"), "HCM_RUN_UID": str(os.getuid() or 10001), "HCM_RUN_GID": str(os.getgid() or 10001)} | env
        return subprocess.run([sys.executable, "-m", "hcm_core.admin_tools", cmd], env=e, input=stdin, capture_output=True)
    f.tok = lambda n: (tmp_path / "d" / "secrets" / n / "token").read_text().strip()
    f.data = tmp_path / "d"
    f.path = tmp_path
    return f


@A("A19")
def test_tokens_are_created_once_and_never_printed(run):
    r = run("init")
    assert r.returncode == 0, r.stderr
    t = {n: run.tok(n) for n in ("admin", "internal", "sandbox")}
    assert len(set(t.values())) == 3 and all(len(x) == 64 for x in t.values())
    assert (run.data / "secrets/admin/token").stat().st_mode & 0o777 == 0o600 and (run.data / "secrets").stat().st_mode & 0o777 == 0o700
    r2 = run("init")
    assert {n: run.tok(n) for n in t} == t
    r3 = run("init", HCM_ADMIN_TOKEN="my-own-admin-token-0123456789")
    assert run.tok("admin") == "my-own-admin-token-0123456789" and run.tok("internal") == t["internal"]
    assert run("init").returncode == 0 and run.tok("admin") == "my-own-admin-token-0123456789"
    out = b"".join(x.stdout + x.stderr for x in (r, r2, r3)).decode()
    assert not any(x in out for x in [*t.values(), "my-own-admin-token-0123456789"])
    assert run("init", HCM_ADMIN_TOKEN="short").returncode != 0 and run.tok("admin") == "my-own-admin-token-0123456789"


@A("A18")
@pytest.mark.parametrize("name", ["../x", "blobs/../../x", "/etc/x", "db/hcm.sqlite3"])
def test_restore_rejects_bad_archives_and_keeps_current_data(run, name):
    run("init")
    (run.data / "db" / "hcm.sqlite3").write_text("지금 자료")
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode="w:gz") as t:
        i = tarfile.TarInfo(name)
        i.size = 4
        t.addfile(i, io.BytesIO(b"evil"))
    for x in (b.getvalue(), b"", gzip.compress(b"zz")):
        assert run("restore", x).returncode != 0
    assert (run.data / "db" / "hcm.sqlite3").read_text() == "지금 자료" and not list(run.data.glob("before-restore-*")) and not list(run.data.glob(".restore-*")) and not (run.path / "x").exists()


@A("A01")
def test_compose_runs_without_env_and_keeps_v1_syntax():
    s = (ROOT / "docker-compose.yml").read_text()
    assert ":?" not in s and not (ROOT / "compose.yaml").exists()  # 필수 변수가 없다
    assert not any(l.startswith("name:") for l in s.splitlines())  # docker-compose v1 은 최상위 name 을 거부한다
    assert '"${HCM_BIND:-0.0.0.0}:${HCM_PORT:-4000}:8080"' in s
    v = yaml.safe_load(s)
    assert all(k.endswith('_sock') for k in v['volumes'])  # 보존할 자료는 모두 ./data 바인드 마운트
    core = v['services']['core']['volumes']
    assert all(f'${{HCM_DATA_DIR:-./data}}/{n}:/data/{n}' in core for n in ('db', 'blobs', 'staging', 'backups'))


@A("A01", "A19")
def test_install_script_only_prepares_env_and_folders(tmp_path):
    """docker 를 부르지 않고, 두 번 실행해도 값을 바꾸지 않으며, 기존 토큰이 있으면 새로 만들지 않는다."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "bin").mkdir()
    for f in ("scripts/install.sh", ".env.example"):
        shutil.copy(ROOT / f, tmp_path / f)
    (tmp_path / "bin/docker").write_text("#!/bin/sh\ntouch called\n")
    (tmp_path / "bin/docker").chmod(0o755)
    go = lambda: subprocess.run([str(tmp_path / "scripts/install.sh")], capture_output=True, text=True, env={**os.environ, "PATH": f"{tmp_path}/bin:{os.environ['PATH']}"})
    r = go()
    assert r.returncode == 0, r.stderr
    e = tmp_path / ".env"
    kv = lambda: dict(l.split("=", 1) for l in e.read_text().splitlines() if "=" in l and not l.startswith("#"))
    a = kv()
    assert e.stat().st_mode & 0o777 == 0o600 and a["HCM_UID"] == str(os.getuid() or 10001) and not (tmp_path / "called").exists()
    toks = [a[k] for k in ("HCM_ADMIN_TOKEN", "HCM_INTERNAL_TOKEN", "HCM_SANDBOX_TOKEN")]
    assert len(set(toks)) == 3 and all(len(t) == 64 for t in toks) and not any(t in r.stdout + r.stderr for t in toks)
    assert (tmp_path / "data/db").is_dir()
    assert go().returncode == 0 and kv() == a
    e.unlink()
    assert go().returncode == 0 and "HCM_ADMIN_TOKEN" not in kv()


@A("A19")
def test_unwritable_data_folder_gives_clear_error(tmp_path):
    (tmp_path / "db").write_text("폴더가 아님")
    r = subprocess.run([sys.executable, "-c", f"from hcm_core.main import check_writable; check_writable({str(tmp_path)!r})"], env={**os.environ, "PYTHONPATH": f"{ROOT}/services/core:{ROOT}/services/common"}, capture_output=True, text=True)
    assert r.returncode != 0 and "HCM_UID" in r.stderr and "Traceback" not in r.stderr


@A("A01")
def test_every_log_folder_is_prepared_by_init():
    v = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    used = {x.split("/logs/")[1].split(":")[0] for s in v.values() for x in s.get("volumes", []) if "/logs/" in x}
    assert used == set(v["init"]["environment"]["HCM_LOG_SERVICES"].split()) and {"core", "learning-worker", "learning-hcm-1-1"} <= used
