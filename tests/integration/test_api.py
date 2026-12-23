"""웹 API·OpenAI 호환·MCP·권한·대화 (A05, A06, A07, A16, A17, A19, A21, A25, A26, A37)."""
import asyncio
import json
import threading
import time

import httpx
import pytest
from conftest_int import ADMIN, OBJ, Http, Lab, fake_ctl, fake_log

A = pytest.mark.a


def finish(lab, run, h=None):
    return (h or lab.h).sse(f"/api/runs/{run['run_id']}/events")


@A("A05")
def test_chat_streaming_and_session_isolation(lab, mods):
    a = lab.h.post("/api/sessions", {"mode": "llm_only", "llm_model": "fake/teacher-a"})
    b = lab.h.post("/api/sessions", {"mode": "llm_only", "llm_model": "fake/teacher-b"})
    ra, rb = (lab.h.post(f"/api/sessions/{x['id']}/messages", {"text": "안녕 하세요"}) for x in (a, b))
    ea, eb = finish(lab, ra), finish(lab, rb)
    for e, m in ((ea, "fake/teacher-a"), (eb, "fake/teacher-b")):
        f = e[-1]
        assert f["llm_model"] == "nvidia::" + m and m in f["content"] and "".join(x["t"] for x in e if x["e"] == "token") == f["content"] and f["llm_calls"] == 1 and f["route"] == "llm_only"
    ms = lab.h.get(f"/api/sessions/{a['id']}/messages")["items"]
    assert [m["role"] for m in ms] == ["user", "assistant"] and ms[1]["meta"]["route"] == "llm_only" and ms[1]["status"] == "done"
    lab.h.patch(f"/api/sessions/{a['id']}", {"llm_model": "fake/chat-small"})
    assert lab.h.get(f"/api/sessions/{b['id']}/messages")["session"]["llm_model"] == "nvidia::fake/teacher-b"
    tail = lab.h.sse(f"/api/runs/{ra['run_id']}/events", cursor=len(ea) - 1)
    assert len(tail) == 1 and tail[0]["e"] == "final"  # 끊긴 화면은 cursor 로 이어 받는다


@A("A05")
def test_cancel_one_chat_does_not_touch_other(lab, mods):
    fake_ctl(mods, default={"token_delay": 0.15, "text": "하나 둘 셋 넷 다섯 여섯 일곱 여덟 아홉 열 " * 3})
    s = [lab.h.post("/api/sessions", {"mode": "llm_only"})["id"] for _ in range(2)]
    r = [lab.h.post(f"/api/sessions/{x}/messages", {"text": "세어 줘"}) for x in s]
    assert lab.h.code("POST", f"/api/sessions/{s[0]}/messages", {"text": "또"}) == (409, "busy")
    time.sleep(0.6)
    assert lab.h.post(f"/api/runs/{r[0]['run_id']}/cancel")["cancelled"]
    x, y = finish(lab, r[0])[-1], finish(lab, r[1])[-1]
    assert x["status"] == "cancelled" and y["status"] == "answered"
    assert lab.h.get(f"/api/sessions/{s[0]}/messages")["items"][-1]["status"] == "cancelled"


@A("A05", "A04")
def test_stream_interruption_shows_partial_and_needs_explicit_retry(lab, mods):
    fake_ctl(mods, script=[{"drop_after": 2}])
    s = lab.h.post("/api/sessions", {"mode": "llm_only"})["id"]
    f = finish(lab, lab.h.post(f"/api/sessions/{s}/messages", {"text": "긴 답을 줘 부탁해"}))[-1]
    assert f["error"]["code"] == "stream_interrupted" and f["partial"] and f["content"] and len(fake_log(mods)) == 1
    assert lab.h.get(f"/api/sessions/{s}/messages")["items"][-1]["status"] == "partial"
    assert finish(lab, lab.h.post(f"/api/sessions/{s}/messages", {"text": "다시"}))[-1]["status"] == "answered"


@A("A05")
def test_retry_events_are_visible(lab, mods):
    lab.h.patch("/api/settings", {"retry.subsequent_503_seconds": 0.1})
    fake_ctl(mods, script=[{"status": 503}, {"status": 503}])
    s = lab.h.post("/api/sessions", {"mode": "llm_only"})["id"]
    e = finish(lab, lab.h.post(f"/api/sessions/{s}/messages", {"text": "안녕"}))
    w = [x["event"] for x in e if x["e"] == "llm" and x["event"]["e"] == "wait"]
    assert [x["seconds"] for x in w] == [0, 0.1] and all(x["until"] for x in w)


