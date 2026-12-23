"""체크포인트·복원·분기·병합·이동·저장량 (A18, A27~A37)."""
import io
import json
import time
import zipfile

import pytest
from conftest_int import OBJ, Lab
from hcm_common.util import sha256

A = pytest.mark.a
ASK = lambda lab, s, t, **k: lab.h.post("/api/infer", {"text": t, "specialist_id": s, "mode": "structure_only", **k})


@pytest.fixture
def coder(lab):
    s = lab.spec("코딩", engine="learning-hcm-1.1.0", objectives=OBJ("task:sort_asc", "task:gcd"))
    lab.learn(s, "sort-asc")
    lab.learn(s, "gcd")
    return s


@A("A35")
def test_point_in_time_restore_is_exact(clab):
    s = clab.spec(objectives=OBJ("task:gcd", "task:lcm", "task:factorial"))
    st, snap = clab.core.store, {}
    for o in ("gcd", "lcm", "factorial"):
        clab.clock.advance(3600)
        clab.learn(s, o)
        sp = st.spec(s)
        snap[clab.clock.iso()] = (sp["revision"], sp["state_hash"], {r["id"]: r["hash"] for r in st.records(s)})
    for t, (rev, h, recs) in snap.items():
        p = clab.h.post(f"/api/specialists/{s}/restore/preview", {"time": t})
        assert p["target_revision"] == rev and p["exact"]
        x = st.state_at(s, rev)
        assert x["state_hash"] == h and {r["id"]: r["hash"] for r in x["records"]} == recs
    t1 = list(snap)[0]
    j = clab.job(f"/api/specialists/{s}/restore", {"time": t1})
    n = j["result"]["specialist_id"]
    assert n != s and ASK(clab, n, "gcd(12, 18) 계산")["content"] == "6" and ASK(clab, n, "lcm(4, 6) 계산")["status"] == "abstain"
    assert ASK(clab, s, "lcm(4, 6) 계산")["content"] == "12"
    assert clab.h.code("POST", f"/api/specialists/{s}/restore/preview", {"time": "2001-01-01T00:00:00Z"}) == (410, "out_of_range")


@A("A35")
def test_out_of_retention_is_refused_with_nearest(clab):
    s = clab.spec(objectives=OBJ("task:gcd"))
    st = clab.core.store
    clab.core.cfg.over["storage.snapshot_every_seconds"] = 10 ** 9  # 주기 스냅샷을 끄고 journal 만으로 본다
    for i in range(5):
        clab.clock.advance(86400)
        st.commit(s, [{"op": "put", "kind": "fact", "body": {"text": f"p(a, b{i})."}}])
    clab.clock.advance(86400 * 28)
    assert st.prune_journal(s) > 0
    g = clab.h.get(f"/api/specialists/{s}/checkpoints")
    assert len(g["restorable_ranges"]) == 2 and g["restorable"] < g["current_revision"]
    gap = g["restorable_ranges"][0][1] + 1
    r = clab.h.req("POST", f"/api/specialists/{s}/restore/preview", {"revision": gap}, ok=False)
    assert r.status_code == 410 and r.data["error"]["code"] == "not_restorable" and r.data["error"]["details"]["nearest"]["id"]
    for a, b in g["restorable_ranges"]:
        for v in range(a, b + 1):
            assert st.state_at(s, v)["revision"] == v


@A("A35", "A18")
def test_corrupt_journal_is_detected(lab, coder):
    lab.core.db.run("UPDATE journal SET changes=replace(changes,'sort_asc','sort_xyz') WHERE specialist_id=?", coder)
    lab.core.store.cache.clear()
    rev = lab.core.store.spec(coder)["revision"]
    lab.core.db.run("DELETE FROM checkpoints WHERE specialist_id=? AND revision>1", coder)
    lab.core.db.run("UPDATE journal SET state_hash='1' WHERE specialist_id=? AND revision=?", coder, rev)
    assert lab.h.code("POST", f"/api/specialists/{coder}/restore/preview", {"revision": rev})[1] == "journal_corrupt"


