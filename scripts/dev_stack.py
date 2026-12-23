#!/usr/bin/env python3
"""Docker 없이 모든 서비스를 프로세스로 띄운다(개발·통합 시험용). 각 서비스는 Compose 와 같은 코드다.

  python scripts/dev_stack.py --data /tmp/hcm --port 4000 [--fake-llm] [--code-exec]
"""
from __future__ import annotations

import argparse
import os
import pathlib
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
PATHS = ["services/common", "services/core", "services/worker", "services/sandbox", "services/engines_cpu", "services/research", "services/gen", "services/media", "services/gpu_worker", "modules/llm/nvidia/1.1.0", "modules/learning/hcm/1.0.0", "modules/learning/hcm/1.1.0"]


_used = set()


def free_port():
    """임시 포트 범위(32768~) 밖에서 고른다. 다른 연결이 먼저 가져가는 충돌을 피한다."""
    while True:
        p = 20000 + secrets.randbelow(12000)
        if p in _used:
            continue
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
            except OSError:
                continue
        _used.add(p)
        return p


class Stack:
    def __init__(self, data, *, port=None, fake=False, code=False, env=None, services=None, admin=None, internal=None, quiet=True):
        self.data, self.fake, self.code, self.extra, self.quiet = str(data), fake, code, env or {}, quiet
        self.port, self.admin, self.internal = port or free_port(), admin or "dev-admin-" + secrets.token_hex(16), internal or secrets.token_hex(24)
        self.p = {n: free_port() for n in ("llm", "l10", "l11", "sandbox", "engines", "fake", "research")}
        self.procs, self.services = {}, services
        self.url, self.fake_url = f"http://127.0.0.1:{self.port}", f"http://127.0.0.1:{self.p['fake']}"

    def env(self, **k):
        e = {x: v for x, v in os.environ.items() if not x.lower().endswith("_proxy")}
        e.update(PYTHONPATH=os.pathsep.join(str(ROOT / p) for p in PATHS), HCM_INTERNAL_TOKEN=self.internal, PYTHONDONTWRITEBYTECODE="1", **k)
        e.update(self.extra)
        return e

    def spawn(self, name, cmd, **env):
        os.makedirs(self.data, exist_ok=True)
        log = open(os.path.join(self.data, f"{name}.log"), "ab")
        self.procs[name] = subprocess.Popen(cmd, env=self.env(**env), stdout=log if self.quiet else None, stderr=subprocess.STDOUT if self.quiet else None, cwd=ROOT)

    def uv(self, app, port):
        return [sys.executable, "-m", "uvicorn", app, "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"]

    def start_service(self, n):
        p, u = self.p, lambda x: f"http://127.0.0.1:{self.p[x]}"
        if n == "fake":
            self.spawn(n, [sys.executable, str(ROOT / "tests/fakes/nvidia_fake.py"), str(p["fake"])])
        elif n == "llm":
            self.spawn(n, self.uv("hcm_llm_nvidia.app:app", p["llm"]), HCM_BLOCKED_HOSTS="")
        elif n == "l10":
            self.spawn(n, self.uv("hcm_learning_1_0.app:app", p["l10"]))
        elif n == "l11":
            self.spawn(n, self.uv("hcm_learning_1_1.app:app", p["l11"]))
        elif n == "sandbox":
            self.spawn(n, self.uv("hcm_sandbox.app:app", p["sandbox"]), HCM_SANDBOX_CODE_EXEC="true" if self.code else "false", HCM_SANDBOX_LANGS="python,node,java,csharp")
        elif n == "engines":
            self.spawn(n, self.uv("hcm_engines_cpu.app:app", p["engines"]))
        elif n == "research":
            self.spawn(n, self.uv("hcm_research.app:app", p["research"]), HCM_MODULE_URLS=f"learning-hcm-1.0.0={u('l10')},learning-hcm-1.1.0={u('l11')}")
        elif n == "worker":
            self.spawn(n, [sys.executable, "-m", "hcm_worker.main"], HCM_CORE_URL=self.url)
        elif n == "core":
            self.spawn(n, [sys.executable, "-m", "hcm_core.main"], **self.core_env())

    def core_env(self):
        u = lambda x: f"http://127.0.0.1:{self.p[x]}"
        code = ",".join(f"code-{l}={u('sandbox')}" for l in ("python", "node", "java", "csharp"))
        return dict(HCM_ADMIN_TOKEN=self.admin, HCM_DATA=self.data, HCM_LISTEN="127.0.0.1", HCM_PORT=str(self.port), HCM_CONFIG=str(ROOT / "config/hcm.yaml"), HCM_MANIFESTS=str(ROOT / "modules"), HCM_BENCH_DIR=str(ROOT / "benchmarks/results"),
                    HCM_MODULES=f"llm-nvidia={u('llm')},learning-hcm-1.0.0={u('l10')},learning-hcm-1.1.0={u('l11')}", HCM_ENGINES=f"engines-cpu={u('engines')},{code}", **({"NVIDIA_BASE_URL": f"{self.fake_url}/v1", "NVIDIA_API_KEY": "nvapi-fake-test-key-000000"} if self.fake else {}), **({"HCM_RESEARCH_URL": u("research")} if self.services and "research" in self.services else {}))

    def start(self):
        names = self.services or (["fake"] if self.fake else []) + ["llm", "l10", "l11", "sandbox", "engines", "core", "worker"]
        try:
            for n in names:
                self.start_service(n)
            for n in names:
                if n != "worker":
                    self.wait(n)
        except BaseException:
            self.stop()
            raise
        return self

    def wait(self, n, timeout=60):
        port = self.port if n == "core" else self.p[n]
        path, t = "/_ctl" if n == "fake" else "/health", time.time() + timeout
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        while time.time() < t:
            if self.procs[n].poll() is not None:
                raise RuntimeError(f"{n} 가 종료됨({self.procs[n].returncode}): " + open(os.path.join(self.data, f"{n}.log"), errors="replace").read()[-1500:])
            try:
                op.open(f"http://127.0.0.1:{port}{path}", timeout=2)
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError(f"{n} 가 뜨지 않음")

    def stop_service(self, n, sig=signal.SIGTERM):
        p = self.procs.pop(n, None)
        if p and p.poll() is None:
            p.send_signal(sig)
            try:
                p.wait(25)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()

    def stop(self):
        for n in reversed(list(self.procs)):
            self.stop_service(n)


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--data", required=True)
    a.add_argument("--port", type=int, default=4000)
    a.add_argument("--fake-llm", action="store_true")
    a.add_argument("--code-exec", action="store_true")
    a.add_argument("--admin-token", default=os.environ.get("HCM_ADMIN_TOKEN"))
    o = a.parse_args()
    s = Stack(o.data, port=o.port, fake=o.fake_llm, code=o.code_exec, admin=o.admin_token).start()
    print(f"API: {s.url}\n관리자 토큰: {s.admin}\n(웹 화면은 nginx 가 필요합니다. Compose 로 실행하세요)", flush=True)
    try:
        signal.sigwait({signal.SIGINT, signal.SIGTERM})
    finally:
        s.stop()