@A("A05")
@pytest.mark.parametrize("b,code", [({"specialist_id": "none", "llm_model": "none"}, "no_model"), ({"mode": "structure_only", "specialist_id": "none"}, "bad_combination"), ({"mode": "hybrid", "llm_model": "none"}, "bad_combination"), ({"mode": "x"}, "bad_mode"), ({"checkpoint_id": "ckpt_x"}, "bad_combination"),
                                    ({"mode": "llm_only", "llm_model": "fake/paid-model"}, "model_not_free")])
def test_invalid_combinations_are_refused_before_sending(lab, b, code):
    assert lab.h.code("POST", "/api/sessions", b)[1] == code


@A("A08")
def test_structure_only_works_with_llm_module_down(lab):
    lab.core.llm.svc.base = "http://127.0.0.1:9"
    ctx = {"fact_text": ["edge(가, 나).", "edge(나, 다)."], "rules": ["r(X,Y) :- edge(X,Y).", "r(X,Z) :- edge(X,Y), r(Y,Z)."]}
    r = lab.h.post("/api/infer", {"text": "r(가, X)?", "context": ctx, "mode": "structure_only"})
    assert r["content"] == "나, 다" and r["llm_calls"] == 0 and r["structure"]["network_blocked"] is True
    r = lab.h.post("/api/infer", {"text": "오늘 어때?"})
    assert r["abstained"] and any("LLM 사용 불가" in w for w in r["why"])
    assert lab.h.get("/api/llm")["status"]["status"] == "degraded"


@A("A08")
def test_learning_module_process_blocks_network(mods):
    h = httpx.get(f"http://127.0.0.1:{mods.p['l11']}/health", trust_env=False).json()
    assert h["network_guard"]["on"] and h["counters"]["llm_calls"] == 0
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-c", "from hcm_common import netguard; netguard.install()\nimport socket,subprocess\nfor f in (lambda: socket.create_connection(('127.0.0.1', 9)), lambda: socket.getaddrinfo('x.example', 80), lambda: subprocess.run(['id'])):\n  try: f(); print('open')\n  except PermissionError: print('blocked')"], capture_output=True, text=True, env=mods.env())
    assert r.stdout.split() == ["blocked"] * 3


def test_hybrid_translates_solves_and_verifies(lab, mods):
    s = lab.spec(objectives=OBJ("task:gcd"))
    lab.learn(s)
    r = lab.h.post("/api/infer", {"text": "84 하고 36 을 둘 다 나누는 가장 큰 공통 수", "mode": "hybrid", "specialist_id": s})
    assert r["route"] == "hybrid" and r["structure"]["value"] == 12 and "12" in r["content"] and r["proof"] and r["llm_calls"] == 2
    assert [x["step"] for x in r["steps"]] == ["to_dsl", "verbalize"] and r["steps"][1]["verified"]
    fake_ctl(mods, script=[{"text": '{"query":{"kind":"call","expr":"gcd(84, 36)"}}'}, {"text": "답은 13 입니다"}])
    r = lab.h.post("/api/infer", {"text": "84 하고 36 을 둘 다 나누는 가장 큰 공통 수", "mode": "hybrid", "specialist_id": s})
    assert r["content"] == "12" and not r["steps"][1]["verified"]  # LLM 이 값을 바꾸면 증명된 값을 쓴다
    r = lab.h.post("/api/infer", {"text": "시를 써 줘", "mode": "hybrid", "specialist_id": s})
    assert r["route"] == "hybrid:llm_fallback" and r["unverified"]


def test_compare_mode(lab):
    r = lab.h.post("/api/infer", {"text": "3+4*2 계산", "mode": "compare"})
    assert r["compare"]["structure"]["content"] == "11" and r["compare"]["structure"]["llm_calls"] == 0 and r["compare"]["llm"]["llm_calls"] == 1 and r["route"] == "compare"