@A("A35", "A19")
def test_erased_personal_data_never_returns(lab):
    s = lab.spec()
    st = lab.core.store
    lab.h.post(f"/api/specialists/{s}/teach", {"text": "phone(kim, \"010-1234-5678\")."})
    rid = st.records(s, "fact")[0]["id"]
    cp = lab.h.post(f"/api/specialists/{s}/checkpoints", {"name": "전", "protected": True})
    b = st.spec(s)["revision"]
    lab.h.delete(f"/api/specialists/{s}/records/{rid}", erase=True, reason="본인 요청")
    raw = json.dumps(lab.core.db.q("SELECT changes FROM journal WHERE specialist_id=?", s)) + "".join(json.dumps(st._load(c["blob"])) for c in lab.core.db.q("SELECT blob FROM checkpoints WHERE specialist_id=?", s))
    assert "010-1234" not in raw
    n = lab.job(f"/api/specialists/{s}/restore", {"checkpoint_id": cp["id"]})["result"]
    assert n["preview"]["tombstoned_excluded"] == 1 and not st.records(n["specialist_id"], "fact")
    assert not [r for r in st.state_at(s, b)["records"] if r["id"] == rid]
    lab.h.post(f"/api/specialists/{s}/teach", {"text": "phone(kim, \"010-1234-5678\")."})
    assert st.rec(s, rid) is None


@A("A36")
def test_in_place_restore_needs_approval_uses_cas_and_pins_running_chat(lab, coder):
    st = lab.core.store
    rev = st.spec(coder)["revision"]
    first = next(j["revision"] for j in lab.h.get(f"/api/specialists/{coder}/journal")["items"][::-1] if "정렬" in (j["reason"] or "") or "sort_asc" in (j["reason"] or ""))
    r = lab.job(f"/api/specialists/{coder}/restore", {"revision": first, "in_place": True})["result"]
    assert st.spec(coder)["revision"] == rev  # 승인 전에는 그대로
    pinned = st.infer_state(coder)
    lab.h.post(f"/api/approvals/{r['approval_id']}", {"approve": True})
    assert ASK(lab, coder, "gcd(12, 18) 계산")["status"] == "abstain"
    old = lab.core.infer.structure(coder, {"text": "gcd(12, 18) 계산"}, state=pinned)
    assert old["value"] == 6 and old["revision"] == rev  # 진행 중이던 요청은 시작할 때의 revision
    assert ASK(lab, coder, "gcd(12, 18) 계산", revision=rev)["content"] == "6"
    assert any(c["reason"] == "before_restore" and c["protected"] for c in lab.h.get(f"/api/specialists/{coder}/checkpoints")["checkpoints"])
    r = lab.job(f"/api/specialists/{coder}/restore", {"revision": rev, "in_place": True})["result"]
    st.commit(coder, [{"op": "put", "kind": "fact", "body": {"text": "p(a)."}}])
    h = st.spec(coder)["state_hash"]
    assert lab.h.code("POST", f"/api/approvals/{r['approval_id']}", {"approve": True}) == (409, "revision_conflict")
    assert st.spec(coder)["state_hash"] == h
    assert lab.h.get("/api/audit")["items"]  # 감사 기록은 되돌리지 않는다


