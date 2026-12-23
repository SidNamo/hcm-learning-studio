"""웹에서 등록하는 AI 공급자: 등록·시험·키 보관·무료 정책·SSRF·이전 버전 자료."""
import json
import pathlib
import sqlite3
import threading

import pytest
from conftest_int import OBJ, Lab, fake_ctl
from hcm_common.errors import HcmError
from hcm_common.netcheck import check_ip, check_url
from nvidia_fake import State, make_server

A = pytest.mark.a
pytestmark = pytest.mark.a("A03")
KEY, KEY2 = "zq7-plainkey-4417-XyZw", "zq7-rotated-9921-AbCd"
HDR = "team-secret-value-5566"
ROOT = pathlib.Path(__file__).resolve().parents[2]


@pytest.fixture
def local():
    s = make_server(0, State(["qwen-local", "fake/chat-small"], KEY))
    threading.Thread(target=s.serve_forever, daemon=True).start()
    s.url = f"http://127.0.0.1:{s.server_address[1]}/v1"
    yield s
    s.shutdown()
    s.server_close()


def body(local, **k):
    return {"id": "home", "kind": "openai-compatible", "name": "집 서버", "allow_local": True, "fields": {"base_url": local.url, "api_key": KEY, "headers": f"X-Team: {HDR}"}, **k}


def ms(lab):
    return {m["id"]: m for m in lab.h.get("/api/llm")["models"]}


def ask(lab, model, **k):
    return lab.h.post("/api/infer", {"text": "안녕", "mode": "llm_only", "llm_model": model, **k})


def scan(root: pathlib.Path, *secrets):
    """파일 이름과 내용 어디에도 원문이 없어야 한다(ZIP 은 풀어서 본다)."""
    import zipfile
    hit = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        d = [p.read_bytes()]
        if zipfile.is_zipfile(p):
            with zipfile.ZipFile(p) as z:
                d += [z.read(n) for n in z.namelist()]
        hit += [(str(p), s) for s in secrets if any(s.encode() in x for x in d)]
    return hit


@A("A06", "A19")
def test_register_test_select_chat_and_restart(lab, local, mods, tmp_path_factory):
    r = lab.h.post("/api/providers/test", {k: v for k, v in body(local).items() if k != "id"})
    assert r["ok"] and r["models"] == 2 and r["key_checked"] is True and not any(p["id"] == "home" for p in lab.h.get("/api/providers")["items"])  # 시험만으로는 저장하지 않는다
    v = lab.h.post("/api/providers", body(local))
    assert v["status"] == "ok" and v["models"] == {"total": 2, "free": 0} and v["secrets"]["api_key"]["hint"] == "••••XyZw" and v["secrets"]["headers"]["names"] == ["X-Team"]
    assert ms(lab)["home::qwen-local"]["status"] == "unverified" and ms(lab)["home::qwen-local"]["manual"]
    # 같은 종류를 하나 더, 같은 모델 ID 는 공급자로 구분한다
    assert lab.h.post("/api/providers", body(local, id="home-2", name="둘째"))["id"] == "home-2" and lab.h.code("POST", "/api/providers", body(local))[1] == "exists"
    assert lab.h.code("POST", "/api/infer", {"text": "a", "mode": "llm_only", "llm_model": "qwen-local"})[1] == "ambiguous_model"
    assert ask(lab, "fake/chat-small")["llm_model"] == "nvidia::fake/chat-small"  # 옛 ID 는 nvidia 로 해석
    lab.h.post("/api/llm/evidence", {"model_id": "home::qwen-local", "evidence_url": "https://example.invalid/free", "checked_by": "시험"})
    f = ask(lab, "home::qwen-local")
    assert f["status"] == "answered" and f["llm_model"] == "home::qwen-local" and "qwen-local" in f["content"]
    h = local.state.log[-1]
    assert h["model"] == "qwen-local" and h["headers"]["authorization"] == f"Bearer {KEY}" and h["headers"]["x-team"] == HDR
    s = lab.h.post("/api/sessions", {"mode": "llm_only", "llm_model": "home::qwen-local"})["id"]
    assert any(m["id"] == "llm:home::qwen-local" for m in lab.h.get("/v1/models")["data"])
    # 다시 시작해도 남는다
    b = Lab(mods, lab.data, lab.clock, llms=False)
    try:
        assert {p["id"] for p in b.h.get("/api/providers")["items"]} == {"nvidia", "home", "home-2"} and b.h.get(f"/api/sessions/{s}/messages")["session"]["llm_model"] == "home::qwen-local"
        assert ask(b, "home::qwen-local")["status"] == "answered"
    finally:
        b.close()


