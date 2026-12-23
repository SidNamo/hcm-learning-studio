"""토큰 인증과 역할(23 C03). DB 에는 해시만 둔다."""
from __future__ import annotations

import hmac
import secrets
import threading
from collections import deque
from dataclasses import dataclass

from hcm_common.errors import HcmError
from hcm_common.util import new_id, sha256

RANK = {"readonly": 0, "user": 1, "admin": 2}


@dataclass(frozen=True)
class Principal:
    id: str
    name: str
    role: str

    def need(self, role):
        if RANK[self.role] < RANK[role]:
            raise HcmError("forbidden", f"{role} 권한이 필요합니다", 403)
        return self


class Auth:
    def __init__(self, core, admin_token):
        self.c, self.db, self.admin = core, core.db, sha256(admin_token)
        self.hits, self.lock = {}, threading.Lock()

    def check(self, header: str | None, client="") -> Principal:
        tok = header[7:].strip() if header and header.lower().startswith("bearer ") else ""
        if not tok:
            raise HcmError("unauthorized", "Authorization: Bearer 토큰이 필요합니다", 401)
        h = sha256(tok)
        if hmac.compare_digest(h, self.admin):
            p = Principal("admin", "관리자", "admin")
        else:
            r = self.db.one("SELECT * FROM api_keys WHERE hash=? AND revoked_at IS NULL", h)
            if not r:
                self.limit("fail:" + client, 30)
                raise HcmError("unauthorized", "올바르지 않은 토큰입니다", 401)
            p = Principal(r["id"], r["name"], r["role"])
            now = self.c.clock.iso()
            if (r["last_used_at"] or "")[:16] != now[:16]:
                self.db.update("api_keys", {"id": r["id"]}, last_used_at=now)
        self.limit(p.id, self.c.cfg("limits.requests_per_minute"))
        return p

    def limit(self, key, n):
        now = self.c.clock.time()
        with self.lock:
            q = self.hits.setdefault(key, deque())
            while q and q[0] < now - 60:
                q.popleft()
            if len(q) >= n:
                raise HcmError("rate_limited", "요청이 너무 많습니다. 잠시 뒤 다시 시도하세요", 429)
            q.append(now)

    def create(self, name, role, actor) -> dict:
        if role not in RANK or not name or len(name) > 80:
            raise HcmError("bad_request", "이름과 역할(admin, user, readonly)이 필요합니다")
        tok, i = f"hcm_{role}_{secrets.token_urlsafe(32)}", new_id("key")
        self.db.insert("api_keys", id=i, name=name, role=role, hash=sha256(tok), prefix=tok[:12], created_at=self.c.clock.iso())
        self.c.audit(actor, "key.create", i, {"role": role})
        return {"id": i, "name": name, "role": role, "token": tok, "note": "이 토큰은 지금 한 번만 표시됩니다"}

    def list(self):
        return self.db.q("SELECT id,name,role,prefix,created_at,revoked_at,last_used_at FROM api_keys ORDER BY created_at DESC")

    def revoke(self, i, actor):
        if not self.db.run("UPDATE api_keys SET revoked_at=? WHERE id=? AND revoked_at IS NULL", self.c.clock.iso(), i):
            raise HcmError("not_found", "키가 없습니다", 404)
        self.c.audit(actor, "key.revoke", i)
