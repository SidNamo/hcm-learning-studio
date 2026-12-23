"""실제 Docker Compose 시험. 별도 프로젝트·포트·자료 폴더를 쓰고 끝나면 지운다. 운영 중인 HCM 과 섞이지 않는다.

  docker compose build && pytest tests/e2e -m e2e        (이미지는 미리 빌드)
"""
import json
import os
import pathlib
import secrets
import shutil
import subprocess
import time

import pytest
from conftest_int import OBJ, Http, approve_llms

NV_KEY, OA_KEY = "nvapi-fake-e2e-key-000", "zq7-e2e-openai-key-5521"

ROOT = pathlib.Path(__file__).resolve().parents[2]
PORT = int(os.environ.get("HCM_E2E_PORT", 3939))
pytestmark = pytest.mark.e2e
A = pytest.mark.a


def sh(*a, ok=True, **k):
    r = subprocess.run(a, capture_output=True, text=True, cwd=ROOT, **k)
    assert not ok or r.returncode == 0, f"{' '.join(map(str, a))}\n{r.stdout[-1500:]}\n{r.stderr[-1500:]}"
    return r


class C:
    def __init__(self, tmp):
        self.data, self.env, self.admin = tmp / "data", tmp / "env", secrets.token_hex(24)
        self.data.mkdir()
        os.chmod(self.data, 0o777)
        self.write()

    def write(self, **k):
        d = dict(HCM_ADMIN_TOKEN=self.admin, HCM_INTERNAL_TOKEN=secrets.token_hex(24), HCM_SANDBOX_TOKEN=secrets.token_hex(24), HCM_BIND="127.0.0.1", HCM_PORT=PORT, HCM_DATA_DIR=self.data, HCM_SANDBOX_CODE_EXEC="true", HCM_UID=os.getuid() or 10001, HCM_GID=os.getgid() or 10001, **k)
        if hasattr(self, "d"):
            d = {**self.d, **k}
        self.d = d
        self.env.write_text("".join(f"{a}={b}\n" for a, b in d.items()))
        if os.getuid() == 0:
            shutil.chown(self.data, 10001, 10001)

    def dc(self, *a, **k):
        e = {x: v for x, v in os.environ.items() if not x.startswith("HCM_") and x != "NVIDIA_API_KEY"}
        return sh("docker", "compose", "-p", "hcm-e2e", "--env-file", str(self.env), "-f", "docker-compose.yml", "-f", "tests/e2e/compose.fake.yaml", *a, env=e, **k)

    def up(self, *a):
        self.dc("up", "-d", "--wait", "--wait-timeout", "150", *a)

    def py(self, svc, code, ok=True):
        return self.dc("exec", "-T", svc, "python", "-c", code, ok=ok)

    @property
    def h(self):
        return Http(f"http://127.0.0.1:{PORT}", self.admin)


@pytest.fixture(scope="module")
def c(tmp_path_factory):
    if shutil.which("docker") is None or sh("docker", "info", ok=False).returncode:
        pytest.skip("Docker 데몬이 없습니다")
    x = C(tmp_path_factory.mktemp("e2e"))
    x.dc("--profile", "*", "down", "-v", ok=False)
    try:
        x.up()
        assert x.h.get("/api/providers")["items"] == []  # 키 없이 시작한다
        x.h.post("/api/providers", {"id": "nvidia", "kind": "nvidia", "allow_local": True, "fields": {"api_key": NV_KEY, "base_url": "http://fake-nvidia:8099/v1"}})
        yield x
    finally:
        if os.environ.get("HCM_E2E_KEEP") != "1":
            x.dc("--profile", "*", "down", "-v", ok=False)


@A("A01")
def test_starts_healthy_without_gpu(c):
    ps = [json.loads(l) for l in c.dc("ps", "--format", "json").stdout.splitlines()]
    assert {p["Service"] for p in ps} >= {"web", "core", "llm-nvidia", "learning-hcm-1-0", "learning-hcm-1-1", "learning-worker", "sandbox", "engines-cpu"} and all(p["State"] == "running" and p["Health"] in ("healthy", "") for p in ps)
    ports = [p["Service"] for p in ps for x in p["Publishers"] or [] if x["PublishedPort"]]
    assert set(ports) == {"web"}
    o = c.h.get("/api/overview")
    assert o["core"]["status"] == "ok" and all(m["health"] == "ok" for m in o["modules"])
    t = time.time()
    while (e := {x["id"]: x["status"] for x in c.h.get("/api/engines")["items"]})["engines-cpu"] != "available" and time.time() - t < 20:
        time.sleep(1)  # 시작 직후에는 엔진이 늦게 뜰 수 있다
    assert e["engines-cpu"] == e["dsl"] == "available" and c.h.get("/api/compute")["gpu"]["available"] is False
    assert c.h.post("/api/infer", {"text": "2x+3=7 풀어줘"})["content"] == "x = 2"