@A("A19", "A18")
def test_key_never_appears_anywhere(lab, local):
    lab.h.post("/api/providers", body(local))
    lab.h.post("/api/providers/home/evidence", {"evidence_url": local.url, "checked_by": "시험"})
    sp = lab.spec(objectives=OBJ("task:gcd"))
    ask(lab, "home::qwen-local", text=f"내 키는 {KEY} 야")
    assert KEY not in json.dumps(local.state.log[-1]["messages"])  # 대화에 붙여 넣은 키도 공급자에게 보내지 않는다
    local.state.expect_key = "other"  # 401 본문이 받은 키를 되돌려 준다
    e = ask(lab, "home::qwen-local")
    assert e["error"]["code"] == "auth_blocked" and KEY not in json.dumps(e)
    r = lab.h.post("/api/providers/test", {"provider_id": "home"})
    assert not r["ok"] and r["status"] == 401 and "401" in r["message"]
    local.state.expect_key = KEY2
    lab.h.patch("/api/providers/home", {"fields": {"api_key": KEY2}})
    lab.job(f"/api/specialists/{sp}/export")
    assert lab.h.post("/api/backups")["ok"]
    texts = [json.dumps(lab.h.get(p), ensure_ascii=False) for p in ("/api/providers", "/api/llm", "/api/audit", "/api/events", "/api/settings", "/api/overview", "/api/jobs", "/api/providers/kinds")]
    assert not [s for s in (KEY, KEY2, HDR) if any(s in t for t in texts)]
    lab.core.db.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
    assert list(pathlib.Path(lab.data).rglob("*.sqlite3")) and scan(pathlib.Path(lab.data), KEY, KEY2, HDR) == []
    k = pathlib.Path(lab.data) / "secrets/master/key"
    assert k.stat().st_mode & 0o777 == 0o600 and scan(pathlib.Path(lab.data) / "db", k.read_text().strip()) == [] and scan(pathlib.Path(lab.data) / "backups", k.read_text().strip()) == []
    assert "provider.update" in texts[2] and "api_key" in texts[2]


@A("A19")
def test_only_admin_manages_and_others_see_no_config(lab, local):
    lab.h.post("/api/providers", body(local))
    for role in ("user", "readonly"):
        u = lab.key(role)
        p = next(p for p in u.get("/api/providers")["items"] if p["id"] == "home")
        assert "config" not in p and "secrets" not in p and p["models"]["total"] == 2
        for m, path, b in (("POST", "/api/providers", body(local, id="x")), ("POST", "/api/providers/test", body(local)), ("PATCH", "/api/providers/home", {"enabled": False}), ("DELETE", "/api/providers/home", None), ("PUT", "/api/llm/roles", {}), ("POST", "/api/providers/home/evidence", {})):
            assert u.code(m, path, b)[0] == 403


def test_failures_are_explained_and_not_saved(lab, local):
    bad = body(local, fields={"base_url": local.url, "api_key": "wrong-key-000000"})
    assert "401" in lab.h.post("/api/providers/test", {k: v for k, v in bad.items() if k != "id"})["message"]
    r = lab.h.req("POST", "/api/providers", bad, ok=False)
    assert r.status_code == 409 and r.data["error"]["code"] == "connection_failed" and "wrong-key" not in r.text
    off = body(local, fields={"base_url": "http://127.0.0.1:9/v1"})
    r = lab.h.post("/api/providers/test", {k: v for k, v in off.items() if k != "id"})
    assert r["code"] == "network" and "host.docker.internal" in r["message"]
    assert "/v1" in lab.h.post("/api/providers/test", {"kind": "openai-compatible", "allow_local": True, "fields": {"base_url": local.url + "x", "api_key": KEY}})["message"]
    assert [p["id"] for p in lab.h.get("/api/providers")["items"]] == ["nvidia"]
    v = lab.h.post("/api/providers", {**off, "save_anyway": True})  # 서버가 꺼져 있어도 명시하면 저장
    assert v["status"] == "error" and v["models"]["total"] == 0
    for f, code in (({}, "missing_field"), ({"base_url": local.url, "nope": 1}, "bad_request"), ({"base_url": local.url, "headers": "Host: evil"}, "bad_headers"), ({"base_url": local.url, "headers": "X-A: b\x01"}, "bad_headers"), ({"base_url": local.url, "api_key": "has space"}, "bad_field")):
        assert lab.h.code("POST", "/api/providers/test", {"kind": "openai-compatible", "allow_local": True, "fields": f})[1] == code, f
    assert lab.h.code("POST", "/api/providers", body(local, id="Bad ID"))[1] == "bad_id" and lab.h.code("POST", "/api/providers", body(local, kind="none"))[1] == "unknown_kind"


