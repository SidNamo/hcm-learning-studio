"""모듈 등록·계약 시험·활성화·롤백(03). 학습 엔진 여러 버전을 동시에 돌린다."""
from __future__ import annotations

import json
import threading

from hcm_common import INTERFACE_VERSION, SCHEMA_VERSION, datasets
from hcm_common.errors import HcmError
from hcm_common.util import cjson, sha256

from .clients import Learning, Service


class Registry:
    def __init__(self, core):
        self.c, self.db = core, core.db
        self.learning, self.lock = {}, threading.Lock()

    def seed(self, defaults: list[dict]):
        """기본 모듈 등록. 이미 있으면 주소와 manifest 만 새로 고친다."""
        for d in defaults:
            m = d["manifest"]
            now = self.c.clock.iso()
            if self.db.one("SELECT id FROM modules WHERE id=?", m["id"]):
                self.db.update("modules", {"id": m["id"]}, url=d["url"], manifest=m)
            else:
                active = not self.db.val("SELECT 1 FROM modules WHERE type=? AND status='active'", m["type"])
                self.db.insert("modules", id=m["id"], type=m["type"], version=m["version"], manifest=m, url=d["url"], status="active" if active else "approved", created_at=now, activated_at=now if active else None)

    def row(self, mid):
        r = self.db.one("SELECT * FROM modules WHERE id=?", mid)
        if not r:
            raise HcmError("not_found", f"모듈이 없습니다: {mid}", 404)
        for k in ("manifest", "options", "health", "contract"):
            r[k] = json.loads(r[k]) if r[k] else None
        return r

    def list(self, type_=None):
        rs = [self.row(r["id"]) for r in self.db.q("SELECT id FROM modules ORDER BY type, version")]
        for r in rs:
            c = self.learning.get(r["id"])
            r["inflight"] = c.inflight if c else None
            r["specialists"] = self.db.val("SELECT COUNT(*) FROM specialists WHERE engine=? AND status<>'deleted'", r["id"])
        return [r for r in rs if not type_ or r["type"] == type_]

    def active(self, type_="learning") -> str:
        r = self.db.val("SELECT id FROM modules WHERE type=? AND status='active'", type_)
        if not r:
            raise HcmError("no_active_module", f"활성 모듈이 없습니다: {type_}", 503)
        return r

    def engine(self, mid) -> Learning:
        r = self.row(mid)
        if r["type"] != "learning":
            raise HcmError("bad_module", f"학습 모듈이 아닙니다: {mid}")
        if r["status"] in ("removed", "rejected"):
            raise HcmError("module_disabled", f"쓸 수 없는 모듈입니다: {mid}", 409)
        with self.lock:
            c = self.learning.get(mid)
            if c is None or c.svc.url != r["url"] or c.options != r["options"]:
                c = self.learning[mid] = Learning(Service(r["url"], self.c.token, mid), r["options"])
            return c

    def register(self, manifest: dict, url: str, actor, options=None, status="registered") -> dict:
        for k in ("id", "type", "version", "interface_version", "schema_version", "capabilities", "devices", "dependencies", "compatibility"):
            if k not in manifest:
                raise HcmError("bad_manifest", f"manifest 에 {k} 가 없습니다")
        if manifest["type"] not in ("learning", "llm", "execution", "evaluation"):
            raise HcmError("bad_manifest", "모듈 종류가 올바르지 않습니다")
        self.c.check_internal_url(url)
        if self.db.val("SELECT status FROM modules WHERE id=?", manifest["id"]) == "removed":  # 제거한 모듈은 같은 ID 로 다시 설치할 수 있다
            self.db.run("DELETE FROM modules WHERE id=?", manifest["id"])
            self.learning.pop(manifest["id"], None)
        if self.db.one("SELECT 1 FROM modules WHERE id=?", manifest["id"]):
            raise HcmError("exists", "같은 ID 의 모듈이 이미 있습니다", 409)
        self.db.insert("modules", id=manifest["id"], type=manifest["type"], version=manifest["version"], manifest=manifest, url=url, options=options, status=status, created_at=self.c.clock.iso())
        self.c.audit(actor, "module.register", manifest["id"], {"url": url})
        return self.row(manifest["id"])

    def check(self, mid) -> dict:
        """상태·계약 검사. 학습 모듈은 고정 문제를 실제로 풀어 본다."""
        r = self.row(mid)
        svc = self.engine(mid).svc if r["type"] == "learning" else Service(r["url"], self.c.token, mid)
        h = svc.health()
        res = {"health": h.get("status"), "checks": [], "ok": False}

        def ck(name, ok, detail=""):
            res["checks"].append({"name": name, "ok": bool(ok), "detail": str(detail)[:200]})
        ck("health", h.get("status") in ("ok", "degraded"), h.get("reason") or "")
        if h.get("status") != "down":
            ck("interface_version", str(h.get("interface_version", "")).split(".")[0] == INTERFACE_VERSION.split(".")[0], h.get("interface_version"))
            ck("schema_version", str(r["manifest"]["schema_version"]) == SCHEMA_VERSION, r["manifest"]["schema_version"])
            ck("version", h.get("version") == r["version"].split("+")[0], h.get("version"))
            try:
                cap = svc.get("/capabilities")
                ck("capabilities", set(r["manifest"]["capabilities"]) <= set(cap["capabilities"]), "")
                if r["type"] == "learning":
                    e, st = self.engine(mid), {"ref": {"specialist_id": "contract", "revision": 0, "state_hash": "contract"}, "records": []}
                    items = datasets.generate("rule_combo", "validation", 5, 1) + datasets.generate("expression", "validation", 5, 1)
                    s = [datasets.score(i, x) for i, x in zip(items, e.infer_batch(st, items))]
                    ck("infer", s.count("wrong") == 0 and s.count("correct") >= 8, f"{s.count('correct')}/{len(s)}")
                    v = e.validate(st, "identity", {"equation": "(a+b)^2 = a^2+b^2"}, 1)
                    ck("validate", v["evidence"]["verdict"] == "fail", v["evidence"]["verdict"])
            except HcmError as x:
                ck("contract", False, x.message)
        res["ok"] = all(c["ok"] for c in res["checks"])
        self.db.update("modules", {"id": mid}, health=h, health_at=self.c.clock.iso(), contract=res)
        if r["status"] == "registered" and res["ok"]:
            self.db.update("modules", {"id": mid}, status="verified")
        return res

    def experiment(self, mid, families=("rule_combo", "rule_wide", "graph_path", "expression"), n=20) -> dict:
        """같은 문제로 현재 활성 모듈과 비교한다(shadow 평가)."""
        cur, out = self.active("learning"), {}
        st = {"ref": {"specialist_id": "experiment", "revision": 0, "state_hash": "empty"}, "records": []}
        for m in (cur, mid):
            out[m] = {}
            for f in families:
                items = datasets.generate(f, "validation", n, 7)
                rs = self.engine(m).infer_batch(st, items)
                s = [datasets.score(i, x) for i, x in zip(items, rs)]
                out[m][f] = {"n": n, "correct": s.count("correct"), "wrong": s.count("wrong"), "abstain": s.count("abstain"), "mean_ms": round(sum(x["stats"]["ms"] for x in rs) / n, 3)}
        return {"baseline": cur, "candidate": mid, "results": out, "conditions": {"split": "validation", "seed": 7, "dataset_revision": datasets.DATASET_REVISION}}

    def approve(self, mid, actor):
        r = self.row(mid)
        if r["status"] not in ("verified", "candidate"):
            raise HcmError("not_verified", "계약 검사를 통과한 모듈만 승인할 수 있습니다", 409)
        if not (r["contract"] or {}).get("ok"):
            raise HcmError("not_verified", "계약 검사를 먼저 통과해야 합니다", 409)
        self.db.update("modules", {"id": mid}, status="approved")
        self.c.audit(actor, "module.approve", mid)
        return self.row(mid)

    def activate(self, mid, actor) -> dict:
        """새 요청부터 전환한다. 진행 중 요청은 시작할 때의 모듈로 끝난다."""
        with self.db.tx():
            r = self.row(mid)
            if r["status"] == "active":
                return r
            if r["status"] != "approved":
                raise HcmError("not_approved", "승인된 모듈만 활성화할 수 있습니다", 409)
            if not self.check(mid)["ok"]:
                raise HcmError("unhealthy", "계약 검사를 통과하지 못해 활성화하지 않았습니다", 409)
            old = self.db.val("SELECT id FROM modules WHERE type=? AND status='active'", r["type"])
            if old:
                self.db.update("modules", {"id": old}, status="approved")
            self.db.update("modules", {"id": mid}, status="active", activated_at=self.c.clock.iso(), previous_active=old)
            self.c.audit(actor, "module.activate", mid, {"previous": old})
        return self.row(mid)

    def rollback(self, type_, actor) -> dict:
        prev = self.row(self.active(type_))["previous_active"]
        if not prev:
            raise HcmError("no_previous", "되돌릴 이전 모듈이 없습니다", 409)
        return self.activate(prev, actor)

    def remove(self, mid, actor):
        r = self.row(mid)
        n = self.db.val("SELECT COUNT(*) FROM specialists WHERE engine=? AND status<>'deleted'", mid)
        if r["status"] == "active" or n:
            raise HcmError("in_use", f"사용 중인 모듈입니다(활성: {r['status'] == 'active'}, 전문 모델 {n}개)", 409)
        if self.learning.get(mid) and self.learning[mid].inflight:
            raise HcmError("draining", "진행 중인 요청이 끝난 뒤 다시 시도하세요", 409)
        self.db.update("modules", {"id": mid}, status="removed")
        self.c.audit(actor, "module.remove", mid)

    def digest(self, mid):
        r = self.row(mid)
        return sha256(cjson({"m": r["manifest"], "o": r["options"]}))[:16]