@A("A32")
def test_branch_is_independent_and_shares_blobs(lab, coder):
    st = lab.core.store
    h = st.spec(coder)["state_hash"]
    b = lab.h.post(f"/api/specialists/{coder}/branch", {"name": "자바", "goal": "문자열 처리를 배운다"})
    assert ASK(lab, b["id"], "sort_asc([2,1]) 계산")["content"] == "[1, 2]"
    lab.learn(b["id"], "string-is_palindrome")
    assert st.spec(coder)["state_hash"] == h and ASK(lab, coder, 'is_palindrome("aba") 계산')["status"] == "abstain"
    lab.h.delete(f"/api/specialists/{b['id']}/records/{next(r['id'] for r in st.records(b['id'], 'capability') if r['key'] == 'sort_asc')}")
    assert ASK(lab, coder, "sort_asc([2,1]) 계산")["content"] == "[1, 2]"
    e = lab.h.get("/api/lineage", specialist_id=coder)["edges"][0]
    assert e["kind"] == "branch" and e["parent"] == coder
    c = lab.h.post(f"/api/specialists/{coder}/branch", {"clone": True})
    assert c["name"].endswith("(복제)") and not c["schedule"]["enabled"]


@A("A33")
def test_three_way_merge(lab, coder):
    """추가·중복·내용 충돌·삭제 대 수정·의존성, 승인 전 비활성."""
    st = lab.core.store
    put = lambda s, k, b, status="verified": st.commit(s, [{"op": "put", "kind": k, "body": b, "status": status, "evidence": [{"verifier": "admin.manual", "version": "1", "verdict": "pass"}]}])
    put(coder, "fact", {"text": "likes(kim, tea)."})
    put(coder, "fact", {"text": "likes(lee, tea)."})
    x, y = (lab.h.post(f"/api/specialists/{coder}/branch", {"name": n})["id"] for n in "XY")
    put(x, "fact", {"text": "only_x(a, b)."})
    put(y, "fact", {"text": "only_y(a, b)."})
    rid = {r["key"]: r["id"] for r in st.records(coder, ("fact", "capability"))}
    st.remove(x, rid["likes(kim, tea)"], actor="t")  # X 만 삭제, Y 는 그대로 → 삭제
    st.remove(x, rid["gcd"], actor="t")
    put(y, "capability", {"source": "fn gcd(a: int, b: int) -> int = if a == 0 then b else gcd(b % a, a)", "implements": "gcd"})  # 삭제 대 수정
    put(x, "capability", {"source": "fn sort_asc(xs: list[int]) -> list[int] = fold(xs, [], (acc, x) => filter(acc, y => y < x) + [x] + filter(acc, y => y >= x))", "implements": "sort_asc"})
    put(y, "capability", {"source": "fn sort_asc(xs: list[int]) -> list[int] = let r = fold(xs, [], (acc, x) => filter(acc, y => y <= x) + [x] + filter(acc, y => y > x)) in r", "implements": "sort_asc"})
    h = [st.spec(i)["state_hash"] for i in (x, y)]
    p = lab.h.post("/api/merge/preview", {"a": x, "b": y})
    assert p["mode"] == "3-way" and p["common_ancestor"]["id"] == coder
    types = {c["key"]: c["type"] for c in p["conflicts"]}
    assert types["gcd"] == "delete_modify" and types["sort_asc"] == "version" and "likes(kim, tea)" in [d["key"] for d in p["deleted"]] and p["summary"]["duplicates"] > 0
    j = lab.job("/api/merge", {"a": x, "b": y, "name": "합", "choices": {rid["gcd"]: "b", rid["sort_asc"]: "a"}})
    r = j["result"]
    m = r["specialist_id"]
    assert r["status"] == "candidate" and lab.h.get(f"/api/specialists/{m}")["status"] == "candidate" and m not in {k["id"].split(":")[1] for k in lab.h.get("/v1/models")["data"] if k["id"].startswith("hcm:")}
    keys = {k["key"]: k["status"] for k in st.records(m)}
    assert {"only_x(a, b)", "only_y(a, b)", "likes(lee, tea)"} <= set(keys) and "likes(kim, tea)" not in keys
    lab.h.post(f"/api/approvals/{r['approval_id']}", {"approve": True})
    assert lab.h.get(f"/api/specialists/{m}")["status"] == "active" and ASK(lab, m, "gcd(12, 18) 계산")["content"] == "6" and ASK(lab, m, "sort_asc([3,1]) 계산")["content"] == "[1, 3]"
    assert [st.spec(i)["state_hash"] for i in (x, y)] == h


