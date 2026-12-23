"""Core 조립: 모든 하위 모듈과 공용 기능. 웹·MCP·OpenAI API·CLI 가 같은 인스턴스를 쓴다."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import pathlib
import secrets
import socket
import threading
from urllib.parse import urlparse

from hcm_common.errors import HcmError
from hcm_common.util import Clock, new_id, redact, redact_obj, sha256

from .approvals import Approvals
from .auth import Auth, Principal
from .clients import Service
from .collab import Collab
from .compute import Compute
from .config import Config
from .curriculum import Curriculum
from .db import DB
from .engines import Engines
from .infer import Inference
from .jobs import Jobs
from .learning import Learn
from .llm import LLM
from .metrics import Metrics
from .models import Models
from .portability import Portability
from .registry import Registry
from .scheduler import Scheduler
from .store import Blobs, Store
from .vault import Vault

log = logging.getLogger("hcm.core")
SYSTEM = Principal("system", "시스템", "admin")


class Core:
    def __init__(self, *, data: str, config: Config, admin_token: str, internal_token: str, llm_url: str, modules: list[dict], engine_urls: dict | None = None, gpu_url: str | None = None, seed_dir: str | None = None, clock: Clock | None = None):
        self.data, self.cfg, self.token, self.clock = data, config, internal_token, clock or Clock()
        for d in ("db", "blobs", "staging", "backups"):
            os.makedirs(os.path.join(data, d), exist_ok=True)
        self.db = DB(os.path.join(data, "db", "hcm.sqlite3"), self.clock)
        config.load(self.db)
        self.blobs = Blobs(self.db, os.path.join(data, "blobs"))
        self.store = Store(self.db, self.blobs, config)
        self.last_request, self.runs, self.runs_lock = self.clock.time(), {}, threading.Lock()
        self.auth = Auth(self, admin_token)
        self.approvals = Approvals(self)
        self.jobs = Jobs(self)
        self.registry = Registry(self)
        self.llm = LLM(self, Service(llm_url, internal_token, "LLM 어댑터", 120), Vault(config.env.get("HCM_MASTER_KEY_FILE") or os.path.join(data, "secrets", "master", "key")))
        self.engines = Engines(self)
        self.compute = Compute(self, gpu_url)
        self.curriculum = Curriculum(self)
        self.learning = Learn(self)
        self.infer = Inference(self)
        self.scheduler = Scheduler(self)
        self.metrics = Metrics(self)
        self.models = Models(self)
        self.port = Portability(self, os.path.join(data, "staging"))
        self.collab = Collab(self)
        self.registry.seed(modules)
        self.engines.seed(engine_urls or {})
        self.llm.providers.load_secrets()
        self.llm.providers.import_env()
        self._handlers()
        self._actions()
        self.stop_ev, self.threads = threading.Event(), []
        if seed_dir:
            self.seed(seed_dir)

    # ---- 공용
    def event(self, type_, message, specialist_id=None, job_id=None, data=None):
        self.db.insert("events", ts=self.clock.iso(), specialist_id=specialist_id, job_id=job_id, type=type_, message=redact(str(message or ""))[:1000], data=json.dumps(redact_obj(data), ensure_ascii=False) if data is not None else None)

    def audit(self, actor, action, target=None, detail=None):
        self.db.insert("audit", ts=self.clock.iso(), actor=str(actor), action=action, target=target, detail=redact(json.dumps(detail, ensure_ascii=False)) if detail is not None else None)

    def setting(self, key):
        v = self.db.val("SELECT value FROM settings WHERE key=?", key)
        return json.loads(v) if v else None

    def put_setting(self, key, value, actor="system"):
        self.db.run("INSERT INTO settings VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at,updated_by=excluded.updated_by", key, json.dumps(value, ensure_ascii=False), self.clock.iso(), actor)

    def touch(self):
        self.last_request = self.clock.time()

    def default_specialist(self) -> str | None:
        return self.setting("#default_specialist")

    def set_default(self, sid, actor):
        if self.store.spec(sid)["status"] != "active":
            raise HcmError("bad_status", "활성 모델만 기본으로 정할 수 있습니다", 409)
        old = self.default_specialist()
        self.put_setting("#default_specialist", sid, actor)
        self.put_setting("#previous_default", old, actor)
        self.audit(actor, "default.set", sid, {"previous": old})
        return {"default": sid, "previous": old}

    def checkpoint(self, sid, cid) -> dict:
        r = self.db.one("SELECT * FROM checkpoints WHERE id=? AND specialist_id=?", cid, sid)
        if not r:
            raise HcmError("not_found", "이 모델의 체크포인트가 아닙니다", 404)
        return r

    def events(self, after=0, specialist_id=None, job_id=None, limit=200, type_=None) -> list[dict]:
        w, a = ["seq>?"], [int(after)]
        for k, v in (("specialist_id", specialist_id), ("job_id", job_id)):
            if v:
                w.append(f"{k}=?")
                a.append(v)
        if type_:
            w.append("type LIKE ?")
            a.append(type_ + "%")
        if after:
            rs = self.db.q(f"SELECT * FROM events WHERE {' AND '.join(w)} ORDER BY seq LIMIT ?", *a, min(int(limit), 1000))
        else:
            rs = self.db.q(f"SELECT * FROM events WHERE {' AND '.join(w)} ORDER BY seq DESC LIMIT ?", *a, min(int(limit), 1000))[::-1]
        for r in rs:
            r["data"] = json.loads(r["data"]) if r["data"] else None
        return rs

    # ---- 주소 검사(SSRF)
    def check_internal_url(self, url):
        p = urlparse(url)
        if p.scheme == "unix":
            return
        h = p.hostname or ""
        try:
            ok = ipaddress.ip_address(h).is_loopback
        except ValueError:
            ok = "." not in h and h != ""  # Compose 서비스 이름
        if p.scheme != "http" or not ok or p.username:
            raise HcmError("bad_url", "모듈 주소는 내부 서비스 이름이어야 합니다")

    def check_external_url(self, url, allow_private=None):
        p = urlparse(url)
        allowed = [h.strip() for h in self.cfg.env.get("HCM_ENGINE_ALLOWED_HOSTS", "").split(",") if h.strip()]
        if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
            raise HcmError("bad_url", "http 또는 https 주소만 등록할 수 있습니다")
        if p.hostname not in allowed:
            raise HcmError("host_not_allowed", f"허용 목록(HCM_ENGINE_ALLOWED_HOSTS)에 없는 호스트입니다: {p.hostname}", 403)
        try:
            ips = {ipaddress.ip_address(p.hostname)}
        except ValueError:
            try:
                ips = {ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(p.hostname, None)}
            except OSError:
                raise HcmError("bad_url", "호스트 주소를 확인할 수 없습니다")
        for ip in ips:
            if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
                raise HcmError("host_not_allowed", f"허용하지 않는 주소입니다: {ip}", 403)
            if (ip.is_private or ip.is_loopback) and str(ip) != str(allow_private or "") and p.hostname != allow_private:
                raise HcmError("private_address", f"사설 주소({ip})는 allow_private 에 같은 주소를 명시해야 합니다", 403)

    # ---- 초기 자료
    def seed(self, d: str):
        """저장소에 든 승인 데이터셋. SHA256SUMS 와 맞는 파일만 받는다."""
        root = pathlib.Path(d)
        sums = {}
        if (root / "SHA256SUMS").exists():
            sums = {n: h for h, n in (l.split("  ", 1) for l in (root / "SHA256SUMS").read_text().splitlines() if l)}
        for p in sorted(root.glob("*.json")):
            raw = p.read_bytes()
            if sums.get(p.name) != sha256(raw):
                self.event("seed.rejected", f"해시가 맞지 않아 쓰지 않았습니다: {p.name}")
                continue
            self.learning.add_dataset(json.loads(raw), "system", approve=True, source=f"저장소 config/seed/{p.name}")
        if not self.db.val("SELECT 1 FROM specialists"):
            goal = "가족관계와 그래프의 논리 추론, 단위 환산, 산술·리스트·문자열 알고리즘을 익힌다"
            first = None
            for m in self.registry.list("learning"):
                if m["status"] in ("active", "approved"):
                    v = self.models.create({"name": f"기본 모델 {m['version']}", "goal": goal, "category": "general", "engine": m["id"], "sharing": "verified", "teacher_curriculum": False}, "system")
                    if m["status"] == "active":
                        first = v["id"]
            if first:
                self.put_setting("#default_specialist", first)

    # ---- 작업 처리기
    def _handlers(self):
        h = self.jobs.handler

        @h("curriculum_plan")
        def _(ctx, p):
            sid = ctx.job["specialist_id"]
            sp = self.store.spec(sid)
            rev = self.curriculum.get(sid)["revision"]
            r = self.llm.complete(self.curriculum.teacher_prompt(sp), role="planner", lane="background", model=(sp["teachers"].get("planner") or ["auto"])[0], max_tokens=3000, temperature=0.2, specialist_id=sid, job_id=ctx.id, budget_sp=sp)
            if not r["ok"]:
                if r.get("retry_at"):
                    return {"_status": "completed", "summary": f"교사를 쓸 수 없어 초안을 유지합니다({r['code']})", "retry_at": r["retry_at"]}
                return {"summary": f"교사를 쓸 수 없어 초안을 유지합니다({r['code']})"}
            obj, notes = self.curriculum.clean(self.curriculum.parse_teacher(r["text"]), sp["exclusions"])
            good = [o for o in obj if o["evaluator"]]
            if not good:
                return {"summary": "교사 제안에 채점할 수 있는 목표가 없어 초안을 유지합니다", "notes": notes}
            if self.curriculum.get(sid)["revision"] != rev:
                return {"summary": "그 사이 커리큘럼이 바뀌어 적용하지 않았습니다"}
            c = self.curriculum.apply(sid, obj, source=f"teacher:{r['model']}", actor=ctx.job["actor"], notes=notes)
            return {"summary": f"교사 제안을 검사해 채택했습니다: 목표 {len(obj)}개", "revision": c["revision"], "notes": notes}

        @h("evaluate")
        def _(ctx, p):
            sid, out = ctx.job["specialist_id"], []
            for f in p.get("families") or [o["evaluator"] for o in self.curriculum.get(sid)["objectives"] if o["evaluator"] and o["state"] != "excluded"]:
                ctx.check()
                e = self.learning.evaluate(sid, f, n=int(p.get("n", 20)), seed=int(p.get("seed", 0)), revision=p.get("revision"), engine=p.get("engine"), job_id=ctx.id, phase="manual")
                out.append(e)
                ctx.event(f"{f}: {e['correct']}/{e['n']}", {"done": len(out)})
            return {"evaluations": out, "summary": f"{len(out)}개 계열 평가"}

        h("reevaluate")(lambda ctx, p: self.learning.reevaluate(ctx.job["specialist_id"], ctx.id))
        h("compress")(lambda ctx, p: self.learning.compress(ctx.job["specialist_id"], actor=ctx.job["actor"], job_id=ctx.id, dry_run=p.get("dry_run", False)))
        h("export")(self.port.export)
        h("import")(self.port.import_)
        h("merge")(self.models.merge)
        h("restore")(self.models.restore)
        h("transfer")(self.models.transfer)
        h("collab")(self.collab.run)
        h("llm_probe")(lambda ctx, p: {"results": self.llm.probe(p.get("model")), "summary": "모델 상태 확인"})
        h("compute_benchmark")(lambda ctx, p: {"runs": self.compute.benchmark()[:12], "summary": "장치 실측 완료"})

        @h("engine_execute")
        def _(ctx, p):
            pr = Principal(p["actor"], "", p["role"])
            r = self.engines.execute(p["engine"], p["op"], p.get("params"), p.get("artifact_id"), principal=pr, specialist_id=ctx.job["specialist_id"], job_id=ctx.id)
            return {**r, "summary": f"{p['op']} 완료"}

        @h("research")
        def _(ctx, p):
            return self.research(ctx, p)

    def _actions(self):
        a = self.approvals.action
        a("dataset")(lambda r, actor: self.learning.approve_dataset(r["target"], actor))
        a("activate_specialist")(lambda r, actor: self.models.activate(r["target"], actor))
        a("restore_in_place")(lambda r, actor: self.models.restore_in_place(r["target"], r["detail"]["revision"], r["detail"]["expected_revision"], actor))
        a("new_specialist")(lambda r, actor: self.models.create(r["detail"], actor))
        a("promote_module")(lambda r, actor: (self.registry.approve(r["target"], actor), {"module": r["target"], "note": "승인됨. 활성화는 모듈 화면에서 따로 합니다"})[1])

    # ---- 선택 연구(12): 엔진 전략 후보
    def research(self, ctx, p) -> dict:
        """연구 서비스가 만든 전략 후보를 복제 자료로만 평가하고, 나아지면 후보 모듈로 등록한다. 승격은 하지 않는다."""
        if not self.cfg("research.enabled"):
            raise HcmError("research_disabled", "연구 기능이 꺼져 있습니다(research.enabled)", 409)
        url = self.cfg.env.get("HCM_RESEARCH_URL")
        if not url:
            raise HcmError("engine_unavailable", "연구 서비스가 없습니다(docker compose --profile research)", 409)
        base = self.registry.row(p.get("module") or self.registry.active("learning"))
        gaps = self.db.q("SELECT gap,reason,SUM(count) n FROM gaps WHERE resolved_at IS NULL GROUP BY gap,reason ORDER BY n DESC LIMIT 20")
        r = Service(url, self.token, "연구 서비스", 600).post("/study", {"module": base["manifest"], "options": base["options"] or {}, "gaps": gaps, "seed": int(p.get("seed", 0)), "trials": int(p.get("trials", 6))}, timeout=600)
        best = r.get("best")
        out = {"hypotheses": r["hypotheses"], "baseline": r["baseline"], "trials": r["trials"], "best": best, "summary": "개선된 후보가 없습니다(결과는 기록했습니다)"}
        if best and self.cfg("research.automatic_candidate_registration"):
            m = {**base["manifest"], "id": f"{base['id']}+research.{ctx.id[-6:]}", "version": f"{base['version']}+research.{ctx.id[-6:]}"}
            self.registry.register(m, base["url"], ctx.job["actor"], options=best["options"], status="candidate")
            self.registry.check(m["id"])
            ap = self.approvals.create("promote_module", m["id"], f"연구 후보 승인: {m['id']}", {"baseline": r["baseline"], "best": best}, ctx.job["actor"])
            out.update(candidate=m["id"], approval_id=ap["id"], summary="후보 모듈을 등록했습니다. 관리자가 승인하기 전에는 쓰이지 않습니다")
        return out

    # ---- 백업
    def backup(self, actor) -> dict:
        """DB 일관 사본 + 해시. blob 은 내용 주소라 폴더째 복사하면 된다(scripts/backup.sh)."""
        name = f"hcm-{self.clock.iso()[:19].replace(':', '').replace('-', '')}-{secrets.token_hex(2)}.sqlite3"
        p = os.path.join(self.data, "backups", name)
        self.db.backup(p)
        v = self.verify_backup(name)
        self.audit(actor, "backup.create", name)
        return v

    def verify_backup(self, name) -> dict:
        import sqlite3
        if "/" in name or not name.endswith(".sqlite3"):
            raise HcmError("bad_request", "잘못된 백업 이름")
        p = os.path.join(self.data, "backups", name)
        if not os.path.exists(p):
            raise HcmError("not_found", "백업이 없습니다", 404)
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        try:
            ok = c.execute("PRAGMA integrity_check").fetchone()[0]
            v = c.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            miss = [s for (s,) in c.execute("SELECT DISTINCT sha256 FROM blob_refs") if not os.path.exists(self.blobs.path(s))]
            n = c.execute("SELECT COUNT(*) FROM specialists WHERE status<>'deleted'").fetchone()[0]
        finally:
            c.close()
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        return {"name": name, "bytes": os.path.getsize(p), "sha256": h.hexdigest(), "integrity": ok, "schema_version": v, "specialists": n, "missing_blobs": len(miss), "ok": ok == "ok" and not miss}

    def backups(self):
        d = os.path.join(self.data, "backups")
        return [{"name": n, "bytes": os.path.getsize(os.path.join(d, n)), "modified": os.path.getmtime(os.path.join(d, n))} for n in sorted(os.listdir(d), reverse=True) if n.endswith(".sqlite3")]

    # ---- 상태·수명
    def health(self) -> dict:
        try:
            db = self.db.val("SELECT 1") == 1
        except Exception:
            db = False
        return {"status": "ok" if db else "down", "db": db, "leader": self.db.val("SELECT owner FROM leases WHERE name='leader'") == self.scheduler.owner}

    def overview(self) -> dict:
        mods = []
        for m in self.registry.list():
            if m["status"] in ("removed", "rejected"):
                continue
            h = Service(m["url"], self.token, m["id"], 3).health(2)
            mods.append({"id": m["id"], "type": m["type"], "status": m["status"], "health": h.get("status"), "reason": h.get("reason")})
        w = self.setting("#worker_seen")
        return {"core": self.health(), "modules": mods, "engines": [{k: e[k] for k in ("id", "title", "status", "reason")} for e in self.engines.list()], "llm": self.llm.status(), "worker": {"last_seen": w, "alive": bool(w) and self.clock.time() - w["t"] < 30 if w else False},
                "learning_enabled": self.cfg("learning.enabled"), "default_specialist": self.default_specialist()}

    def start(self):
        def core_jobs(i):
            while not self.stop_ev.is_set():
                try:
                    if not self.jobs.run_one(f"{self.scheduler.owner}:{i}"):
                        self.jobs.wake.wait(0.5)
                        self.jobs.wake.clear()
                except Exception:
                    log.exception("작업 실행기 오류")
                    self.stop_ev.wait(1)
        self.llm.configure()
        ts = [threading.Thread(target=self.scheduler.loop, args=(self.stop_ev,), daemon=True, name="scheduler")]
        ts += [threading.Thread(target=core_jobs, args=(i,), daemon=True, name=f"core-job-{i}") for i in range(2)]
        ts.append(threading.Thread(target=self._warm, daemon=True, name="warmup"))
        for t in ts:
            t.start()
        self.threads = ts

    def _warm(self):
        """다른 서비스가 뜨기를 기다렸다가 상태 확인·목록 갱신·장치 실측을 한다."""
        for _ in range(60):
            if self.stop_ev.wait(1):
                return
            if self.llm.svc.health(2).get("status") != "down":
                break
        try:
            self.llm.configure()
            self.engines.probe_all()
            for m in self.registry.list():
                if m["status"] in ("active", "approved") and not m["contract"]:
                    self.registry.check(m["id"])
            if self.db.val("SELECT 1 FROM providers WHERE enabled=1"):
                self.llm.refresh()
            if self.cfg("compute.benchmark_on_startup"):
                self.jobs.create("compute_benchmark")
            for _ in range(30):  # 기본 엔진이 Core 보다 늦게 떴으면 정기 검사(5분)를 기다리지 않고 다시 본다
                late = [e["id"] for e in self.engines.list() if e["builtin"] and e["enabled"] and e["url"] and e["status"] != "available" and not e["spec"].get("profile") and str(e["reason"]).startswith("설치·연결되지 않음")]
                if not late or self.stop_ev.wait(2):
                    break
                for i in late:
                    self.engines.probe(i)
        except HcmError as e:
            log.warning("준비 작업: %s", e.message)
        except Exception:
            log.exception("준비 작업 오류")

    def close(self):
        self.stop_ev.set()
        self.jobs.wake.set()
        for t in self.threads:
            t.join(15)
        try:
            self.scheduler.resign()
        except Exception:
            pass
        self.db.close()


