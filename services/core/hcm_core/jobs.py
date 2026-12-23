"""영구 작업 큐: DB lease·heartbeat·재시작 복구·취소·단계별 실제 시간. 모델별로 공정하게 나눠 준다."""
from __future__ import annotations

import json
import logging
import threading

from hcm_common.errors import HcmError
from hcm_common.util import new_id, redact

log = logging.getLogger("hcm.jobs")
RUNNING = ("planning", "asking", "verifying", "committing", "evaluating", "running")
WAITING = ("queued", "retry_wait", "blocked")
DONE = ("completed", "rejected", "cancelled", "failed")
LEASE = 60
PRIVATE = ("collab", "engine_execute")


class Cancelled(Exception):
    pass


class Jobs:
    def __init__(self, core):
        self.c, self.db, self.clock = core, core.db, core.clock
        self.handlers, self.wake = {}, threading.Event()

    def get(self, jid) -> dict:
        j = self.db.one("SELECT * FROM jobs WHERE id=?", jid)
        if not j:
            raise HcmError("not_found", "작업이 없습니다", 404)
        for k in ("payload", "checkpoint", "result", "steps"):
            j[k] = json.loads(j[k]) if j[k] else None
        return j

    def create(self, type_, *, specialist_id=None, payload=None, runner=None, idem=None, priority=0, actor="system") -> dict:
        with self.db.tx():
            if idem and (x := self.db.val("SELECT id FROM jobs WHERE idempotency_key=?", idem)):
                return self.get(x)
            now, jid = self.clock.iso(), new_id("job")
            self.db.insert("jobs", id=jid, type=type_, runner=runner or ("worker" if type_ == "learning_cycle" else "core"), specialist_id=specialist_id, status="queued", payload=payload or {},
                           priority=priority, idempotency_key=idem, created_at=now, updated_at=now, actor=actor)
            self.c.event("job.queued", type_, specialist_id, jid)
        self.wake.set()
        return self.get(jid)

    def visible(self, j, p) -> dict:
        """대화 내용이 담길 수 있는 작업은 만든 사람과 관리자만 본다."""
        if p.role != "admin" and j["type"] in PRIVATE and j["actor"] != p.id:
            raise HcmError("not_found", "작업이 없습니다", 404)
        return j

    def list(self, specialist_id=None, status=None, type_=None, limit=50, offset=0, viewer=None) -> dict:
        w, a = ["1=1"], []
        if viewer and viewer.role != "admin":
            w.append(f"(type NOT IN ({','.join('?' * len(PRIVATE))}) OR actor=?)")
            a += [*PRIVATE, viewer.id]
        for col, v in (("specialist_id", specialist_id), ("type", type_)):
            if v:
                w.append(f"{col}=?")
                a.append(v)
        if status:
            ss = {"running": RUNNING, "waiting": WAITING, "done": DONE}.get(status, (status,))
            w.append(f"status IN ({','.join('?' * len(ss))})")
            a += ss
        n = self.db.val(f"SELECT COUNT(*) FROM jobs WHERE {' AND '.join(w)}", *a)
        rs = self.db.q(f"SELECT id FROM jobs WHERE {' AND '.join(w)} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?", *a, min(int(limit), 500), int(offset))
        return {"total": n, "items": [self.view(r["id"]) for r in rs]}

    def view(self, jid) -> dict:
        j = self.get(jid)
        j.pop("checkpoint")
        if j["status"] in RUNNING and j["steps"]:
            j["step_elapsed"] = round(self.clock.time() - j["steps"][-1]["t0"], 1)
        return j

    # ---- lease
    def lease(self, runner, owner, types=None) -> dict | None:
        """실행할 작업 하나를 빌린다. 학습은 가장 오래 순서를 못 받은 모델부터."""
        now = self.clock.time()
        with self.db.tx():
            self.recover()
            if runner == "worker":
                busy = self.db.val(f"SELECT COUNT(*) FROM jobs WHERE runner='worker' AND status IN ({','.join('?' * len(RUNNING))})", *RUNNING)
                if busy >= self.c.cfg("learning.workers"):
                    return None
            r = self.db.one(f"""SELECT j.id, j.specialist_id FROM jobs j LEFT JOIN specialists s ON s.id=j.specialist_id
                WHERE j.runner=? AND j.status IN('queued','retry_wait') AND j.next_run_at<=? AND j.cancel_requested=0
                AND NOT EXISTS(SELECT 1 FROM jobs k WHERE j.runner='worker' AND k.specialist_id=j.specialist_id AND k.runner='worker' AND k.status IN ({','.join('?' * len(RUNNING))}))
                ORDER BY j.priority DESC, COALESCE(s.last_served,0), j.next_run_at, j.created_at LIMIT 1""", runner, now, *RUNNING)
            if not r:
                return None
            self.db.run("UPDATE jobs SET status='running',lease_owner=?,lease_until=?,attempts=attempts+1,started_at=COALESCE(started_at,?),updated_at=? WHERE id=?",
                        owner, now + LEASE, self.clock.iso(), self.clock.iso(), r["id"])
            if r["specialist_id"] and runner == "worker":
                self.db.run("UPDATE specialists SET last_served=? WHERE id=?", now, r["specialist_id"])
            return self.get(r["id"])

    def recover(self) -> int:
        """lease 가 끊긴 작업을 큐로 되돌린다. 저장된 checkpoint 부터 이어서 한다."""
        now = self.clock.time()
        n = 0
        for j in self.db.q(f"SELECT id,specialist_id FROM jobs WHERE status IN ({','.join('?' * len(RUNNING))}) AND lease_until<?", *RUNNING, now):
            self._close_step(j["id"])
            self.db.run("UPDATE jobs SET status='queued',lease_owner=NULL,next_run_at=?,updated_at=? WHERE id=?", now, self.clock.iso(), j["id"])
            self.c.event("job.recovered", "실행기가 사라져 저장된 지점부터 다시 시작합니다", j["specialist_id"], j["id"])
            n += 1
        return n

    def owned(self, jid, owner) -> dict:
        j = self.get(jid)
        if j["lease_owner"] != owner or j["status"] not in RUNNING:
            raise HcmError("lease_lost", "이 작업의 lease 를 잃었습니다", 409)
        return j

    def heartbeat(self, jid, owner, status=None, checkpoint=None) -> dict:
        with self.db.tx():
            j = self.owned(jid, owner)
            now = self.clock.time()
            if status and status != j["status"]:
                self._close_step(jid)
                s = self.get(jid)["steps"]
                s.append({"step": status, "t0": now, "ms": None})
                self.db.update("jobs", {"id": jid}, status=status, steps=s[-60:])
                self.c.event("job.step", status, j["specialist_id"], jid)
            if checkpoint is not None:
                self.db.update("jobs", {"id": jid}, checkpoint={**j["checkpoint"], **checkpoint})
            self.db.run("UPDATE jobs SET lease_until=?,updated_at=? WHERE id=?", now + LEASE, self.clock.iso(), jid)
            return {"cancel": bool(j["cancel_requested"]), "yield": bool(self.c.llm.chat_waiting) and self.c.cfg("learning.chat_priority")}

    def _close_step(self, jid):
        j = self.get(jid)
        s, now = j["steps"], self.clock.time()
        if s and s[-1]["ms"] is None:
            d = max(0.0, now - s[-1]["t0"])
            s[-1]["ms"] = round(d * 1000, 1)
            self.db.run("UPDATE jobs SET steps=?,active_seconds=active_seconds+? WHERE id=?", json.dumps(s), d, jid)
            if j["specialist_id"] and j["runner"] == "worker":
                self.db.run("UPDATE specialists SET active_seconds=active_seconds+? WHERE id=?", d, j["specialist_id"])

    def release(self, jid, owner, status, *, retry_at=None, result=None, error=None) -> dict:
        """작업을 끝내거나(completed·rejected·failed·cancelled) 대기(retry_wait·blocked·queued)로 돌린다."""
        if status not in DONE + WAITING:
            raise HcmError("bad_status", status)
        with self.db.tx():
            j = self.owned(jid, owner) if owner else self.get(jid)
            self._close_step(jid)
            now = self.clock.iso()
            self.db.update("jobs", {"id": jid}, status=status, lease_owner=None, lease_until=None, next_run_at=retry_at or self.clock.time(), updated_at=now,
                           error=redact(str(error))[:500] if error else None, **({"result": result} if result is not None else {}), **({"finished_at": now} if status in DONE else {}))
            self.c.event(f"job.{status}", str(error)[:300] if error else (result or {}).get("summary", ""), j["specialist_id"], jid, {"retry_at": retry_at} if retry_at else None)
        return self.get(jid)

    def cancel(self, jid, actor) -> dict:
        with self.db.tx():
            j = self.get(jid)
            if j["status"] in DONE:
                return j
            self.db.run("UPDATE jobs SET cancel_requested=1,updated_at=? WHERE id=?", self.clock.iso(), jid)
            if j["status"] in WAITING:
                self.release(jid, None, "cancelled", error="사용자가 취소함")
        self.c.audit(actor, "job.cancel", jid)
        for r in self.db.q("SELECT request_id FROM llm_calls WHERE job_id=? AND status='running'", jid):
            self.c.llm.cancel(r["request_id"])
        return self.get(jid)

    def retry(self, jid, actor) -> dict:
        j = self.get(jid)
        if j["status"] not in ("blocked", "retry_wait", "failed", "rejected"):
            raise HcmError("bad_status", f"다시 시도할 수 없는 상태입니다: {j['status']}", 409)
        self.db.run("UPDATE jobs SET status='queued',next_run_at=0,finished_at=NULL,cancel_requested=0,updated_at=? WHERE id=?", self.clock.iso(), jid)
        self.c.audit(actor, "job.retry", jid)
        self.wake.set()
        return self.get(jid)

    # ---- Core 가 직접 하는 작업
    def handler(self, type_):
        def deco(f):
            self.handlers[type_] = f
            return f
        return deco

    def run_one(self, owner="core") -> bool:
        j = self.lease("core", owner)
        if not j:
            return False
        ctx = Ctx(self, j, owner)
        try:
            h = self.handlers.get(j["type"])
            if not h:
                raise HcmError("unknown_job", f"알 수 없는 작업: {j['type']}")
            ctx.step("running")
            res = h(ctx, j["payload"]) or {}
            ctx.stop()
            self.release(j["id"], owner, res.pop("_status", "completed"), result=res)
        except Cancelled:
            ctx.stop()
            self.release(j["id"], owner, "cancelled", error="사용자가 취소함")
        except HcmError as e:
            ctx.stop()
            if e.code != "lease_lost":
                self.release(j["id"], owner, "failed", result={"error": e.to_dict()["error"]}, error=e.message)
        except Exception as e:
            ctx.stop()
            log.exception("작업 실패 %s", j["id"])
            self.release(j["id"], owner, "failed", error=f"{type(e).__name__}: {e}")
        return True

    def wait(self, jid, timeout=60.0) -> dict:
        import time
        t = time.monotonic() + timeout
        while time.monotonic() < t:
            j = self.get(jid)
            if j["status"] in DONE:
                return j
            time.sleep(0.05)
        raise HcmError("timeout", "작업이 제시간에 끝나지 않았습니다", 504)


class Ctx:
    """Core 작업 처리기에 주는 문맥. 오래 걸리는 동안 lease 를 이어 간다."""

    def __init__(self, jobs: Jobs, job, owner):
        self.jobs, self.job, self.id, self.owner = jobs, job, job["id"], owner
        self._stop, self.cancelled = threading.Event(), False
        self.t = threading.Thread(target=self._beat, daemon=True)
        self.t.start()

    def _beat(self):
        while not self._stop.wait(10):
            try:
                self.cancelled = self.jobs.heartbeat(self.id, self.owner)["cancel"]
            except HcmError:
                self.cancelled = True
                return

    def step(self, status="running"):
        self.check()
        self.jobs.heartbeat(self.id, self.owner, status)

    def check(self):
        if self.cancelled or self.jobs.db.val("SELECT cancel_requested FROM jobs WHERE id=?", self.id):
            raise Cancelled

    def event(self, message, data=None):
        self.check()
        self.jobs.c.event("job.progress", message, self.job["specialist_id"], self.id, data)

    def stop(self):
        self._stop.set()