@A("A33")
def test_unresolved_conflicts_and_dependencies_are_quarantined(lab, coder):
    st = lab.core.store
    put = lambda s, src, t: st.commit(s, [{"op": "put", "kind": "capability", "body": {"source": src, "implements": t}, "status": "verified", "evidence": []}])
    x, y = (lab.h.post(f"/api/specialists/{coder}/branch", {"name": n})["id"] for n in "XY")
    put(x, "fn sort_asc(xs: list[int]) -> list[int] = fold(xs, [], (acc, x) => filter(acc, y => y < x) + [x] + filter(acc, y => y >= x))", "sort_asc")
    put(y, "fn sort_asc(xs: list[int]) -> list[int] = xs", "sort_asc")
    put(y, "fn merge_sorted(a: list[int], b: list[int]) -> list[int] = sort_asc(a + b)", "merge_sorted")
    p = lab.h.post("/api/merge/preview", {"a": x, "b": y})
    t = {c["key"]: c["type"] for c in p["conflicts"]}
    assert t["sort_asc"] == "version" and t["merge_sorted"] == "dependency" and p["summary"]["unresolved"] >= 2
    j = lab.job("/api/merge", {"a": x, "b": y, "allow_regression": True})
    keys = {k["key"]: k["status"] for k in st.records(j["result"]["specialist_id"], "capability")}
    assert keys["sort_asc"] == keys["merge_sorted"] == "candidate" and keys["gcd"] == "verified"


@A("A33")
def test_merge_without_ancestor_different_engines_and_functional_conflict(lab):
    st = lab.core.store
    a, b = lab.spec("가", engine="learning-hcm-1.0.0", objectives=OBJ("task:gcd")), lab.spec("나", engine="learning-hcm-1.1.0", objectives=OBJ("task:lcm"))
    ev = [{"verifier": "admin.manual", "version": "1", "verdict": "pass"}]
    for s, v in ((a, "seoul"), (b, "busan")):
        st.commit(s, [{"op": "put", "kind": "predicate", "body": {"name": "home", "functional": True}, "status": "verified", "evidence": ev}, {"op": "put", "kind": "fact", "body": {"text": f"home(kim, {v})."}, "status": "verified", "evidence": ev}])
    lab.learn(b)
    p = lab.h.post("/api/merge/preview", {"a": a, "b": b})
    assert p["mode"] == "record-import" and p["engine_note"] and [c["type"] for c in p["conflicts"]] == ["fact_value"] * 2
    r = lab.job("/api/merge", {"a": a, "b": b})["result"]
    keys = {k["key"]: k["status"] for k in st.records(r["specialist_id"])}
    assert keys["home(kim, seoul)"] == keys["home(kim, busan)"] == "candidate" and keys["lcm"] == "verified"


@A("A34")
def test_merge_regression_and_revision_conflict_leave_no_trace(lab, coder):
    st = lab.core.store
    x, y = (lab.h.post(f"/api/specialists/{coder}/branch", {"name": n})["id"] for n in "XY")
    bad = "fn sort_asc(xs: list[int]) -> list[int] = xs"
    st.commit(y, [{"op": "put", "kind": "capability", "body": {"source": bad, "implements": "sort_asc"}, "status": "verified", "evidence": []}])
    n = lab.core.db.val("SELECT COUNT(*) FROM specialists")
    h = [st.spec(i)["state_hash"] for i in (x, y)]
    j = lab.job("/api/merge", {"a": x, "b": y, "choices": {next(r["id"] for r in st.records(x) if r["key"] == "sort_asc"): "b"}})
    assert j["status"] == "failed" and j["result"]["error"]["code"] == "merge_regression"
    j = lab.job("/api/merge", {"a": x, "b": y, "revision_a": 999})
    assert j["result"]["error"]["code"] == "revision_conflict"
    assert lab.core.db.val("SELECT COUNT(*) FROM specialists") == n and [st.spec(i)["state_hash"] for i in (x, y)] == h