@A("A01", "A06")
def test_single_port_routes(c):
    h = c.h
    assert b"HCM Studio" in h.get("/") and h.code("GET", "/internal/lease")[0] == 404 and h.get("/v1/models")["data"]
    r = h.req("GET", "/", ok=False)
    assert "default-src 'self'" in r.headers["content-security-policy"] and "nginx/" not in r.headers.get("server", "")
    assert h.code("POST", "/internal/lease", {"owner": "x"})[0] in (404, 405)
    assert Http(h.url, None).code("GET", "/api/me")[0] == 401 and h.code("POST", "/mcp", {})[0] in (400, 406)


@A("A08", "A19")
def test_network_isolation(c):
    t = "import socket,sys\ntry:\n s=socket.create_connection(('%s',%d),3); print('open')\nexcept Exception as e: print('blocked', type(e).__name__)"
    raw = "docker run --rm --network hcm-e2e_hcm_internal hcm-studio/learning-worker:1.0.0 python -c".split()
    assert "blocked" in sh(*raw, t % ("1.1.1.1", 443)).stdout  # 내부망에는 외부로 나가는 길이 없다
    assert "blocked" in c.py("learning-hcm-1-1", t % ("1.1.1.1", 443)).stdout and "blocked" in c.py("core", t % ("1.1.1.1", 443)).stdout
    assert "open" in c.py("core", t % ("learning-hcm-1-1", 8000)).stdout
    assert "blocked" in c.py("sandbox", t % ("core", 8000)).stdout
    assert sorted(x for x in c.py("sandbox", "import os; print(*os.listdir('/sys/class/net'))").stdout.split() if x in ("eth0", "lo")) == ["lo"]
    n = json.loads(sh("docker", "network", "inspect", "hcm-e2e_hcm_egress").stdout)[0]["Containers"].values()
    assert {x["Name"].split("-e2e-")[1].rsplit("-", 1)[0] for x in n} == {"llm-nvidia", "fake-nvidia", "fake-openai"}


@A("A19")
def test_container_hardening(c):
    for s in ("core", "llm-nvidia", "learning-hcm-1-0", "learning-hcm-1-1", "learning-worker", "sandbox", "engines-cpu", "web"):
        i = json.loads(sh("docker", "inspect", c.dc("ps", "-q", s).stdout.strip()).stdout)[0]
        hc = i["HostConfig"]
        assert hc["ReadonlyRootfs"] and hc["CapDrop"] == ["ALL"] and "no-new-privileges:true" in hc["SecurityOpt"] and not hc["Privileged"] and hc["Memory"] and i["Config"]["User"] not in ("", "0", "root"), s
        assert not any("docker.sock" in m["Source"] for m in i["Mounts"])
        env = " ".join(i["Config"]["Env"])
        assert (NV_KEY not in env) and not any(c.d[k] in env for k in ("HCM_ADMIN_TOKEN", "HCM_INTERNAL_TOKEN", "HCM_SANDBOX_TOKEN")), s
        want = {"core": {"admin", "internal", "sandbox", "master"}, "sandbox": {"sandbox"}, "web": set()}.get(s, {"internal"})
        assert {m["Destination"].split("secrets-")[1] for m in i["Mounts"] if "secrets-" in m["Destination"] and not m["RW"]} == want == {m["Source"].rsplit("/", 1)[1] for m in i["Mounts"] if "/secrets/" in m["Source"]}, s
    r = c.py("sandbox", "import os\nprint(os.getuid())\ntry: open('/app/x','w'); print('writable')\nexcept OSError: print('ro')").stdout.split()
    assert r[0] != "0" and r[1] == "ro"


