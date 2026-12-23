"""관리자 승인함. 승인해야 실제 동작이 실행된다."""
from __future__ import annotations

import json

from hcm_common.errors import HcmError
from hcm_common.util import new_id


class Approvals:
    def __init__(self, core):
        self.c, self.db, self.actions = core, core.db, {}

    def action(self, type_):
        def deco(f):
            self.actions[type_] = f
            return f
        return deco

    def create(self, type_, target, title, detail=None, actor="system") -> dict:
        old = self.db.one("SELECT id FROM approvals WHERE type=? AND target IS ? AND status='pending'", type_, target)
        if old:
            self.db.update("approvals", {"id": old["id"]}, title=title, detail=detail or {})
            return self.get(old["id"])
        i = new_id("apv")
        self.db.insert("approvals", id=i, type=type_, target=target, title=title, detail=detail or {}, created_at=self.c.clock.iso(), created_by=actor)
        self.c.event("approval.requested", title, data={"id": i, "type": type_})
        return self.get(i)

    def get(self, i) -> dict:
        r = self.db.one("SELECT * FROM approvals WHERE id=?", i)
        if not r:
            raise HcmError("not_found", "승인 요청이 없습니다", 404)
        r["detail"], r["result"] = json.loads(r["detail"]), json.loads(r["result"]) if r["result"] else None
        return r

    def list(self, status=None):
        return [self.get(r["id"]) for r in self.db.q("SELECT id FROM approvals WHERE (? IS NULL OR status=?) ORDER BY created_at DESC LIMIT 200", status, status)]

    def decide(self, i, approve: bool, actor, note="") -> dict:
        r = self.get(i)
        if r["status"] != "pending":
            raise HcmError("already_decided", "이미 처리된 요청입니다", 409)
        res = None
        if approve:
            f = self.actions.get(r["type"])
            if not f:
                raise HcmError("unknown_action", f"실행할 수 없는 승인 종류: {r['type']}")
            res = f(r, actor) or {}  # 실패하면 요청은 pending 으로 남는다
        self.db.update("approvals", {"id": i}, status="approved" if approve else "rejected", decided_at=self.c.clock.iso(), decided_by=actor, note=note, result=res)
        self.c.audit(actor, "approval.approve" if approve else "approval.reject", i, {"type": r["type"], "target": r["target"]})
        return self.get(i)