def export(lab, s):
    r = lab.job(f"/api/specialists/{s}/export")["result"]
    return r, lab.h.req("GET", f"/api/artifacts/{r['artifact_id']}/download")


def upload(lab, data, ok=True):
    return lab.h.req("POST", "/api/import/upload", ok=ok, files={"file": ("m.zip", data, "application/zip")})


@A("A29", "A31")
def test_export_import_equivalence_and_resume(lab, coder, mods, tmp_path):
    lab.learn(coder)
    r, z = export(lab, coder)
    names = zipfile.ZipFile(io.BytesIO(z)).namelist()
    assert {"manifest.json", "checksums.sha256", "records/capability.jsonl", "curriculum/records.jsonl", "evaluations/evaluations.jsonl"} <= set(names) and any(n.startswith("checkpoints/") for n in names)
    man = json.loads(zipfile.ZipFile(io.BytesIO(z)).read("manifest.json"))
    assert man["architecture_neutral"] and man["schema_version"] and man["weights"] is None
    other = Lab(mods, tmp_path / "other")
    try:
        up = upload(other, z)
        assert up["preview"]["importable"] and up["preview"]["total_records"] == man["records"]
        assert not [x for x in other.h.get("/api/specialists")["items"] if x["name"] == "코딩"]  # dry-run 은 저장하지 않는다
        j = other.job("/api/import", {"artifact_id": up["artifact_id"]})
        n = j["result"]["specialist_id"]
        assert j["result"]["reverified"]["verified"] == 2 and n != coder and all(j["result"]["objectives"].values())
        for t in ("sort_asc([5,3,9]) 계산", "gcd(84, 36) 계산", "gcd(sum_list([1]), 2) 계산"):
            a, b = ASK(lab, coder, t), ASK(other, n, t)
            assert (a["status"], a["content"]) == (b["status"], b["content"])
        other.h.patch(f"/api/specialists/{n}/curriculum", {"add": OBJ("task:lcm")})
        assert other.learn(n, "lcm")["result"]["passed"]
        assert not other.h.get(f"/api/specialists/{n}")["schedule"]["enabled"]
    finally:
        other.close()


@A("A30")
def test_malicious_zips(lab, coder):
    _, z = export(lab, coder)
    src = {n: zipfile.ZipFile(io.BytesIO(z)).read(n) for n in zipfile.ZipFile(io.BytesIO(z)).namelist()}

    def make(files, fix=True, raw=None):
        files = dict(files)
        if fix:
            files["checksums.sha256"] = "".join(f"{sha256(d)}  {n}\n" for n, d in sorted(files.items()) if n != "checksums.sha256").encode()
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as f:
            for n, d in files.items():
                f.writestr(n, d)
            if raw:
                raw(f)
        return b.getvalue()

    def link(f):
        i = zipfile.ZipInfo("records/link.jsonl")
        i.external_attr = 0o120777 << 16
        f.writestr(i, "/etc/passwd")
    man = json.loads(src["manifest.json"])
    cases = {"zip_bad_path": [make({**src, "../evil": b"x"}), make({**src, "/abs": b"x"}), make({**src, "a\\..\\b": b"x"}), make({**src, "C:/x": b"x"})], "zip_symlink": [make(src, raw=link)], "zip_duplicate": [make(src, raw=lambda f: f.writestr("MANIFEST.json", b"{}"))],
             "checksum_mismatch": [make({**src, "records/capability.jsonl": src["records/capability.jsonl"] + b" "}, fix=False), make({**src, "extra.txt": b"x"}, fix=False)], "zip_bomb": [make({**src, "records/fact.jsonl": b"0" * (30 << 20)})],
             "schema_mismatch": [make({**src, "manifest.json": json.dumps({**man, "schema_version": "99"}).encode()})], "format_mismatch": [make({**src, "manifest.json": json.dumps({**man, "format_version": 9}).encode()})], "bad_zip": [b"not a zip", z[:200]]}
    n = lab.core.db.val("SELECT COUNT(*) FROM specialists")
    import warnings
    warnings.simplefilter("ignore")
    for code, zs in cases.items():
        for x in zs:
            r = upload(lab, x, ok=False)
            assert r.status_code == 422 and r.data["error"]["code"] == code, (code, r.data)
    lab.core.cfg.over["limits.import_files"] = 3
    assert upload(lab, z, ok=False).data["error"]["code"] == "zip_too_many_files"
    del lab.core.cfg.over["limits.import_files"]
    assert lab.core.db.val("SELECT COUNT(*) FROM specialists") == n