@A("A19")
@pytest.mark.parametrize("url,allow,code", [("http://127.0.0.1:1/v1", False, "bad_url"), ("https://127.0.0.1/v1", False, "blocked_address"), ("https://localhost/v1", False, "blocked_address"), ("https://core/v1", False, "blocked_address"), ("https://10.0.0.5/v1", False, "blocked_address"),
                                            ("http://169.254.169.254/latest", True, "blocked_address"), ("http://[::ffff:169.254.169.254]/", True, "blocked_address"), ("https://0.0.0.0/", True, "blocked_address"), ("http://8.8.8.8/v1", True, "blocked_address"), ("ftp://x.example/v1", True, "bad_url"),
                                            ("https://u:p@x.example/v1", True, "bad_url"), ("https://x.example/v1?a=1", True, "bad_url"), ("file:///etc/passwd", True, "bad_url")])
def test_ssrf_shapes(lab, url, allow, code):
    assert lab.h.code("POST", "/api/providers/test", {"kind": "openai-compatible", "allow_local": allow, "fields": {"base_url": url}})[1] == code


@A("A19")
def test_ssrf_is_checked_on_the_resolved_ip(monkeypatch, local):
    """이름이 공인처럼 보여도 실제로 연결할 IP 로 판단하고, 검사한 IP 에만 연결한다."""
    import socket

    from hcm_llm_nvidia import net
    from hcm_llm_nvidia.client import NvidiaClient
    port, seen = local.server_address[1], []

    def fake(host, p, *a, **k):
        if host[0].isdigit():  # 이미 IP 이면 그대로(연결 단계)
            return [(2, 1, 6, "", (host, p or 0))]
        seen.append(host)
        return [(2, 1, 6, "", ("169.254.169.254" if host == "meta.example.com" else "127.0.0.1" if len(seen) % 2 else "8.8.8.8", p or 0))]
    monkeypatch.setattr(net.socket, "getaddrinfo", fake)
    go = lambda host, allow, plain=True: NvidiaClient(f"http://{host}:{port}/v1", KEY, http=net.make_client(allow, plain), need_key=False).list_models()
    assert go("meta.example.com", True)["code"] == "blocked_address"
    seen.clear()
    assert go("rebind.example.com", True)["ok"] and seen == ["rebind.example.com"]  # 한 번만 해석한다
    seen.clear()
    assert go("rebind.example.com", False)["code"] == "blocked_address"
    seen.clear()
    monkeypatch.setattr(net, "INTERNAL", ["core"])
    monkeypatch.setattr(net.socket, "getaddrinfo", lambda h, p, *a, **k: [(2, 1, 6, "", ("127.0.0.1", p or 0))])
    assert "내부 서비스" in go("x.example.com", True)["message"]
    assert socket and check_ip("8.8.8.8") is None and check_ip("100.64.0.1") and check_ip("fd00::1") and check_ip("fd00::1", allow_local=True) is None
    assert check_url("https://api.example.com/v1/") == "https://api.example.com/v1"
    with pytest.raises(HcmError):
        check_url("https://intra.local/v1")


