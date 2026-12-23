"""외부 주소 검사(SSRF). Core 는 등록할 때 모양을, 어댑터는 접속 직전에 실제 IP 를 검사한다."""
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from .errors import HcmError


def check_ip(ip, *, allow_local=False, local_only=False) -> str | None:
    """막아야 하면 이유, 아니면 None. local_only 는 암호화하지 않은 http 주소에 쓴다."""
    ip = ipaddress.ip_address(ip) if isinstance(ip, str) else ip
    ip = getattr(ip, "ipv4_mapped", None) or ip
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return f"허용하지 않는 주소입니다({ip}: link-local·멀티캐스트·미지정)"
    if ip.is_global:
        return f"http 로는 공인 주소({ip})에 연결할 수 없습니다. https 를 쓰세요" if local_only else None
    if not allow_local:
        return f"사설·내부 주소({ip})입니다. 로컬 서버라면 '로컬 공급자 허용'을 켜세요"
    if ip.is_reserved and not ip.is_loopback and not ip.is_private:
        return f"허용하지 않는 주소입니다({ip})"
    return None


def check_url(url: str, allow_local=False) -> str:
    """등록할 base URL 의 모양 검사. 정리한 URL 을 돌려준다."""
    url = str(url or "").strip()
    try:
        p = urlsplit(url)
        host, _ = p.hostname, p.port
    except ValueError:
        raise HcmError("bad_url", "주소 형식이 올바르지 않습니다")
    if p.scheme not in ("http", "https") or not host:
        raise HcmError("bad_url", "http:// 또는 https:// 로 시작하는 주소를 적으세요")
    if p.username is not None or p.password is not None or p.query or p.fragment or "?" in url or "#" in url or any(c.isspace() or ord(c) < 32 for c in url):
        raise HcmError("bad_url", "주소에 사용자 정보·물음표·#·공백을 넣을 수 없습니다")
    if p.scheme == "http" and not allow_local:
        raise HcmError("bad_url", "https 주소만 등록할 수 있습니다. 로컬 서버라면 '로컬 공급자 허용'을 켜세요")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
        if not allow_local and (host.endswith((".localhost", ".internal", ".local")) or "." not in host):
            raise HcmError("blocked_address", f"내부 이름({host})입니다. 로컬 서버라면 '로컬 공급자 허용'을 켜세요", 403)
    if ip is not None and (why := check_ip(ip, allow_local=allow_local, local_only=p.scheme == "http")):
        raise HcmError("blocked_address", why, 403)
    return url.rstrip("/")