@A("A30")
def test_imported_code_is_reverified_never_trusted(lab, coder):
    _, z = export(lab, coder)
    f = {n: zipfile.ZipFile(io.BytesIO(z)).read(n) for n in zipfile.ZipFile(io.BytesIO(z)).namelist()}
    r = [json.loads(l) for l in f["records/capability.jsonl"].decode().splitlines()]
    for x in r:
        if x["key"] == "gcd":
            x["body"]["source"] = "fn gcd(a: int, b: int) -> int = 1"
    f["records/capability.jsonl"] = "".join(json.dumps(x) + "\n" for x in r).encode()
    f["checksums.sha256"] = "".join(f"{sha256(d)}  {n}\n" for n, d in f.items() if n != "checksums.sha256").encode()
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as o:
        for n, d in f.items():
            o.writestr(n, d)
    j = lab.job("/api/import", {"artifact_id": upload(lab, b.getvalue())["artifact_id"]})["result"]
    assert j["reverified"]["rejected"] == 1 and j["objectives"]["gcd"] is False
    assert ASK(lab, j["specialist_id"], "gcd(4, 2) 계산")["status"] == "abstain"


@A("A30")
def test_import_failure_rolls_back(lab, coder, monkeypatch):
    _, z = export(lab, coder)
    a = upload(lab, z)["artifact_id"]
    n = lab.core.db.val("SELECT COUNT(*) FROM specialists")
    monkeypatch.setattr(lab.core.port, "_reverify", lambda *a: (_ for _ in ()).throw(RuntimeError("중간 실패")))
    assert lab.job("/api/import", {"artifact_id": a})["status"] == "failed"
    assert lab.core.db.val("SELECT COUNT(*) FROM specialists") == n and not lab.core.db.val("SELECT COUNT(*) FROM records WHERE specialist_id NOT IN (SELECT id FROM specialists)")


@A("A30", "A19")
def test_export_excludes_secrets_and_private_data(lab):
    s, st = lab.spec("비밀"), lab.core.store
    u = lab.key("user")
    u.post(f"/api/specialists/{s}/teach", {"text": "diary(me, secretplace).", "consent": True})
    st.commit(s, [{"op": "put", "kind": "experience", "body": {"key": "e1", "text": "key nvapi-abcdefghijklmnop123456 password=hunter22222"}, "status": "verified"}])
    lab.h.post("/api/sessions", {"title": "대화 내용"})
    r, z = export(lab, s)
    txt = b"".join(zipfile.ZipFile(io.BytesIO(z)).read(n) for n in zipfile.ZipFile(io.BytesIO(z)).namelist()).decode()
    assert "nvapi-abc" not in txt and "hunter22222" not in txt and "secretplace" not in txt and "대화 내용" not in txt and r["excluded"]["private_records"] == 1
    from conftest_int import ADMIN
    assert ADMIN not in txt


