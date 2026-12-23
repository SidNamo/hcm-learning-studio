"""실행·평가 엔진 관리(15). 실제 시험 실행을 통과한 기능만 available 이다."""
from __future__ import annotations

import base64
import json

from hcm_common import datasets, tasks
from hcm_common.errors import HcmError
from hcm_common.util import iso, new_id

from .clients import Service

IMG = ["image/png", "image/jpeg", "image/webp", "image/bmp"]
VID = ["video/mp4", "video/webm", "video/x-matroska", "video/quicktime", "video/x-msvideo"]
AUD = ["audio/wav"]
BUILTIN = [
    ("dsl", "core", "능력 DSL 실행기", {"dsl.run": {}}, "자체", None),
    ("math", "core", "정확 계산·등식 검증기", {"math.eval": {}, "math.identity": {}}, "자체", None),
    ("engines-cpu", "analysis", "CPU 이미지·영상 분석(OpenCV·FFmpeg)", {"image.analyze": {"in": IMG}, "video.analyze": {"in": VID}, "video.frame": {"in": VID, "out": ["image/png"]}}, "Apache-2.0 / LGPL·GPL", None),
    ("code-python", "code", "Python 격리 실행", {"code.run": {"lang": "python"}}, "PSF", None),
    ("code-node", "code", "Node.js 격리 실행", {"code.run": {"lang": "node"}}, "MIT", "code"),
    ("code-java", "code", "Java 격리 컴파일·실행", {"code.run": {"lang": "java"}}, "GPLv2+CE", "code"),
    ("code-csharp", "code", "C# 격리 컴파일·실행", {"code.run": {"lang": "csharp"}}, "MIT", "code"),
    ("stt-whisper", "media", "음성 인식(whisper.cpp)", {"stt.transcribe": {"in": AUD}}, "MIT(가중치 MIT)", "media"),
    ("tts-piper", "media", "음성 합성(Piper)", {"tts.piper": {"out": AUD}}, "GPL-3.0(음성별 라이선스 확인 필요)", "media"),
    ("tts-espeak", "media", "음성 합성(eSpeak NG)", {"tts.espeak": {"out": AUD}}, "GPL-3.0", "media"),
    ("gen-comfyui", "generation", "이미지·영상 생성(ComfyUI 연결)", {"image.generate": {"out": ["image/png"]}, "video.generate": {"out": ["video/mp4", "image/webp", "image/gif"]}}, "GPL-3.0(가중치별 라이선스 확인 필요)", "gen"),
]
OP_TYPES = {"image.analyze": ("image", "json"), "video.analyze": ("video", "json"), "video.frame": ("video", "image"), "stt.transcribe": ("audio", "text"), "tts.piper": ("text", "audio"), "tts.espeak": ("text", "audio"),
            "image.generate": ("text", "image"), "video.generate": ("text", "video"), "code.run": ("text", "json"), "dsl.run": ("text", "json"), "math.eval": ("text", "number"), "math.identity": ("text", "json")}
LIMIT = {"image": "limits.image_bytes", "audio": "limits.audio_bytes", "video": "limits.video_bytes"}


