"""전문 모델 수명주기: 생성·수정·복제·삭제, 분기·비교·병합, 시점 복원, 모델 간 전이."""
from __future__ import annotations

import json

from hcm_common import INTERFACE_VERSION, SCHEMA_VERSION, knowledge, verify
from hcm_common.errors import HcmError
from hcm_common.knowledge import Knowledge
from hcm_common.util import cjson, new_id

from .store import slim

TEMPLATES = ["coding", "infrastructure", "image analysis", "image generation", "image editing", "video analysis", "video generation", "video editing", "TTS", "STT", "language", "math", "science", "general"]
CONFIG = ("name", "goal", "category", "subcategory", "exclusions", "engine", "teachers", "exec_engines", "device", "budget", "schedule", "sharing", "quota_bytes")
ROLES = ("planner", "teacher", "critic", "verifier", "evaluator")
MERGE_KINDS = ("fact", "rule", "capability", "predicate", "concept", "identity", "constraint", "task", "program")


class Models:
    def __init__(self, core):
        self.c, self.db, self.store = core, core.db, core.store

    # ---- 설정 검사와 CRUD
    def clean(self, b: dict, partial=False) -> dict:
        o = {}
        if not partial or "name" in b:
            o["name"] = str(b.get("name") or "").strip()
            if not 1 <= len(o["name"]) <= 100:
                raise HcmError("bad_specialist", "이름은 1~100자여야 합니다")
        if not partial or "goal" in b:
            o["goal"] = str(b.get("goal") or "").strip()
            if not 2 <= len(o["goal"]) <= 4000:
                raise HcmError("bad_specialist", "학습 방향을 2~4000자로 적어 주세요")
        for k in ("category", "subcategory"):
            if k in b:
                o[k] = str(b[k])[:80] if b[k] else None
        if "exclusions" in b:
            o["exclusions"] = [str(x)[:100] for x in b["exclusions"] or [] if str(x).strip()][:50]
        if "engine" in b or not partial:
            o["engine"] = b.get("engine") or self.c.registry.active("learning")
            self.c.registry.engine(o["engine"])
        if "teachers" in b:
            t = b["teachers"] or {}
            if not isinstance(t, dict) or set(t) - set(ROLES):
                raise HcmError("bad_specialist", f"교사 역할은 {', '.join(ROLES)} 입니다")
            o["teachers"] = {k: [str(x) for x in (v if isinstance(v, list) else [v]) if x][:5] for k, v in t.items()}
            o["teachers"] = {k: [m if m in ("auto", "none") else self.c.llm.choose(m, "teacher")[0] for m in v] for k, v in o["teachers"].items()}
        if "exec_engines" in b:
            o["exec_engines"] = [self.c.engines.row(x)["id"] for x in b["exec_engines"] or []]
        if "device" in b:
            if b["device"] not in ("auto", "cpu", "gpu", "hybrid"):
                raise HcmError("bad_specialist", "장치는 auto, cpu, gpu, hybrid 중 하나입니다")
            o["device"] = b["device"]
            self.c.compute.require("learning", b["device"])
        if "budget" in b:
            o["budget"] = {k: int(v) for k, v in (b["budget"] or {}).items() if k in ("daily_requests", "daily_tokens") and v is not None and int(v) >= 0}
        if "schedule" in b:
            s = b["schedule"] or {}
            if s.get("mode") and s["mode"] not in ("continuous", "interval", "idle", "manual"):
                raise HcmError("bad_specialist", "학습 모드는 continuous, interval, idle, manual 중 하나입니다")
            o["schedule"] = {k: s[k] for k in ("enabled", "mode", "interval_minutes", "idle_after_seconds") if s.get(k) is not None}
        if "sharing" in b:
            if b["sharing"] not in ("none", "verified", "common"):
                raise HcmError("bad_specialist", "공유 정책은 none, verified, common 중 하나입니다")
            o["sharing"] = b["sharing"]
        if b.get("quota_bytes") is not None:
            o["quota_bytes"] = int(b["quota_bytes"])
        return o

    def _insert(self, cfg: dict, actor, status="active") -> str:
        sid, now = new_id("sp"), self.c.clock.iso()
        self.db.insert("specialists", id=sid, status=status, created_at=now, updated_at=now, created_by=actor, **cfg)
        self._history(sid, actor)
        return sid

    def _history(self, sid, actor):
        sp = self.store.spec(sid)
        self.db.run("INSERT OR REPLACE INTO config_history VALUES(?,?,?,?,?)", sid, sp["config_rev"], self.c.clock.iso(), actor, json.dumps({k: sp[k] for k in CONFIG}, ensure_ascii=False))

    def create(self, b: dict, actor, curriculum=True) -> dict:
        cfg = self.clean({"schedule": {"enabled": False}, **b})
        with self.db.tx():
            sid = self._insert(cfg, actor)
            if curriculum:
                sp = self.store.spec(sid)
                obj = b.get("objectives")
                if obj:
                    o, notes = self.c.curriculum.clean(obj, sp["exclusions"])
                    self.c.curriculum.apply(sid, o, source="manual", actor=actor, notes=notes)
                else:
                    self.c.curriculum.apply(sid, self.c.curriculum.local(sp["goal"], sp["exclusions"]), source="local", actor=actor, notes=["교사 없이 목표 문장에서 만든 초안입니다"])
            self.c.audit(actor, "specialist.create", sid, {"name": cfg["name"]})
        self.store.checkpoint(sid, reason="created")
        if curriculum and not b.get("objectives") and b.get("teacher_curriculum", True) and self.c.llm.available() is None:
            self.c.jobs.create("curriculum_plan", specialist_id=sid, actor=actor)
        return self.view(sid)

    def update(self, sid, b: dict, actor) -> dict:
        sp = self.store.spec(sid)
        cfg = {k: v for k, v in self.clean(b, partial=True).items() if v != sp.get(k)}
        if not cfg:
            return self.view(sid)
        if "engine" in cfg:
            self.store.checkpoint(sid, reason="before_engine_change")
        with self.db.tx():
            self.db.update("specialists", {"id": sid}, **cfg, config_rev=sp["config_rev"] + 1, updated_at=self.c.clock.iso())
            self._history(sid, actor)
            self.c.audit(actor, "specialist.update", sid, {"fields": sorted(cfg)})
            if "goal" in cfg or "exclusions" in cfg:
                new = self.store.spec(sid)
                self.store.checkpoint(sid, reason="before_goal_change")
                self.c.curriculum.apply(sid, self.c.curriculum.local(new["goal"], new["exclusions"]), source="local", actor=actor, notes=["목표 변경으로 새로 만듦. 이미 배운 지식과 능력은 그대로입니다"])
        if "goal" in cfg and self.c.llm.available() is None:
            self.c.jobs.create("curriculum_plan", specialist_id=sid, actor=actor)
        if "quota_bytes" in cfg:
            self.c.metrics.check_quota(sid)
        return self.view(sid)

    def view(self, sid) -> dict:
        sp = self.store.spec(sid)
        for k in ("state_hash", "infer_hash"):
            sp[k] = sp[k][:16]
        sp["counts"], cur = self.store.counts(sid), self.c.curriculum.get(sid)
        sp["curriculum"] = {k: cur[k] for k in ("revision", "progress", "stage")}
        sp["performance"], sp["supports"] = self.c.infer.performance(sid), self.supports(sid)
        sp["learning"] = self.c.scheduler.state(sp)
        return sp

    def supports(self, sid) -> dict:
        """텍스트 지식과 실제 실행 능력을 구분해 보여 준다."""
        c, sp = self.store.counts(sid), self.store.spec(sid)
        v = lambda k: c.get(k, {}).get("verified", 0)
        eng = []
        for e in sp["exec_engines"]:
            r = self.c.engines.row(e)
            eng.append({"id": e, "title": r["title"], "status": r["status"], "reason": r["reason"]})
        return {"knowledge": v("fact") + v("rule"), "dsl_capabilities": v("capability"), "programs": v("program"), "engines": eng,
                "note": "텍스트 지식만으로는 이미지·음성·영상 생성이나 코드 실행을 할 수 없습니다. 실행 능력은 연결된 엔진이 available 일 때만 있습니다"}

    def list(self, include_archived=False):
        return [self.view(r["id"]) for r in self.db.q("SELECT id FROM specialists WHERE status<>'deleted' ORDER BY created_at") if include_archived or self.store.spec(r["id"])["status"] != "archived"]

    def references(self, sid) -> dict:
        n = lambda q: self.db.val(q, sid)
        return {"sessions": n("SELECT COUNT(*) FROM sessions WHERE specialist_id=?"), "children": n("SELECT COUNT(*) FROM lineage l JOIN specialists s ON s.id=l.child WHERE l.parent=? AND s.status<>'deleted'"),
                "running_jobs": n("SELECT COUNT(*) FROM jobs WHERE specialist_id=? AND status NOT IN('completed','rejected','cancelled','failed')"), "is_default": self.c.default_specialist() == sid}

    def delete(self, sid, actor, confirm=None) -> dict:
        """참조 검사 후 이름을 확인해야 지운다. 다른 모델이 함께 쓰는 blob 은 남는다."""
        sp, ref = self.store.spec(sid), self.references(sid)
        if confirm != sp["name"]:
            raise HcmError("confirm_required", "삭제하려면 confirm 에 모델 이름을 그대로 적으세요", 409, references=ref, name=sp["name"])
        if ref["is_default"]:
            raise HcmError("in_use", "기본 모델은 지울 수 없습니다. 먼저 기본 모델을 바꾸세요", 409, references=ref)
        for j in self.c.jobs.list(sid, limit=500)["items"]:
            if j["status"] not in ("completed", "rejected", "cancelled", "failed"):
                self.c.jobs.cancel(j["id"], actor)
        with self.db.tx() as c:
            for cp in self.db.q("SELECT id FROM checkpoints WHERE specialist_id=?", sid):
                self.c.blobs.unref("checkpoint", cp["id"])
            for t in ("records", "dependencies", "journal", "checkpoints", "gaps", "objective_stats"):
                c.execute(f"DELETE FROM {t} WHERE specialist_id=?", (sid,))
            c.execute("UPDATE sessions SET specialist_id='auto',checkpoint_id=NULL WHERE specialist_id=?", (sid,))
            c.execute("UPDATE specialists SET status='deleted',updated_at=? WHERE id=?", (self.c.clock.iso(), sid))
        self.c.audit(actor, "specialist.delete", sid, {"name": sp["name"], "references": ref})
        return {"deleted": sid, "gc": self.c.blobs.gc()}

    # ---- 분기·계보
    def branch(self, sid, b: dict, actor, kind="branch") -> dict:
        """체크포인트(또는 현재) 상태에서 새 모델. 스냅샷 blob 은 내용 주소로 공유하고 원본은 바꾸지 않는다."""
        sp = self.store.spec(sid)
        rev = self.c.checkpoint(sid, b["checkpoint_id"])["revision"] if b.get("checkpoint_id") else int(b["revision"]) if b.get("revision") is not None else sp["revision"]
        st = self.store.state_at(sid, rev)
        cfg = {k: sp[k] for k in CONFIG if sp[k] is not None}
        cfg.update(self.clean({k: b[k] for k in CONFIG if k in b}, partial=True))
        cfg.setdefault("name", sp["name"])
        if "name" not in b:
            cfg["name"] = f"{sp['name']} ({'복제' if kind == 'clone' else '복원' if kind == 'restore' else '분기'})"[:100]
        cfg["schedule"] = {**sp["schedule"], **(b.get("schedule") or {}), "enabled": False}  # 분기 모델의 자동 학습은 따로 켠다
        with self.db.tx() as c:
            new = self._insert(cfg, actor, status=b.get("status", "active"))
            ch = [{"op": "put", **{k: r[k] for k in ("kind", "body", "status", "evidence", "source", "scope")}} for r in st["records"] if r["scope"] == "public"]
            self.store.commit(new, ch, actor=actor, reason=f"{kind}: {sid}@{rev}")
            self.store.checkpoint(new, reason=f"{kind}_base", protected=True)
            for t in self.db.q("SELECT record_id,ts,actor,reason FROM tombstones WHERE specialist_id=?", sid):
                c.execute("INSERT OR IGNORE INTO tombstones VALUES(?,?,?,?,?)", (new, t["record_id"], t["ts"], t["actor"], t["reason"]))
            self.db.insert("lineage", child=new, parent=sid, parent_revision=rev, kind=kind, ts=self.c.clock.iso(), detail={"base_revision": self.store.spec(new)["revision"], "goal_changed": "goal" in b})
            self.c.audit(actor, f"specialist.{kind}", new, {"parent": sid, "revision": rev})
            if "goal" in b and b["goal"] != sp["goal"]:
                n = self.store.spec(new)
                self.c.curriculum.apply(new, self.c.curriculum.local(n["goal"], n["exclusions"]), source="local", actor=actor, notes=["분기하면서 목표를 바꿈"])
        return self.view(new)

    def lineage(self, sid=None) -> dict:
        rs = self.db.q("SELECT * FROM lineage ORDER BY ts")
        if sid:
            keep = {sid}
            for _ in range(len(rs)):
                more = {r["child"] for r in rs if r["parent"] in keep} | {r["parent"] for r in rs if r["child"] in keep}
                if more <= keep:
                    break
                keep |= more
            rs = [r for r in rs if r["child"] in keep]
        ids = {r["child"] for r in rs} | {r["parent"] for r in rs} | ({sid} if sid else set())
        nodes = [{"id": i, **(self.db.one("SELECT name,status,revision,engine,created_at FROM specialists WHERE id=?", i) or {"name": "(외부에서 가져옴)", "status": "external"})} for i in sorted(ids)]
        return {"nodes": nodes, "edges": [{**r, "detail": json.loads(r["detail"] or "{}")} for r in rs]}

    def ancestor(self, a, b):
        """가장 가까운 공통 조상 (id, a 쪽 revision, b 쪽 revision)."""
        def ups(x):
            out, todo = {x: None}, [x]
            while todo:
                y = todo.pop(0)
                for e in self.db.q("SELECT parent,parent_revision FROM lineage WHERE child=? AND kind IN('branch','clone','restore')", y):
                    if e["parent"] not in out:
                        out[e["parent"]] = e["parent_revision"]
                        todo.append(e["parent"])
            return out
        ua, ub = ups(a), ups(b)
        for x, ra in ua.items():
            if x in ub:
                sp = self.db.one("SELECT revision,status FROM specialists WHERE id=?", x)
                if sp["status"] == "deleted":
                    continue
                revs = [r for r in (ra, ub[x]) if r is not None]
                rev = min(revs) if revs else sp["revision"]
                try:
                    return x, rev, self.store.state_at(x, rev)["records"]
                except HcmError:
                    continue
        return None

    # ---- 비교
    @staticmethod
    def _sem(r):
        return cjson([r["status"], r["body"].get("hash") or r["body"]]) if r else None

    def diff_records(self, A, B) -> dict:
        # 개인 영역 레코드는 비교 결과에 드러내지 않는다
        a, b = ({r["id"]: r for r in x if r["kind"] in MERGE_KINDS and r.get("scope", "public") == "public"} for x in (A, B))
        lab = lambda r: {"id": r["id"], "kind": r["kind"], "key": r["key"], "status": r["status"]}
        return {"added": [lab(b[i]) for i in b if i not in a], "removed": [lab(a[i]) for i in a if i not in b], "changed": [{**lab(b[i]), "from_status": a[i]["status"]} for i in a if i in b and self._sem(a[i]) != self._sem(b[i])],
                "same": sum(1 for i in a if i in b and self._sem(a[i]) == self._sem(b[i]))}

    def diff(self, a, b, rev_a=None, rev_b=None) -> dict:
        ra, rb = self.store.spec(a)["revision"] if rev_a is None else rev_a, self.store.spec(b)["revision"] if rev_b is None else rev_b
        d = self.diff_records(self.store.state_at(a, ra)["records"], self.store.state_at(b, rb)["records"])
        anc = self.ancestor(a, b) if a != b else None
        return {"a": {"id": a, "revision": ra}, "b": {"id": b, "revision": rb}, "common_ancestor": {"id": anc[0], "revision": anc[1]} if anc else None, "summary": {k: v if isinstance(v, int) else len(v) for k, v in d.items()}, **{k: v if isinstance(v, int) else v[:500] for k, v in d.items()}}

    # ---- 병합
    def merge_plan(self, a, b, choices=None, exclude_outside=False) -> dict:
        """3-way(공통 조상 있음) 또는 명시적 레코드 가져오기. 양쪽 원본은 읽기만 한다.

        choices: {record_id: "a" | "b" | "skip"} — 충돌에 대한 관리자의 선택.
        """
        choices = choices or {}
        sa, sb = self.store.spec(a), self.store.spec(b)
        if a == b:
            raise HcmError("bad_merge", "서로 다른 두 모델이 필요합니다")
        A, B = ({r["id"]: r for r in self.store.state_at(x["id"], x["revision"])["records"] if r["kind"] in MERGE_KINDS and r["scope"] == "public"} for x in (sa, sb))
        anc = self.ancestor(a, b)
        O = {r["id"]: r for r in anc[2] if r["kind"] in MERGE_KINDS} if anc else None
        tomb = {r["record_id"] for r in self.db.q("SELECT record_id FROM tombstones WHERE specialist_id IN(?,?)", a, b)}
        take, conflicts, dup, added, deleted, unsupported, skipped = {}, [], 0, [], [], [], []
        kinds = set(self.c.registry.engine(sa["engine"]).svc.get("/capabilities")["record_kinds"]) | {"program"}

        def conflict(i, t, why):
            r = A.get(i) or B.get(i)
            conflicts.append({"id": i, "kind": r["kind"], "key": r["key"], "type": t, "detail": why, "a": self._brief(A.get(i)), "b": self._brief(B.get(i)), "choice": choices.get(i)})
            c = choices.get(i)
            pick = {"a": A.get(i), "b": B.get(i)}.get(c)
            if pick:
                take[i] = ("choice", pick)
            elif not c:  # 고르지 않은 충돌은 후보로 격리한다
                for r in (A.get(i), B.get(i)):
                    if r:
                        take[i] = ("quarantine", r)
                        break
        for i in sorted(set(A) | set(B)):
            x, y, o = A.get(i), B.get(i), (O or {}).get(i)
            if i in tomb:
                skipped.append({"id": i, "reason": "삭제 요청된 레코드(tombstone)"})
                continue
            if (x or y)["kind"] not in kinds:
                unsupported.append(self._brief(x or y))
            if x and y:
                if self._sem(x) == self._sem(y):
                    dup += 1
                    take[i] = ("same", x)
                elif O is not None and o and self._sem(o) == self._sem(x):
                    take[i] = ("b", y)
                    added.append(self._brief(y))
                elif O is not None and o and self._sem(o) == self._sem(y):
                    take[i] = ("a", x)
                elif x["body"].get("hash", cjson(x["body"])) == y["body"].get("hash", cjson(y["body"])):
                    best = x if x["status"] == "verified" else y  # 내용은 같고 검증 상태만 다름: 재검증 대상
                    take[i] = ("status", best)
                else:
                    conflict(i, "version", "같은 키의 내용이 다릅니다")
            else:
                r, side = (x, "a") if x else (y, "b")
                if o:
                    if self._sem(o) == self._sem(r):
                        deleted.append(self._brief(r))  # 다른 쪽이 지웠고 이쪽은 그대로: 삭제를 따른다
                    else:
                        conflict(i, "delete_modify", "한쪽은 지웠고 다른 쪽은 고쳤습니다")
                else:
                    take[i] = (side, r)
                    if side == "b":
                        added.append(self._brief(r))
        # 사실 값 충돌(함수형 술어)과 모순
        self._semantic(take, choices, conflicts)
        if exclude_outside:
            fam = [o["evaluator"] for o in self.c.curriculum.get(a)["objectives"] if o["evaluator"]]
            for i, (w, r) in list(take.items()):
                if w == "b" and r["kind"] in ("rule", "capability", "program") and fam and not any(self.c.learning.matches(r["body"].get("implements") or r["key"].split("(")[0], f) for f in fam):
                    take.pop(i)
                    skipped.append({"id": i, "reason": "대상 모델의 목표 밖"})
        self._closure(take, conflicts, choices)
        size = sum(len(cjson(r["body"])) + len(cjson(r["evidence"])) for _, r in take.values())
        return {"a": {"id": a, "name": sa["name"], "revision": sa["revision"], "engine": sa["engine"]}, "b": {"id": b, "name": sb["name"], "revision": sb["revision"], "engine": sb["engine"]},
                "mode": "3-way" if anc else "record-import", "common_ancestor": {"id": anc[0], "revision": anc[1]} if anc else None, "engine_note": "엔진 버전이 달라 중립 레코드만 합칩니다" if sa["engine"] != sb["engine"] else None,
                "summary": {"result": len(take), "added": len(added), "duplicates": dup, "conflicts": len(conflicts), "unresolved": sum(not c["choice"] for c in conflicts), "deleted": len(deleted), "unsupported": len(unsupported), "skipped": len(skipped)},
                "added": added[:300], "deleted": deleted[:300], "conflicts": conflicts[:300], "unsupported": unsupported[:100], "skipped": skipped[:100], "estimated_bytes": size, "_take": take}

    @staticmethod
    def _brief(r):
        if not r:
            return None
        b = r["body"]
        return {"id": r["id"], "kind": r["kind"], "key": r["key"][:300], "status": r["status"], "content": (b.get("source") or b.get("text") or b.get("equation") or r["key"])[:500], "source": r["source"].get("origin")}

    def _semantic(self, take, choices, conflicts):
        recs = [{**r, "status": "verified" if w != "quarantine" and r["status"] == "verified" else "candidate"} for w, r in take.values()]
        kb = Knowledge(recs)
        for p, d in kb.preds.items():
            if d.get("functional"):
                by = {}
                for t, i in kb.fact_index.get(p, {}).items():
                    by.setdefault(t[:-1], []).append((t[-1], i))
                for k, vs in by.items():
                    if len(vs) > 1 and not any(choices.get(i) for _, i in vs):
                        for v, i in vs:
                            conflicts.append({"id": i, "kind": "fact", "key": take[i][1]["key"], "type": "fact_value", "detail": f"{p}{k} 의 값이 여럿: {[str(x) for x, _ in vs]}", "a": self._brief(take[i][1]), "b": None, "choice": None})
                            take[i] = ("quarantine", take[i][1])
                    elif len(vs) > 1:
                        for v, i in vs:
                            if choices.get(i) not in ("a", "b"):
                                take[i] = ("quarantine", take[i][1])
        # 한쪽 규칙이 다른 쪽 사실과 모순되면 그 규칙을 격리한다
        for i, (w, r) in list(take.items()):
            if w in ("a", "b") and r["kind"] == "rule" and r["status"] == "verified":
                rest = Knowledge([{**x, "status": x["status"] if v != "quarantine" else "candidate"} for j, (v, x) in take.items() if j != i])
                from hcm_common.datalog import parse_rule
                bad = verify.consistency(rest, [parse_rule(r["body"]["text"])])
                if bad:
                    conflicts.append({"id": i, "kind": "rule", "key": r["key"], "type": "contradiction", "detail": cjson(bad[0]), "a": self._brief(r), "b": None, "choice": choices.get(i)})
                    take[i] = ("quarantine", r)

    def _closure(self, take, conflicts, choices):
        """의존성 닫힘: 필요한 능력이 결과에 없거나 격리됐으면 그 능력도 격리한다."""
        ok = lambda: {r["body"]["name"] for w, r in take.values() if r["kind"] == "capability" and w != "quarantine" and r["status"] == "verified"}
        changed = True
        while changed:
            changed, have = False, ok()
            for i, (w, r) in list(take.items()):
                if r["kind"] == "capability" and w != "quarantine" and r["status"] == "verified" and set(r["body"].get("deps", [])) - have:
                    conflicts.append({"id": i, "kind": "capability", "key": r["key"], "type": "dependency", "detail": f"없는 의존 능력: {sorted(set(r['body']['deps']) - have)}", "a": self._brief(r), "b": None, "choice": choices.get(i)})
                    take[i] = ("quarantine", r)
                    changed = True

    def preview(self, plan) -> dict:
        return {k: v for k, v in plan.items() if not k.startswith("_")}

    def merge(self, ctx, p: dict) -> dict:
        """후보 모델을 만들고, 가져온 지식을 다시 검증하고, 두 원본의 목표로 평가한다. 활성화는 관리자 승인 뒤."""
        a, b, actor = p["a"], p["b"], p.get("actor", "system")
        for k, s in (("revision_a", a), ("revision_b", b)):
            if p.get(k) is not None and self.store.spec(s)["revision"] != p[k]:
                raise HcmError("revision_conflict", "미리보기 뒤에 원본이 바뀌었습니다. 다시 계획하세요", 409, current=self.store.spec(s)["revision"])
        plan = self.merge_plan(a, b, p.get("choices"), p.get("exclude_outside", False))
        sa, sb = self.store.spec(a), self.store.spec(b)
        ctx.event("병합 계획을 확정했습니다", plan["summary"])
        cfg = {k: sa[k] for k in CONFIG if sa[k] is not None}
        cfg.update(name=(p.get("name") or f"{sa['name']} + {sb['name']}")[:100], goal=p.get("goal") or (sa["goal"] if sa["goal"] == sb["goal"] else f"{sa['goal']}\n{sb['goal']}")[:4000], schedule={**sa["schedule"], "enabled": False}, exclusions=sa["exclusions"])
        new = None
        try:
            new = self._insert(cfg, actor, status="staging")
            views = self.c.learning.train_views()
            eng_same = sa["engine"] == sb["engine"]
            ch, recheck = [], {"kept": 0, "reverified": 0, "demoted": []}
            base = [r for w, r in take_iter(plan) if w in ("same", "a") and r["status"] == "verified"]
            kb = Knowledge([{**r, "status": "verified"} for r in base])
            for w, r in self._merge_order(take_iter(plan)):
                ctx.check()
                st, ev = r["status"], list(r["evidence"])
                if w == "quarantine":
                    st = "candidate" if st == "verified" else st
                    ev.append({"verifier": "merge", "version": "1", "verdict": "quarantined"})
                elif st == "verified" and w not in ("same", "a") and r["kind"] in ("rule", "capability", "identity", "fact", "program"):
                    man = any(e.get("verifier") == "admin.manual" and e.get("verdict") == "pass" for e in ev)
                    e = self.c.learning.gate(r["kind"], r["body"], kb, 4242, views)
                    ev.append({**e, "purpose": "merge"})
                    if e["verdict"] == "pass":
                        recheck["reverified"] += 1
                    elif e["verdict"] == "fail" or not man:
                        st = "candidate" if e["verdict"] != "fail" else "rejected"
                        recheck["demoted"].append({"id": r["id"], "key": r["key"][:200], "reason": e.get("reason")})
                else:
                    recheck["kept"] += 1
                if st == "verified" and w not in ("same", "a"):
                    try:
                        kb._add(r["id"], r["kind"], r["body"])
                    except HcmError:
                        st = "candidate"
                ch.append({"op": "put", "kind": r["kind"], "body": r["body"], "status": st, "evidence": ev[-8:], "source": {**r["source"], "merged_from": a if r["id"] in plan["_take"] and w in ("a", "same") else b}, "scope": "public"})
            self.store.commit(new, ch, actor=actor, job_id=ctx.id, reason=f"merge: {a}@{sa['revision']} + {b}@{sb['revision']}")
            # 커리큘럼: 두 원본 목표의 합. 상태는 새로 평가해 정한다
            obj, fams = {}, {}
            for s in (a, b):
                for o in self.c.curriculum.get(s)["objectives"]:
                    k = o["key"]
                    if k in obj and obj[k]["evaluator"] != o["evaluator"]:
                        k = f"{k}-{s[-4:]}"
                    obj.setdefault(k, {**{x: v for x, v in o.items() if x != "_id"}, "key": k, "state": "pending" if o["evaluator"] and o["state"] != "excluded" else o["state"], "evidence": None})
                    if o["state"] == "passed" and o["evaluator"]:
                        fams[o["evaluator"]] = s
            if obj:
                self.c.curriculum.check_dag({k: o["prerequisites"] for k, o in obj.items()})
                self.c.curriculum.apply(new, list(obj.values()), source="merge", actor=actor)
            res, bad = {}, []
            for f, s in fams.items():
                ctx.check()
                o1 = self.c.learning.evaluate(s, f, n=20, seed=31, save=False)
                o2 = self.c.learning.evaluate(new, f, n=20, seed=31, job_id=ctx.id, phase="merge")
                res[f] = {"source": s, "before": o1["accuracy"], "after": o2["accuracy"], "n": o2["n"]}
                if (o2["accuracy"] or 0) < (o1["accuracy"] or 0) - self.c.cfg("learning.regression_drop"):
                    bad.append(f)
                elif (o2["accuracy"] or 0) >= 0.9:
                    for k, o in obj.items():
                        if o["evaluator"] == f:
                            self.c.curriculum.set_state(new, k, "passed", {**self.c.learning.brief(o2), "ts": self.c.clock.iso(), "job": ctx.id}, job_id=ctx.id)
            for s in (a, b):
                if self.store.spec(s)["revision"] != plan["a" if s == a else "b"]["revision"]:
                    raise HcmError("revision_conflict", "병합하는 동안 원본이 바뀌었습니다. 다시 계획하세요", 409)
            if bad and not p.get("allow_regression"):
                raise HcmError("merge_regression", f"병합 결과가 원본보다 나쁩니다: {', '.join(bad)}", 409, evaluation=res)
        except BaseException:
            if new:  # 실패한 후보는 흔적 없이 지운다. 원본은 처음부터 읽기만 했다
                self._discard(new)
            raise
        with self.db.tx():
            for s, r in ((a, sa), (b, sb)):
                self.db.insert("lineage", child=new, parent=s, parent_revision=r["revision"], kind="merge", ts=self.c.clock.iso(), detail={"ancestor": plan["common_ancestor"]})
            self.db.update("specialists", {"id": new}, status="candidate")
            self.store.checkpoint(new, reason="merge_base", protected=True)
            ap = self.c.approvals.create("activate_specialist", new, f"병합 후보 활성화: {cfg['name']}", {"evaluation": res, "summary": plan["summary"], "recheck": recheck}, actor)
            self.c.audit(actor, "specialist.merge", new, {"a": a, "b": b})
        return {"specialist_id": new, "status": "candidate", "approval_id": ap["id"], "plan": plan["summary"], "conflicts": plan["conflicts"], "recheck": recheck, "evaluation": res, "same_engine": eng_same, "summary": f"병합 후보를 만들었습니다(승인 전 비활성). 재검증 {recheck['reverified']}개, 강등 {len(recheck['demoted'])}개"}

    @staticmethod
    def _merge_order(rows):
        """대상 쪽 레코드 먼저, 능력은 의존하는 것 먼저."""
        kind = {"predicate": 0, "fact": 1, "rule": 2}
        return sorted(rows, key=lambda x: (x[0] not in ("same", "a"), kind.get(x[1]["kind"], 3), len(x[1]["body"].get("deps", [])), x[1]["id"]))

    def _discard(self, sid):
        with self.db.tx() as c:
            for cp in self.db.q("SELECT id FROM checkpoints WHERE specialist_id=?", sid):
                self.c.blobs.unref("checkpoint", cp["id"])
            for t in ("records", "dependencies", "journal", "checkpoints", "evaluations", "config_history", "tombstones"):
                c.execute(f"DELETE FROM {t} WHERE specialist_id=?", (sid,))
            c.execute("DELETE FROM lineage WHERE child=?", (sid,))
            c.execute("DELETE FROM specialists WHERE id=?", (sid,))
        self.c.blobs.gc()

    def activate(self, sid, actor):
        sp = self.store.spec(sid)
        if sp["status"] not in ("candidate", "archived"):
            raise HcmError("bad_status", f"활성화할 수 없는 상태입니다: {sp['status']}", 409)
        self.db.update("specialists", {"id": sid}, status="active", status_reason=None)
        self.c.audit(actor, "specialist.activate", sid)
        return {"specialist_id": sid, "status": "active"}

    # ---- 시점 복원
    def restore_preview(self, sid, b: dict) -> dict:
        sp = self.store.spec(sid)
        if b.get("time"):
            t = self.store.revision_at_time(sid, b["time"])
        elif b.get("checkpoint_id"):
            cp = self.c.checkpoint(sid, b["checkpoint_id"])
            t = {"revision": cp["revision"], "ts": cp["ts"]}
        elif b.get("revision") is not None:
            t = {"revision": int(b["revision"])}
        else:
            raise HcmError("bad_request", "time, checkpoint_id, revision 중 하나가 필요합니다")
        st = self.store.state_at(sid, t["revision"])
        d = self.diff_records(self.store.state_at(sid, sp["revision"])["records"], st["records"])
        j = self.db.one("SELECT engine,schema_version,curriculum_rev FROM journal WHERE specialist_id=? AND revision=?", sid, t["revision"]) or {}
        g = self.store.range(sid)
        size = lambda rs: sum(len(cjson(r["body"])) + len(cjson(r["evidence"])) for r in rs)
        return {"specialist_id": sid, "target_revision": t["revision"], "target_ts": st["ts"], "requested": t.get("requested"), "current_revision": sp["revision"], "exact": True, "base_checkpoint": st["base_checkpoint"], "replayed_commits": st["replayed"],
                "tombstoned_excluded": st["tombstoned"], "compatibility": {"schema": j.get("schema_version", SCHEMA_VERSION), "schema_ok": j.get("schema_version", SCHEMA_VERSION) == SCHEMA_VERSION, "engine_then": j.get("engine"), "engine_now": sp["engine"]},
                "curriculum_revision": self.c.curriculum.get(sid, st["records"])["revision"], "bytes": {"target": size(st["records"]), "current": size(self.store.records(sid))},
                "diff": {"summary": {k: v if isinstance(v, int) else len(v) for k, v in d.items()}, "added": d["added"][:100], "removed": d["removed"][:100], "changed": d["changed"][:100]},
                "range": {k: g[k] for k in ("oldest_revision", "oldest_ts", "newest_ts", "restorable", "retention_days")}, "not_restored": ["외부 LLM 의 과거 상태", "API 키·인증 설정", "감사 로그", "삭제 요청된 개인정보"]}

    def restore(self, ctx, p: dict) -> dict:
        """기본은 새 분기로 복원하고 비교한다. 같은 모델을 되돌리는 것은 승인을 받아 새 commit 으로 한다."""
        sid, actor = p["specialist_id"], p.get("actor", "system")
        pv = self.restore_preview(sid, p)
        ctx.event(f"revision {pv['target_revision']} ({pv['target_ts']}) 상태를 다시 만들었습니다")
        fams = [o["evaluator"] for o in self.c.curriculum.get(sid)["objectives"] if o["evaluator"] and o["state"] in ("passed", "regressed")][:8]
        if p.get("in_place"):
            ap = self.c.approvals.create("restore_in_place", sid, f"운영 모델을 revision {pv['target_revision']} 상태로 전환", {"revision": pv["target_revision"], "expected_revision": pv["current_revision"], "diff": pv["diff"]["summary"], "compare": self.compare_revisions(sid, pv["current_revision"], pv["target_revision"], fams)["evaluations"]}, actor)
            return {"approval_id": ap["id"], "preview": pv, "summary": "관리자 승인을 기다립니다. 현재 상태는 그대로입니다"}
        v = self.branch(sid, {"revision": pv["target_revision"], **({"name": p["name"]} if p.get("name") else {})}, actor, kind="restore")
        ev = {f: {"current": self.c.learning.evaluate(sid, f, n=20, seed=17, save=False)["accuracy"], "restored": self.c.learning.evaluate(v["id"], f, n=20, seed=17, job_id=ctx.id, phase="restore")["accuracy"], "n": 20} for f in fams}
        return {"specialist_id": v["id"], "preview": pv, "evaluation": ev, "summary": f"새 분기로 복원했습니다: {v['name']}"}

    def restore_in_place(self, sid, revision, expected, actor) -> dict:
        """작업을 멈추고(drain) CAS 로 한 번에 바꾼다. 진행 중인 추론은 시작할 때의 revision 을 계속 쓴다."""
        with self.db.tx():
            run = self.db.q("SELECT id FROM jobs WHERE specialist_id=? AND status IN('planning','asking','verifying','committing','evaluating','running')", sid)
            if run:
                raise HcmError("busy", "이 모델의 작업이 진행 중입니다. 일시정지한 뒤 다시 승인하세요", 409, jobs=[r["id"] for r in run])
            st = self.store.state_at(sid, revision)
            pre = self.store.checkpoint(sid, reason="before_restore", protected=True)
            want = {r["id"]: r for r in st["records"]}
            now = {r["id"]: r for r in self.store.records(sid)}
            ch = [{"op": "delete", "id": i} for i, r in now.items() if i not in want and r["scope"] == "public"]
            ch += [{"op": "put", **{k: r[k] for k in ("kind", "body", "status", "evidence", "source", "scope")}} for i, r in want.items() if i not in now or now[i]["hash"] != r["hash"]]
            r = self.store.commit(sid, ch, expected_rev=expected, actor=actor, reason=f"revision {revision} 로 복원")
            self.db.insert("lineage", child=sid, parent=sid, parent_revision=revision, kind=f"restore@{r['revision']}", ts=self.c.clock.iso(), detail={"protected_checkpoint": pre["id"]})
        self.c.audit(actor, "specialist.restore", sid, {"to": revision, "new_revision": r["revision"], "protected": pre["id"]})
        return {**r, "protected_checkpoint": pre["id"], "restored_revision": revision}

    def compare_revisions(self, sid, a: int, b: int, families=None) -> dict:
        sa, sb = self.store.state_at(sid, a), self.store.state_at(sid, b)
        d = self.diff_records(sa["records"], sb["records"])
        fams = families if families is not None else [o["evaluator"] for o in self.c.curriculum.get(sid)["objectives"] if o["evaluator"] and o["state"] == "passed"][:6]
        fams = [f for f in fams if not f.startswith("code:") and f not in ("image_shapes", "video_scenes")]
        ev = {f: {"a": self.c.learning.evaluate(sid, f, n=20, seed=23, revision=a, save=False)["accuracy"], "b": self.c.learning.evaluate(sid, f, n=20, seed=23, revision=b, save=False)["accuracy"], "n": 20} for f in fams}
        return {"a": {"revision": a, "ts": sa["ts"], "records": len(sa["records"])}, "b": {"revision": b, "ts": sb["ts"], "records": len(sb["records"])}, "diff": {k: v if isinstance(v, int) else v[:200] for k, v in d.items()}, "evaluations": ev, "conditions": {"split": "holdout", "seed": 23}}

    # ---- 모델 간 전이(07)
    def transfer(self, ctx, p: dict) -> dict:
        """source 의 검증된 레코드를 target 의 별도 분기에 넣어 target 엔진으로 다시 검증하고, 나아졌을 때만 승인을 올린다."""
        src, dst, actor = p["source"], p["target"], p.get("actor", "system")
        s, t = self.store.spec(src), self.store.spec(dst)
        if s["sharing"] == "none":
            raise HcmError("sharing_denied", f"{s['name']} 은(는) 공유가 금지돼 있습니다(sharing=none)", 403)
        kinds = p.get("kinds") or ["rule", "capability", "identity", "predicate", "fact"]
        recs = [r for r in self.store.records(src, kinds, "verified", "public") if not p.get("ids") or r["id"] in p["ids"]]
        eng = self.c.registry.engine(t["engine"])
        neutral = eng.svc.post("/import_state", {"schema_version": SCHEMA_VERSION, "records": slim(recs)}, timeout=60)
        by = {r["id"]: r for r in recs}
        shadow = self.branch(dst, {"name": f"{t['name']} (전이 후보)", "status": "staging"}, actor, kind="branch")["id"]
        try:
            res, ch = {"verified": 0, "candidate": 0, "rejected": 0, "unsupported": neutral["unsupported"]}, []
            kb = Knowledge(slim(self.store.records(shadow, knowledge.INFER_KINDS, "verified")))
            views = self.c.learning.train_views()
            for r in self.c.learning.order(neutral["records"]):
                ctx.check()
                old = self.store.rec(shadow, r["id"])
                if old and old["status"] == "verified":
                    continue
                e = self.c.learning.gate(r["kind"], r["body"], kb, 777, views)
                st = {"pass": "verified", "fail": "rejected"}.get(e["verdict"], "candidate")
                res[st] += 1
                if st == "verified":
                    kb._add(r["id"], r["kind"], r["body"])
                ch.append({"op": "put", "kind": r["kind"], "body": r["body"], "status": st, "evidence": [*by[r["id"]]["evidence"][-2:], {**e, "purpose": "transfer"}], "source": {"origin": "transfer", "from": src, "from_revision": s["revision"], "original": by[r["id"]]["source"]}})
            self.store.commit(shadow, ch, actor=actor, job_id=ctx.id, reason=f"transfer: {src}@{s['revision']}")
            fams = list(dict.fromkeys(o["evaluator"] for x in (dst, src) for o in self.c.curriculum.get(x)["objectives"] if o["evaluator"] and o["state"] != "excluded" and not o["evaluator"].startswith("code:") and o["evaluator"] not in ("image_shapes", "video_scenes")))[:10]
            ev = {}
            for f in fams:
                ctx.check()
                ev[f] = {"before": self.c.learning.evaluate(dst, f, n=20, seed=41, save=False)["accuracy"], "after": self.c.learning.evaluate(shadow, f, n=20, seed=41, save=False)["accuracy"], "n": 20}
            worse = [f for f, e in ev.items() if (e["after"] or 0) < (e["before"] or 0) - self.c.cfg("learning.regression_drop")]
            better = [f for f, e in ev.items() if (e["after"] or 0) > (e["before"] or 0)]
            if worse:
                raise HcmError("transfer_regression", f"전이 뒤 나빠진 평가가 있습니다: {', '.join(worse)}", 409, evaluation=ev)
        except BaseException:
            self._discard(shadow)
            raise
        self.db.update("specialists", {"id": shadow}, status="candidate")
        ap = self.c.approvals.create("activate_specialist", shadow, f"전이 후보 활성화: {t['name']} ← {s['name']}", {"evaluation": ev, "result": {k: v for k, v in res.items() if k != "unsupported"}}, actor)
        return {"specialist_id": shadow, "approval_id": ap["id"], "result": res, "evaluation": ev, "improved": better, "interface_version": INTERFACE_VERSION, "summary": f"전이: 통과 {res['verified']} · 보류 {res['candidate']} · 거부 {res['rejected']}, 나아진 평가 {len(better)}개. 원본은 바뀌지 않았습니다"}


def take_iter(plan):
    return list(plan["_take"].values())