@A("A14")
def test_unverified_models_need_human_confirmation_and_never_reach_auto_or_learning(lab, local, mods):
    lab.h.post("/api/providers", body(local))
    q = "home::qwen-local"
    assert lab.h.code("POST", "/api/infer", {"text": "a", "mode": "llm_only", "llm_model": q})[1] == "paid_risk_unconfirmed"
    f = ask(lab, q, confirm_paid_risk=True)
    assert f["status"] == "answered" and lab.h.get("/api/metrics/api")["cost"]["value"] is None
    assert lab.h.code("POST", "/api/sessions", {"mode": "llm_only", "llm_model": q})[1] == "paid_risk_unconfirmed"
    s = lab.h.post("/api/sessions", {"mode": "llm_only", "llm_model": q, "confirm_paid_risk": True})["id"]
    n = len(local.state.log)
    r = lab.h.post(f"/api/sessions/{s}/messages", {"text": "안녕"})
    assert lab.h.sse(f"/api/runs/{r['run_id']}/events")[-1]["status"] == "answered" and len(local.state.log) == n + 1
    assert lab.h.patch(f"/api/sessions/{s}", {"title": "그대로"})["llm_model"] == q
    assert lab.h.code("PATCH", f"/api/sessions/{s}", {"llm_model": "home::fake/chat-small"})[1] == "paid_risk_unconfirmed"  # 다른 모델이면 다시 묻는다
    # 사람이 확인해도 배경 작업·역할·교사에는 쓸 수 없다
    assert lab.h.code("POST", "/api/specialists", {"name": "x", "goal": "정렬", "teachers": {"teacher": [q]}, "confirm_paid_risk": True})[1] == "model_not_free" and lab.h.code("PUT", "/api/llm/roles", {"teacher": q})[1] == "model_not_free"
    with pytest.raises(HcmError):
        lab.core.llm.choose(q, "teacher", paid_ok=True)
    lab.core.db.run("UPDATE llm_models SET status='unverified',evidence_url=NULL WHERE provider='nvidia'")
    n = len(local.state.log)
    assert lab.core.llm.complete([{"role": "user", "content": "a"}], role="teacher", lane="background")["code"] == "no_free_model"
    assert lab.h.post("/api/infer", {"text": "안녕", "mode": "llm_only"})["error"]["code"] == "no_free_model" and len(local.state.log) == n


def test_paid_response_blocks_even_with_evidence(lab, local):
    lab.h.post("/api/providers", body(local))
    lab.h.post("/api/providers/home/evidence", {"evidence_url": "https://example.invalid/free", "checked_by": "시험"})
    assert ms(lab)["home::qwen-local"]["evidence_source"] == "provider" and ms(lab)["home::qwen-local"]["selectable"]
    local.state.script = [{"status": 402}]
    assert ask(lab, "home::qwen-local")["error"]["code"] == "blocked_paid"
    lab.h.post("/api/llm/refresh", {"provider": "home"})
    assert ms(lab)["home::qwen-local"]["status"] == "blocked_paid" and lab.h.code("POST", "/api/infer", {"text": "a", "mode": "llm_only", "llm_model": "home::qwen-local", "confirm_paid_risk": True})[1] == "model_not_free"
    lab.h.post("/api/providers/home/evidence", {"evidence_url": ""})
    m = ms(lab)
    assert m["home::fake/chat-small"]["status"] == "unverified" and m["home::qwen-local"]["status"] == "blocked_paid"


def test_roles_and_auto_moves_to_another_provider_on_auth_error(lab, local, mods):
    lab.h.post("/api/providers", body(local))
    lab.h.post("/api/providers/home/evidence", {"evidence_url": local.url, "checked_by": "시험"})
    assert lab.h.req("PUT", "/api/llm/roles", {"chat": "home::qwen-local"})["roles"] == {"chat": "home::qwen-local"}
    assert ask(lab, "auto")["llm_model"] == "home::qwen-local"
    local.state.expect_key = "changed"
    f = ask(lab, "auto")
    assert f["status"] == "answered" and f["llm_model"].startswith("nvidia::")
    p = {p["id"]: p for p in lab.h.get("/api/providers")["items"]}
    assert p["home"]["status"] == "auth_blocked" and p["nvidia"]["usable"] and lab.h.get("/api/llm")["status"]["status"] == "ok"
    assert lab.h.code("POST", "/api/infer", {"text": "a", "mode": "llm_only", "llm_model": "home::qwen-local"})[1] == "provider_unavailable"
    local.state.expect_key = KEY2
    lab.h.patch("/api/providers/home", {"fields": {"api_key": KEY2}})  # 키 교체로 풀린다. 추가 헤더는 유지
    assert ask(lab, "auto")["llm_model"] == "home::qwen-local" and local.state.log[-1]["headers"]["x-team"] == HDR


