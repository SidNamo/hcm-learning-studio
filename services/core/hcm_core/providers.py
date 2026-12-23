"""AI 공급자 등록·시험·수정·삭제. 종류는 config/providers/*.json 이 정한다. 키 원문은 이 파일과 어댑터 요청 밖으로 나가지 않는다."""
from __future__ import annotations

import json
import re

from hcm_common.errors import HcmError
from hcm_common.netcheck import check_url
from hcm_common.util import remember_secret

from .clients import Service

SEP = "::"
FIELD_TYPES = ("text", "url", "password", "headers")
BLOCKED = ("auth_blocked", "key_missing", "key_unreadable")
WHY = {401: "인증에 실패했습니다(401). 키가 맞는지 확인하세요", 403: "권한이 없습니다(403). 키의 권한이나 계정 상태를 확인하세요", 404: "모델 목록 주소가 없습니다(404). API 주소가 /v1 로 끝나는지 확인하세요", 402: "과금 응답(402)입니다", 429: "요청 한도를 넘었습니다(429). 잠시 뒤 다시 시도하세요"}
NOT_ALLOWED_HEADERS = {"host", "content-length", "content-type", "transfer-encoding", "connection", "upgrade", "te", "trailer", "expect", "accept-encoding", "proxy-authorization", "proxy-connection", "keep-alive"}


def mask(v: str) -> str:
    return "••••" + (v[-4:] if len(v) >= 12 else "")


