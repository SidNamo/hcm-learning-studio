"""실측 지표·저장량·자원·quota(16, 17). 잴 수 없는 값은 None(N/A)으로 두고 추정값은 kind=estimated 로 표시한다."""
from __future__ import annotations

import csv
import io
import json
import os
import time

from hcm_common.errors import HcmError
from hcm_common.util import iso, parse_iso

from .db import free_bytes


def ratio(a, b, nd=4):
    return round(a / b, nd) if b else None


class Metrics:
    def __init__(self, core):
        self.c, self.db = core, core.db
        self.cpu_prev = None

    # ---- 자원
    def resources(self) -> dict:
        """Core 컨테이너와 호스트에서 읽을 수 있는 값. 모듈별 분리는 할 수 없다."""
        out = {"ts": self.c.clock.iso(), "scope": "host(/proc)", "per_model": None, "per_model_note": "worker 와 모듈을 여러 모델이 함께 써서 모델별 CPU·RAM 은 정확히 나눌 수 없습니다(N/A)"}
        try:
            def cpu():
                v = [int(x) for x in open("/proc/stat").readline().split()[1:9]]
                return v[3] + v[4], sum(v)
            if not self.cpu_prev:  # 첫 측정은 짧은 간격으로 두 번 읽는다
                self.cpu_prev = cpu()
                time.sleep(0.1)
            idle, tot = cpu()
            if self.cpu_prev and tot > self.cpu_prev[1]:
                out["cpu_percent"] = round(100 * (1 - (idle - self.cpu_prev[0]) / (tot - self.cpu_prev[1])), 1)
            else:
                out["cpu_percent"] = None
            self.cpu_prev = (idle, tot)
            m = {l.split(":")[0]: int(l.split()[1]) * 1024 for l in open("/proc/meminfo") if l.split()[1].isdigit()}
            out["ram_total"], out["ram_used"] = m["MemTotal"], m["MemTotal"] - m["MemAvailable"]
            out["core_rss"] = int(open("/proc/self/statm").read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, KeyError, ValueError, IndexError):
            out.update(cpu_percent=None, ram_total=None, ram_used=None)
        st = os.statvfs(self.c.blobs.root)
        out["disk_total"], out["disk_free"] = st.f_blocks * st.f_frsize, free_bytes(self.c.blobs.root)
        g = self.c.compute.gpu()
        out["gpu"] = g if g["available"] else {"available": False, "reason": g["reason"]}
        return out

    def put(self, name, value, sid="", kind="measured"):
        self.db.run("INSERT OR REPLACE INTO metrics(ts,specialist_id,name,value,kind) VALUES(?,?,?,?,?)", self.c.clock.iso(), sid, name, value, kind)

    def sample(self):
        """1분마다 한 번. 실제로 잰 값만 넣는다."""
        r = self.resources()
        with self.db.tx():
            for k in ("cpu_percent", "ram_used", "disk_free", "core_rss"):
                if r.get(k) is not None:
                    self.put(k, r[k])
            if r["gpu"].get("available"):
                for k in ("vram_used", "utilization"):
                    if r["gpu"].get(k) is not None:
                        self.put(f"gpu_{k}", r["gpu"][k])
            for s in self.db.q("SELECT id FROM specialists WHERE status IN('active','candidate','paused_quota')"):
                c = self.c.store.counts(s["id"])
                self.put("bytes_unique", self.storage(s["id"])["unique_bytes"], s["id"])
                self.put("verified_records", sum(v.get("verified", 0) for k, v in c.items() if k in ("fact", "rule", "capability", "program", "identity")), s["id"])
                self.put("capabilities", c.get("capability", {}).get("verified", 0) + c.get("program", {}).get("verified", 0), s["id"])
                p = self.c.curriculum.get(s["id"])["progress"]["value"]
                if p is not None:
                    self.put("curriculum_progress", p, s["id"])

    def downsample(self) -> int:
        """오래된 원자료는 시간 평균으로 줄이고, 보존 기간이 지나면 지운다."""
        now = self.c.clock.time()
        cut, old = iso(now - 86400 * self.c.cfg("storage.metrics_raw_days")), iso(now - 86400 * self.c.cfg("storage.metrics_days"))
        with self.db.tx() as c:
            c.execute("INSERT OR REPLACE INTO metrics(ts,specialist_id,name,value,kind,res) SELECT substr(ts,1,13)||':00:00.000Z',specialist_id,name,AVG(value),kind,'hour' FROM metrics WHERE res='raw' AND ts<? GROUP BY 1,2,3", (cut,))
            n = c.execute("DELETE FROM metrics WHERE res='raw' AND ts<?", (cut,)).rowcount
            c.execute("DELETE FROM metrics WHERE ts<?", (old,))
        return n

    def series(self, name, sid="", since=None, until=None, limit=2000) -> list[dict]:
        return self.db.q("SELECT ts,value,kind,res FROM metrics WHERE name=? AND specialist_id=? AND (? IS NULL OR ts>=?) AND (? IS NULL OR ts<=?) ORDER BY ts DESC LIMIT ?", name, sid, since, since, until, until, min(int(limit), 10000))[::-1]

    # ---- 저장량
    def storage(self, sid) -> dict:
        """논리 바이트(레코드 본문), 체크포인트·산출물 파일의 고유/공유 바이트."""
        self.c.store.spec(sid)
        t0 = time.monotonic()
        kinds = {r["kind"]: r["b"] for r in self.db.q("SELECT kind, SUM(LENGTH(CAST(body AS BLOB))+LENGTH(CAST(evidence AS BLOB))+LENGTH(CAST(source AS BLOB))+LENGTH(CAST(key AS BLOB))) b FROM records WHERE specialist_id=? GROUP BY kind", sid)}
        jr = self.db.val("SELECT COALESCE(SUM(LENGTH(CAST(changes AS BLOB))),0) FROM journal WHERE specialist_id=?", sid)
        ev = self.db.val("SELECT COALESCE(SUM(LENGTH(CAST(COALESCE(message,'')||COALESCE(data,'') AS BLOB))),0) FROM events WHERE specialist_id=?", sid)
        bl = self.db.q("SELECT DISTINCT r.owner_type t, b.sha256 s, b.bytes b, (SELECT COUNT(DISTINCT COALESCE(x.specialist_id,'')) FROM blob_refs x WHERE x.sha256=b.sha256) n FROM blob_refs r JOIN blobs b ON b.sha256=r.sha256 WHERE r.specialist_id=?", sid)
        blobs = {}
        for b in bl:
            d = blobs.setdefault(b["t"], {"unique": 0, "shared": 0})
            d["unique" if b["n"] == 1 else "shared"] += b["b"]
        logical = sum(kinds.values()) + jr + ev
        un, sh = sum(d["unique"] for d in blobs.values()), sum(d["shared"] for d in blobs.values())
        q = self.quota(sid)
        used = logical + un + sh
        return {"specialist_id": sid, "measured_at": self.c.clock.iso(), "records": kinds, "journal": jr, "logs": ev, "blobs": blobs, "weights": 0, "index": None, "index_note": "추론 색인은 메모리에서 다시 만들어 파일로 저장하지 않습니다", "logical_bytes": logical,
                "unique_bytes": logical + un, "shared_bytes": sh, "total_bytes": used, "allocated_bytes": None, "allocated_note": "SQLite 페이지를 여러 모델이 함께 써서 모델별 실제 할당량은 N/A 입니다", "estimated": False, "remote_weights": "NVIDIA 원격 가중치는 로컬 용량이 아니므로 제외",
                "quota_bytes": q, "quota_ratio": ratio(used, q), "ms": round((time.monotonic() - t0) * 1000, 2)}

    def quota(self, sid) -> int:
        return self.db.val("SELECT quota_bytes FROM specialists WHERE id=?", sid) or self.c.cfg("storage.model_quota_bytes")

    def total(self) -> dict:
        db = sum(os.path.getsize(self.db.path + s) for s in ("", "-wal", "-shm") if os.path.exists(self.db.path + s))
        disk = 0
        for d, _, fs in os.walk(self.c.blobs.root):
            for f in fs:
                try:
                    disk += os.stat(os.path.join(d, f)).st_blocks * 512
                except OSError:
                    pass
        b = self.db.one("SELECT COALESCE(SUM(bytes),0) s, COUNT(*) n FROM blobs")
        refs = self.db.val("SELECT COALESCE(SUM(b.bytes),0) FROM blob_refs r JOIN blobs b ON b.sha256=r.sha256")
        per = [{k: s[k] for k in ("specialist_id", "logical_bytes", "unique_bytes", "shared_bytes", "total_bytes", "quota_bytes", "quota_ratio")} for s in (self.storage(r["id"]) for r in self.db.q("SELECT id FROM specialists WHERE status<>'deleted'"))]
        try:
            pages = {r["name"]: r["b"] for r in self.db.q("SELECT name, SUM(pgsize) b FROM dbstat GROUP BY name ORDER BY b DESC LIMIT 12")}
        except Exception:
            pages = None
        gq = self.c.cfg("storage.global_quota_bytes")
        return {"measured_at": self.c.clock.iso(), "db_bytes": db, "db_tables": pages, "blob_bytes": b["s"], "blob_count": b["n"], "blob_allocated_bytes": disk, "dedup_saved_bytes": refs - b["s"], "total_bytes": db + b["s"], "global_quota_bytes": gq, "global_ratio": ratio(db + b["s"], gq), "disk_free": free_bytes(self.c.blobs.root),
                "docker_images": None, "docker_note": "Docker 소켓을 주지 않으므로 이미지 용량은 볼 수 없습니다. 호스트에서 docker system df 로 확인하세요", "models": per, "shared_note": "공유 blob 은 전체 합계에 한 번만 셉니다"}

    def check_quota(self, sid) -> dict:
        """80% 경고, 100% 에서 새 학습 일시정지. 채팅·조회·백업은 계속된다."""
        s, sp = self.storage(sid), self.c.store.spec(sid)
        warn = self.c.cfg("storage.warn_ratio")
        g = self.total_fast()
        over = s["total_bytes"] >= s["quota_bytes"] or g >= self.c.cfg("storage.global_quota_bytes") or free_bytes(self.c.blobs.root) < self.c.cfg("storage.min_free_bytes")
        st = "exceeded" if over else "warning" if s["quota_ratio"] >= warn else "ok"
        if over and sp["status"] == "active":
            self.db.update("specialists", {"id": sid}, status="paused_quota", status_reason="저장 한도를 넘어 새 학습을 멈췄습니다. 채팅·조회·내보내기는 됩니다")
            self.c.event("storage.quota_exceeded", f"저장 한도 초과: {s['total_bytes']}/{s['quota_bytes']}", sid)
        elif not over and sp["status"] == "paused_quota":
            self.db.update("specialists", {"id": sid}, status="active", status_reason=None)
            self.c.event("storage.quota_recovered", "저장 한도 안으로 돌아와 학습을 다시 할 수 있습니다", sid)
        if st == "warning" and (sp["meta"].get("quota_warned") or 0) < s["total_bytes"] * 0.99:
            self.c.event("storage.quota_warning", f"저장량이 한도의 {s['quota_ratio']*100:.0f}% 입니다", sid)
            self.db.update("specialists", {"id": sid}, meta={**self.c.store.spec(sid)["meta"], "quota_warned": s["total_bytes"]})
        return {"state": st, "total_bytes": s["total_bytes"], "quota_bytes": s["quota_bytes"], "ratio": s["quota_ratio"]}

    def total_fast(self) -> int:
        return os.path.getsize(self.db.path) + (self.db.val("SELECT COALESCE(SUM(bytes),0) FROM blobs") or 0)

    def expire(self):
        """보관 기한(내보내기·가져오기 ZIP 7일)이 지난 산출물과 30일 지난 로그를 지운다."""
        with self.db.tx():
            for e in self.db.q("SELECT id FROM artifacts WHERE expires_at IS NOT NULL AND expires_at<?", self.c.clock.iso()):
                self.c.blobs.unref("artifact", e["id"])
                self.db.run("DELETE FROM artifacts WHERE id=?", e["id"])
            self.db.run("DELETE FROM events WHERE ts<?", iso(self.c.clock.time() - 86400 * 30))

    def cleanup(self, actor, dry_run=True) -> dict:
        """참조 없는 blob, 만료 산출물, 오래된 로그 정리. 검증 지식·보호 체크포인트는 대상이 아니다."""
        before, cut = self.total_fast(), iso(self.c.clock.time() - 86400 * 30)
        exp = self.db.q("SELECT id,bytes FROM artifacts WHERE expires_at IS NOT NULL AND expires_at<?", self.c.clock.iso())
        logs = self.db.val("SELECT COUNT(*) FROM events WHERE ts<?", cut)
        est = self.c.blobs.gc(dry_run=True)
        out = {"dry_run": dry_run, "unreferenced": est, "expired_artifacts": len(exp), "old_events": logs, "estimated_bytes": est["estimated_bytes"] + sum(e["bytes"] for e in exp)}
        if not dry_run:
            self.expire()
            out["freed"] = self.c.blobs.gc()
            self.db.conn().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.db.conn().execute("VACUUM")
            out["actual_saved_bytes"] = before - self.total_fast()
            self.c.audit(actor, "storage.cleanup", None, out)
        return out

    # ---- 학습·API 지표
    def model(self, sid, since=None, until=None) -> dict:
        sp = self.c.store.spec(sid)
        rng = "AND (? IS NULL OR ts>=?) AND (? IS NULL OR ts<=?)"
        a = (since, since, until, until)
        ev = self.db.q(f"SELECT family,phase,split,n,correct,wrong,abstain,p50_ms,p95_ms,revision,ts,seed,dataset_rev,engine FROM evaluations WHERE specialist_id=? {rng} ORDER BY ts", sid, *a)
        fam = {}
        for e in ev:
            if e["split"] == "holdout" and e["phase"] not in ("before",):
                fam[e["family"]] = {**e, "accuracy": ratio(e["correct"], e["n"]), "coverage": ratio(e["n"] - e["abstain"], e["n"]), "error_rate": ratio(e["wrong"], e["n"]), "ci95": wilson(e["correct"], e["n"])}
        first = {}
        for e in ev:
            if e["phase"] == "before":
                first.setdefault(e["family"], ratio(e["correct"], e["n"]))
        js = self.db.q(f"SELECT status,result,active_seconds,created_at ts FROM jobs WHERE specialist_id=? AND type='learning_cycle' {rng.replace('ts', 'created_at')}", sid, *a)
        rs = [json.loads(j["result"]) for j in js if j["result"]]
        ver, cand, rej, dup = (sum(r.get(k) or 0 for r in rs if isinstance(r.get(k), int)) for k in ("verified", "candidate", "rejected", "duplicates"))
        api = self.api(sid, since, until)
        s, active = self.storage(sid), sp["active_seconds"]
        caps = self.c.store.counts(sid)
        nc = caps.get("capability", {}).get("verified", 0) + caps.get("program", {}).get("verified", 0) + caps.get("rule", {}).get("verified", 0)
        inf = self.db.one(f"SELECT COUNT(*) n, SUM(status='answered') ok, SUM(status IN('abstain','empty')) ab, AVG(latency_ms) ms FROM inferences WHERE specialist_id=? {rng}", sid, *a)
        wall = self.c.clock.time() - parse_iso(sp["created_at"])
        return {"specialist_id": sid, "period": {"since": since, "until": until}, "evaluations": fam, "first_accuracy": first, "regressions": sum(bool(r.get("regression")) for r in rs), "cycles": len(js), "completed_cycles": sum(j["status"] == "completed" for j in js),
                "verification": {"verified": ver, "candidate": cand, "rejected": rej, "duplicates": dup, "pass_rate": ratio(ver, ver + cand + rej), "duplicate_rate": ratio(dup, ver + cand + rej + dup)}, "active_learning_seconds": round(active, 1), "wall_seconds": round(wall, 1), "api": api,
                "inference": {"count": inf["n"], "answered": inf["ok"] or 0, "abstained": inf["ab"] or 0, "abstain_rate": ratio(inf["ab"] or 0, inf["n"]), "mean_ms": round(inf["ms"], 2) if inf["ms"] is not None else None},
                "efficiency": {"new_abilities": nc, "per_active_hour": ratio(nc, active / 3600) if active else None, "per_mb": ratio(nc, s["total_bytes"] / 1e6), "per_api_request": ratio(nc, api["requests"]), "per_1k_tokens": ratio(nc, api["tokens"] / 1000), "note": "분모가 0이면 N/A"},
                "conditions": {"split": "holdout", "note": "같은 family·표본 수·dataset_rev 끼리만 비교하세요. 분야가 다른 점수를 순위로 매기지 않습니다"}}

    def growth(self, sid, since=None, until=None) -> dict:
        pts = self.db.q("SELECT ts,revision,json_array_length(changes) changes,reason FROM journal WHERE specialist_id=? AND (? IS NULL OR ts>=?) AND (? IS NULL OR ts<=?) ORDER BY revision", sid, since, since, until, until)
        ev = self.db.q("SELECT ts,family,phase,correct,n,abstain,revision FROM evaluations WHERE specialist_id=? AND split='holdout' ORDER BY ts", sid)
        return {"specialist_id": sid, "commits": pts[-1000:], "evaluations": [{**e, "accuracy": ratio(e["correct"], e["n"])} for e in ev][-1000:], "series": {k: self.series(k, sid, since, until) for k in ("bytes_unique", "verified_records", "capabilities", "curriculum_progress")}}

    def api(self, sid=None, since=None, until=None) -> dict:
        w, a = "(? IS NULL OR ts>=?) AND (? IS NULL OR ts<=?)", [since, since, until, until]
        if sid:
            w += " AND specialist_id=?"
            a.append(sid)
        r = self.db.one(f"SELECT COUNT(*) calls, COALESCE(SUM(attempts),0) requests, COALESCE(SUM(prompt_tokens),0) pt, COALESCE(SUM(completion_tokens),0) ct, COALESCE(SUM(n503),0) n503, COALESCE(SUM(n429),0) n429, SUM(status='ok') ok, SUM(tokens_estimated) est, SUM(free=0) unk FROM llm_calls WHERE {w} AND status<>'running'", *a)
        ms = [x["latency_ms"] for x in self.db.q(f"SELECT latency_ms FROM llm_calls WHERE {w} AND status='ok' ORDER BY latency_ms", *a)]
        by = self.db.q(f"SELECT model, role, COUNT(*) calls, SUM(attempts) requests, SUM(status='ok') ok, SUM(n503) n503, SUM(n429) n429, SUM(prompt_tokens+completion_tokens) tokens, AVG(latency_ms) mean_ms FROM llm_calls WHERE {w} GROUP BY model, role", *a)
        return {"calls": r["calls"], "requests": r["requests"], "tokens": r["pt"] + r["ct"], "prompt_tokens": r["pt"], "completion_tokens": r["ct"], "tokens_estimated_calls": r["est"] or 0, "http_503": r["n503"], "http_429": r["n429"], "success_rate": ratio(r["ok"] or 0, r["calls"]),
                "p50_ms": ms[len(ms) // 2] if ms else None, "p95_ms": ms[min(len(ms) - 1, int(len(ms) * .95))] if ms else None, "by_model": by, "cost": {"value": 0 if r["calls"] and not r["unk"] else None, "unverified_calls": r["unk"] or 0, "note": f"무료로 확인되지 않은 모델 호출 {r['unk']}회가 있어 비용을 알 수 없습니다. 제공자 화면에서 확인하세요" if r["unk"] else "무료로 확인된 모델만 호출했습니다. 실제 청구는 제공자 화면에서 확인하세요"}}

    def compare(self, ids: list[str], families=None, n=20, seed=61) -> dict:
        """같은 문제·같은 표본으로 지금 다시 평가해 비교한다. 겹치는 평가 계열이 없으면 순위를 내지 않는다."""
        if not 2 <= len(ids) <= 6:
            raise HcmError("bad_request", "2~6개 모델을 고르세요")
        fs = {i: {o["evaluator"] for o in self.c.curriculum.get(i)["objectives"] if o["evaluator"] and o["state"] != "excluded" and not o["evaluator"].startswith("code:")} for i in ids}
        fams = families or sorted(set.intersection(*fs.values()))[:8]
        res = {f: {i: {**{k: v for k, v in self.c.learning.evaluate(i, f, n=n, seed=seed, save=False).items() if k in ("n", "correct", "wrong", "abstain", "accuracy", "p50_ms", "revision", "engine")}} for i in ids} for f in fams}
        for f in res:
            for i in ids:
                res[f][i]["ci95"] = wilson(res[f][i]["correct"], res[f][i]["n"])
        return {"specialists": {i: self.c.store.spec(i)["name"] for i in ids}, "families": fams, "results": res, "conditions": {"split": "holdout", "seed": seed, "n": n, "llm": "사용 안 함"}, "note": None if fams else "공통 평가 계열이 없어 비교할 수 없습니다. 분야가 다른 점수는 순위로 매기지 않습니다"}

    def report(self, sid, fmt="json") -> tuple[bytes, str]:
        d = {"generated_at": self.c.clock.iso(), "model": self.c.models.view(sid), "metrics": self.model(sid), "storage": self.storage(sid), "growth": self.growth(sid), "resources": self.resources()}
        if fmt == "json":
            return json.dumps(d, ensure_ascii=False, indent=1).encode(), "application/json"
        if fmt != "csv":
            raise HcmError("bad_request", "형식은 json 또는 csv 입니다")
        b = io.StringIO()
        w = csv.writer(b)
        w.writerow(["ts", "family", "phase", "revision", "n", "correct", "abstain", "accuracy"])
        for e in d["growth"]["evaluations"]:
            w.writerow([e[k] if e[k] is not None else "N/A" for k in ("ts", "family", "phase", "revision", "n", "correct", "abstain", "accuracy")])
        return ("\ufeff" + b.getvalue()).encode(), "text/csv"


def wilson(k, n, z=1.96):
    """비율의 95% 신뢰구간(Wilson)."""
    if not n:
        return None
    p, d = k / n, 1 + z * z / n
    c, h = (p + z * z / (2 * n)) / d, z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** .5) / d
    return [round(max(0, c - h), 4), round(min(1, c + h), 4)]