class Engines:
    def __init__(self, core):
        self.c, self.db = core, core.db

    def seed(self, urls: dict):
        for i, kind, title, ops, lic, prof in BUILTIN:
            url = urls.get(i)
            spec = {"operations": ops, "license": lic, "profile": prof, "cost": "무료(로컬)", "devices": ["cpu"] if kind != "generation" else ["외부 엔진에 따름"]}
            if self.db.one("SELECT 1 FROM engines WHERE id=?", i):
                self.db.update("engines", {"id": i}, url=url, spec=spec, title=title)
            else:
                self.db.insert("engines", id=i, kind=kind, title=title, url=url, transport="core" if kind == "core" else "http", spec=spec, status="available" if kind == "core" else "unavailable", reason=None if kind == "core" else "아직 검사하지 않음", builtin=1)

    def row(self, i) -> dict:
        r = self.db.one("SELECT * FROM engines WHERE id=?", i)
        if not r:
            raise HcmError("not_found", f"엔진이 없습니다: {i}", 404)
        r["spec"], r["probe"] = json.loads(r["spec"]), json.loads(r["probe"]) if r["probe"] else None
        return r

    def list(self):
        return [self.row(r["id"]) for r in self.db.q("SELECT id FROM engines ORDER BY builtin DESC, kind, id")]

    def svc(self, r) -> Service:
        # 코드 실행 컨테이너에는 다른 내부 서비스에 쓸 수 없는 별도 토큰만 준다
        tok = self.c.cfg.env.get("HCM_SANDBOX_TOKEN") or self.c.token if r["id"].startswith("code-") else self.c.token
        return Service(r["url"], tok, r["title"], 300)

    def probe(self, i) -> dict:
        r = self.row(i)
        if r["transport"] == "core":
            return r
        up = {"status": "unavailable", "reason": None, "probe": None, "probed_at": self.c.clock.iso()}
        if not r["enabled"]:
            up["reason"] = "관리자가 껐습니다"
        elif not r["url"]:
            up["reason"] = f"설치·연결되지 않음(선택 profile: {r['spec'].get('profile') or '-'})"
        else:
            try:
                cap = self.svc(r).get("/capabilities", timeout=60)
                ops, bad = {}, []
                for op, o in r["spec"]["operations"].items():
                    if op == "code.run":
                        s = cap.get("languages", {}).get(o["lang"]) or {"available": False, "reason": "이 엔진에 없는 언어"}
                    else:
                        s = cap.get("operations", {}).get(op) or {"available": False, "reason": "이 엔진에 없는 작업"}
                    ops[op] = {"available": bool(s["available"]), "reason": s.get("reason")}
                    if not s["available"]:
                        bad.append(s.get("reason"))
                ok = [o for o, s in ops.items() if s["available"]]
                up.update(status="available" if ok else "unavailable", reason=None if ok else bad[0], probe={"operations": ops, "versions": cap.get("versions"), "isolation": cap.get("isolation")}, version=str(cap.get("version") or (cap.get("versions") or {}).get("opencv") or ""))
            except HcmError as e:
                up["reason"] = f"설치·연결되지 않음: {e.message}" + (f" (선택 profile: {r['spec']['profile']})" if r["spec"].get("profile") else "")
        if up["status"] != r["status"]:
            self.c.event("engine.status", f"{r['title']}: {up['status']}" + (f" ({up['reason']})" if up["reason"] else ""), data={"engine": i})
        self.db.update("engines", {"id": i}, **up)
        return self.row(i)

    def probe_all(self):
        return [self.probe(r["id"]) for r in self.db.q("SELECT id FROM engines")]

    def available(self, i, op=None) -> str | None:
        """None 이면 사용 가능, 아니면 이유."""
        r = self.row(i)
        if r["status"] != "available":
            return r["reason"] or "사용할 수 없습니다"
        if op and op not in r["spec"]["operations"]:
            return f"{r['title']} 은(는) {op} 을(를) 지원하지 않습니다"
        if op and r["probe"] and not r["probe"]["operations"].get(op, {}).get("available"):
            return r["probe"]["operations"].get(op, {}).get("reason") or "사용할 수 없습니다"
        return None

    def register(self, b: dict, actor) -> dict:
        """외부 엔진 등록(관리자). 주소는 허용 목록과 사설 IP 규칙을 통과해야 한다."""
        for k in ("id", "title", "url", "operations", "license"):
            if not b.get(k):
                raise HcmError("bad_engine", f"{k} 가 필요합니다")
        if self.db.one("SELECT 1 FROM engines WHERE id=?", b["id"]):
            raise HcmError("exists", "같은 ID 의 엔진이 있습니다", 409)
        self.c.check_external_url(b["url"], allow_private=b.get("allow_private"))
        self.db.insert("engines", id=b["id"], kind=b.get("kind", "external"), title=b["title"], url=b["url"], transport="http", status="unavailable", reason="검사 전",
                       spec={"operations": {o: {} for o in b["operations"]}, "license": b["license"], "cost": b.get("cost", "미확인"), "external": True, "allow_private": b.get("allow_private")})
        self.c.audit(actor, "engine.register", b["id"], {"url": b["url"]})
        return self.probe(b["id"])

    def find(self, op, lang=None) -> str | None:
        for r in self.list():
            o = r["spec"]["operations"].get(op)
            if o is not None and r["status"] == "available" and (not lang or o.get("lang") == lang) and self.available(r["id"], op) is None:
                return r["id"]
        return None

    # ---- 산출물
    def save(self, data: bytes, name, mime, *, owner=None, specialist_id=None, job_id=None, engine=None, provenance=None, days=None) -> dict:
        i = new_id("art")
        sha = self.c.blobs.put(data, "artifact", i, specialist_id, mime)
        self.db.insert("artifacts", id=i, sha256=sha, name=str(name).replace("/", "_").replace("\\", "_")[:150] or "file", mime=mime, bytes=len(data), owner=owner, specialist_id=specialist_id, job_id=job_id, engine=engine, provenance=provenance or {}, created_at=self.c.clock.iso(), expires_at=iso(self.c.clock.time() + days * 86400) if days else None)
        return self.artifact(i)

    def artifact(self, i, principal=None) -> dict:
        r = self.db.one("SELECT * FROM artifacts WHERE id=?", i)
        if not r or principal and principal.role != "admin" and r["owner"] not in (None, principal.id):
            raise HcmError("not_found", "산출물이 없습니다", 404)
        r["provenance"] = json.loads(r["provenance"])
        return r

    def upload(self, data: bytes, name, principal) -> dict:
        m = sniff(data)
        if not m:
            raise HcmError("bad_mime", "지원하지 않는 파일 형식입니다(내용 기준으로 판단)", 415)
        kind = m.split("/")[0]
        if len(data) > self.c.cfg(LIMIT[kind]):
            raise HcmError("too_large", f"{kind} 업로드 한도 {self.c.cfg(LIMIT[kind])}바이트를 넘었습니다", 413)
        if kind in ("image", "video"):  # 실제로 해석되는지 검사
            r = self.row("engines-cpu")
            if r["status"] == "available":
                self.svc(r).call("POST", "/validate_input", data={"op": f"{kind}.analyze"}, files={"file": (name or "f", data, m)}, timeout=60)
        elif not wav_ok(data):
            raise HcmError("bad_audio", "WAV(PCM) 로 해석할 수 없는 파일입니다", 422)
        return self.save(data, name or f"upload.{m.split('/')[1]}", m, owner=principal.id, provenance={"origin": "upload"})

    # ---- 실행
    def execute(self, engine, op, params=None, artifact_id=None, *, principal=None, specialist_id=None, job_id=None, text=None) -> dict:
        r = self.row(engine)
        why = self.available(engine, op)
        if why:
            raise HcmError("engine_unavailable", f"{r['title']}: {why}", 409, engine=engine, op=op)
        params = dict(params or {})
        if text is not None:
            params.setdefault("text", text)
        if r["transport"] == "core":
            return {"result": self._core(op, params), "artifacts": [], "engine": engine, "version": "core", "device": "cpu"}
        if op == "code.run":
            lang = r["spec"]["operations"][op]["lang"]
            x = self.svc(r).post("/exec", {"lang": lang, "source": params.get("source") or "", "cases": params.get("cases"), "stdin": params.get("stdin"), "seconds": params.get("seconds", 10)}, timeout=200)
            return {"result": x, "artifacts": [], "engine": engine, "device": "cpu"}
        files, src = {}, None
        if artifact_id:
            src = self.artifact(artifact_id, principal)
            want = r["spec"]["operations"][op].get("in")
            if want and src["mime"] not in want:
                raise HcmError("bad_mime", f"{op} 은(는) {src['mime']} 입력을 받지 않습니다", 415)
            files = {"file": (src["name"], self.c.blobs.get(src["sha256"]), src["mime"])}
        x = self.svc(r).call("POST", "/execute", data={"op": op, "params": json.dumps(params, ensure_ascii=False)}, timeout=900, **({"files": files} if files else {}))
        arts = []
        for a in x.pop("artifacts", []):
            data = base64.b64decode(a["data"])
            if not data or sniff(data) not in (a["mime"], None) and a["mime"].split("/")[0] != (sniff(data) or "").split("/")[0]:
                raise HcmError("bad_output", "엔진이 돌려준 파일의 형식이 다릅니다", 502)
            arts.append(self.save(data, a["name"], a["mime"], owner=principal.id if principal else None, specialist_id=specialist_id, job_id=job_id, engine=engine,
                                  provenance={"engine": engine, "version": x.get("version"), "op": op, "params": {k: str(v)[:500] for k, v in params.items()}, "input": artifact_id, "input_sha256": src["sha256"] if src else None}))
        return {**x, "artifacts": arts}

    def _core(self, op, p):
        from hcm_common import capdsl, mathx
        from hcm_common.util import enc, norm_num
        if op == "math.eval":
            return {"value": enc(norm_num(mathx.evaluate(mathx.parse(p.get("expr") or p.get("text") or ""))))}
        if op == "math.identity":
            return mathx.check_identity(p.get("equation") or p.get("text") or "")
        f = {}
        for s in p.get("sources") or []:
            x = capdsl.parse_fn(s)
            f[x.name] = x
        v, steps, ty = capdsl.run_expr(p.get("expr") or p.get("text") or "", f)
        return {"value": capdsl.to_json(v), "type": ty, "steps": steps}

    # ---- 검증·평가 엔진
    def run_cases(self, lang, source, cases):
        e = self.find("code.run", lang)
        if not e:
            why = next((r["reason"] for r in self.list() if r["spec"]["operations"].get("code.run", {}).get("lang") == lang), None)
            raise HcmError("engine_unavailable", why or f"{lang} 실행 엔진이 없습니다", 409)
        return self.execute(e, "code.run", {"source": source, "cases": cases, "seconds": 15})["result"]

    def verify_program(self, b, seed, split="validation", n=40) -> dict:
        """일반 코드 후보: 격리 컴파일·실행 + HCM 기준 구현과 비교."""
        t0 = self.c.clock.time()
        ev = lambda v, **k: {"verifier": "program.sandbox", "version": "1.0.0", "seed": seed, "inputs": 0, "passed": 0, "failed": 0, "verdict": v, "duration_ms": round((self.c.clock.time() - t0) * 1000, 1), **k}
        t = tasks.TASKS.get(b["implements"])
        if not t:
            return ev("insufficient", reason="no_oracle", detail="HCM 기준 구현이 있는 과제가 아닙니다")
        r = datasets.rng_for(f"program:{t.id}", split, seed, 0)
        cases = [t.gen(r) for _ in range(n)]
        try:
            x = self.run_cases(b["lang"], b["source"], cases)
        except HcmError as e:
            return ev("insufficient", reason="engine_unavailable", detail=e.message)
        if x["phase"] == "compile":
            return ev("fail", reason="compile_error", detail=x["stderr"][-500:])
        ok, counter = 0, None
        rs = x.get("results", [])
        for i, c in enumerate(cases):
            exp = t.oracle(*c)
            exp = {str(k): v for k, v in exp.items()} if isinstance(exp, dict) else exp
            good = i < len(rs) and rs[i]["ok"] and (rs[i]["value"] == exp if isinstance(exp, dict) else datasets.same(rs[i]["value"], exp))
            ok += good
            if not good and counter is None:
                counter = {"input": c, "got": rs[i].get("value", rs[i].get("raw")) if i < len(rs) else ("시간 초과" if x["timeout"] else x["stderr"][-200:] or "출력 없음")}
        return ev("pass" if ok == n else "fail", inputs=n, passed=ok, failed=n - ok, oracle=f"HCM 기준 구현 {t.id}", counterexample=counter, engine=f"code-{b['lang']}", run_ms=x["ms"])

    def evaluate(self, sid, ev, *, n, seed, split) -> dict:
        if ev in ("image_shapes", "video_scenes"):
            r = self.row("engines-cpu")
            if r["status"] != "available":
                raise HcmError("engine_unavailable", r["reason"], 409)
            return self.svc(r).post("/evaluate", {"family": ev, "n": n, "seed": seed, "split": split}, timeout=300)
        _, lang, fam = ev.split(":")
        ids = [fam] if fam in tasks.TASKS else [t.id for t in tasks.TASKS.values() if t.family == fam]
        have = {r["body"]["implements"]: r["body"] for r in self.c.store.records(sid, "program", "verified") if r["body"]["lang"] == lang}
        c, w, ab, per = 0, 0, 0, {}
        for i in range(n):
            per[ids[i % len(ids)]] = per.get(ids[i % len(ids)], 0) + 1
        for t, k in per.items():
            if t not in have:
                ab += k
                continue
            v = self.verify_program(have[t], seed, split, k)
            if v.get("reason") == "engine_unavailable":
                ab += k
            else:
                c, w = c + v["passed"], w + k - v["passed"]
        return {"n": n, "correct": c, "wrong": w, "abstain": ab, "p50_ms": None, "p95_ms": None}


def wav_ok(data) -> bool:
    import io
    import wave
    try:
        with wave.open(io.BytesIO(data)) as w:
            return w.getnframes() > 0 and w.getframerate() > 0
    except (wave.Error, EOFError, ValueError):
        return False


def sniff(d: bytes) -> str | None:
    """파일 이름이 아니라 내용으로 형식을 정한다."""
    if d.startswith(b"\x89PNG\r\n"):
        return "image/png"
    if d.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if d[:4] == b"RIFF":
        return {b"WEBP": "image/webp", b"AVI ": "video/x-msvideo", b"WAVE": "audio/wav"}.get(d[8:12])
    if d.startswith(b"BM") and len(d) > 54:
        return "image/bmp"
    if d[4:8] == b"ftyp":
        return "video/quicktime" if d[8:10] == b"qt" else "video/mp4"
    if d.startswith(b"\x1aE\xdf\xa3"):
        return "video/webm"
    return None