@A("A27")
def test_storage_dedup_quota_and_protection(lab, coder):
    m, st = lab.core.metrics, lab.core.store
    cp = lab.h.post(f"/api/specialists/{coder}/checkpoints", {"name": "보호", "protected": True})
    data = b"x" * 5000
    for s in (coder, lab.spec("둘")):
        lab.core.engines.save(data, "f", "application/octet-stream", specialist_id=s)
    a = m.storage(coder)
    assert a["shared_bytes"] == 5000 and a["records"]["capability"] > 0 and a["allocated_bytes"] is None and a["total_bytes"] == a["unique_bytes"] + a["shared_bytes"]
    t = lab.h.get("/api/metrics/storage")
    assert t["dedup_saved_bytes"] >= 5000 and t["blob_bytes"] == sum(r["bytes"] for r in lab.core.db.q("SELECT bytes FROM blobs"))
    lab.h.patch(f"/api/specialists/{coder}", {"quota_bytes": int(a["total_bytes"] / 0.85)})
    assert m.check_quota(coder)["state"] == "warning" and any(e["type"] == "storage.quota_warning" for e in lab.core.events(specialist_id=coder, limit=1000))
    lab.h.patch(f"/api/specialists/{coder}", {"quota_bytes": 2000})
    assert lab.h.get(f"/api/specialists/{coder}")["status"] == "paused_quota"
    assert lab.h.code("POST", f"/api/specialists/{coder}/learning/run")[0] == 409
    assert ASK(lab, coder, "gcd(4, 6) 계산")["content"] == "2" and export(lab, coder)[1]
    lab.core.cfg.over["storage.checkpoint_retention"] = 2
    for i in range(6):
        st.commit(coder, [{"op": "put", "kind": "fact", "body": {"text": f"n(a, {i})."}}])
        st.checkpoint(coder, reason="manual")
    ids = [c["id"] for c in lab.h.get(f"/api/specialists/{coder}/checkpoints")["checkpoints"]]
    assert cp["id"] in ids and len([1 for c in lab.h.get(f"/api/specialists/{coder}/checkpoints")["checkpoints"] if not c["protected"]]) == 2
    assert lab.h.code("DELETE", f"/api/specialists/{coder}/checkpoints/{cp['id']}") == (409, "protected")
    lab.h.patch(f"/api/specialists/{coder}", {"quota_bytes": 10 ** 9})
    assert lab.h.get(f"/api/specialists/{coder}")["status"] == "active"
    c = lab.h.post("/api/metrics/cleanup", {"dry_run": False})
    assert "actual_saved_bytes" in c and st.state_at(coder, cp["revision"])["records"]


@A("A37")
def test_delete_checks_references_and_keeps_shared_blobs(lab, coder):
    b = lab.h.post(f"/api/specialists/{coder}/branch", {"name": "분기"})["id"]
    code, _ = lab.h.code("DELETE", f"/api/specialists/{coder}")
    assert code == 409
    r = lab.h.delete(f"/api/specialists/{coder}", confirm="코딩")
    assert r["deleted"] == coder and lab.h.code("GET", f"/api/specialists/{coder}")[0] == 404
    assert ASK(lab, b, "gcd(4, 6) 계산")["content"] == "2" and lab.core.store.state_at(b, 1)
    d = lab.core.default_specialist()
    assert lab.h.code("DELETE", f"/api/specialists/{d}", params={"confirm": lab.h.get(f"/api/specialists/{d}")["name"]}) == (409, "in_use")


