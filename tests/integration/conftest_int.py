"""통합 시험 환경: 학습 모듈·sandbox·엔진·LLM 어댑터는 실제 프로세스, 외부 NVIDIA 는 가짜 서버다."""
import json
import threading
import time

import httpx
import pytest
import uvicorn
from dev_stack import ROOT, Stack, free_port
from hcm_common.util import FakeClock
from hcm_core.main import build_core, create_app
from hcm_worker.pipeline import Api, Cycle

ADMIN = "test-admin-token-0123456789abcdef"


class Http:
    def __init__(self, url, token):
        self.url, self.token = url, token
        self.c = httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"} if token else {}, timeout=60, trust_env=False)

    def req(self, m, p, body=None, ok=True, **k):
        r = self.c.request(m, p, **({"json": body} if body is not None else {}), **k)
        if ok and r.status_code >= 400:
            raise AssertionError(f"{m} {p} → {r.status_code} {r.text[:600]}")
        r.data = r.json() if "json" in r.headers.get("content-type", "") else r.content
        return r.data if ok else r

    def get(self, p, **k):
        return self.req("GET", p, params=k)

    def post(self, p, body=None):
        return self.req("POST", p, body if body is not None else {})

    def patch(self, p, body):
        return self.req("PATCH", p, body)

    def delete(self, p, **k):
        return self.req("DELETE", p, params=k)

    def code(self, m, p, body=None, **k):
        r = self.req(m, p, body, ok=False, **k)
        return r.status_code, (r.data.get("error") or {}).get("code") if isinstance(r.data, dict) else None

    def wait(self, jid, timeout=60, until=("completed", "failed", "rejected", "cancelled")):
        t = time.time() + timeout
        while time.time() < t:
            j = self.get(f"/api/jobs/{jid}")
            if j["status"] in until:
                return j
            time.sleep(0.05)
        raise AssertionError(f"작업이 끝나지 않음: {j['status']} {j['error']}")

    def sse_post(self, p, body):
        with self.c.stream("POST", p, json=body) as r:
            assert r.status_code == 200
            return [l[6:] for l in r.iter_lines() if l.startswith("data: ")]

    def sse(self, p, **k):
        out = []
        with self.c.stream("GET", p, params=k) as r:
            assert r.status_code == 200, r.read()
            for l in r.iter_lines():
                if l.startswith("data: "):
                    out.append(json.loads(l[6:]))
        return out


def fake_ctl(stack, **b):
    return httpx.post(stack.fake_url + "/_ctl", json=b, trust_env=False).json()


def fake_log(stack):
    return httpx.get(stack.fake_url + "/_ctl", trust_env=False).json()["log"]


def approve_llms(h, *ids):
    h.post("/api/llm/refresh")
    for m in ids or ("fake/teacher-a", "fake/teacher-b", "fake/chat-small"):
        h.post("/api/llm/evidence", {"model_id": m, "evidence_url": "https://example.invalid/fake-evidence", "checked_by": "시험"})


@pytest.fixture(scope="session")
def mods(tmp_path_factory):
    """상태 없는 모듈 묶음(가짜 LLM 포함). 모든 통합 시험이 함께 쓴다."""
    s = Stack(tmp_path_factory.mktemp("mods"), fake=True, code=True, services=["fake", "llm", "l10", "l11", "sandbox", "engines", "research"], admin=ADMIN)
    s.start()
    yield s
    s.stop()


@pytest.fixture(autouse=True)
def _reset_fake(request):
    if "mods" in request.fixturenames:
        fake_ctl(request.getfixturevalue("mods"), reset=True)
    yield


class Lab:
    """시험이 시계와 스케줄러를 직접 움직이는 Core. HTTP 는 실제로 연다."""

    def __init__(self, mods, data, clock=None, env=None, llms=True):
        self.mods, self.data, self.clock = mods, data, clock
        self.port = free_port()
        e = {**mods.core_env(), "HCM_DATA": str(data), "HCM_ADMIN_TOKEN": ADMIN, "HCM_INTERNAL_TOKEN": mods.internal, **(env or {})}
        self.core = build_core(e, clock)
        self.core.llm.configure()
        self.core.cfg.set(self.core.db, "learning.min_cycle_gap_seconds", 0, "test")
        self.core.cfg.set(self.core.db, "compute.benchmark_on_startup", False, "test")
        self.core.cfg.set(self.core.db, "llm.health_probe_daily", False, "test")
        self.core.cfg.set(self.core.db, "budget.rpm", 10000, "test")
        self.core.llm.configure()
        self.core.engines.probe_all()
        self.server = uvicorn.Server(uvicorn.Config(create_app(self.core, start=False), host="127.0.0.1", port=self.port, log_level="error"))
        self.th = threading.Thread(target=self.server.run, daemon=True)
        self.th.start()
        while not self.server.started:
            time.sleep(0.01)
        self.url = f"http://127.0.0.1:{self.port}"
        self.h = Http(self.url, ADMIN)
        if llms:
            approve_llms(self.h)

    def worker(self, name="w1"):
        """learning-worker 가 하는 일을 한 번. 할 일이 없으면 None."""
        a = Api(self.url, self.mods.internal, name)
        r = a.post("/internal/lease", {"owner": name, "modules": True})
        if not r["job"]:
            return None
        Cycle(a, r["job"], r["modules"]).run()
        return self.core.jobs.get(r["job"]["id"])

    def learn(self, sid, objective=None):
        j = self.h.post(f"/api/specialists/{sid}/learning/run", {"objective": objective})
        self.worker()
        return self.core.jobs.get(j["id"])

    def job(self, path, body=None):
        """Core 가 하는 작업을 만들고 끝까지 실행."""
        r = self.h.post(path, body)
        i = r.get("id") or r["job_id"]
        while self.core.jobs.get(i)["status"] in ("queued", "running"):
            assert self.core.jobs.run_one("test")
        return self.core.jobs.get(i)

    def spec(self, name="모델", goal="리스트 정렬 알고리즘", **k):
        return self.h.post("/api/specialists", {"name": name, "goal": goal, "teacher_curriculum": False, "sharing": "verified", **k})["id"]

    def key(self, role):
        return Http(self.url, self.h.post("/api/keys", {"name": f"{role} 키", "role": role})["token"])

    def close(self):
        self.server.should_exit = True
        self.th.join(10)


@pytest.fixture
def lab(mods, tmp_path):
    x = Lab(mods, tmp_path / "data")
    yield x
    x.close()


@pytest.fixture
def clab(mods, tmp_path):
    """가짜 시계를 쓰는 Core."""
    x = Lab(mods, tmp_path / "data", FakeClock(time.time()))
    yield x
    x.close()


OBJ = lambda *ev: [{"id": e.split(":")[-1].replace("_", "-"), "title": e, "evaluator": e} for e in ev]
__all__ = ["ROOT"]