class Providers:
    def __init__(self, core, svc, vault):
        self.c, self.db, self.svc, self.vault = core, core.db, svc, vault
        self.others, self.bad = {}, set()

    # ---- 종류(manifest)
    def kinds(self) -> dict:
        out = {}
        for p in sorted((self.c.cfg.dir / "providers").glob("*.json")):
            try:
                k = json.loads(p.read_text())
                self._check_kind(k)
                out[k["id"]] = k
            except (OSError, ValueError, KeyError, TypeError, HcmError) as e:
                if p.name not in self.bad:
                    self.bad.add(p.name)
                    self.c.event("provider.bad_kind", f"공급자 종류 파일을 쓰지 않습니다: {p.name} ({getattr(e, 'message', type(e).__name__)})")
        return out

    def _check_kind(self, k):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", k["id"]) or not k["title"] or not isinstance(k["fields"], list):
            raise HcmError("bad_kind", "id·title·fields 형식 오류")
        for f in k["fields"]:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", f["name"]) or f["type"] not in FIELD_TYPES or not f["label"]:
                raise HcmError("bad_kind", f"필드 형식 오류: {f.get('name')}")
            if f["type"] in ("password", "headers") and not f.get("secret"):
                raise HcmError("bad_kind", f"{f['name']} 은(는) secret 이어야 합니다")
        if "base_url" not in [f["name"] for f in k["fields"]]:
            raise HcmError("bad_kind", "base_url 필드가 필요합니다")
        if k.get("endpoint"):
            self.c.check_internal_url(k["endpoint"])
        elif k.get("protocol") != "openai":
            raise HcmError("bad_kind", "openai 가 아닌 프로토콜은 어댑터 endpoint 가 필요합니다")

    def kind(self, i) -> dict:
        k = self.kinds().get(i)
        if not k:
            raise HcmError("unknown_kind", f"없는 공급자 종류입니다: {i}", 404)
        return k

    def adapter(self, kind_id) -> Service:
        ep = (self.kinds().get(kind_id) or {}).get("endpoint")
        if not ep:
            return self.svc
        if ep not in self.others:
            self.others[ep] = Service(ep, self.c.token, f"LLM 어댑터({kind_id})", 120)
        return self.others[ep]

    # ---- 조회
    def rows(self) -> list[dict]:
        out = self.db.q("SELECT * FROM providers ORDER BY created_at, id")
        for r in out:
            for k in ("config", "secrets", "hints"):
                r[k] = json.loads(r[k])
        return out

    def row(self, i) -> dict:
        r = next((r for r in self.rows() if r["id"] == i), None)
        if not r:
            raise HcmError("not_found", f"공급자가 없습니다: {i}", 404)
        return r

    @staticmethod
    def usable(r) -> bool:
        return bool(r["enabled"]) and r["status"] not in BLOCKED

    def view(self, r, full=False) -> dict:
        k = self.kinds().get(r["kind"]) or {}
        n = self.db.one("SELECT COUNT(*) total, COALESCE(SUM(status='verified_free'),0) free FROM llm_models WHERE provider=? AND in_catalog=1", r["id"])
        out = {"id": r["id"], "name": r["name"], "kind": r["kind"], "kind_title": k.get("title", r["kind"]), "enabled": bool(r["enabled"]), "status": r["status"] if r["enabled"] else "disabled", "reason": r["reason"], "usable": self.usable(r),
               "checked_at": r["checked_at"], "refreshed_at": r["refreshed_at"], "models": n, "evidence": {"url": r["evidence_url"], "checked_on": r["evidence_on"], "checked_by": r["evidence_by"]} if r["evidence_url"] else None}
        if full:  # 관리자용. 비밀은 끝 4자리(또는 헤더 이름)만
            out.update(config=r["config"], secrets=r["hints"], allow_local=bool(r["allow_local"]), source=r["source"], created_at=r["created_at"], updated_at=r["updated_at"], in_use=self.usage(r["id"]))
        return out

    def list(self, full=False):
        return [self.view(r, full) for r in self.rows()]

    # ---- 비밀
    def conn(self, r) -> dict:
        """어댑터에 보낼 연결 정보(원문 키 포함). 기록하거나 응답에 넣지 않는다."""
        plain = {f: self.vault.open(r["id"], f, b) for f, b in r["secrets"].items()}
        return self._conn(r["config"], plain, r["allow_local"])

    @staticmethod
    def _conn(config, plain, allow_local) -> dict:
        for v in plain.values():
            for x in ([v] if not v.startswith("{") else json.loads(v).values()):
                remember_secret(x)
        o = {**config, **{k: v for k, v in plain.items() if k != "headers"}, "allow_local": bool(allow_local)}
        if plain.get("headers"):
            o["headers"] = json.loads(plain["headers"])
        return o

    def load_secrets(self):
        """시작할 때 저장된 키를 가림 목록에 올리고, 풀 수 없으면 표시한다."""
        for r in self.rows():
            try:
                self.conn(r)
                if r["status"] == "key_unreadable":
                    self.mark(r["id"], "unchecked")
            except HcmError as e:
                self.mark(r["id"], "key_unreadable", e.message)

    def mark(self, i, status, reason=None, **kw):
        self.db.update("providers", {"id": i}, status=status, reason=reason, checked_at=self.c.clock.iso(), **kw)

    # ---- 입력 검사
    @staticmethod
    def _headers(v) -> str:
        if isinstance(v, str):
            ls = [l for l in v.splitlines() if l.strip()]
            if any(":" not in l for l in ls):
                raise HcmError("bad_headers", "추가 헤더는 한 줄에 하나씩 '이름: 값' 으로 적으세요")
            v = {a.strip(): b.strip() for a, b in (l.split(":", 1) for l in ls)}
        if not isinstance(v, dict) or len(v) > 20:
            raise HcmError("bad_headers", "추가 헤더 형식이 올바르지 않습니다")
        for a, b in v.items():
            if not re.fullmatch(r"[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}", str(a)) or not isinstance(b, str) or not b or len(b) > 4000 or not re.fullmatch(r"[\x20-\x7e]+", b):
                raise HcmError("bad_headers", "헤더 이름과 값은 영문·숫자·기호만 쓸 수 있습니다")
            if a.lower() in NOT_ALLOWED_HEADERS:
                raise HcmError("bad_headers", f"직접 정할 수 없는 헤더입니다: {a}")
        return json.dumps(v) if v else ""

    def clean(self, kind, fields, allow_local, old=None) -> tuple[dict, dict]:
        """(공개 설정, 비밀 원문). old 가 있으면 빠진 값은 유지한다. 오류 문구에 값은 넣지 않는다."""
        if not isinstance(fields, dict):
            raise HcmError("bad_request", "fields 가 필요합니다")
        names = {f["name"] for f in kind["fields"]}
        if set(fields) - names:
            raise HcmError("bad_request", f"이 종류에 없는 필드: {', '.join(sorted(map(str, set(fields) - names)))[:200]}")
        cfg, sec = dict(old["config"]) if old else {}, {}
        keep = dict(old["secrets"]) if old else {}
        for f in kind["fields"]:
            n = f["name"]
            v = fields.get(n)
            if isinstance(v, str):
                v = v.strip()
            if f.get("secret"):
                if v:
                    v = self._headers(v) if f["type"] == "headers" else v
                    if not isinstance(v, str) or len(v) > 8000 or f["type"] != "headers" and not re.fullmatch(r"[\x21-\x7e]+", v):
                        raise HcmError("bad_field", f"{f['label']}: 공백 없는 영문·숫자·기호여야 합니다")
                    sec[n] = v
                elif n in fields and v is not None:  # 빈 값을 명시하면 지운다
                    keep.pop(n, None)
            elif v or n not in cfg:
                v = v or f.get("default")
                if v:
                    cfg[n] = check_url(v, allow_local) if f["type"] == "url" else str(v)[:1000]
            if f.get("required") and not (n in cfg or n in sec or n in keep):
                raise HcmError("missing_field", f"{f['label']} 을(를) 입력하세요")
        cfg["base_url"] = check_url(cfg["base_url"], allow_local)
        if old and cfg["base_url"] != old["config"].get("base_url") and set(keep) - set(sec):
            raise HcmError("secret_required", "API 주소를 바꾸려면 키와 추가 헤더를 다시 입력해야 합니다. 저장된 키가 다른 서버로 가는 것을 막기 위해서입니다", 409)
        for n, b in keep.items():
            if n not in sec:
                sec[n] = self.vault.open(old["id"], n, b)
        return cfg, sec

    # ---- 연결 시험
    def fetch(self, kind_id, conn, verify=False) -> dict:
        r = self.adapter(kind_id).post("/models", {"provider": conn, "verify_key": verify}, timeout=60)
        if not r["ok"]:
            why = WHY.get(r.get("status"))
            if r["code"] == "network":
                why = "서버에 연결할 수 없습니다. 주소와 서버 실행 여부를 확인하세요" + (". 컨테이너 안의 localhost 는 이 컴퓨터가 아닙니다. host.docker.internal 로 적으세요" if re.match(r"https?://(localhost|127\.|\[::1\])", conn["base_url"]) else "")
            r["detail"], r["message"] = r.get("message"), why or r.get("message") or r["code"]
        return r

    def try_conn(self, kind_id, cfg, sec, allow_local) -> dict:
        r = self.fetch(kind_id, self._conn(cfg, sec, allow_local), True)
        if not r["ok"]:
            return {k: r.get(k) for k in ("ok", "code", "status", "message", "detail")}
        note = "이 서버는 키 없이도 목록을 보여 줍니다. 키가 맞는지는 첫 호출 때 확인됩니다" if sec.get("api_key") and r.get("key_checked") is False else None
        return {"ok": True, "models": len(r["models"]), "sample": [m["id"] for m in r["models"][:20]], "key_checked": r.get("key_checked"), "message": f"연결됐습니다. 모델 {len(r['models'])}개", "note": note}

    def test(self, b: dict) -> dict:
        old = self.row(b["provider_id"]) if b.get("provider_id") else None
        kind = self.kind(old["kind"] if old else b.get("kind"))
        local = bool(b.get("allow_local", old["allow_local"] if old else False))
        cfg, sec = self.clean(kind, b.get("fields") or {}, local, old)
        r = self.try_conn(kind["id"], cfg, sec, local)
        if old and not b.get("fields") and "allow_local" not in b:  # 저장된 값 그대로 시험했으면 상태에 반영
            self._mark_result(old["id"], r)
        return r

    def _mark_result(self, i, r):
        self.mark(i, "ok" if r["ok"] else "auth_blocked" if r["code"] == "auth_blocked" else "error", None if r["ok"] else r["message"])

    # ---- 등록·수정·삭제
    def _store(self, i, sec) -> dict:
        hints = {}
        for n, v in sec.items():
            hints[n] = {"set": True, "names": sorted(json.loads(v))} if n == "headers" else {"set": True, "hint": mask(v)}
        return {"secrets": {n: self.vault.seal(i, n, v) for n, v in sec.items()}, "hints": hints}

    def _name(self, b, default):
        n = str(b.get("name") or default).strip()
        if not 1 <= len(n) <= 60:
            raise HcmError("bad_request", "이름은 1~60자여야 합니다")
        return n

    def create(self, b: dict, actor, source="web", test=True) -> dict:
        kind = self.kind(b.get("kind"))
        i = str(b.get("id") or "").strip()
        if not i:  # 정하지 않으면 종류 이름에서 만든다
            have, n = {r["id"] for r in self.rows()}, 1
            i = kind["id"]
            while i in have:
                n += 1
                i = f"{kind['id']}-{n}"
        if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,38}[a-z0-9])?", i):
            raise HcmError("bad_id", "공급자 ID 는 영문 소문자·숫자·- 로 40자까지입니다")
        if self.db.one("SELECT 1 FROM providers WHERE id=?", i):
            raise HcmError("exists", f"이미 있는 공급자 ID 입니다: {i}", 409)
        local, now = bool(b.get("allow_local")), self.c.clock.iso()
        name = self._name(b, kind["title"] if i == kind["id"] else i)
        cfg, sec = self.clean(kind, b.get("fields") or {}, local)
        r = None
        if test:
            r = self.try_conn(kind["id"], cfg, sec, local)
            if not r["ok"] and not b.get("save_anyway"):
                raise HcmError("connection_failed", f"연결 시험에 실패해 등록하지 않았습니다: {r['message']}", 409, reason=r["code"], detail=r.get("detail"))
        self.db.insert("providers", id=i, kind=kind["id"], name=name, config=cfg, **self._store(i, sec), allow_local=int(local), source=source, created_at=now, updated_at=now, created_by=str(actor))
        self.c.audit(actor, "provider.create", i, {"kind": kind["id"], "fields": sorted([*cfg, *sec]), "allow_local": local})
        if r:
            self._mark_result(i, r)
        if r and r["ok"]:
            self.c.llm.refresh(actor, i)
        return self.view(self.row(i), True)

    def update(self, i, b: dict, actor) -> dict:
        old = self.row(i)
        up = {}
        if "name" in b:
            up["name"] = self._name(b, "")
        if "enabled" in b:
            up["enabled"] = int(bool(b["enabled"]))
        local = bool(b.get("allow_local", old["allow_local"]))
        r = None
        if b.get("fields") or local != bool(old["allow_local"]):
            kind = self.kind(old["kind"])
            cfg, sec = self.clean(kind, b.get("fields") or {}, local, old)
            r = self.try_conn(kind["id"], cfg, sec, local)
            if not r["ok"] and not b.get("save_anyway"):
                raise HcmError("connection_failed", f"연결 시험에 실패해 바꾸지 않았습니다: {r['message']}", 409, reason=r["code"], detail=r.get("detail"))
            up.update(config=cfg, allow_local=int(local), **self._store(i, sec))
            if cfg["base_url"] != old["config"].get("base_url"):  # 다른 서버의 근거를 이어 쓰지 않는다
                up.update(evidence_url=None, evidence_on=None, evidence_by=None)
                self.db.run("UPDATE llm_models SET in_catalog=0,status=CASE WHEN status='blocked_paid' THEN status ELSE 'unverified' END,evidence_url=NULL,evidence_source=NULL,checked_on=NULL,checked_by=NULL WHERE provider=?", i)
        if not up:
            return self.view(old, True)
        self.db.update("providers", {"id": i}, **up, updated_at=self.c.clock.iso())
        self.c.audit(actor, "provider.update", i, {"changed": sorted([*(k for k in ("name", "enabled", "allow_local") if k in b), *(b.get("fields") or {})])})
        if r:
            self._mark_result(i, r)
        if (r and r["ok"]) or up.get("enabled") and not old["enabled"]:
            try:
                self.c.llm.refresh(actor, i)
            except HcmError:
                pass
        return self.view(self.row(i), True)

    def usage(self, i) -> dict:
        pre = i + SEP
        sp = [s for s in self.db.q("SELECT id,name,teachers FROM specialists WHERE status<>'deleted'") if any(str(m).startswith(pre) for v in json.loads(s["teachers"]).values() for m in v)]
        return {"sessions": self.db.val("SELECT COUNT(*) FROM sessions WHERE substr(llm_model,1,?)=?", len(pre), pre), "specialists": [{"id": s["id"], "name": s["name"]} for s in sp],
                "roles": sorted(k for k, v in self.c.llm.roles().items() if v.startswith(pre))}

    def delete(self, i, actor, reassign=None) -> dict:
        self.row(i)
        u, pre = self.usage(i), i + SEP
        if (u["sessions"] or u["specialists"] or u["roles"]) and reassign != "auto":
            raise HcmError("provider_in_use", f"쓰는 곳이 있어 지울 수 없습니다: 대화 {u['sessions']}개, 전문 모델 {len(u['specialists'])}개, 역할 배정 {len(u['roles'])}개. 모두 '자동'으로 바꾸고 지울 수 있습니다", 409, in_use=u)
        with self.db.tx():
            self.db.run("UPDATE sessions SET llm_model='auto' WHERE substr(llm_model,1,?)=?", len(pre), pre)
            for s in u["specialists"]:
                t = self.c.store.spec(s["id"])["teachers"]
                self.db.update("specialists", {"id": s["id"]}, teachers={k: list(dict.fromkeys("auto" if m.startswith(pre) else m for m in v)) for k, v in t.items()}, config_rev=self.c.store.spec(s["id"])["config_rev"] + 1, updated_at=self.c.clock.iso())
                self.c.models._history(s["id"], actor)
            if u["roles"]:
                self.c.put_setting("#llm_roles", {k: v for k, v in self.c.llm.roles().items() if not v.startswith(pre)}, str(actor))
            self.db.run("DELETE FROM llm_models WHERE provider=?", i)
            self.db.run("DELETE FROM settings WHERE substr(key,1,?)=?", len(pre) + 15, "#teacher_stats:" + pre)
            self.db.run("DELETE FROM providers WHERE id=?", i)
            self.c.audit(actor, "provider.delete", i, {"reassigned": u if reassign else None})
        return {"deleted": i, "reassigned": u if reassign else None}

    def set_evidence(self, i, url, by, actor) -> dict:
        """공급자 전체가 무료라는 근거(예: 내 컴퓨터의 로컬 서버). url 이 비면 거둔다."""
        r = self.row(i)
        url = self.evidence_url(url, r) if url else None
        with self.db.tx():
            self.db.update("providers", {"id": i}, evidence_url=url, evidence_on=self.c.clock.iso()[:10] if url else None, evidence_by=by if url else None, updated_at=self.c.clock.iso())
            if url:
                self.db.run("UPDATE llm_models SET status='verified_free',evidence_url=?,checked_on=?,checked_by=?,evidence_source='provider' WHERE provider=? AND (status='unverified' OR status='verified_free' AND evidence_source='provider')", url, self.c.clock.iso()[:10], by, i)
            else:
                self.db.run("UPDATE llm_models SET status='unverified',evidence_url=NULL,checked_on=NULL,checked_by=NULL,evidence_source=NULL WHERE provider=? AND evidence_source='provider' AND status='verified_free'", i)
            self.c.audit(actor, "provider.evidence", i, {"url": url})
        return self.view(self.row(i), True)

    @staticmethod
    def evidence_url(url, r) -> str:
        url = str(url or "").strip()
        if not re.fullmatch(r"https?://[^\s\"'<>]{1,1000}", url) or url.startswith("http://") and not r["allow_local"]:
            raise HcmError("bad_evidence", "근거 URL 은 https 여야 합니다(로컬 공급자는 http 가능)")
        return url

    # ---- .env 의 키를 한 번만 가져오기
    def import_env(self):
        env = self.c.cfg.env
        key, base = (env.pop("NVIDIA_API_KEY", "") or "").strip(), (env.pop("NVIDIA_BASE_URL", "") or "").strip()
        if not key or self.c.setting("#nvidia_env_imported"):
            return
        old = next((r for r in self.rows() if r["id"] == "nvidia"), None)
        try:
            if old and (old["secrets"] or old["kind"] != "nvidia"):
                pass
            elif old:
                local = base.startswith("http://")
                cfg, sec = self.clean(self.kind("nvidia"), {"api_key": key, **({"base_url": base} if base else {})}, local, old)
                self.db.update("providers", {"id": "nvidia"}, config=cfg, **self._store("nvidia", sec), allow_local=int(local), status="unchecked", reason=None, updated_at=self.c.clock.iso())
            else:
                self.create({"id": "nvidia", "kind": "nvidia", "allow_local": base.startswith("http://"), "fields": {"api_key": key, **({"base_url": base} if base else {})}}, "system", source="env", test=False)
            self.c.put_setting("#nvidia_env_imported", True)
            self.c.event("provider.env_imported", ".env 의 NVIDIA_API_KEY 를 'nvidia' 공급자로 가져왔습니다. 앞으로는 웹의 AI 공급자 화면에서 관리하며, .env 의 값은 지워도 됩니다")
        except HcmError as e:
            self.c.event("provider.env_failed", f".env 의 NVIDIA 설정을 가져오지 못했습니다: {e.message}")
