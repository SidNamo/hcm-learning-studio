"""재시도 규칙과 가짜 NVIDIA 서버 (A04, 23 C05). 시간은 주입한 시계로 잰다."""
import random
import threading

import httpx
import pytest
from hcm_common.util import FakeClock
from hcm_llm_nvidia.client import NvidiaClient
from hcm_llm_nvidia.retry import Gate, RetrySettings, decide, parse_retry_after
from nvidia_fake import make_server

pytestmark = pytest.mark.a("A04")


@pytest.fixture
def fake():
    s = make_server()
    threading.Thread(target=s.serve_forever, args=(0.01,), daemon=True).start()
    yield s
    s.shutdown()


def client(fake, **gate):
    ck = FakeClock()
    return NvidiaClient(f"http://127.0.0.1:{fake.server_address[1]}/v1", "nvapi-test-000000", ck, Gate(ck, **{"rpm": 1000, "concurrency": 4, **gate}), http=httpx.Client(trust_env=False), seed=1), ck


def call(c, script=None, fake=None, **k):
    if script is not None:
        fake.state.script = list(script)
    return list(c.generate({"request_id": k.pop("rid", "r1"), "model": "fake/chat-small", "messages": [{"role": "user", "content": "안녕 하세요 여러분"}], **k}))


def test_first_503_immediate_then_five_seconds(fake):
    c, ck = client(fake)
    ev = call(c, [{"status": 503}] * 4, fake)
    assert [e["seconds"] for e in ev if e["e"] == "wait"] == [0, 5, 5, 5]
    assert ck.sleeps == [5, 5, 5] and ev[-1]["e"] == "done" and ev[-1]["attempts"] == 5 and len(fake.state.log) == 5


def test_503_retry_after_has_priority_even_first(fake):
    c, _ = client(fake)
    ev = call(c, [{"status": 503, "retry_after": 7}, {"status": 503}], fake)
    assert [e["seconds"] for e in ev if e["e"] == "wait"] == [7, 5]


def test_429_retry_after_and_backoff(fake):
    c, _ = client(fake)
    ev = call(c, [{"status": 429, "retry_after": 3}, {"status": 429}, {"status": 429}], fake)
    w = [e["seconds"] for e in ev if e["e"] == "wait"]
    assert w[0] == 3 and 2 <= w[1] <= 2.5 and 4 <= w[2] <= 5
    s = RetrySettings()
    assert max(decide(429, None, 0, 20, s, random.Random(i)).delay for i in range(20)) <= 60


@pytest.mark.parametrize("status,code", [(400, "bad_request"), (401, "auth_blocked"), (403, "auth_blocked"), (402, "blocked_paid"), (404, "model_not_found"), (422, "bad_request")])
def test_no_retry_statuses(fake, status, code):
    c, ck = client(fake)
    ev = call(c, [{"status": status}], fake)
    assert ev[-1]["code"] == code and len(fake.state.log) == 1 and not ck.sleeps


@pytest.mark.parametrize("status", [500, 502, 504])
def test_transient_statuses_retry(fake, status):
    c, _ = client(fake)
    assert call(c, [{"status": status}], fake)[-1]["e"] == "done"


def test_chat_budget_is_finite(fake):
    c, ck = client(fake)
    t = ck.now
    ev = call(c, [{"status": 503}] * 100, fake)
    assert ev[-1]["code"] == "retry_budget_exhausted" and ck.now - t <= 60 and len(fake.state.log) == 14


def test_background_returns_to_queue_and_continues_count(fake):
    c, _ = client(fake)
    ev = call(c, [{"status": 503}] * 100, fake, lane="background")
    assert ev[-1]["code"] == "retry_later" and ev[-1]["retry_at"] and ev[-1]["consecutive_503"] == 8
    ev = call(c, None, None, lane="background", consecutive_503=8)
    assert [e["seconds"] for e in ev if e["e"] == "wait"][0] == 5  # 이어진 실패에는 '첫 즉시' 를 다시 주지 않는다


def test_circuit_opens(fake):
    c, _ = client(fake)
    ev = call(c, [{"status": 503}] * 5, fake, lane="background", consecutive_503=58)
    assert ev[-1]["code"] == "circuit_open" and ev[-1]["consecutive_503"] == 60


def test_cancel_while_waiting(fake):
    c, ck = client(fake)
    ck.on_sleep = lambda k: c.cancel("r1")
    ev = call(c, [{"status": 503}] * 10, fake)
    assert ev[-1]["code"] == "cancelled" and len(fake.state.log) == 2


def test_cancel_before_start(fake):
    c, _ = client(fake)
    assert c.cancel("early") is False
    assert call(c, [], fake, rid="early")[-1]["code"] == "cancelled" and not fake.state.log


def test_deadline(fake):
    c, ck = client(fake)
    ev = call(c, [{"status": 503}] * 10, fake, deadline=ck.now + 7)
    assert ev[-1]["code"] == "retry_budget_exhausted" and len(fake.state.log) == 3


def test_stream_and_interruption_never_joins_tokens(fake):
    c, _ = client(fake)
    ev = call(c, [], fake, stream=True)
    assert "".join(e["t"] for e in ev if e["e"] == "token") == ev[-1]["text"] and ev[-1]["usage"]["total_tokens"] > 0
    fake.state.log.clear()
    ev = call(c, [{"drop_after": 2}], fake, stream=True)
    assert ev[-1]["code"] == "stream_interrupted" and ev[-1]["partial"] == "".join(e["t"] for e in ev if e["e"] == "token") and len(fake.state.log) == 1


def test_interruption_before_first_token_is_retried(fake):
    c, _ = client(fake)
    assert call(c, [{"drop_after": 0}], fake, stream=True)[-1]["e"] == "done"


def test_no_key_makes_no_request(fake):
    c, _ = client(fake)
    c.key = None
    assert call(c, [], fake)[-1]["code"] == "no_api_key" and not fake.state.log and not c.list_models()["ok"]


def test_gate_reserves_chat_slot_and_yields():
    ck = FakeClock()
    g = Gate(ck, rpm=100, concurrency=2, chat_reserved=1)
    assert g.try_acquire("background") is None and g.try_acquire("background") is not None
    assert g.try_acquire("chat") is None and g.try_acquire("chat") is not None
    g.release("background"), g.release("chat")
    g.chat_wait(1)
    assert g.try_acquire("background") is not None  # 채팅이 기다리면 배경은 시작하지 않는다
    g.chat_wait(-1)
    assert g.try_acquire("background") is None


def test_gate_rpm_window():
    ck = FakeClock()
    g = Gate(ck, rpm=2, concurrency=5, chat_reserved=0)
    assert [g.try_acquire("chat"), g.try_acquire("chat")] == [None, None]
    assert g.try_acquire("chat") == pytest.approx(60)
    ck.advance(60.1)
    assert g.try_acquire("chat") is None


def test_retry_after_formats():
    assert parse_retry_after("12", 0) == 12 and parse_retry_after("bad", 0) is None and parse_retry_after("-3", 0) == 0
    assert parse_retry_after("Thu, 01 Jan 1970 00:01:00 GMT", 10) == 50


def test_secret_is_not_in_events(fake):
    c, _ = client(fake)
    ev = call(c, [{"status": 400, "message": "key nvapi-test-000000 is bad"}], fake)
    assert "nvapi-test" not in str(ev)
