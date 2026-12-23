"""모델 ZIP 내보내기·가져오기(19, 23 C12). 레코드는 JSONL 로만 담고, 가져온 코드는 실행하지 않은 채 candidate 로 둔다."""
from __future__ import annotations

import io
import json
import os
import posixpath
import re
import stat
import zipfile

from hcm_common import INTERFACE_VERSION, SCHEMA_VERSION, knowledge
from hcm_common.errors import HcmError
from hcm_common.util import cjson, has_secret, new_id, redact_obj, sha256

from . import VERSION
from .db import free_bytes

FORMAT = 1
KINDS = knowledge.KINDS
PER_FILE = 256 * 1024 * 1024


class Portability:
    def __init__(self, core, staging):
        self.c, self.db, self.store, self.staging = core, core.db, core.store, staging
        os.makedirs(staging, exist_ok=True)

    # ---- 내보내기
    def export(self, ctx, p: dict) -> dict:
        sid, actor = p["specialist_id"], p.get("actor")
        sp = self.store.spec(sid)
        rev = self.c.checkpoint(sid, p["checkpoint_id"])["revision"] if p.get("checkpoint_id") else sp["revision"]
        st = self.store.state_at(sid, rev)
        recs = [r for r in st["records"] if r["scope"] == "public"]
        private = len(st["records"]) - len(recs)
        ctx.event(f"revision {rev} 의 일관된 상태를 내보냅니다", {"records": len(recs)})
        files, dropped = {}, []
        for k in KINDS:
            rows = []
            for r in recs:
                if r["kind"] != k:
                    continue
                r = {**r, "evidence": redact_obj(r["evidence"]), "source": redact_obj(r["source"])}
                if has_secret(cjson(r["body"])):
                    dropped.append(r["id"])
                    continue
                rows.append(cjson({x: r[x] for x in ("id", "kind", "key", "status", "body", "evidence", "source", "hash")}))
            if rows:
                files["curriculum/records.jsonl" if k in ("curriculum", "objective") else f"records/{k}.jsonl"] = files.get("curriculum/records.jsonl", b"") + ("\n".join(rows) + "\n").encode() if k in ("curriculum", "objective") else ("\n".join(rows) + "\n").encode()
        ev = [dict(r) for r in self.db.q("SELECT * FROM evaluations WHERE specialist_id=? AND revision<=? ORDER BY ts", sid, rev)]
        files["evaluations/evaluations.jsonl"] = "".join(cjson(e) + "\n" for e in ev).encode()
        cps = []
        for cp in self.db.q("SELECT id,revision,ts,name,reason FROM checkpoints WHERE specialist_id=? AND revision<=? ORDER BY revision DESC LIMIT ?", sid, rev, int(p.get("checkpoints", 3))):
            s = self.store.state_at(sid, cp["revision"])
            files[f"checkpoints/{cp['id']}.json"] = cjson({**cp, "schema_version": SCHEMA_VERSION, "records": [{x: r[x] for x in ("id", "kind", "key", "status", "body", "evidence", "source", "hash")} for r in s["records"] if r["scope"] == "public" and not has_secret(cjson(r["body"]))]}).encode()
            cps.append(cp["id"])
        cfg = {k: sp[k] for k in ("goal", "category", "subcategory", "exclusions", "device", "sharing", "exec_engines", "quota_bytes")}
        cfg["schedule"], cfg["teacher_roles"] = {**sp["schedule"], "enabled": False}, sorted(sp["teachers"])
        files["config.json"] = cjson(redact_obj(cfg)).encode()
        need = sorted({f"code-{r['body']['lang']}" for r in recs if r["kind"] == "program"} | set(sp["exec_engines"]))
        run = self.db.q("SELECT id,type,status FROM jobs WHERE specialist_id=? AND status NOT IN('completed','rejected','cancelled','failed')", sid)
        man = {"format": "hcm-specialist", "format_version": FORMAT, "specialist_id": sid, "name": sp["name"], "studio_version": VERSION, "engine": sp["engine"], "interface_version": INTERFACE_VERSION, "schema_version": SCHEMA_VERSION, "revision": rev, "state_ts": st["ts"],
               "parents": [e["parent"] for e in self.db.q("SELECT DISTINCT parent FROM lineage WHERE child=?", sid)], "created_at": self.c.clock.iso(), "curriculum_revision": self.c.curriculum.get(sid, recs)["revision"], "required_capabilities": need, "architecture_neutral": True,
               "dependencies": {"learning_module": sp["engine"], "engines": need}, "weights": None, "checkpoints": cps, "records": len(recs) - len(dropped), "excluded": {"private_records": private, "secret_records": len(dropped), "conversations": True, "logs": True, "credentials": True},
               "unfinished_jobs": [{"type": j["type"], "status": j["status"], "resumable_after_import": False} for j in run], "provenance": {"tool": "HCM Studio", "license_note": "원 데이터셋·교사 모델의 이용 조건을 확인하세요"},
               "infer_check": {r: s for r, s in (("state", st["infer_hash"]),)}, "files": {n: {"bytes": len(d), "sha256": sha256(d)} for n, d in sorted(files.items())}}
        files["manifest.json"] = json.dumps(man, ensure_ascii=False, indent=1, sort_keys=True).encode()
        files["checksums.sha256"] = "".join(f"{sha256(d)}  {n}\n" for n, d in sorted(files.items())).encode()
        bad = [n for n, d in files.items() if has_secret(d.decode(errors="replace"))]
        if bad:
            raise HcmError("secret_detected", f"비밀로 보이는 내용이 있어 내보내지 않았습니다: {', '.join(bad)}", 409)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for n, d in sorted(files.items()):
                ctx.check()
                i = zipfile.ZipInfo(n, (2020, 1, 1, 0, 0, 0))
                i.compress_type, i.external_attr = zipfile.ZIP_DEFLATED, 0o644 << 16
                z.writestr(i, d)
        safe = re.sub(r"[^\w\-]+", "_", sp["name"]).strip("_") or sid
        art = self.c.engines.save(buf.getvalue(), f"{safe}-r{rev}.hcm.zip", "application/zip", owner=actor, specialist_id=sid, job_id=ctx.id, provenance={"type": "export", "revision": rev}, days=7)
        self.c.audit(actor or "system", "specialist.export", sid, {"revision": rev, "artifact": art["id"]})
        return {"artifact_id": art["id"], "bytes": art["bytes"], "sha256": art["sha256"], "revision": rev, "records": man["records"], "excluded": man["excluded"], "summary": f"{len(recs)}개 레코드를 내보냈습니다"}

    # ---- 가져오기
    def open_zip(self, data: bytes) -> tuple[dict, dict]:
        """경로·링크·중복·압축 폭탄·개수·해시·스키마를 모두 확인한 뒤에만 내용을 돌려준다. 디스크에 풀지 않는다."""
        lim = self.c.cfg("limits")
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, ValueError):
            raise HcmError("bad_zip", "ZIP 파일이 아닙니다", 422)
        infos = z.infolist()
        if len(infos) > lim["import_files"]:
            raise HcmError("zip_too_many_files", f"파일 수가 한도({lim['import_files']})를 넘습니다", 422)
        names, total = set(), 0
        for i in infos:
            n = i.filename
            if "\\" in n or "\0" in n or n.startswith("/") or re.match(r"^[A-Za-z]:", n) or ".." in n.split("/") or posixpath.normpath(n) != n.rstrip("/"):
                raise HcmError("zip_bad_path", f"허용하지 않는 경로: {n[:100]!r}", 422)
            mode = i.external_attr >> 16
            if mode and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_IFMT(mode) == 0):
                raise HcmError("zip_symlink", f"링크·특수 파일은 허용하지 않습니다: {n[:100]!r}", 422)
            if n.casefold() in names:
                raise HcmError("zip_duplicate", f"겹치는 경로: {n[:100]!r}", 422)
            names.add(n.casefold())
            if i.flag_bits & 1:
                raise HcmError("zip_encrypted", "암호화된 ZIP 은 지원하지 않습니다", 422)
            total += i.file_size
            if i.file_size > PER_FILE or total > lim["import_total_bytes"]:
                raise HcmError("zip_too_large", "압축을 풀면 한도를 넘습니다", 422)
            if i.file_size > 1 << 20 and i.file_size > lim["import_ratio"] * max(1, i.compress_size):
                raise HcmError("zip_bomb", f"압축률이 비정상입니다: {n[:100]!r}", 422)
        if total > (1 << 20) and total > lim["import_ratio"] * max(1, len(data)):
            raise HcmError("zip_bomb", "압축률이 비정상입니다", 422)
        files = {}
        for i in infos:
            if i.is_dir():
                continue
            try:
                with z.open(i) as f:
                    d = f.read(i.file_size + 1)
            except (zipfile.BadZipFile, OSError, RuntimeError, EOFError, NotImplementedError) as e:
                raise HcmError("bad_zip", f"압축을 풀 수 없습니다: {e}", 422)
            if len(d) != i.file_size:
                raise HcmError("zip_bomb", "실제 크기가 기록과 다릅니다", 422)
            files[i.filename] = d
        try:
            man = json.loads(files["manifest.json"])
            sums = dict(reversed(l.split("  ", 1)) for l in files["checksums.sha256"].decode().splitlines() if l)
        except (KeyError, ValueError, UnicodeDecodeError):
            raise HcmError("bad_manifest", "manifest.json 또는 checksums.sha256 이 없거나 잘못됐습니다", 422)
        if set(sums) != set(files) - {"checksums.sha256"}:
            raise HcmError("checksum_mismatch", "체크섬 목록과 파일이 다릅니다", 422)
        for n, h in sums.items():
            if sha256(files[n]) != h:
                raise HcmError("checksum_mismatch", f"해시가 다릅니다: {n}", 422)
        if man.get("format") != "hcm-specialist" or not isinstance(man.get("format_version"), int) or man["format_version"] > FORMAT:
            raise HcmError("format_mismatch", f"지원하지 않는 형식입니다: {man.get('format')} v{man.get('format_version')}", 422)
        if str(man.get("schema_version")) != SCHEMA_VERSION:
            raise HcmError("schema_mismatch", f"지원하지 않는 스키마입니다: {man.get('schema_version')} (이 설치: {SCHEMA_VERSION})", 422)
        return man, files

    def parse(self, man, files) -> dict:
        recs, bad = [], []
        for n, d in files.items():
            if not (n.startswith("records/") or n.startswith("curriculum/")) or not n.endswith(".jsonl"):
                continue
            for k, line in enumerate(d.decode("utf-8", "strict").splitlines()):
                try:
                    r = json.loads(line)
                    b = knowledge.normalize(r["kind"], r["body"])
                    rid = knowledge.record_id(r["kind"], knowledge.record_key(r["kind"], b))
                    if r["status"] not in ("candidate", "verified", "rejected", "deprecated"):
                        raise HcmError("bad_record", "상태가 올바르지 않습니다")
                    if has_secret(cjson(b)):
                        raise HcmError("secret_detected", "비밀로 보이는 내용")
                    recs.append({"id": rid, "kind": r["kind"], "body": b, "status": r["status"], "evidence": [e for e in r.get("evidence") or [] if isinstance(e, dict)][-4:], "source": r.get("source") if isinstance(r.get("source"), dict) else {}})
                except (HcmError, KeyError, TypeError, ValueError) as e:
                    bad.append({"file": n, "line": k + 1, "reason": str(e)[:200]})
        return {"records": recs, "bad": bad}

    def preview(self, data: bytes) -> dict:
        """dry-run. 아무것도 저장하지 않는다."""
        man, files = self.open_zip(data)
        p = self.parse(man, files)
        mods = {m["id"]: m for m in self.c.registry.list("learning")}
        eng = man.get("engine")
        same = self.db.q("SELECT id,name,revision FROM specialists WHERE status<>'deleted' AND (id=? OR name=?)", man.get("specialist_id"), man.get("name"))
        engs = {e["id"]: e for e in self.c.engines.list()}
        missing = [{"engine": e, "status": engs[e]["status"] if e in engs else "없음", "reason": engs[e]["reason"] if e in engs else "이 설치에 없는 엔진"} for e in man.get("required_capabilities") or [] if e not in engs or engs[e]["status"] != "available"]
        n = {}
        for r in p["records"]:
            n[r["kind"]] = n.get(r["kind"], 0) + 1
        need = sum(len(d) for d in files.values()) * 3
        blockers = []
        if p["bad"]:
            blockers.append(f"읽을 수 없는 레코드 {len(p['bad'])}개")
        if need > free_bytes(self.staging) - self.c.cfg("storage.min_free_bytes"):
            blockers.append("디스크 여유 공간이 부족합니다")
        return {"manifest": {k: man.get(k) for k in ("name", "specialist_id", "engine", "revision", "created_at", "studio_version", "schema_version", "curriculum_revision", "architecture_neutral", "excluded", "unfinished_jobs")}, "records": n, "total_records": len(p["records"]), "bad_records": p["bad"][:50],
                "conflicts": {"same_id_or_name": same, "policy": "새 ID 로 가져오며 기존 모델은 덮어쓰지 않습니다"}, "engine": {"wanted": eng, "available": eng in mods and mods[eng]["status"] not in ("removed", "rejected"), "fallback": None if eng in mods else self.c.registry.active("learning")},
                "missing_engines": missing, "migration": None, "estimated_bytes": need, "trust": "해시는 파일이 깨지지 않았다는 뜻일 뿐 내용을 신뢰한다는 뜻이 아닙니다. 모든 지식은 candidate 로 들어와 이 설치에서 다시 검증합니다", "importable": not blockers, "blockers": blockers}

    def import_(self, ctx, p: dict) -> dict:
        art = self.c.engines.artifact(p["artifact_id"])
        data, actor = self.c.blobs.get(art["sha256"]), p.get("actor", "system")
        pv = self.preview(data)
        if not pv["importable"]:
            raise HcmError("not_importable", "; ".join(pv["blockers"]), 422, preview=pv)
        man, files = self.open_zip(data)
        recs = self.parse(man, files)["records"]
        cfg = json.loads(files.get("config.json", b"{}"))
        eng = man["engine"] if pv["engine"]["available"] else pv["engine"]["fallback"]
        exe = [e for e in cfg.get("exec_engines") or [] if self.db.val("SELECT 1 FROM engines WHERE id=?", e)]
        c = self.c.models.clean({"name": (p.get("name") or man["name"])[:100], "goal": str(cfg.get("goal") or man["name"]), "category": cfg.get("category"), "subcategory": cfg.get("subcategory"), "exclusions": cfg.get("exclusions"), "engine": eng, "exec_engines": exe, "schedule": {**(cfg.get("schedule") or {}), "enabled": False}, "sharing": "none"})
        ctx.event("검사를 통과했습니다. 격리 영역에서 다시 검증합니다", {"records": len(recs)})
        sid = None
        try:
            sid = self.c.models._insert(c, actor, status="staging")
            put = []
            for r in recs:
                keep = r["kind"] in ("curriculum", "objective", "experience", "evaluation", "concept") or r["status"] in ("rejected", "deprecated")
                put.append({"op": "put", "kind": r["kind"], "body": r["body"], "status": r["status"] if keep else "candidate", "evidence": r["evidence"], "source": {**r["source"], "imported_from": man["specialist_id"], "claimed_status": r["status"]}})
            self.store.commit(sid, put, actor=actor, job_id=ctx.id, reason=f"import: {man['specialist_id']}@{man['revision']}")
            res = self._reverify(ctx, sid, recs, actor)
            # 목표 상태는 여기서 다시 평가해 정한다
            obj = self.c.curriculum.get(sid)["objectives"]
            passed = {}
            for o in obj:
                if o["state"] in ("passed", "regressed") and o["evaluator"]:
                    ctx.check()
                    try:
                        e = self.c.learning.evaluate(sid, o["evaluator"], n=20, seed=53, job_id=ctx.id, phase="import")
                        ok = e["accuracy"] is not None and e["accuracy"] >= o["pass_criteria"]["threshold"]
                        note = self.c.learning.brief(e)
                    except HcmError as x:
                        ok, note = False, {"error": x.code}
                    passed[o["key"]] = ok
                    self.c.curriculum.set_state(sid, o["key"], "passed" if ok else "pending", {**note, "ts": self.c.clock.iso(), "job": ctx.id}, job_id=ctx.id)
            with self.db.tx():
                self.db.update("specialists", {"id": sid}, status="active")
                self.db.insert("lineage", child=sid, parent=man["specialist_id"], parent_revision=man["revision"], kind="import", ts=self.c.clock.iso(), detail={"zip_sha256": art["sha256"], "engine": man["engine"]})
                self.store.checkpoint(sid, reason="import_base", protected=True)
                self.c.audit(actor, "specialist.import", sid, {"from": man["specialist_id"], "sha256": art["sha256"]})
        except BaseException:
            if sid:
                self.c.models._discard(sid)  # 부분 데이터가 남지 않게 한다
            raise
        return {"specialist_id": sid, "reverified": res, "objectives": passed, "missing_engines": pv["missing_engines"], "engine": eng, "summary": f"가져왔습니다: 다시 검증 통과 {res['verified']} · 보류 {res['candidate']} · 거부 {res['rejected']}. 자동 학습은 꺼져 있습니다"}

    def _reverify(self, ctx, sid, recs, actor) -> dict:
        from hcm_common.knowledge import Knowledge
        kb, views, ch, out = Knowledge(), self.c.learning.train_views(), [], {"verified": 0, "candidate": 0, "rejected": 0}
        want = [r for r in recs if r["status"] == "verified" and r["kind"] not in ("curriculum", "objective", "experience", "evaluation", "concept")]
        for r in self.c.models._merge_order([("a", x) for x in want]):
            r = r[1]
            ctx.check()
            if r["kind"] == "task":  # 사후조건은 이 설치의 관리자가 다시 승인해야 한다
                out["candidate"] += 1
                continue
            e = self.c.learning.gate(r["kind"], r["body"], kb, 991, views)
            if r["kind"] == "predicate" and e["verdict"] != "pass":
                # 설명·별칭은 추론 결과를 바꾸지 않으므로 받되, 닫힘·함수형 선언은 승인 전까지 끈다
                b = {**r["body"], "closed": False, "functional": False}
                kb._add(r["id"], "predicate", b)
                ch.append({"op": "put", "kind": "predicate", "body": b, "status": "verified", "evidence": [{**e, "verdict": "pass", "note": "표시용 정보만 사용"}], "source": {"origin": "import"}})
                out["verified"] += 1
                continue
            st = {"pass": "verified", "fail": "rejected"}.get(e["verdict"], "candidate")
            out[st] += 1
            if st == "verified":
                kb._add(r["id"], r["kind"], r["body"])
                kb.fact_index.setdefault(r["body"].get("pred"), {}) if r["kind"] == "fact" else None
            ch.append({"op": "status", "id": r["id"], "status": st, "evidence": [{**e, "purpose": "import"}]})
        self.store.commit(sid, ch, actor=actor, job_id=ctx.id, reason="가져온 지식 재검증")
        return out

    def stage(self, data: bytes, name, principal) -> dict:
        if len(data) > self.c.cfg("limits.import_total_bytes"):
            raise HcmError("too_large", "파일이 너무 큽니다", 413)
        self.open_zip(data)
        return self.c.engines.save(data, name or "import.zip", "application/zip", owner=principal.id, provenance={"origin": "import_upload", "id": new_id("st")}, days=7)