@A("A06")
def test_openai_api(lab):
    h = lab.h
    ms = h.get("/v1/models")["data"]
    assert ms[0]["id"] == "hcm-auto" and any(m["id"].startswith("llm:nvidia::fake/") for m in ms) and not any("paid" in m["id"] for m in ms)
    r = h.post("/v1/chat/completions", {"model": "hcm-auto", "messages": [{"role": "user", "content": "12*12 계산"}], "presence_penalty": 0.5})
    assert r["choices"][0]["message"]["content"] == "144" and r["hcm"]["llm_calls"] == 0 and r["hcm"]["ignored_parameters"] == ["presence_penalty"] and r["usage"]["total_tokens"] == 0
    r = h.post("/v1/chat/completions", {"model": "llm:fake/chat-small", "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "안녕"}]})
    assert "안녕" in r["choices"][0]["message"]["content"] and r["usage"]["total_tokens"] > 0
    e = h.sse_post("/v1/chat/completions", {"model": "llm:fake/chat-small", "stream": True, "stream_options": {"include_usage": True}, "messages": [{"role": "user", "content": "하나 둘 셋"}]})
    assert e[-1] == "[DONE]" and "하나" in "".join(json.loads(x)["choices"][0]["delta"].get("content", "") for x in e[:-1]) and json.loads(e[-2])["usage"]["total_tokens"] > 0
    assert h.code("POST", "/v1/chat/completions", {"model": "nope", "messages": [{"role": "user", "content": "x"}]}) == (404, "model_not_found")
    assert h.code("POST", "/v1/chat/completions", {"model": "hcm-auto", "tools": [{}], "messages": [{"role": "user", "content": "x"}]}) == (400, "unsupported_parameter")
    assert Http(lab.url, "bad").code("GET", "/v1/models")[0] == 401


def mcp(lab, token, calls, mode="auto"):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=60, trust_env=False) as hc:
            async with Client(streamable_http_client(lab.url + "/mcp", http_client=hc), mode=mode) as c:
                tools = (await c.list_tools()).tools
                out = []
                for n, a in calls:
                    r = await c.call_tool(n, a)
                    t = r.content[0].text if r.content else ""
                    out.append((bool(r.is_error), r.structured_content if r.structured_content is not None else t, t))
                return tools, out
    return asyncio.run(go())


@A("A06", "A37")
@pytest.mark.parametrize("mode", ["auto", "legacy"])
def test_mcp_real_client(lab, mode):
    s = lab.spec(objectives=OBJ("task:gcd"))
    tools, out = mcp(lab, ADMIN, [("hcm_infer", {"text": "2+3 계산"}), ("hcm_start_learning", {"specialist_id": s, "once": True}), ("hcm_list_specialists", {}), ("hcm_health_check", {}), ("hcm_verify", {"kind": "identity", "body": {"equation": "(a+b)^2 = a^2+b^2"}}), ("hcm_get_model_info", {"model_id": "sp_nope"})], mode)
    names = {t.name for t in tools}
    need = """hcm_infer hcm_learn hcm_verify hcm_search_knowledge hcm_search_experience hcm_execute_skill hcm_list_models hcm_get_model_info hcm_select_llm hcm_select_learning_model hcm_compare_models hcm_get_learning_status hcm_create_snapshot
      hcm_restore_snapshot hcm_get_statistics hcm_health_check hcm_start_learning hcm_pause_learning hcm_cancel_job hcm_list_specialists hcm_get_learning_progress hcm_get_model_size hcm_get_curriculum hcm_get_learning_history hcm_get_model_metrics hcm_get_model_growth
      hcm_get_resource_usage hcm_get_api_statistics hcm_compare_specialists hcm_get_storage_usage hcm_export_model_report hcm_export_specialist hcm_preview_import hcm_import_specialist hcm_branch_specialist hcm_diff_specialists hcm_preview_merge hcm_merge_specialists
      hcm_get_lineage hcm_list_restore_points hcm_preview_restore hcm_restore_specialist hcm_compare_revisions""".split()
    assert not set(need) - names, set(need) - names
    assert out[0][1]["content"] == "5" and out[1][1]["job_id"].startswith("job_") and out[2][1]["total"] == 3 and out[3][1]["core"]["status"] == "ok" and out[4][1]["evidence"]["verdict"] == "fail"
    assert out[5][0] and "not_found" in out[5][2]


@A("A06", "A19")
def test_mcp_roles_and_scoped_selection(lab):
    ro, u = lab.key("readonly"), lab.key("user")
    d = lab.core.default_specialist()
    _, out = mcp(lab, ro.token, [("hcm_infer", {"text": "1+1"}), ("hcm_list_specialists", {})])
    assert out[0][0] and "forbidden" in out[0][2] and not out[1][0]
    other = next(x["id"] for x in lab.h.get("/api/specialists")["items"] if x["id"] != d)
    _, out = mcp(lab, u.token, [("hcm_select_learning_model", {"specialist_id": other}), ("hcm_infer", {"text": "1+1", "mode": "structure_only"}), ("hcm_select_learning_model", {"specialist_id": other, "set_global_default": True}), ("hcm_create_specialist", {"name": "x", "goal": "정렬"})], "legacy")
    assert out[1][1]["specialist_id"] == other and out[2][0] and out[3][0] and lab.core.default_specialist() == d
    assert httpx.post(lab.url + "/mcp", json={}, trust_env=False).status_code == 401


@A("A06")
def test_mcp_stdio_adapter(lab):
    import os
    import sys

    from dev_stack import ROOT
    from mcp import Client, StdioServerParameters

    async def go():
        p = StdioServerParameters(command=sys.executable, args=[str(ROOT / "scripts/hcm_mcp_stdio.py")], env={**os.environ, "HCM_URL": lab.url, "HCM_TOKEN": ADMIN})
        async with Client(p) as c:
            t = (await c.list_tools()).tools
            r = await c.call_tool("hcm_infer", {"text": "6*7 계산"})
            return t, r
    t, r = asyncio.run(go())
    assert len(t) > 40 and "42" in r.content[0].text


@A("A19")
def test_roles_and_tokens(lab):
    u, ro, no = lab.key("user"), lab.key("readonly"), Http(lab.url, None)
    assert no.code("GET", "/api/me")[0] == 401 and Http(lab.url, "x" * 40).code("GET", "/api/specialists")[0] == 401
    assert ro.get("/api/me")["role"] == "readonly" and ro.code("POST", "/api/sessions", {})[0] == 403 and ro.code("POST", "/api/infer", {"text": "1+1"})[0] == 403
    for m, p in (("POST", "/api/specialists"), ("PATCH", "/api/settings"), ("POST", "/api/keys"), ("GET", "/api/audit"), ("POST", "/api/backups"), ("POST", "/api/merge"), ("POST", "/api/datasets"), ("POST", "/api/modules"), ("POST", "/api/llm/evidence")):
        assert u.code(m, p, {} if m != "GET" else None)[0] == 403, p
    sid = lab.h.post("/api/sessions", {})["id"]
    assert u.code("GET", f"/api/sessions/{sid}/messages")[0] == 404  # 남의 대화는 존재도 알려 주지 않는다
    raw = json.dumps(lab.core.db.q("SELECT * FROM api_keys")) + json.dumps(lab.core.db.q("SELECT * FROM audit"))
    assert u.token not in raw and ADMIN not in raw
    k = next(x for x in lab.h.get("/api/keys")["items"] if x["role"] == "user")
    lab.h.delete(f"/api/keys/{k['id']}")
    assert u.code("GET", "/api/me")[0] == 401


@A("A19")
def test_internal_api_needs_internal_token(lab, mods):
    assert lab.h.code("POST", "/internal/lease", {"owner": "x"})[0] == 401
    for p in ("l10", "l11", "sandbox", "engines", "llm"):
        assert httpx.get(f"http://127.0.0.1:{mods.p[p]}/capabilities", trust_env=False).status_code == 401


@A("A19")
def test_ssrf_and_module_url_rules(lab):
    b = {"id": "e1", "title": "외부", "operations": ["x"], "license": "MIT"}
    c = lambda u, **k: lab.h.code("POST", "/api/engines", {**b, "url": u, **k})[1]
    assert c("http://169.254.169.254/latest") == "host_not_allowed" and c("file:///etc/passwd") == "bad_url" and c("http://user:pw@h/") == "bad_url"
    lab.core.cfg.env["HCM_ENGINE_ALLOWED_HOSTS"] = "127.0.0.1,169.254.169.254"
    assert c("http://127.0.0.1:1") == "private_address" and c("http://169.254.169.254/") == "host_not_allowed"
    assert lab.h.post("/api/engines", {**b, "url": "http://127.0.0.1:1", "allow_private": "127.0.0.1"})["status"] == "unavailable"
    m = lab.h.get("/api/modules")["items"][0]["manifest"]
    assert lab.h.code("POST", "/api/modules", {"manifest": {**m, "id": "zz"}, "url": "http://evil.example.com"})[1] == "bad_url"


@A("A19")
def test_secrets_are_redacted_everywhere(lab, mods):
    s = lab.h.post("/api/sessions", {"mode": "llm_only"})["id"]
    finish(lab, lab.h.post(f"/api/sessions/{s}/messages", {"text": "내 키는 nvapi-SECRETSECRET123456 이고 password=supersecret1"}))
    assert "SECRETSECRET" not in str(fake_log(mods)) and "supersecret1" not in str(fake_log(mods))
    lab.core.event("x", "Bearer abcdefghijklmnop123")
    assert "abcdefghijklmnop123" not in str(lab.h.get("/api/events"))
    import os
    logs = "".join(open(os.path.join(mods.data, f), errors="replace").read() for f in os.listdir(mods.data) if f.endswith(".log"))
    assert "nvapi-fake-test-key" not in logs and mods.internal not in logs


@A("A19")
def test_bind_rules(caplog):
    """23 C17: TLS 없이 외부로 열면 경고만 한다. 인증은 여전히 필수다."""
    from hcm_core.config import check_bind
    ok = {"HCM_ADMIN_TOKEN": "x" * 32}
    for e in ({"HCM_BIND": "127.0.0.1"}, {"HCM_BIND": "localhost"}, {"HCM_BIND": "0.0.0.0", "HCM_TLS_TERMINATED_UPSTREAM": "true"}, {"HCM_BIND": "10.0.0.5", "HCM_TLS_CERT": "a", "HCM_TLS_KEY": "b"}):
        check_bind({**ok, **e})
    assert not caplog.records
    for e in ({}, {"HCM_BIND": "0.0.0.0"}, {"HCM_BIND": "10.0.0.5", "HCM_TLS_CERT": "a"}):
        caplog.clear()
        check_bind({**ok, **e})
        assert len(caplog.records) == 1 and "TLS 없이 외부 주소로 열림" in caplog.text and ok["HCM_ADMIN_TOKEN"] not in caplog.text
    for bad in ({**ok, "HCM_AUTH_DISABLED": "true"}, {"HCM_ADMIN_TOKEN": "short"}, {}):
        with pytest.raises(SystemExit):
            check_bind(bad)


@A("A19")
def test_rate_limit_and_body_limit(lab):
    lab.h.patch("/api/settings", {"limits.requests_per_minute": 40})
    u = lab.key("user")
    assert 429 in [u.code("GET", "/api/me")[0] for _ in range(60)]
    lab.h.patch("/api/settings", {"limits.requests_per_minute": 6000})
    assert lab.h.c.post("/api/infer", content=b"x" * (17 << 20), headers={"Content-Type": "application/json"}).status_code == 413


@A("A19", "A13")
def test_user_facts_are_private_and_need_consent(lab):
    d, u, v = lab.spec(), lab.key("user"), lab.key("user")
    assert u.code("POST", f"/api/specialists/{d}/teach", {"text": "city(me, seoul)."})[1] == "consent_required"
    r = u.post(f"/api/specialists/{d}/teach", {"text": "city(me, seoul).", "consent": True})
    assert r["status"] == "candidate"
    q = {"text": "city(me, X)?", "specialist_id": d, "mode": "structure_only"}
    assert u.post("/api/infer", q)["status"] == "abstain"  # 미검증 사실은 추론에 쓰지 않는다
    lab.h.post(f"/api/specialists/{d}/records/{r['id']}/decide", {"approve": True})
    assert u.post("/api/infer", q)["content"] == "seoul" and v.post("/api/infer", q)["status"] == "abstain"
    assert not v.get(f"/api/specialists/{d}/records", kind="fact")["items"]
    assert v.code("DELETE", f"/api/specialists/{d}/records/{r['id']}")[0] == 403
    u.delete(f"/api/specialists/{d}/records/{r['id']}", erase=True)
    assert u.post("/api/infer", q)["status"] == "abstain"


@A("A07")
def test_module_versions_register_switch_rollback(lab):
    ms = {m["id"]: m for m in lab.h.get("/api/modules")["items"]}
    assert ms["learning-hcm-1.0.0"]["status"] == "active" and ms["learning-hcm-1.1.0"]["status"] == "approved"
    a, b = lab.spec("일", engine="learning-hcm-1.0.0"), lab.spec("이", engine="learning-hcm-1.1.0")
    w = {"rules": ["r(X,Y) :- e(X,Y)."], "fact_text": ["e(a,b)."]}
    for s, v in ((a, "1.0.0"), (b, "1.1.0")):  # 두 버전 동시 실행
        assert lab.h.post("/api/infer", {"text": "r(a, X)?", "context": w, "specialist_id": s, "mode": "structure_only"})["structure"]["engine_version"] == v
    lab.h.post("/api/modules/learning-hcm-1.1.0/activate")
    c = lab.spec("삼")
    assert lab.h.get(f"/api/specialists/{c}")["engine"] == "learning-hcm-1.1.0" and lab.h.get(f"/api/specialists/{a}")["engine"] == "learning-hcm-1.0.0"
    lab.h.post("/api/module-rollback", {})
    assert lab.core.registry.active() == "learning-hcm-1.0.0"
    m = {**ms["learning-hcm-1.1.0"]["manifest"], "id": "learning-hcm-new"}
    assert lab.h.post("/api/modules", {"manifest": m, "url": ms["learning-hcm-1.1.0"]["url"]})["status"] == "registered"
    assert lab.h.code("POST", "/api/modules/learning-hcm-new/activate")[1] == "not_approved" and lab.h.code("POST", "/api/modules/learning-hcm-new/approve")[1] == "not_verified"
    assert lab.h.post("/api/modules/learning-hcm-new/check")["ok"]
    x = lab.h.post("/api/modules/learning-hcm-new/experiment")["results"]
    assert x["learning-hcm-new"]["rule_wide"]["correct"] > x["learning-hcm-1.0.0"]["rule_wide"]["correct"]
    lab.h.post("/api/modules/learning-hcm-new/approve"), lab.h.post("/api/modules/learning-hcm-new/activate")
    assert lab.h.code("POST", "/api/modules/learning-hcm-1.0.0/remove")[1] == "in_use"
    assert lab.h.code("POST", "/api/modules", {"manifest": {"id": "x"}, "url": "http://a:1"})[1] == "bad_manifest"
    lab.h.patch(f"/api/specialists/{a}", {"engine": "learning-hcm-1.1.0"})
    assert any(k["reason"] == "before_engine_change" for k in lab.h.get(f"/api/specialists/{a}/checkpoints")["checkpoints"]) or lab.core.store.spec(a)["engine"] == "learning-hcm-1.1.0"


@A("A16")
def test_compute_detect_force_and_fallback(lab):
    c = lab.h.get("/api/compute")
    assert c["cpu"]["logical_cores"] >= 1 and c["ram_bytes"] and not c["gpu"]["available"] and c["gpu"]["reason"]
    assert lab.h.code("POST", "/api/compute/check", {"task": "learning", "device": "gpu"}) == (409, "device_unsupported")
    assert lab.h.code("POST", "/api/compute/check", {"task": "similarity", "device": "gpu"}) == (409, "device_unavailable")
    assert lab.h.post("/api/compute/check", {"task": "similarity", "device": "auto"})["device"] == "cpu"
    assert c["recommendations"]["similarity"]["fallback"] and "GPU" in c["recommendations"]["similarity"]["reason"]
    r = lab.job("/api/compute/benchmark")["result"]["runs"]
    ok = [x for x in r if x["status"] == "ok"]
    assert {x["detail"].get("module") for x in ok} >= {"learning-hcm-1.0.0", "learning-hcm-1.1.0"} and all(x["latency_ms"] > 0 for x in ok) and {x["device"] for x in r if x["status"] == "unavailable"} == {"gpu", "hybrid"}
    assert lab.h.code("POST", "/api/specialists", {"name": "g", "goal": "정렬", "device": "gpu"})[1] == "device_unsupported"


@A("A16")
def test_hybrid_split_and_oom_fallback_logic(lab, mods):
    """GPU 대역: 같은 계약의 CPU 구현을 GPU 자리에 놓고 분할·합치기·실패 대체 경로만 확인한다. 실제 GPU 검증이 아니다."""
    from hcm_core.clients import Service
    c = lab.core.compute
    c.gpu_svc = Service(f"http://127.0.0.1:{mods.p['engines']}", mods.internal, "대역")
    q = {"bench": {"n": 400, "d": 16, "q": 3, "seed": 2}, "k": 5}
    a, b = c.similarity(q, "cpu"), c.similarity(q, "hybrid")
    assert a["top"] == b["top"] and b["split"] == {"cpu": 100, "gpu": 300}
    c.record("similarity", "gpu", "ok", 0.001, None, 1.0), c.record("similarity", "cpu", "ok", 5.0, None, 1.0)
    assert c.recommend("similarity")["device"] == "gpu"
    real = c.gpu_svc.post
    c.gpu_svc.post = lambda *x, **k: (_ for _ in ()).throw(__import__("hcm_common.errors", fromlist=["HcmError"]).HcmError("gpu_oom", "메모리 부족", 507))
    assert c.similarity(q, "auto")["fallback"] == "gpu_oom"
    with pytest.raises(Exception):
        c.similarity(q, "gpu")
    c.gpu_svc.post = real


@A("A25")
def test_collab_dag_partial_failure_types_and_limits(lab):
    a, b = lab.spec("수학", objectives=OBJ("task:gcd"), engine="learning-hcm-1.1.0"), lab.spec("정렬", objectives=OBJ("task:sort_asc"), engine="learning-hcm-1.1.0")
    lab.learn(a), lab.learn(b)
    n = [{"id": "g", "kind": "infer", "text": "gcd(84, 36) 계산", "output_type": "number"}, {"id": "s", "kind": "infer", "text": "sort_asc([{{g}}, 3, 7]) 계산"}, {"id": "v", "kind": "engine", "op": "image.generate", "params": {"text": "{{g}}"}}, {"id": "z", "kind": "infer", "text": "{{v}}"}]
    r = lab.job("/api/collab", {"nodes": n})["result"]
    x = r["results"]
    assert r["status"] == "partial" and x["s"]["text"] == "[3, 7, 12]" and x["g"]["specialist_id"] == a and x["s"]["specialist_id"] == b and x["s"]["proof"] and x["s"]["revision"]
    assert x["v"]["status"] == "blocked" and x["v"]["reason"] == "engine_unavailable" and x["z"]["reason"] == "dependency_failed" and r["recheck"]["s"]["agree"] in (True, None)
    c = lambda nodes: lab.h.code("POST", "/api/collab/check", {"nodes": nodes})[1]
    I = lambda i, **k: {"id": i, "kind": "infer", "text": "1+1", **k}
    assert c([I("a", depends_on=["b"]), I("b", depends_on=["a"])]) == "dag_cycle" and c([I("a"), I("a")]) == "bad_dag" and c([I(f"n{i}") for i in range(20)]) == "bad_dag"
    assert c([I(f"n{i}", depends_on=[f"n{i-1}"] if i else []) for i in range(9)]) == "dag_too_deep" and c([I("a"), {"id": "b", "kind": "engine", "op": "image.analyze", "input": "a"}]) == "type_mismatch"
    lab.h.patch(f"/api/specialists/{b}", {"sharing": "none"})
    r = lab.job("/api/collab", {"nodes": [{"id": "s", "kind": "infer", "text": "sort_asc([2,1]) 계산", "allow_llm": False}]})
    assert r["status"] == "failed"  # AUTO 는 공유 금지 모델을 쓰지 않는다
    r = lab.job("/api/collab", {"nodes": [{"id": "s", "kind": "infer", "text": "sort_asc([2,1]) 계산", "specialist_id": b}]})["result"]
    assert r["results"]["s"]["text"] == "[1, 2]"


@A("A25")
def test_collab_text_decomposition(lab):
    s = lab.spec("수학", objectives=OBJ("task:gcd"))
    lab.learn(s)
    r = lab.job("/api/collab", {"text": "gcd(84, 36) 계산 → gcd(그 결과, 18) 계산"})["result"]
    assert r["how"] == "규칙 분해" and r["final"]["n2"] == "6" and r["llm_calls"] == 0
    r = lab.job("/api/collab", {"text": "두 수로 뭔가 해 줘"})["result"]
    assert r["how"].startswith("LLM 분해") and r["final"]["b"] == "6"


@A("A26")
def test_event_stream_reconnects_with_cursor(lab):
    s = lab.spec(objectives=OBJ("task:gcd"))
    lab.learn(s)
    ev = lab.h.get("/api/events", specialist_id=s, limit=1000)["items"]
    seqs = [e["seq"] for e in ev]
    assert seqs == sorted(seqs) and {"job.step", "learning.commit", "job.completed"} <= {e["type"] for e in ev}
    got = []

    def read(after, n):
        with lab.h.c.stream("GET", "/api/events/stream", params={"specialist_id": s}, headers={"Last-Event-ID": str(after)}) as r:
            for l in r.iter_lines():
                if l.startswith("data: "):
                    got.append(json.loads(l[6:])["seq"])
                    if len(got) >= n:
                        return
    t = threading.Thread(target=read, args=(seqs[2], len(seqs) - 3), daemon=True)
    t.start(), t.join(10)
    assert got == seqs[3:]


@A("A26", "A17")
def test_status_pages_show_real_values(lab):
    o = lab.h.get("/api/overview")
    assert {m["id"]: m["health"] for m in o["modules"]} == {"learning-hcm-1.0.0": "ok", "learning-hcm-1.1.0": "ok"} and o["llm"]["key"] == "설정됨(가려짐)" and o["worker"]["alive"] is False
    r = lab.h.get("/api/metrics/resources")
    assert r["ram_total"] > 0 and r["disk_free"] > 0 and r["per_model"] is None and r["gpu"]["available"] is False
    b = lab.h.get("/api/llm")["status"]["budget"]
    assert b["used"]["requests"] == 0
    lab.h.post("/api/infer", {"text": "안녕", "mode": "llm_only"})
    assert lab.h.get("/api/llm")["status"]["budget"]["used"]["requests"] == 1 and lab.h.get("/api/metrics/api")["cost"]["value"] == 0


@A("A03")
def test_free_model_rules(lab, mods):
    ms = {m["id"]: m for m in lab.h.get("/api/llm")["models"]}
    assert ms["nvidia::fake/paid-model"]["status"] == "blocked_paid" and ms["nvidia::fake/chat-small"]["status"] == "verified_free"
    assert lab.h.code("POST", "/api/llm/evidence", {"model_id": "fake/paid-model", "evidence_url": "https://x"})[1] == "blocked_paid" and lab.h.code("POST", "/api/llm/evidence", {"model_id": "none/x", "evidence_url": "https://x"})[0] == 404
    fake_ctl(mods, script=[{"status": 402}])
    r = lab.h.post("/api/infer", {"text": "안녕", "mode": "llm_only", "llm_model": "fake/teacher-a"})
    assert r["error"]["code"] == "blocked_paid" and {m["id"]: m for m in lab.h.get("/api/llm")["models"]}["nvidia::fake/teacher-a"]["status"] == "blocked_paid"
    lab.core.llm.svc.base = "http://127.0.0.1:9"
    n = len(lab.h.get("/api/llm")["models"])
    assert lab.h.code("POST", "/api/llm/refresh")[0] == 503 and len(lab.h.get("/api/llm")["models"]) == n


@A("A04")
def test_manual_model_never_switches_but_auto_does(lab, mods):
    lab.h.patch("/api/settings", {"retry.chat_retry_budget_seconds": 0, "retry.first_503_immediate": False})
    fake_ctl(mods, script=[{"status": 503}])
    r = lab.h.post("/api/infer", {"text": "안녕", "mode": "llm_only", "llm_model": "fake/teacher-a"})
    assert r["status"] == "error" and len(fake_log(mods)) == 1
    fake_ctl(mods, reset=True, script=[{"status": 503}])
    r = lab.h.post("/api/infer", {"text": "안녕", "mode": "llm_only"})
    assert r["status"] == "answered" and len({x["model"] for x in fake_log(mods)}) == 2


@A("A21")
def test_research_candidate_is_isolated_and_not_promoted(lab, mods):
    assert lab.h.code("POST", "/api/research", {})[1] == "research_disabled"
    lab.h.patch("/api/settings", {"research.enabled": True})
    lab.core.cfg.env["HCM_RESEARCH_URL"] = f"http://127.0.0.1:{mods.p['research']}"
    # 일부러 약한 전략을 가진 모듈에서 시작해 개선 후보를 찾는지 본다
    m = lab.core.registry.row("learning-hcm-1.1.0")
    weak = {**m["manifest"], "id": "learning-hcm-1.1.0+weak", "version": "1.1.0+weak"}
    lab.core.registry.register(weak, m["url"], "t", options={"mine_len": 1, "compose_depth": 1})
    act = lab.core.registry.active()
    r = lab.job("/api/research", {"module": weak["id"], "trials": 3})
    assert r["status"] == "completed", r["error"]
    x = r["result"]
    assert x["best"]["mean"] > x["baseline"]["mean"] and x["candidate"]
    c = lab.core.registry.row(x["candidate"])
    assert c["status"] == "candidate" and lab.core.registry.active() == act
    assert lab.h.code("POST", f"/api/modules/{x['candidate']}/activate")[1] == "not_approved"


@A("A37")
def test_cli(lab, tmp_path):
    import os
    import subprocess
    import sys

    from dev_stack import ROOT
    run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts/hcm"), *a], capture_output=True, text=True, env={**os.environ, "HCM_URL": lab.url, "HCM_TOKEN": ADMIN})
    r = run("specialist", "create", "--name", "씨엘아이", "--goal", "정렬을 배운다")
    assert r.returncode == 0, r.stderr
    s = json.loads(r.stdout)["id"]
    for a in (("specialist", "list"), ("curriculum", s), ("checkpoint", "create", s), ("checkpoint", "list", s), ("branch", s, "--name", "가지"), ("lineage", s), ("infer", "2+2"), ("status",), ("restore", "preview", s, "--revision", "1"), ("storage",), ("modules",), ("engines",)):
        r = run(*a)
        assert r.returncode == 0, (a, r.stderr)
    assert run("specialist", "delete", s).returncode != 0
    assert "없습니다" in run("curriculum", "sp_x").stderr


def test_not_found_and_errors_are_json(lab):
    assert lab.h.code("GET", "/api/nothing")[0] == 404 and lab.h.code("GET", "/zzz")[0] == 404
    assert lab.h.req("POST", "/api/infer", ok=False, content=b"{bad", headers={"Content-Type": "application/json"}).status_code == 422
    assert Lab


@A("A19")
def test_private_facts_never_reach_external_llm_or_other_users(lab, mods):
    d, u, v = lab.spec(), lab.key("user"), lab.key("user")
    r = u.post(f"/api/specialists/{d}/teach", {"text": "pin(me, zebra77).", "consent": True})
    lab.h.post(f"/api/specialists/{d}/records/{r['id']}/decide", {"approve": True})
    x = u.post("/api/infer", {"text": "pin(me, X)?", "specialist_id": d, "mode": "hybrid"})
    assert x["content"] == "zebra77" and x["steps"][-1]["error"] == "private_data" and "zebra77" not in str(fake_log(mods))
    b = lab.h.post(f"/api/specialists/{d}/branch", {"name": "b"})["id"]
    assert "zebra77" not in str(v.get("/api/diff", a=b, b=d)) and "zebra77" not in str(v.req("POST", f"/api/specialists/{d}/restore/preview", {"revision": 1}))


@A("A19")
def test_job_contents_are_private_to_creator(lab):
    u, v = lab.key("user"), lab.key("user")
    j = u.post("/api/collab", {"text": "1+1 → 2+2"})["id"]
    lab.core.jobs.run_one("t")
    assert u.get(f"/api/jobs/{j}")["status"] == "completed" and v.code("GET", f"/api/jobs/{j}")[0] == 404
    assert j in str(u.get("/api/jobs")) and j not in str(v.get("/api/jobs")) and j in str(lab.h.get("/api/jobs"))
