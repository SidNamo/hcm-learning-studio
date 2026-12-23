"""단일 리더 스케줄러(23 C02): DB lease 를 가진 Core 만 자동 학습 작업을 만든다."""
from __future__ import annotations

import logging
import threading

from hcm_common.errors import HcmError
from hcm_common.util import new_id, parse_iso

log = logging.getLogger("hcm.scheduler")
TTL, BEAT = 30, 10


class Scheduler:
    def __init__(self, core):
        self.c, self.db, self.clock = core, core.db, core.clock
        self.owner, self.last = new_id("core"), {}

    def lead(self) -> bool:
        now = self.clock.time()
        with self.db.tx() as c:
            c.execute("INSERT INTO leases VALUES('leader',?,?) ON CONFLICT(name) DO UPDATE SET owner=excluded.owner,until=excluded.until WHERE leases.owner=excluded.owner OR leases.until<?", (self.owner, now + TTL, now))
            return self.db.val("SELECT owner FROM leases WHERE name='leader'") == self.owner

    def resign(self):
        self.db.run("DELETE FROM leases WHERE name='leader' AND owner=?", self.owner)

    # ---- 모델별 학습 상태
    def effective(self, sp) -> dict:
        s = sp["schedule"]
        return {"enabled": bool(s.get("enabled")), "mode": s.get("mode") or self.c.cfg("learning.mode"), "interval_minutes": s.get("interval_minutes") or self.c.cfg("learning.interval_minutes"), "idle_after_seconds": s.get("idle_after_seconds") or self.c.cfg("learning.idle_after_seconds")}

    def why_not(self, sp) -> str | None:
        """지금 자동 학습을 시작하지 않는 이유. None 이면 시작해도 된다."""
        e, now = self.effective(sp), self.clock.time()
        if not self.c.cfg("learning.enabled"):
            return "global_disabled"
        if not e["enabled"]:
            return "model_disabled"
        if sp["status"] != "active":
            return sp["status"]
        if e["mode"] == "manual":
            return "manual_mode"
        if self.db.val("SELECT COUNT(*) FROM jobs WHERE specialist_id=? AND type='learning_cycle' AND status NOT IN('completed','rejected','cancelled','failed','blocked')", sp["id"]):
            return "job_pending"
        last = self.db.one("SELECT finished_at,result FROM jobs WHERE specialist_id=? AND type='learning_cycle' AND finished_at IS NOT NULL ORDER BY finished_at DESC LIMIT 1", sp["id"])
        ago = now - parse_iso(last["finished_at"]) if last else 1e12
        if e["mode"] == "interval" and ago < e["interval_minutes"] * 60:
            return "waiting_interval"
        if e["mode"] == "idle" and now - self.c.last_request < e["idle_after_seconds"]:
            return "not_idle"
        if ago < self.c.cfg("learning.min_cycle_gap_seconds"):
            return "cycle_gap"
        r = [x for x in self.c.learning.rank(sp["id"]) if x["cooldown"] <= 0]
        if not r and not self.c.learning.reverify_target(sp["id"]):
            return "nothing_ready"
        return None

    def state(self, sp) -> dict:
        e = self.effective(sp)
        return {**e, "blocked_by": self.why_not(sp) if sp["status"] != "deleted" else "deleted", "cycles": sp["cycles"], "active_seconds": round(sp["active_seconds"], 1)}

    def start(self, sid, actor, **sched) -> dict:
        sp = self.c.store.spec(sid)
        self.c.models.update(sid, {"schedule": {**sp["schedule"], **sched, "enabled": True}}, actor)
        self.c.event("learning.started", "자동 학습을 켰습니다", sid)
        out = {"specialist_id": sid, "learning": self.state(self.c.store.spec(sid))}
        if not self.c.cfg("learning.enabled"):
            out["warning"] = "전역 학습 스위치(learning.enabled)가 꺼져 있어 아직 시작하지 않습니다. 관리자가 설정에서 켜야 합니다"
        self.c.jobs.wake.set()
        return out

    def pause(self, sid, actor) -> dict:
        """새 주기를 만들지 않고, 진행 중 작업은 안전 지점에서 끝난다. 대기 중이던 주기는 취소한다."""
        sp = self.c.store.spec(sid)
        self.c.models.update(sid, {"schedule": {**sp["schedule"], "enabled": False}}, actor)
        for j in self.db.q("SELECT id FROM jobs WHERE specialist_id=? AND type='learning_cycle' AND status IN('queued','retry_wait','blocked') AND actor='scheduler'", sid):
            self.c.jobs.cancel(j["id"], actor)
        self.c.event("learning.paused", "자동 학습을 멈췄습니다", sid)
        return {"specialist_id": sid, "learning": self.state(self.c.store.spec(sid))}

    # ---- 주기 작업
    def every(self, name, seconds) -> bool:
        now = self.clock.time()
        if now - self.last.get(name, 0) >= seconds:
            self.last[name] = now
            return True
        return False

    def tick(self) -> dict:
        """한 번의 점검. 리더가 아니면 아무것도 하지 않는다."""
        if not self.lead():
            return {"leader": False}
        out = {"leader": True, "recovered": self.c.jobs.recover(), "created": []}
        self.unblock()
        for sp in self.db.q("SELECT id FROM specialists WHERE status='active' ORDER BY last_served"):
            s = self.c.store.spec(sp["id"])
            if self.effective(s)["enabled"] and self.why_not(s) is None:
                out["created"].append(self.c.jobs.create("learning_cycle", specialist_id=sp["id"], actor="scheduler")["id"])
            if self.effective(s)["enabled"] and self.c.cfg("learning.enabled") and self.clock.time() - (s["meta"].get("reevaluated_at") or parse_iso(s["created_at"])) > 3600 * self.c.cfg("learning.reevaluate_hours"):
                if not self.db.val("SELECT 1 FROM jobs WHERE specialist_id=? AND type='reevaluate' AND finished_at IS NULL", sp["id"]):
                    self.c.jobs.create("reevaluate", specialist_id=sp["id"], actor="scheduler")
        if self.every("metrics", 60):
            self.c.metrics.sample()
        if self.every("quota", 30):
            for sp in self.db.q("SELECT id FROM specialists WHERE status IN('active','paused_quota')"):
                self.c.metrics.check_quota(sp["id"])
        if self.every("house", 3600):
            self.c.metrics.downsample()
            self.c.metrics.expire()
            self.c.blobs.gc()
            for sp in self.db.q("SELECT id FROM specialists WHERE status<>'deleted'"):
                self.c.store.prune_journal(sp["id"])
        if self.every("engines", 300):
            self.c.engines.probe_all()
        if self.c.cfg("llm.health_probe_daily"):
            day = self.clock.iso()[:10]
            if self.c.setting("#probe_day") != day and self.c.llm.available() is None and not self.c.llm.budget_state()["exhausted"]:
                self.c.put_setting("#probe_day", day)
                self.c.jobs.create("llm_probe", actor="scheduler", idem=f"probe:{day}")
        return out

    def unblock(self):
        """인증·키 문제가 풀리면 막혀 있던 작업을 다시 큐에 넣는다."""
        down = self.c.setting("#teacher_down")
        if not down and not self.db.val("SELECT 1 FROM jobs WHERE status='blocked'"):
            return
        if self.c.llm.available() is None:
            if down:  # 교사가 돌아왔으니 쉬게 했던 목표를 다시 연다
                self.c.put_setting("#teacher_down", False)
                self.db.run("UPDATE objective_stats SET cooldown_until=0")
            for j in self.db.q("SELECT id,specialist_id FROM jobs WHERE status='blocked'"):
                self.db.run("UPDATE jobs SET status='queued',next_run_at=0,updated_at=? WHERE id=?", self.clock.iso(), j["id"])
                self.c.event("job.unblocked", "LLM 을 다시 쓸 수 있어 이어서 합니다", j["specialist_id"], j["id"])

    def loop(self, stop: threading.Event):
        while not stop.wait(1.0):
            try:
                self.tick()
            except HcmError as e:
                log.warning("스케줄러: %s", e.message)
            except Exception:
                log.exception("스케줄러 오류")
        self.resign()
