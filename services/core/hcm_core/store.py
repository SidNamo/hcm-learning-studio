"""전문 모델 상태 저장소: 레코드, journal(before/after), 체크포인트, 내용 주소 blob, tombstone.

상태는 모두 레코드다. 한 번의 commit 이 revision 하나이고, 임의 revision 은 체크포인트 + journal 재생으로 다시 만든다.
"""
from __future__ import annotations

import gzip
import json
import os
import tempfile
import threading

from hcm_common import SCHEMA_VERSION, knowledge
from hcm_common.errors import HcmError
from hcm_common.util import cjson, iso, new_id, parse_iso, redact_obj, sha256

from .db import DB

MOD = 1 << 256
REC_COLS = "id,kind,key,status,scope,body,evidence,source,hash,created_rev,updated_rev,updated_at"


def rec_hash(r: dict) -> str:
    return sha256(cjson([r["kind"], r["key"], r["status"], r.get("scope", "public"), r["body"], r.get("evidence", []), r.get("source", {})]))


def infer_rec_hash(r: dict) -> int:
    """추론 결과에 영향을 주는 부분만의 해시. 관계없는 commit 뒤에도 모듈 캐시를 다시 쓸 수 있다."""
    if r["status"] != "verified" or r["kind"] not in knowledge.INFER_KINDS or r.get("scope", "public") != "public":
        return 0
    return int(sha256(cjson([r["kind"], r["key"], r["body"]])), 16)


def _row(r) -> dict:
    d = dict(r)
    for k in ("body", "evidence", "source"):
        d[k] = json.loads(d[k])
    return d


class Blobs:
    """내용 주소 저장소. 같은 내용은 한 번만 저장하고 참조를 센다."""

    def __init__(self, db: DB, root: str):
        self.db, self.root = db, root
        os.makedirs(root, exist_ok=True)

    def path(self, sha):
        if len(sha) != 64 or not all(c in "0123456789abcdef" for c in sha):
            raise HcmError("bad_blob", "잘못된 blob 주소")
        return os.path.join(self.root, sha[:2], sha)

    def put(self, data: bytes, owner_type, owner_id, specialist_id=None, mime=None) -> str:
        sha = sha256(data)
        p = self.path(sha)
        if not os.path.exists(p):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p))
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp, p)
            except BaseException:
                if os.path.exists(tmp):
                    os.remove(tmp)
                raise
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO blobs VALUES(?,?,?,?)", (sha, len(data), self.db.clock.iso(), mime))
            c.execute("INSERT OR IGNORE INTO blob_refs VALUES(?,?,?,?)", (sha, owner_type, owner_id, specialist_id))
        return sha

    def get(self, sha) -> bytes:
        try:
            with open(self.path(sha), "rb") as f:
                data = f.read()
        except FileNotFoundError:
            raise HcmError("blob_missing", f"저장된 파일이 없습니다: {sha[:12]}", 410)
        if sha256(data) != sha:
            raise HcmError("blob_corrupt", f"저장된 파일의 해시가 다릅니다: {sha[:12]}", 500)
        return data

    def unref(self, owner_type, owner_id):
        self.db.run("DELETE FROM blob_refs WHERE owner_type=? AND owner_id=?", owner_type, owner_id)

    def gc(self, dry_run=False) -> dict:
        """참조 없는 blob 정리. 참조가 하나라도 있으면 지우지 않는다."""
        with self.db.tx():
            rows = self.db.q("SELECT sha256,bytes FROM blobs b WHERE NOT EXISTS(SELECT 1 FROM blob_refs r WHERE r.sha256=b.sha256)")
            est = sum(r["bytes"] for r in rows)
            freed = 0
            if not dry_run:
                for r in rows:
                    self.db.run("DELETE FROM blobs WHERE sha256=?", r["sha256"])
                    p = self.path(r["sha256"])
                    if os.path.exists(p):
                        freed += os.path.getsize(p)
                        os.remove(p)
        return {"count": len(rows), "estimated_bytes": est, "freed_bytes": freed, "dry_run": dry_run}