@A("A10", "A38", "A24")
def test_autonomous_learning_runs_without_browser_and_survives_restart(c):
    h = c.h
    approve_llms(h)
    s = h.post("/api/specialists", {"name": "지속", "goal": "정렬", "teacher_curriculum": False, "objectives": OBJ("task:gcd", "task:sort_asc", "kinship:grandparent", "task:is_prime", "task:dedupe")})["id"]
    h.patch("/api/settings", {"learning.enabled": True, "budget.rpm": 600})
    h.post(f"/api/specialists/{s}/learning/start", {"mode": "continuous"})
    p = lambda: h.get(f"/api/specialists/{s}/curriculum")["progress"]["passed"]
    t = time.time()
    while p() < 2 and time.time() - t < 60:
        time.sleep(0.5)
    assert p() >= 2
    c.dc("kill", "-s", "SIGKILL", "learning-worker", "core")
    c.up()
    t = time.time()
    while p() < 5 and time.time() - t < 150:
        time.sleep(1)
    assert p() == 5, h.get("/api/jobs", specialist_id=s, limit=10)
    rev = [r["revision"] for r in h.get(f"/api/specialists/{s}/journal", limit=500)["items"]]
    assert rev == list(range(max(rev), 0, -1))  # 중복·누락 commit 없음


@A("A01", "A18")
def test_down_up_keeps_data(c):
    h = c.h
    ids = {x["id"]: x["revision"] for x in h.get("/api/specialists")["items"]}
    ch = h.post("/api/sessions", {"title": "남아야 함"})["id"]
    h.patch("/api/settings", {"learning.enabled": False})
    c.dc("down")
    c.up()
    h = c.h
    assert {x["id"] for x in h.get("/api/specialists")["items"]} == set(ids) and any(x["id"] == ch for x in h.get("/api/sessions")["items"]) and h.get("/api/settings")["values"]["learning"]["enabled"] is False
    s = next(x["id"] for x in h.get("/api/specialists")["items"] if x["name"] == "지속")
    assert h.post("/api/infer", {"text": "sort_asc([4,2,9]) 계산", "specialist_id": s, "mode": "structure_only"})["content"] == "[2, 4, 9]"


@A("A24")
def test_real_engines_in_containers(c):
    from hcm_common import datasets
    from hcm_engines_cpu import image
    h = c.h
    e = {x["id"]: h.post(f"/api/engines/{x['id']}/probe") for x in h.get("/api/engines")["items"] if x["id"] in ("engines-cpu", "code-python")}
    assert e["code-python"]["status"] == "available", e["code-python"]["reason"]
    data, truth = image.synth(datasets.rng_for("image_shapes", "validation", 9, 1))
    a = h.req("POST", "/api/files", files={"file": ("a.png", data)})
    r = h.wait(h.post("/api/engines/engines-cpu/execute", {"op": "image.analyze", "artifact_id": a["id"]})["id"])
    assert r["result"]["result"]["count"] == len(truth)
    r = h.wait(h.post("/api/engines/code-python/execute", {"op": "code.run", "params": {"source": "import socket\ntry: socket.socket(); print('open')\nexcept OSError: print('blocked')\nprint(6*7)", "stdin": ""}})["id"])
    assert r["result"]["result"]["stdout"].split() == ["blocked", "42"]


@A("A19")
def test_auth_cannot_be_turned_off(c):
    for e, why in ((("HCM_ADMIN_TOKEN=short",), "24자"), ((f"HCM_ADMIN_TOKEN={c.admin}", "HCM_AUTH_DISABLED=true"), "인증은 끌 수 없습니다")):
        r = sh("docker", "run", "--rm", *(x for v in (*e, "HCM_BIND=0.0.0.0") for x in ("-e", v)), "-v", f"{ROOT}/config:/app/config:ro", "hcm-studio/core:3.2.1", ok=False, timeout=60)
        assert r.returncode != 0 and why in r.stderr


