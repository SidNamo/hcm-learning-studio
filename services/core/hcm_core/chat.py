"""대화 세션과 실행(run). 실행은 브라우저 연결과 무관하게 끝까지 돌고, 화면은 cursor 로 다시 이어 받는다."""
from __future__ import annotations

import json
import logging
import threading

from hcm_common.errors import HcmError
from hcm_common.util import new_id

log = logging.getLogger("hcm.chat")
FIELDS = ("mode", "llm_model", "specialist_id", "checkpoint_id")


class Chat:
    def __init__(self, core):
        self.c, self.db = core, core.db
        self.db.run("UPDATE messages SET status='interrupted' WHERE status='running'")

    def session(self, i, pr) -> dict:
        r = self.db.one("SELECT * FROM sessions WHERE id=?", i)
        if not r or r["owner"] != pr.id:
            raise HcmError("not_found", "대화가 없습니다", 404)
        r["options"], r["learn_consent"] = json.loads(r["options"]), bool(r["learn_consent"])
        return r

    def list(self, pr):
        return [self.session(r["id"], pr) for r in self.db.q("SELECT id FROM sessions WHERE owner=? ORDER BY updated_at DESC LIMIT 200", pr.id)]

    def _cfg(self, b, base) -> dict:
        o = {k: b.get(k, base.get(k)) for k in FIELDS}
        ok = b.get("confirm_paid_risk") is True or bool(o["llm_model"]) and (base.get("options") or {}).get("paid_ok") == o["llm_model"]
        o["llm_model"] = self.c.infer.validate(o["mode"], o["specialist_id"], o["llm_model"], ok)
        if o["checkpoint_id"]:
            if o["specialist_id"] in ("auto", "none"):
                raise HcmError("bad_combination", "체크포인트를 고르려면 학습 모델을 지정해야 합니다")
            self.c.checkpoint(o["specialist_id"], o["checkpoint_id"])
        return o

    def create(self, b, pr) -> dict:
        o = self._cfg(b, {"mode": "auto", "llm_model": "auto", "specialist_id": "auto", "checkpoint_id": None})
        i, now = new_id("chat"), self.c.clock.iso()
        self.db.insert("sessions", id=i, owner=pr.id, title=str(b.get("title") or "새 대화")[:100], options={k: v for k, v in (b.get("options") or {}).items() if k != "paid_ok"}, learn_consent=int(bool(b.get("learn_consent"))), created_at=now, updated_at=now, **o)
        self._confirm(i, b, o)
        return self.session(i, pr)

    def _confirm(self, i, b, o):
        """유료 가능성을 확인한 모델을 이 대화에 기록한다. 다른 모델로 바꾸면 다시 물어본다."""
        if b.get("confirm_paid_risk") is True and o["llm_model"] not in ("auto", "none"):
            opt = json.loads(self.db.val("SELECT options FROM sessions WHERE id=?", i))
            self.db.update("sessions", {"id": i}, options={**opt, "paid_ok": o["llm_model"]})

    def update(self, i, b, pr) -> dict:
        s = self.session(i, pr)
        o = self._cfg({**{"checkpoint_id": None if "specialist_id" in b and b["specialist_id"] != s["specialist_id"] else s["checkpoint_id"]}, **b}, s)
        if "title" in b:
            o["title"] = str(b["title"])[:100] or s["title"]
        if "options" in b:
            o["options"] = {**{k: v for k, v in (b["options"] or {}).items() if k != "paid_ok"}, **({"paid_ok": s["options"]["paid_ok"]} if "paid_ok" in s["options"] else {})}
        if "learn_consent" in b:
            o["learn_consent"] = int(bool(b["learn_consent"]))
        self.db.update("sessions", {"id": i}, **o, updated_at=self.c.clock.iso())
        self._confirm(i, b, o)
        return self.session(i, pr)

    def delete(self, i, pr):
        self.session(i, pr)
        self.db.run("DELETE FROM sessions WHERE id=?", i)

    def messages(self, i, pr) -> list[dict]:
        self.session(i, pr)
        rs = self.db.q("SELECT * FROM messages WHERE session_id=? ORDER BY seq", i)
        for r in rs:
            r["meta"] = json.loads(r["meta"])
        return rs

    def _add(self, sid, role, content, status="done", meta=None) -> str:
        mid = new_id("msg")
        with self.db.tx():
            n = self.db.val("SELECT COALESCE(MAX(seq),0)+1 FROM messages WHERE session_id=?", sid)
            self.db.insert("messages", id=mid, session_id=sid, seq=n, role=role, content=content, status=status, meta=meta or {}, ts=self.c.clock.iso())
            self.db.run("UPDATE sessions SET updated_at=? WHERE id=?", self.c.clock.iso(), sid)
        return mid

    def send(self, i, text, pr, **over) -> dict:
        """메시지를 보내고 실행 id 를 돌려준다."""
        s = self.session(i, pr)
        text = str(text or "").strip()
        if not text or len(text) > 32_000:
            raise HcmError("bad_request", "메시지는 1~32,000자여야 합니다")
        if self.db.val("SELECT 1 FROM messages WHERE session_id=? AND status='running'", i):
            raise HcmError("busy", "이 대화의 앞선 답변이 아직 진행 중입니다. 취소하거나 기다려 주세요", 409)
        hist = [{"role": m["role"], "content": m["content"]} for m in self.messages(i, pr) if m["status"] == "done" and m["content"]]
        req = {**{k: s[k] for k in FIELDS}, "options": s["options"], "text": text, "history": hist, "request_id": new_id("req"), **{k: v for k, v in over.items() if v is not None}}
        req.setdefault("confirm_paid_risk", s["options"].get("paid_ok") == req["llm_model"] and req["llm_model"] not in ("auto", "none"))
        self.c.infer.validate(req["mode"], req["specialist_id"], req["llm_model"], req["confirm_paid_risk"] is True)
        self._add(i, "user", text)
        if s["title"] == "새 대화":
            self.db.update("sessions", {"id": i}, title=text[:40])
        mid = self._add(i, "assistant", "", "running", {"request_id": req["request_id"]})
        return self.start(req, pr, session_id=i, message_id=mid)

    def start(self, req, pr, session_id=None, message_id=None) -> dict:
        rid = req.setdefault("request_id", new_id("req"))
        run = {"id": rid, "owner": pr.id, "events": [], "done": False, "message_id": message_id}
        with self.c.runs_lock:
            self.c.runs[rid] = run
            for k in [k for k, v in self.c.runs.items() if v["done"]][:-200]:
                del self.c.runs[k]

        def work():
            fin = None
            try:
                for x in self.c.infer.run(req, pr, session_id=session_id):
                    run["events"].append(x)
                    if x["e"] == "final":
                        fin = x
            except HcmError as e:
                fin = {"e": "final", "status": "error", "content": "", "route": None, "error": {"code": e.code, "message": e.message}, "request_id": rid, "llm_calls": 0}
                run["events"].append(fin)
            except Exception as e:
                log.exception("추론 실행 오류")
                fin = {"e": "final", "status": "error", "content": "", "route": None, "error": {"code": "internal", "message": type(e).__name__}, "request_id": rid, "llm_calls": 0}
                run["events"].append(fin)
            finally:
                if message_id and fin:
                    st = {"error": "partial" if fin.get("partial") else "error", "cancelled": "cancelled"}.get(fin["status"], "done")
                    self.db.update("messages", {"id": message_id}, content=fin.get("content") or "", status=st, meta={k: v for k, v in fin.items() if k not in ("e", "content")})
                run["done"] = True
        threading.Thread(target=work, daemon=True, name=f"run-{rid}").start()
        return {"run_id": rid, "message_id": message_id}

    def run_of(self, rid, pr) -> dict:
        r = self.c.runs.get(rid)
        if not r or r["owner"] != pr.id:
            raise HcmError("not_found", "실행이 없습니다(이미 끝났으면 대화 기록을 보세요)", 404)
        return r

    def cancel(self, rid, pr) -> dict:
        self.run_of(rid, pr)
        return {"cancelled": self.c.infer.cancel(rid)}