class Store:
    def __init__(self, db: DB, blobs: Blobs, cfg):
        self.db, self.blobs, self.cfg, self.clock = db, blobs, cfg, db.clock
        self.cache, self.cache_lock = {}, threading.Lock()

    # ---- 조회
    def spec(self, sid) -> dict:
        r = self.db.one("SELECT * FROM specialists WHERE id=?", sid)
        if not r or r["status"] == "deleted":
            raise HcmError("not_found", f"전문 모델을 찾을 수 없습니다: {sid}", 404)
        for k in ("exclusions", "teachers", "exec_engines", "budget", "schedule", "meta"):
            r[k] = json.loads(r[k])
        return r

    def rec(self, sid, rid) -> dict | None:
        r = self.db.one(f"SELECT {REC_COLS} FROM records WHERE specialist_id=? AND id=?", sid, rid)
        return _row(r) if r else None

    def records(self, sid, kind=None, status=None, scope=None, limit=None, offset=0, search=None) -> list[dict]:
        w, a = ["specialist_id=?"], [sid]
        for col, v in (("kind", kind), ("status", status), ("scope", scope)):
            if v:
                vs = v if isinstance(v, (list, tuple)) else [v]
                w.append(f"{col} IN ({','.join('?' * len(vs))})")
                a += vs
        if search:
            w.append("(key LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')")
            s = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            a += [s, s]
        sql = f"SELECT {REC_COLS} FROM records WHERE {' AND '.join(w)} ORDER BY kind, id"
        if limit is not None:
            sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
        return [_row(r) for r in self.db.conn().execute(sql, a)]

    def counts(self, sid) -> dict:
        out = {}
        for r in self.db.q("SELECT kind,status,COUNT(*) n FROM records WHERE specialist_id=? GROUP BY kind,status", sid):
            out.setdefault(r["kind"], {})[r["status"]] = r["n"]
        return out

    # ---- commit
    def commit(self, sid, changes: list[dict], *, expected_rev=None, actor="system", reason="", job_id=None, idem=None, allow_tombstoned=False) -> dict:
        """changes: {op: put, kind, body, status, evidence?, source?, scope?} | {op: status, id, status, evidence?} | {op: delete, id}."""
        with self.db.tx() as c:
            sp = self.spec(sid)
            if idem:
                j = self.db.one("SELECT revision FROM journal WHERE specialist_id=? AND idempotency_key=?", sid, idem)
                if j:
                    return {"revision": j["revision"], "changed": 0, "duplicate": True}
            if expected_rev is not None and sp["revision"] != expected_rev:
                raise HcmError("revision_conflict", f"상태가 바뀌었습니다(기대 {expected_rev}, 현재 {sp['revision']})", 409, current=sp["revision"])
            rev, now = sp["revision"] + 1, self.clock.iso()
            tomb = {r["record_id"] for r in self.db.q("SELECT record_id FROM tombstones WHERE specialist_id=?", sid)}
            log, sh, ih = [], int(sp["state_hash"], 16), int(sp["infer_hash"], 16)
            seen = set()
            for ch in changes:
                if ch["op"] == "put":
                    body = knowledge.normalize(ch["kind"], redact_obj(ch["body"]))
                    key = knowledge.record_key(ch["kind"], body)
                    rid = knowledge.record_id(ch["kind"], key)
                else:
                    rid = ch["id"]
                if rid in seen:
                    continue
                seen.add(rid)
                old = self.rec(sid, rid)
                if ch["op"] == "delete":
                    if not old:
                        continue
                    new = None
                elif ch["op"] == "status":
                    if not old:
                        raise HcmError("not_found", f"레코드가 없습니다: {rid}", 404)
                    new = {**old, "status": ch["status"], "evidence": (old["evidence"] + ch["evidence"])[-8:] if ch.get("evidence") else old["evidence"]}
                else:
                    if rid in tomb and not allow_tombstoned:
                        continue
                    new = {"id": rid, "kind": ch["kind"], "key": key, "status": ch.get("status", "candidate"), "scope": ch.get("scope", "public"), "body": body,
                           "evidence": ch.get("evidence") or [], "source": redact_obj(ch.get("source") or {}), "created_rev": old["created_rev"] if old else rev}
                if new:
                    new["hash"] = rec_hash(new)
                    if old and old["hash"] == new["hash"]:
                        continue
                    new["updated_rev"], new["updated_at"] = rev, now
                if old:
                    sh, ih = (sh - int(old["hash"], 16)) % MOD, (ih - infer_rec_hash(old)) % MOD
                if new:
                    sh, ih = (sh + int(new["hash"], 16)) % MOD, (ih + infer_rec_hash(new)) % MOD
                    c.execute(f"INSERT OR REPLACE INTO records(specialist_id,{REC_COLS}) VALUES({','.join('?' * 13)})",
                              (sid, rid, new["kind"], new["key"], new["status"], new["scope"], cjson(new["body"]), cjson(new["evidence"]), cjson(new["source"]),
                               new["hash"], new["created_rev"], rev, now))
                else:
                    c.execute("DELETE FROM records WHERE specialist_id=? AND id=?", (sid, rid))
                self._deps(c, sid, rid, new)
                log.append({"id": rid, "before": old, "after": new})
            if not log:
                return {"revision": sp["revision"], "changed": 0}
            cur = self.db.val("SELECT json_extract(body,'$.revision') FROM records WHERE specialist_id=? AND kind='curriculum'", sid)
            c.execute("INSERT INTO journal VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (sid, rev, sp["revision"], now, cjson(log), f"{sh:x}", f"{ih:x}", sp["engine"], SCHEMA_VERSION, cur, job_id, actor, reason, idem))
            c.execute("UPDATE specialists SET revision=?,state_hash=?,infer_hash=?,updated_at=? WHERE id=?", (rev, f"{sh:x}", f"{ih:x}", now, sid))
        self.auto_checkpoint(sid)
        return {"revision": rev, "changed": len(log), "ids": [l["id"] for l in log]}

    def _deps(self, c, sid, rid, new):
        c.execute("DELETE FROM dependencies WHERE specialist_id=? AND record_id=?", (sid, rid))
        if new:
            d = knowledge.depends(new["kind"], new["body"])
            rows = [("pred", p) for p in d["preds"]] + [("cap", p) for p in d["caps"]] + [("rec", r) for r in new["source"].get("derived_from", [])]
            c.executemany("INSERT OR IGNORE INTO dependencies VALUES(?,?,?,?)", [(sid, rid, t, p) for t, p in rows])

    def dependents(self, sid, rid) -> list[dict]:
        """이 레코드가 없어지면 근거를 잃는 레코드를 의존성 DAG 를 따라 찾는다."""
        out, todo, seen = [], [self.rec(sid, rid)], {rid}
        while todo:
            r = todo.pop(0)
            if not r:
                continue
            w = [("rec", r["id"])]
            if r["kind"] == "capability":
                w.append(("cap", r["body"]["name"]))
            if r["kind"] in ("fact", "rule"):
                pred = r["body"]["pred"] if r["kind"] == "fact" else r["key"].split("(")[0]
                left = [x for x in self.records(sid, ("fact", "rule"), "verified") if x["id"] not in seen and
                        (x["body"]["pred"] if x["kind"] == "fact" else x["key"].split("(")[0]) == pred]
                if not left:  # 그 술어를 정의하는 것이 더 없을 때만 규칙이 근거를 잃는다
                    w.append(("pred", pred))
            for t, d in w:
                for x in self.db.q("SELECT record_id FROM dependencies WHERE specialist_id=? AND dep_type=? AND dep=?", sid, t, d):
                    if x["record_id"] not in seen:
                        seen.add(x["record_id"])
                        y = self.rec(sid, x["record_id"])
                        if y and y["status"] in ("verified", "candidate"):
                            out.append(y)
                            todo.append(y)
        return out

    def remove(self, sid, rid, *, actor, reason="", mode="delete", expected_rev=None) -> dict:
        """삭제·폐기와 파생 결과 무효화를 한 commit 으로. 파생물은 candidate 로 내려 재검증을 기다린다."""
        r = self.rec(sid, rid)
        if not r:
            raise HcmError("not_found", "레코드가 없습니다", 404)
        dep = [d for d in self.dependents(sid, rid) if d["status"] == "verified"]
        ch = [{"op": "delete", "id": rid} if mode == "delete" else {"op": "status", "id": rid, "status": mode}]
        ch += [{"op": "status", "id": d["id"], "status": "candidate", "evidence": [{"verifier": "dependency", "version": "1", "verdict": "invalidated", "reason": f"근거 {rid} 가 없어짐"}]} for d in dep]
        res = self.commit(sid, ch, expected_rev=expected_rev, actor=actor, reason=reason or f"{mode} {rid}")
        return {**res, "invalidated": [d["id"] for d in dep]}

    def erase(self, sid, rid, *, actor, reason) -> dict:
        """개인정보 삭제: 현재 상태·journal·체크포인트에서 내용을 지우고 tombstone 을 남겨 복원·가져오기로 되살아나지 않게 한다."""
        with self.db.tx() as c:
            inv = self.remove(sid, rid, actor=actor, reason="개인정보 삭제") if self.rec(sid, rid) else {}
            c.execute("INSERT OR REPLACE INTO tombstones VALUES(?,?,?,?,?)", (sid, rid, self.clock.iso(), actor, reason))
            n = 0
            for j in self.db.q("SELECT revision,changes FROM journal WHERE specialist_id=? AND instr(changes,?)>0", sid, rid):
                chs = json.loads(j["changes"])
                for ch in chs:
                    if ch["id"] == rid:
                        for k in ("before", "after"):
                            if ch[k]:
                                ch[k] = {"id": rid, "kind": ch[k]["kind"], "hash": ch[k]["hash"], "erased": True}
                                n += 1
                c.execute("UPDATE journal SET changes=? WHERE specialist_id=? AND revision=?", (cjson(chs), sid, j["revision"]))
            for cp in self.db.q("SELECT * FROM checkpoints WHERE specialist_id=?", sid):
                snap = self._load(cp["blob"])
                if any(r["id"] == rid for r in snap["records"]):
                    snap["records"] = [r if r["id"] != rid else {"id": rid, "kind": r["kind"], "hash": r["hash"], "erased": True} for r in snap["records"]]
                    self.blobs.unref("checkpoint", cp["id"])
                    data = gzip.compress(cjson(snap).encode(), mtime=0)
                    sha = self.blobs.put(data, "checkpoint", cp["id"], sid)
                    c.execute("UPDATE checkpoints SET blob=?,bytes=? WHERE id=?", (sha, len(data), cp["id"]))
                    n += 1
        with self.cache_lock:
            self.cache.clear()
        self.blobs.gc()
        return {**inv, "erased": rid, "scrubbed": n}

    # ---- 체크포인트와 시점 재구성
    def _load(self, sha):
        return json.loads(gzip.decompress(self.blobs.get(sha)))

    def checkpoint(self, sid, *, reason="manual", name=None, protected=False, revision=None) -> dict:
        with self.db.tx():
            sp = self.spec(sid)
            if revision is None or revision == sp["revision"]:
                rev, recs, sh, ih, ts = sp["revision"], self.records(sid), sp["state_hash"], sp["infer_hash"], None
            else:
                st = self.state_at(sid, revision)
                rev, recs, sh, ih = revision, st["records"], st["state_hash"], st["infer_hash"]
                ts = st["ts"]
            ts = ts or self.db.val("SELECT ts FROM journal WHERE specialist_id=? AND revision=?", sid, rev) or sp["created_at"]
            ex = self.db.one("SELECT * FROM checkpoints WHERE specialist_id=? AND revision=? AND state_hash=? ORDER BY protected DESC LIMIT 1", sid, rev, sh)
            if ex and not name and (ex["protected"] or not protected):
                return ex
            data = gzip.compress(cjson({"specialist_id": sid, "revision": rev, "state_hash": sh, "infer_hash": ih, "schema_version": SCHEMA_VERSION, "records": recs}).encode(), mtime=0)
            cid = new_id("ckpt")
            sha = self.blobs.put(data, "checkpoint", cid, sid)
            row = dict(id=cid, specialist_id=sid, revision=rev, ts=ts, name=name, reason=reason, protected=int(protected), blob=sha, state_hash=sh, infer_hash=ih, records=len(recs), bytes=len(data), created_at=self.clock.iso())
            self.db.insert("checkpoints", **row)
            self.prune(sid)
            return row

    def auto_checkpoint(self, sid):
        cp = self.db.one("SELECT revision,created_at FROM checkpoints WHERE specialist_id=? ORDER BY revision DESC LIMIT 1", sid)
        rev = self.db.val("SELECT revision FROM specialists WHERE id=?", sid)
        if not cp:
            if rev >= self.cfg("storage.snapshot_every_commits"):
                self.checkpoint(sid, reason="periodic")
        elif rev - cp["revision"] >= self.cfg("storage.snapshot_every_commits") or rev > cp["revision"] and self.clock.time() - parse_iso(cp["created_at"]) >= self.cfg("storage.snapshot_every_seconds"):
            self.checkpoint(sid, reason="periodic")

    def prune(self, sid):
        """보호되지 않은 체크포인트를 보존 개수까지 줄인다. 보존 기간 안의 journal 재생에 필요한 것은 남긴다."""
        keep = int(self.cfg("storage.checkpoint_retention"))
        cps = self.db.q("SELECT id,revision,ts FROM checkpoints WHERE specialist_id=? AND protected=0 ORDER BY revision DESC,created_at DESC", sid)
        first = self.db.val("SELECT MIN(revision) FROM journal WHERE specialist_id=?", sid)
        for cp in cps[keep:]:
            # journal 이 1번부터 있으면 어떤 체크포인트도 재생에 필수는 아니다
            older = self.db.val("SELECT COUNT(*) FROM checkpoints WHERE specialist_id=? AND revision<=? AND id<>?", sid, cp["revision"], cp["id"])
            if first == 1 or older:
                self.db.run("DELETE FROM checkpoints WHERE id=?", cp["id"])
                self.blobs.unref("checkpoint", cp["id"])

    def prune_journal(self, sid) -> int:
        """보존 기간이 지난 journal 정리. 경계에 체크포인트를 먼저 만들어 남은 기간의 복원을 보장한다."""
        cut = iso(self.clock.time() - 86400 * self.cfg("storage.journal_days"))
        rev = self.db.val("SELECT MAX(revision) FROM journal WHERE specialist_id=? AND ts<?", sid, cut)
        if not rev:
            return 0
        with self.db.tx():
            if not self.db.val("SELECT 1 FROM checkpoints WHERE specialist_id=? AND revision=?", sid, rev):
                self.checkpoint(sid, reason="journal_boundary", revision=rev)
            return self.db.run("DELETE FROM journal WHERE specialist_id=? AND revision<=?", sid, rev)

    def range(self, sid) -> dict:
        """실제로 정확히 복원할 수 있는 범위."""
        sp = self.spec(sid)
        cps = self.db.q("SELECT id,revision,ts,name,reason,protected,records,bytes,created_at FROM checkpoints WHERE specialist_id=? ORDER BY revision", sid)
        jr = [r["revision"] for r in self.db.q("SELECT revision FROM journal WHERE specialist_id=? ORDER BY revision", sid)]
        have, bases = set(jr), {0} | {c["revision"] for c in cps}
        ok, cont = set(), False
        for r in range(0, sp["revision"] + 1):
            cont = r in bases and (r > 0 or 1 in have or sp["revision"] == 0) or cont and r in have
            if cont:
                ok.add(r)
        oldest = min(ok) if ok else None
        spans = []
        for r in sorted(ok):
            if spans and spans[-1][1] == r - 1:
                spans[-1][1] = r
            else:
                spans.append([r, r])
        t = lambda r: self.db.val("SELECT ts FROM journal WHERE specialist_id=? AND revision=?", sid, r) or next((c["ts"] for c in cps if c["revision"] == r), sp["created_at"])
        return {"current_revision": sp["revision"], "restorable": len(ok), "restorable_ranges": spans, "oldest_revision": oldest, "oldest_ts": t(oldest) if oldest is not None else None, "newest_ts": t(sp["revision"]),
                "retention_days": self.cfg("storage.journal_days"), "checkpoints": cps, "_ok": ok}

    def state_at(self, sid, revision: int) -> dict:
        """체크포인트 + journal 재생으로 revision 의 상태를 정확히 만든다. 해시가 맞지 않으면 실패한다."""
        k = (sid, revision)
        with self.cache_lock:
            if k in self.cache:
                return self.cache[k]
        sp = self.spec(sid)
        if not 0 <= revision <= sp["revision"]:
            raise HcmError("bad_revision", f"없는 revision 입니다: {revision}", 404)
        with self.db.read():
            cp = self.db.one("SELECT * FROM checkpoints WHERE specialist_id=? AND revision<=? ORDER BY revision DESC LIMIT 1", sid, revision)
            base, recs, sh, ih = 0, {}, "0", "0"
            if cp:
                snap = self._load(cp["blob"])
                base, recs, sh, ih = cp["revision"], {r["id"]: r for r in snap["records"]}, cp["state_hash"], cp["infer_hash"]
            js = self.db.q("SELECT * FROM journal WHERE specialist_id=? AND revision>? AND revision<=? ORDER BY revision", sid, base, revision)
        ts = cp["ts"] if cp else sp["created_at"]
        if [j["revision"] for j in js] != list(range(base + 1, revision + 1)):
            near = [c for c in self.db.q("SELECT id,revision,ts FROM checkpoints WHERE specialist_id=?", sid)]
            n = min(near, key=lambda c: abs(c["revision"] - revision), default=None)
            raise HcmError("not_restorable", "이 시점의 변경 기록이 보존 기간을 지나 정확히 복원할 수 없습니다", 410, nearest=n)
        for j in js:
            for ch in json.loads(j["changes"]):
                if ch["after"]:
                    recs[ch["id"]] = ch["after"]
                else:
                    recs.pop(ch["id"], None)
            sh, ih, ts = j["state_hash"], j["infer_hash"], j["ts"]
        got = sum(int(r["hash"], 16) for r in recs.values()) % MOD
        if got != int(sh, 16):
            raise HcmError("journal_corrupt", "재생한 상태의 해시가 기록과 다릅니다", 500)
        tomb = {r["record_id"] for r in self.db.q("SELECT record_id FROM tombstones WHERE specialist_id=?", sid)}
        live = [r for r in recs.values() if not r.get("erased") and r["id"] not in tomb]
        out = {"specialist_id": sid, "revision": revision, "ts": ts, "records": sorted(live, key=lambda r: r["id"]), "state_hash": sh, "infer_hash": ih,
               "tombstoned": len(recs) - len(live), "base_checkpoint": cp["id"] if cp else None, "replayed": len(js)}
        if out["tombstoned"]:
            out["infer_hash"] = f"{sum(infer_rec_hash(r) for r in live) % MOD:x}"
        with self.cache_lock:
            self.cache[k] = out
            while len(self.cache) > 8:
                self.cache.pop(next(iter(self.cache)))
        return out

    def revision_at_time(self, sid, t: str) -> dict:
        """시각 T 이하의 마지막 commit."""
        sp, ts = self.spec(sid), iso(parse_iso(t))
        r = self.db.one("SELECT revision,ts FROM journal WHERE specialist_id=? AND ts<=? ORDER BY revision DESC LIMIT 1", sid, ts)
        cp = self.db.one("SELECT revision,ts FROM checkpoints WHERE specialist_id=? AND ts<=? ORDER BY revision DESC LIMIT 1", sid, ts)
        best = max([x for x in (r, cp) if x], key=lambda x: x["revision"], default=None)
        if best:
            return {**best, "requested": ts}
        if ts >= sp["created_at"] and (self.db.val("SELECT MIN(revision) FROM journal WHERE specialist_id=?", sid) or 1) == 1:
            return {"revision": 0, "ts": sp["created_at"], "requested": ts}
        g = self.range(sid)
        raise HcmError("out_of_range", "요청한 시각은 복원 가능 범위 밖입니다", 410, oldest_revision=g["oldest_revision"], oldest_ts=g["oldest_ts"])

    def infer_state(self, sid, revision=None, user=None) -> dict:
        """추론용 스냅샷 참조. 개인 영역 사실은 그 사용자의 요청에만 더한다."""
        if revision is not None:
            st = self.state_at(sid, revision)
            rev, h, recs = revision, st["infer_hash"], [r for r in st["records"] if r["kind"] in knowledge.INFER_KINDS and r["status"] == "verified"]
        else:
            with self.db.read():
                sp = self.db.one("SELECT revision,infer_hash FROM specialists WHERE id=?", sid)
                if not sp:
                    raise HcmError("not_found", "전문 모델을 찾을 수 없습니다", 404)
                rev, h = sp["revision"], sp["infer_hash"]
                priv = [r["id"] + r["hash"] for r in self.db.q("SELECT id,hash FROM records WHERE specialist_id=? AND scope=? AND status='verified'", sid, f"user:{user}")] if user else []
                scopes = ["public"] + ([f"user:{user}"] if priv else [])

                def load():
                    # 참조를 읽은 뒤 commit 이 끼어들었으면 journal 로 그 revision 을 다시 만든다
                    with self.db.read():
                        if self.db.val("SELECT infer_hash FROM specialists WHERE id=?", sid) == sp["infer_hash"]:
                            return self.records(sid, knowledge.INFER_KINDS, "verified", scopes)
                    return [r for r in self.state_at(sid, rev)["records"] if r["kind"] in knowledge.INFER_KINDS and r["status"] == "verified" and r["scope"] in scopes]
                if priv:
                    h = sha256(h + "|" + "|".join(sorted(priv)))
                    recs = load()
                else:
                    recs = None
            if recs is None:
                recs = _Lazy(load)
        if isinstance(recs, list):
            recs = [r for r in recs if r["scope"] == "public" or user and r["scope"] == f"user:{user}"]
        return {"ref": {"specialist_id": sid, "revision": rev, "state_hash": h}, "records": recs}


class _Lazy:
    """모듈이 상태를 캐시하고 있으면 레코드를 읽지 않는다."""

    def __init__(self, load):
        self.load = load


def slim(recs) -> list[dict]:
    recs = recs.load() if isinstance(recs, _Lazy) else recs
    return [{"id": r["id"], "kind": r["kind"], "status": r["status"], "body": r["body"]} for r in recs]