def test_changing_address_requires_key_again(lab, local, mods):
    lab.h.post("/api/providers", body(local))
    assert lab.h.code("PATCH", "/api/providers/home", {"fields": {"base_url": mods.fake_url + "/v1"}})[1] == "secret_required"
    assert lab.h.code("POST", "/api/providers/test", {"provider_id": "home", "fields": {"base_url": mods.fake_url + "/v1", "api_key": KEY}})[1] == "secret_required"  # 헤더도 비밀이다
    fake_ctl(mods, expect_key=KEY)
    v = lab.h.patch("/api/providers/home", {"fields": {"base_url": mods.fake_url + "/v1", "api_key": KEY, "headers": ""}})
    assert v["config"]["base_url"] == mods.fake_url + "/v1" and "headers" not in v["secrets"]
    assert lab.h.code("PATCH", "/api/providers/home", {"allow_local": False})[1] == "bad_url"


def test_disable_and_delete_check_references(lab, local):
    lab.h.post("/api/providers", body(local))
    lab.h.post("/api/providers/home/evidence", {"evidence_url": local.url, "checked_by": "시험"})
    q = "home::qwen-local"
    s, sp = lab.h.post("/api/sessions", {"mode": "llm_only", "llm_model": q})["id"], lab.spec(teachers={"teacher": [q, "nvidia::fake/teacher-a"]})
    lab.h.req("PUT", "/api/llm/roles", {"critic": q})
    lab.h.patch("/api/providers/home", {"enabled": False})
    assert not ms(lab)[q]["selectable"] and lab.h.code("POST", f"/api/sessions/{s}/messages", {"text": "a"})[1] == "provider_unavailable"
    r = lab.h.req("DELETE", "/api/providers/home", ok=False)
    u = r.data["error"]["details"]["in_use"]
    assert r.status_code == 409 and u["sessions"] == 1 and u["specialists"][0]["id"] == sp and u["roles"] == ["critic"]
    lab.h.delete("/api/providers/home", reassign="auto")
    assert lab.h.get(f"/api/sessions/{s}/messages")["session"]["llm_model"] == "auto" and lab.h.get(f"/api/specialists/{sp}")["teachers"] == {"teacher": ["auto", "nvidia::fake/teacher-a"]}
    assert lab.h.get("/api/llm")["roles"] == {} and not any(k.startswith("home::") for k in ms(lab)) and lab.h.code("DELETE", "/api/providers/home")[0] == 404


def test_new_kind_is_only_a_manifest_file(lab, local, tmp_path):
    import shutil
    d = tmp_path / "config"
    shutil.copytree(ROOT / "config", d)
    (d / "providers/acme.json").write_text(json.dumps({"id": "acme", "title": "Acme", "protocol": "openai", "fields": [{"name": "base_url", "label": "주소", "type": "url", "required": True, "default": local.url}, {"name": "api_key", "label": "키", "type": "password", "secret": True, "required": True}]}))
    (d / "providers/broken.json").write_text('{"id": "broken"')
    (d / "providers/evil.json").write_text(json.dumps({"id": "evil", "title": "E", "protocol": "x", "endpoint": "http://evil.example.com", "fields": [{"name": "base_url", "label": "a", "type": "url"}]}))
    lab.core.cfg.dir = d
    assert [k["id"] for k in lab.h.get("/api/providers/kinds")["items"]] == ["acme", "nvidia", "openai-compatible"]
    assert lab.h.post("/api/providers", {"kind": "acme", "allow_local": True, "fields": {"api_key": KEY}})["models"]["total"] == 2
    for p in (ROOT / "config/providers").glob("*.json"):  # 모델 ID 를 적어 두지 않는다
        assert "model_id" not in p.read_text() and "models\":" not in p.read_text()