@A("A28")
def test_metrics_have_denominators_and_reports(lab, coder):
    m = lab.h.get(f"/api/specialists/{coder}/metrics")
    e = m["evaluations"]["task:gcd"]
    assert e["n"] >= 20 and e["dataset_rev"] and e["ci95"][0] < 1 and m["verification"]["pass_rate"] == 1 and m["api"]["requests"] == 2 and m["efficiency"]["per_api_request"] == 1
    z = lab.h.get(f"/api/specialists/{lab.spec('빈')}/metrics")
    assert z["efficiency"]["per_api_request"] is None and z["verification"]["pass_rate"] is None and z["inference"]["abstain_rate"] is None
    lab.core.metrics.sample()
    g = lab.h.get(f"/api/specialists/{coder}/growth")
    assert g["series"]["bytes_unique"] and g["series"]["curriculum_progress"][-1]["value"] == 1
    c = lab.h.req("GET", f"/api/specialists/{coder}/report", params={"format": "csv"}).decode("utf-8-sig")
    assert c.splitlines()[0].startswith("ts,family") and len(c.splitlines()) > 4
    o = lab.spec("다른 분야", objectives=OBJ("kinship:father"))
    x = lab.h.post("/api/metrics/compare", {"ids": [coder, o]})
    assert x["families"] == [] and "순위" in x["note"]
    b = lab.h.post(f"/api/specialists/{coder}/branch", {"name": "b"})["id"]
    x = lab.h.post("/api/metrics/compare", {"ids": [coder, b]})
    assert x["results"]["task:gcd"][coder]["accuracy"] == x["results"]["task:gcd"][b]["accuracy"] == 1


@A("A28")
def test_metrics_downsample(clab):
    m = clab.core.metrics
    for i in range(5):
        m.put("cpu_percent", 10 * i)
        clab.clock.advance(60)
    clab.clock.advance(86400 * 8)
    assert m.downsample() == 5
    r = m.series("cpu_percent")
    assert r and all(x["res"] == "hour" for x in r)


@A("A18")
def test_backup_verify_restore(lab, coder, mods, tmp_path):
    import shutil
    b = lab.h.post("/api/backups")
    assert b["ok"] and b["integrity"] == "ok" and lab.h.post(f"/api/backups/{b['name']}/verify")["sha256"] == b["sha256"]
    d = tmp_path / "restored"
    (d / "db").mkdir(parents=True)
    shutil.copy(lab.data / "backups" / b["name"], d / "db" / "hcm.sqlite3")
    shutil.copytree(lab.data / "blobs", d / "blobs")
    y = Lab(mods, d, llms=False)
    try:
        assert ASK(y, coder, "gcd(84, 36) 계산")["content"] == "12"
    finally:
        y.close()


@A("A18")
def test_migration_dry_run_backup_and_rollback(tmp_path):
    import shutil

    from hcm_common.errors import HcmError
    from hcm_core.db import DB, MIGRATIONS
    mg = tmp_path / "m"
    shutil.copytree(MIGRATIONS, mg)
    d = DB(tmp_path / "x.db", migrations=mg)
    d.insert("audit", ts="t", actor="a", action="b")
    (mg / "900_ok.sql").write_text("CREATE TABLE extra(a);")
    d.migrations = mg
    assert d.migrate(dry_run=True)["ok"] and d.version() < 900
    d.migrate()
    assert d.version() == 900 and list(tmp_path.glob("x.db.pre-v900.bak"))
    (mg / "901_bad.sql").write_text("CREATE TABLE half(a); INSERT INTO nope VALUES(1);")
    assert not d.migrate(dry_run=True)["ok"]
    with pytest.raises(HcmError):
        d.migrate()
    assert d.version() == 900 and d.val("SELECT COUNT(*) FROM sqlite_master WHERE name='half'") == 0 and d.val("SELECT COUNT(*) FROM audit") == 1
    d.close()


def test_time_range_metadata(lab, coder):
    g = lab.h.get(f"/api/specialists/{coder}/checkpoints")
    assert g["restorable"] == g["current_revision"] + 1 and g["oldest_ts"] <= g["newest_ts"] and g["retention_days"] == 30
    time.sleep(0)


@A("A27")
def test_export_zip_expires_and_is_collected(clab):
    s = clab.spec()
    a = clab.job(f"/api/specialists/{s}/export")["result"]["artifact_id"]
    p = clab.core.blobs.path(clab.core.engines.artifact(a)["sha256"])
    assert p and __import__("os").path.exists(p)
    clab.clock.advance(86400 * 8)
    clab.core.scheduler.tick()
    assert clab.h.code("GET", f"/api/artifacts/{a}/download")[0] == 404 and not __import__("os").path.exists(p)
