"""접속 직전 주소 검사. 이름을 한 번만 해석해 검사한 바로 그 IP 에 접속한다(DNS rebinding 방지)."""
from __future__ import annotations

import os
import socket
import ssl
import threading

import certifi
import httpcore
import httpx

from hcm_common.netcheck import check_ip

INTERNAL = [h for h in os.environ.get("HCM_BLOCKED_HOSTS", "").split(",") if h.strip()]


class Blocked(Exception):
    """정책으로 막은 주소. 재시도하지 않는다."""


def resolve(host, port) -> list[str]:
    try:
        return list(dict.fromkeys(x[4][0].split("%")[0] for x in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)))
    except (OSError, UnicodeError):
        raise httpcore.ConnectError(f"호스트 이름을 찾을 수 없습니다: {host}")


def internal_ips() -> set:
    out = set()
    for h in INTERNAL:
        try:
            out |= {x[4][0] for x in socket.getaddrinfo(h.strip(), None)}
        except OSError:
            pass
    return out


class Guard(httpcore.NetworkBackend):
    def __init__(self, allow_local, plain):
        self.allow_local, self.plain, self.real = allow_local, plain, httpcore.SyncBackend()

    def pick(self, host, port) -> str:
        ips = resolve(host, port)
        for ip in ips:  # 하나라도 막힌 주소면 전체를 거부한다
            if why := check_ip(ip, allow_local=self.allow_local, local_only=self.plain):
                raise Blocked(why)
        if self.allow_local and INTERNAL and set(ips) & internal_ips():
            raise Blocked("HCM 내부 서비스에는 연결할 수 없습니다")
        return ips[0]

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        return self.real.connect_tcp(self.pick(host, port), port, timeout, local_address, socket_options)

    def connect_unix_socket(self, *a, **k):
        raise Blocked("유닉스 소켓은 쓸 수 없습니다")

    def sleep(self, seconds):
        self.real.sleep(seconds)


def make_client(allow_local: bool, plain: bool) -> httpx.Client:
    """자동 재시도·리다이렉트·환경 프록시를 쓰지 않는 클라이언트."""
    t = httpx.HTTPTransport(retries=0)
    t._pool = httpcore.ConnectionPool(ssl_context=ssl.create_default_context(cafile=certifi.where()), max_connections=16, max_keepalive_connections=4, keepalive_expiry=30, network_backend=Guard(allow_local, plain))
    return httpx.Client(transport=t, timeout=httpx.Timeout(120, connect=10), trust_env=False, follow_redirects=False)


class Clients:
    """(로컬 허용, http) 조합마다 하나. 키는 담지 않는다."""

    def __init__(self):
        self.d, self.lock = {}, threading.Lock()

    def get(self, base: str, allow_local: bool) -> httpx.Client:
        k = (bool(allow_local), base.startswith("http://"))
        with self.lock:
            if k not in self.d:
                self.d[k] = make_client(*k)
            return self.d[k]