@A("A19")
def test_tls(c, tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("openssl 없음")
    sh("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp_path / "k.pem"), "-out", str(tmp_path / "c.pem"), "-days", "2", "-subj", "/CN=localhost")
    for f in ("k.pem", "c.pem"):
        os.chmod(tmp_path / f, 0o644)
    os.chmod(tmp_path, 0o755)
    c.write(HCM_TLS_CERT=tmp_path / "c.pem", HCM_TLS_KEY=tmp_path / "k.pem")
    c.up()
    r = sh("curl", "--noproxy", "*", "-sk", f"https://127.0.0.1:{PORT}/healthz")
    assert '"ok"' in r.stdout
    c.write(HCM_TLS_CERT="", HCM_TLS_KEY="")
    c.up()
    assert c.h.get("/api/me")["role"] == "admin"


@A("A17")
def test_web_ui_in_browser(c):  # 가짜 OpenAI 호환 서버를 화면에서 등록하고 쓴다
    """실제 브라우저로 주요 화면을 열고 대화·생성·미리보기를 해 본다. 콘솔 오류가 있으면 실패."""
    if not shutil.which("node") or sh("node", "-e", "require('playwright')", ok=False).returncode:
        pytest.skip("Node Playwright 가 없습니다")
    out = pathlib.Path(os.environ.get("HCM_E2E_SHOTS", c.data.parent / "shots"))
    out.mkdir(parents=True, exist_ok=True)
    r = sh("node", str(ROOT / "tests/e2e/ui.cjs"), f"http://127.0.0.1:{PORT}", c.admin, str(out), OA_KEY, ok=False, timeout=170)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]


@A("A03", "A18", "A19")
def test_providers_survive_restart_and_keys_stay_encrypted(c):
    """등록 → 시험 → 모델 선택 → 채팅 → 다시 시작 → 유지. 키 원문은 자료 폴더·로그·export·백업 어디에도 없다."""
    h = c.h
    if not any(p["id"] == "web-local" for p in h.get("/api/providers")["items"]):  # 브라우저 시험이 등록했으면 그것을 쓴다
        h.post("/api/providers", {"id": "web-local", "kind": "openai-compatible", "allow_local": True, "fields": {"base_url": "http://fake-openai:8098/v1", "api_key": OA_KEY}})
    assert h.post("/api/providers/test", {"provider_id": "web-local"})["ok"]
    for u, code in (("http://core:8000/v1", "blocked_address"), ("http://169.254.169.254/v1", "blocked_address")):  # 내부 서비스·메타데이터 주소
        r = h.req("POST", "/api/providers/test", {"kind": "openai-compatible", "allow_local": True, "fields": {"base_url": u}}, ok=False).data
        assert (r.get("code") or r["error"]["code"]) == code, r
    h.post("/api/llm/evidence", {"model_id": "web-local::qwen-local", "evidence_url": "https://example.invalid/free", "checked_by": "시험"})
    q = {"text": "안녕", "mode": "llm_only", "llm_model": "web-local::qwen-local"}
    assert h.post("/api/infer", q)["llm_model"] == "web-local::qwen-local"
    sp = h.get("/api/specialists")["default"]
    assert h.wait(h.post(f"/api/specialists/{sp}/export")["id"])["status"] == "completed" and h.post("/api/backups")["ok"]
    c.dc("down")
    c.up()
    h = c.h
    assert {p["id"]: p["status"] for p in h.get("/api/providers")["items"]} == {"nvidia": "ok", "web-local": "ok"} and h.post("/api/infer", q)["status"] == "answered"
    logs = c.dc("logs").stdout
    env = dict(os.environ, COMPOSE_PROJECT_NAME="hcm-e2e", HCM_DATA_DIR=str(c.data))
    tar = c.data.parent / "backup"
    b = subprocess.run(["bash", "-c", f"set -a; . {c.env}; set +a; scripts/backup.sh {tar}"], cwd=ROOT, env=env, capture_output=True, text=True)
    assert b.returncode == 0, b.stdout + b.stderr
    sh("bash", "-c", f"cd {tar} && tar -xzf *.tar.gz")
    import zipfile
    seen = zips = 0
    for root in (c.data, tar):
        for p in root.rglob("*"):
            if p.is_file() and not p.is_symlink():
                d = [p.read_bytes()]
                if zipfile.is_zipfile(p):
                    zips += 1
                    with zipfile.ZipFile(p) as z:
                        d += [z.read(n) for n in z.namelist()]
                seen += 1
                assert not any(k.encode() in x for k in (NV_KEY, OA_KEY) for x in d), p
    assert seen > 10 and zips and NV_KEY not in logs and OA_KEY not in logs
    master = (c.data / "secrets/master/key").read_text().strip()
    assert not any(master in p.read_text(errors="replace") for p in tar.rglob("*") if p.is_file())  # 백업에 마스터 키도 없다


@A("A18")
def test_backup_and_restore_scripts_are_consistent(c):
    b = c.h.post("/api/backups")
    assert b["ok"] and b["missing_blobs"] == 0
    assert c.dc("exec", "-T", "core", "hcm", "--help").returncode == 0


CS = """using System;using System.Text.Json;
class P{static int G(int a,int b)=>b==0?a:G(b,a%b);static void Main(){string l;while((l=Console.ReadLine())!=null){var a=JsonSerializer.Deserialize<int[]>(l);Console.WriteLine(G(a[0],a[1]));}}}"""


@A("A24")
def test_optional_code_profile(c):
    """Node·Java·C# 를 컨테이너 안에서 실제로 컴파일·실행해 HCM 기준 구현과 비교한다."""
    from test_engines import JAVA, NODE
    if sh("docker", "image", "inspect", "hcm-studio/sandbox-csharp:1.0.0", ok=False).returncode:
        pytest.skip("code profile 이미지가 없습니다: docker compose --profile code build")
    c.dc("--profile", "code", "up", "-d", "--wait", "--wait-timeout", "150", "--no-build", "sandbox-node", "sandbox-java", "sandbox-csharp")
    h = c.h
    s = h.get("/api/specialists")["default"]
    for lang, src in (("node", NODE), ("java", JAVA), ("csharp", CS)):
        e = h.post(f"/api/engines/code-{lang}/probe")
        assert e["status"] == "available", e["reason"]
        r = h.post(f"/api/specialists/{s}/teach", {"kind": "program", "body": {"lang": lang, "implements": "gcd", "source": src}})
        assert r["status"] == "verified" and r["evidence"]["passed"] == 40, r
    r = h.wait(h.post(f"/api/specialists/{s}/evaluate", {"families": ["code:csharp:gcd"], "n": 20})["id"], 120)
    assert r["result"]["evaluations"][0]["accuracy"] == 1


@A("A24")
def test_optional_media_profile(c):
    """eSpeak NG 로 실제 음성을 만들고, 가중치가 없는 Whisper·Piper 는 unavailable 인지 본다."""
    if sh("docker", "image", "inspect", "hcm-studio/media:1.0.0", ok=False).returncode:
        pytest.skip("media profile 이미지가 없습니다: docker compose --profile media build")
    c.dc("--profile", "media", "up", "-d", "--wait", "--wait-timeout", "150", "--no-build", "media")
    h = c.h
    e = {i: h.post(f"/api/engines/{i}/probe") for i in ("tts-espeak", "tts-piper", "stt-whisper")}
    assert e["tts-espeak"]["status"] == "available" and e["tts-piper"]["status"] == e["stt-whisper"]["status"] == "unavailable", e
    j = h.wait(h.post("/api/engines/tts-espeak/execute", {"op": "tts.espeak", "params": {"text": "안녕하세요", "voice": "ko"}})["id"])
    d = h.req("GET", f"/api/artifacts/{j['result']['artifacts'][0]['id']}/download")
    assert d[:4] == b"RIFF" and j["result"]["result"]["seconds"] > 0.3


@A("A21")
def test_optional_research_and_gen_profiles(c):
    if sh("docker", "image", "inspect", "hcm-studio/research:1.0.0", ok=False).returncode or sh("docker", "image", "inspect", "hcm-studio/gen:1.0.0", ok=False).returncode:
        pytest.skip("research·gen 이미지가 없습니다")
    c.dc("--profile", "research", "--profile", "gen", "up", "-d", "--wait", "--wait-timeout", "150", "--no-build", "research", "gen")
    h = c.h
    assert "COMFYUI_URL" in h.post("/api/engines/gen-comfyui/probe")["reason"]
    h.patch("/api/settings", {"research.enabled": True})
    a = next(m["id"] for m in h.get("/api/modules")["items"] if m["status"] == "active")
    j = h.wait(h.post("/api/research", {"trials": 2})["id"], 150)
    assert j["status"] == "completed" and j["result"]["baseline"]["scores"] and next(m["id"] for m in h.get("/api/modules")["items"] if m["status"] == "active") == a