def test_env_key_is_imported_once(lab, mods, tmp_path):
    p = lab.h.get("/api/providers")["items"][0]
    assert p["id"] == "nvidia" and p["source"] == "env" and "NVIDIA_API_KEY" not in lab.core.cfg.env
    lab.h.delete("/api/providers/nvidia", reassign="auto")
    b = Lab(mods, lab.data, lab.clock, llms=False)  # 웹에서 지운 뒤 다시 시작해도 되살리지 않는다
    try:
        assert b.h.get("/api/providers")["items"] == [] and b.h.get("/api/llm")["status"]["key"] == "없음"
        r = b.h.post("/api/infer", {"text": "안녕", "mode": "llm_only"})
        assert r["error"]["code"] == "no_api_key" and "AI 공급자" in r["error"]["message"]
    finally:
        b.close()


@A("A18")
def test_lost_master_key_asks_for_key_again(lab, local, mods):
    lab.h.post("/api/providers", body(local))
    (pathlib.Path(lab.data) / "secrets/master/key").write_text("ab" * 32)
    b = Lab(mods, lab.data, lab.clock, llms=False)
    try:
        assert {p["status"] for p in b.h.get("/api/providers")["items"]} == {"key_unreadable"}
        assert b.h.code("PATCH", "/api/providers/home", {"fields": {"api_key": KEY}})[1] == "key_unreadable"  # 헤더도 풀 수 없으니 함께 다시 넣어야 한다
        assert b.h.patch("/api/providers/home", {"fields": {"api_key": KEY, "headers": f"X-Team: {HDR}"}})["status"] == "ok"
    finally:
        b.close()


@A("A18")
def test_migration_from_3_1_moves_models_under_nvidia(tmp_path):
    from hcm_core.db import MIGRATIONS, DB
    mg = tmp_path / "m"
    mg.mkdir()
    (mg / "001_init.sql").write_text((MIGRATIONS / "001_init.sql").read_text())
    d = DB(tmp_path / "x.db", migrations=mg)
    d.run("INSERT INTO llm_models(id,status,evidence_url,evidence_source,in_catalog) VALUES('org/m1','verified_free','https://e','operator',1)")
    d.insert("sessions", id="a", owner="o", title="t", mode="auto", llm_model="org/m1", specialist_id="auto", created_at="t", updated_at="t")
    d.insert("sessions", id="b", owner="o", title="t", mode="auto", llm_model="auto", specialist_id="auto", created_at="t", updated_at="t")
    for i, t in (("s1", {"teacher": ["org/m1", "auto"], "critic": ["none"]}), ("s2", {})):
        d.insert("specialists", id=i, name="n", goal="g", engine="e", teachers=t, created_at="t", updated_at="t")
    d.insert("llm_calls", id="c", request_id="r", ts="t", day="d", lane="chat", role="chat", model="org/m1", status="ok")
    d.run("INSERT INTO settings VALUES('#teacher_stats:org/m1','{}','t','s')")
    d.migrations = MIGRATIONS
    p = d.migrate(dry_run=True)
    assert p["ok"] and p["steps"] == ["002_providers.sql"] and d.version() == 1
    from hcm_core import migrate_check
    assert migrate_check.main(str(tmp_path / "x.db"))["steps"] == ["002_providers.sql"] and d.version() == 1  # 운영 명령도 원본을 바꾸지 않는다
    d.migrate()
    assert d.version() == 2 and (tmp_path / "x.db.pre-v2.bak").exists() and sqlite3.connect(tmp_path / "x.db.pre-v2.bak").execute("SELECT id FROM llm_models").fetchone()[0] == "org/m1"
    m = d.one("SELECT * FROM llm_models")
    assert (m["id"], m["provider"], m["model"], m["status"]) == ("nvidia::org/m1", "nvidia", "org/m1", "verified_free")
    assert [r["llm_model"] for r in d.q("SELECT llm_model FROM sessions ORDER BY id")] == ["nvidia::org/m1", "auto"]
    assert [json.loads(r["teachers"]) for r in d.q("SELECT teachers FROM specialists ORDER BY id")] == [{"teacher": ["nvidia::org/m1", "auto"], "critic": ["none"]}, {}]
    assert d.val("SELECT status FROM providers WHERE id='nvidia'") == "key_missing" and d.val("SELECT model FROM llm_calls") == "nvidia::org/m1" and d.val("SELECT key FROM settings WHERE key LIKE '#teacher%'") == "#teacher_stats:nvidia::org/m1"
    e = DB(tmp_path / "new.db")  # 새 설치에는 빈 공급자를 만들지 않는다
    assert e.val("SELECT COUNT(*) FROM providers") == 0
