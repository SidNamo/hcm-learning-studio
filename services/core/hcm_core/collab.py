"""전문 모델 협력(18): 타입이 있는 DAG 를 만들고, 독립 노드는 병렬로, 실패는 뒤 단계만 막는다."""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from hcm_common.errors import HcmError
from hcm_common.util import cjson

from .auth import Principal
from .engines import OP_TYPES
from .infer import fmt_answer

TYPES = ("text", "number", "list", "json", "bool", "image", "video", "audio", "any")
FILES = ("image", "video", "audio")


class Collab:
    def __init__(self, core):
        self.c = core

    def check(self, nodes: list[dict]) -> list[dict]:
        """구조·순환·깊이·타입 검사. 실행 전에 모두 확인한다."""
        lim = self.c.cfg("collab")
        if not isinstance(nodes, list) or not nodes or len(nodes) > lim["max_nodes"]:
            raise HcmError("bad_dag", f"노드는 1~{lim['max_nodes']}개여야 합니다")
        by, out = {}, []
        for n in nodes:
            i = str(n.get("id") or "")
            if not re.fullmatch(r"\w{1,40}", i) or i in by:
                raise HcmError("bad_dag", f"노드 id 가 잘못됐거나 겹칩니다: {i!r}")
            if n.get("kind") not in ("infer", "engine"):
                raise HcmError("bad_dag", f"{i}: kind 는 infer 또는 engine 이어야 합니다")
            n = {**n, "id": i}
            refs = set(re.findall(r"\{\{\s*(\w+)\s*\}\}", cjson({k: n.get(k) for k in ("text", "params", "query")})))
            n["depends_on"] = sorted(set(n.get("depends_on") or []) | refs | ({n["input"]} if n.get("input") else set()))
            if n["kind"] == "engine":
                if n.get("op") not in OP_TYPES:
                    raise HcmError("bad_dag", f"{i}: 알 수 없는 작업 {n.get('op')}")
                n["output_type"] = OP_TYPES[n["op"]][1]
            else:
                n["output_type"] = n.get("output_type") or "any"
                if n["output_type"] not in TYPES or n["output_type"] in FILES:
                    raise HcmError("bad_dag", f"{i}: 추론 노드의 출력 타입이 올바르지 않습니다")
            by[i] = n
            out.append(n)
        depth = {}

        def go(i, path):
            if i in path:
                raise HcmError("dag_cycle", f"순환하는 의존입니다: {' → '.join(path + [i])}")
            if i not in by:
                raise HcmError("bad_dag", f"없는 노드를 참조합니다: {i}")
            if i not in depth:
                depth[i] = 1 + max([go(d, path + [i]) for d in by[i]["depends_on"]], default=0)
            return depth[i]
        for i in by:
            if go(i, []) > lim["max_depth"]:
                raise HcmError("dag_too_deep", f"의존 깊이가 {lim['max_depth']} 를 넘습니다")
        for n in out:
            if n["kind"] == "engine" and OP_TYPES[n["op"]][0] in FILES:
                want = OP_TYPES[n["op"]][0]
                if n.get("input"):
                    got = by[n["input"]]["output_type"]
                    if got != want:
                        raise HcmError("type_mismatch", f"{n['id']}: {want} 입력이 필요한데 {n['input']} 의 출력은 {got} 입니다")
                elif not n.get("artifact_id"):
                    raise HcmError("type_mismatch", f"{n['id']}: {want} 입력(input 또는 artifact_id)이 필요합니다")
        return out

    def decompose(self, text, principal, rid) -> tuple[list[dict], str]:
        """'A 그 결과로 B' 처럼 나눌 수 있으면 규칙으로, 아니면 LLM 제안을 검사해 쓴다."""
        parts = [p.strip() for p in re.split(r"\s*(?:→|->|;|\n|그\s*다음(?:에)?|그리고\s*나서|이어서)\s*", text) if p.strip()]
        if len(parts) > 1:
            nodes = []
            for i, p in enumerate(parts):
                p = re.sub(r"(?:그|앞|이전)\s*(?:결과|값)", lambda m, i=i: f"{{{{n{i}}}}}" if i else m.group(), p)
                nodes.append({"id": f"n{i+1}", "kind": "infer", "text": p})
            return self.check(nodes), "규칙 분해"
        no = self.c.llm.available()
        if no:
            return self.check([{"id": "n1", "kind": "infer", "text": text}]), f"단일 단계(LLM 사용 불가: {no})"
        ops = {o: f"{a}→{b}" for o, (a, b) in OP_TYPES.items() if self.c.engines.find(o)}
        r = self.c.llm.complete([{"role": "system", "content": "요청을 의존 관계가 있는 단계로 나눠 JSON 하나만 출력하라. 앞 단계 결과는 {{id}} 로 참조한다.\n"
                                  '형식: {"nodes":[{"id":"a","kind":"infer","text":"…","output_type":"number"},{"id":"b","kind":"engine","op":"…","input":"a"}]}\n사용 가능한 엔진 작업: ' + cjson(ops) + "\n<<HCM:dag>>"}, {"role": "user", "content": text}],
                                role="planner", lane="chat", max_tokens=800, temperature=0, request_id=f"{rid}/dag")
        if r["ok"]:
            try:
                return self.check(json.loads(re.search(r"\{.*\}", r["text"], re.S).group())["nodes"]), f"LLM 분해({r['model']})"
            except (AttributeError, ValueError, KeyError, TypeError, HcmError) as e:
                return self.check([{"id": "n1", "kind": "infer", "text": text}]), f"단일 단계(LLM 분해가 검사를 통과하지 못함: {e})"
        return self.check([{"id": "n1", "kind": "infer", "text": text}]), f"단일 단계(LLM 오류: {r['code']})"

    def pick(self, n, text, principal) -> tuple[str | None, str, dict | None]:
        """전문 모델 선택. AUTO 는 공유를 허용한 모델만 보고, 실제로 풀 수 있는 모델 가운데 홀드아웃 성능이 좋은 쪽을 고른다."""
        want = n.get("specialist_id") or "auto"
        if want != "auto":
            sp = self.c.store.spec(want)
            if sp["status"] != "active":
                raise HcmError("specialist_unavailable", f"{sp['name']} 은(는) 사용할 수 없는 상태입니다({sp['status']})", 409)
            return want, "직접 지정", None
        best = None
        rows = [r["id"] for r in self.c.db.q("SELECT id FROM specialists WHERE status='active' AND sharing<>'none' ORDER BY created_at")]
        for sid in rows:
            r = self.c.infer._try(sid, text, n.get("query"), n.get("context"), principal.id)
            if r["status"] == "answered":
                p = self.c.infer.performance(sid)
                k = (p["accuracy"] if p["n"] >= 20 else 0.5, -r["stats"]["ms"])
                if best is None or k > best[0]:
                    best = (k, sid, r, p)
        if best:
            return best[1], f"AUTO: 지원 범위 확인, 홀드아웃 {best[3]['accuracy']} (n={best[3]['n']})", best[2]
        return None, f"AUTO: 공유가 허용된 전문 모델 {len(rows)}개 가운데 풀 수 있는 모델이 없음", None

    def run(self, ctx, payload) -> dict:
        lim = self.c.cfg("collab")
        pr = Principal(payload.get("actor", "system"), "협력", payload.get("role", "user"))
        rid = f"collab-{ctx.id}"
        saved = ctx.jobs.get(ctx.id)["checkpoint"]
        if "nodes" in saved:
            nodes, how = saved["nodes"], saved["how"]
        else:
            nodes, how = (self.check(payload["nodes"]), "사용자 DAG") if payload.get("nodes") else self.decompose(payload.get("text") or "", pr, rid)
            ctx.jobs.heartbeat(ctx.id, ctx.owner, checkpoint={"nodes": nodes, "how": how})
        res = dict(saved.get("res") or {})  # 재시작하면 끝난 노드는 다시 하지 않는다
        t0, left = self.c.clock.time(), [n for n in nodes if n["id"] not in res]
        ctx.event(f"{how}: 노드 {len(nodes)}개")
        with ThreadPoolExecutor(4) as ex:
            while left:
                ctx.check()
                ready = [n for n in left if all(d in res for d in n["depends_on"])]
                if self.c.clock.time() - t0 > lim["max_seconds"]:
                    for n in left:
                        res[n["id"]] = {"status": "blocked", "reason": "time_limit", "message": "전체 시간 제한을 넘었습니다"}
                    break
                run, fut = [], {}
                for n in ready:
                    bad = [d for d in n["depends_on"] if res[d]["status"] != "done"]
                    if bad:
                        res[n["id"]] = {"status": "blocked", "reason": "dependency_failed", "message": f"앞 단계가 끝나지 않아 막힘: {', '.join(bad)}"}
                    else:
                        run.append(n)
                for n in run:
                    fut[n["id"]] = ex.submit(self.node, n, dict(res), pr, rid, lim, ctx.id)
                for i, f in fut.items():
                    res[i] = f.result()
                for n in ready:
                    ctx.event(f"{n['id']}: {res[n['id']]['status']}" + (f" ({res[n['id']].get('message')})" if res[n["id"]].get("message") else ""), {"node": n["id"], "status": res[n["id"]]["status"]})
                left = [n for n in left if n["id"] not in res]
                ctx.jobs.heartbeat(ctx.id, ctx.owner, checkpoint={"res": res})
        used = {d for n in nodes for d in n["depends_on"]}
        finals = [n["id"] for n in nodes if n["id"] not in used]
        ok = sum(r["status"] == "done" for r in res.values())
        chk = {i: self.recheck(res[i]) for i in finals if res[i]["status"] == "done" and res[i].get("structure")}
        st = "done" if ok == len(nodes) else "partial" if ok else "failed"
        return {"status": st, "how": how, "nodes": nodes, "results": res, "final": {i: res[i].get("text") for i in finals}, "recheck": chk, "summary": f"협력 {ok}/{len(nodes)} 단계 완료",
                **{k: v for k, v in self.c.llm.calls(rid).items()}, "_status": "completed" if ok else "failed"}

    def node(self, n, res, pr, rid, lim, job_id) -> dict:
        t0 = self.c.clock.time()
        done = lambda **k: {**k, "ms": round((self.c.clock.time() - t0) * 1000, 1)}
        sub = lambda s: re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: str(res[m[1]].get("text", "")), s)

        def deep(v):
            return sub(v) if isinstance(v, str) else [deep(x) for x in v] if isinstance(v, list) else {k: deep(x) for k, x in v.items()} if isinstance(v, dict) else v
        try:
            if n["kind"] == "engine":
                e = n.get("engine") or self.c.engines.find(n["op"])
                if not e:
                    why = next((r["reason"] for r in self.c.engines.list() if n["op"] in r["spec"]["operations"]), None)
                    return done(status="blocked", reason="engine_unavailable", message=f"{n['op']} 엔진을 쓸 수 없습니다: {why or '등록되지 않음'}")
                want = OP_TYPES[n["op"]][0]
                art = (res[n["input"]].get("artifacts") or [{}])[0].get("id") if n.get("input") and want in ("image", "video", "audio") else n.get("artifact_id")
                p = deep(n.get("params") or {})
                if want == "text" and n.get("input"):
                    p.setdefault("text", res[n["input"]].get("text"))
                x = self.c.engines.execute(e, n["op"], p, art, principal=pr, job_id=job_id, text=sub(n["text"]) if n.get("text") else None)
                r = x.get("result")
                return done(status="done", engine=e, version=x.get("version"), result=r, artifacts=x["artifacts"], text=str(r.get("text") if isinstance(r, dict) and "text" in r else r.get("value") if isinstance(r, dict) and "value" in r else cjson(r))[:4000])
            text = sub(n.get("text") or "")
            q = deep(n["query"]) if n.get("query") else None
            sid, why, r = self.pick({**n, "query": q}, text, pr)
            if sid and r is None:
                r = self.c.infer.structure(sid, {"text": text, **({"query": q} if q else {}), "context": n.get("context")}, user=pr.id)
            if r and r["status"] == "answered":
                sp = self.c.store.spec(sid)
                return done(status="done", specialist_id=sid, specialist=sp["name"], why=why, engine=r["engine"], revision=r["revision"], proof=r.get("proof") or [p for a in r.get("answers", []) for p in a.get("proof", [])], text=fmt_answer(r).split("  ※")[0], value=r.get("value"),
                            query=r["query"], context=n.get("context"), structure=True, verified=not r.get("inductive"))
            u = self.c.llm.calls(rid)
            if n.get("allow_llm", True) and u["llm_calls"] < lim["max_llm_calls"] and u["tokens"] < lim["max_tokens"] and not self.c.llm.available():
                x = self.c.llm.complete([{"role": "user", "content": text}], role="chat", lane="chat", request_id=f"{rid}/{n['id']}", max_tokens=600)
                if x["ok"]:
                    return done(status="done", llm_model=x["model"], why=why + " → LLM", text=x["text"], verified=False)
                return done(status="failed", reason=x["code"], message=x.get("message"), why=why)
            return done(status="failed", reason=(r or {}).get("reason") or "unsupported", message=(r or {}).get("message") or why, why=why)
        except HcmError as e:
            return done(status="blocked" if e.code == "engine_unavailable" else "failed", reason=e.code, message=e.message)

    def recheck(self, r) -> dict:
        """최종 구조 결과를 같은 revision 에서 다른 학습 엔진 버전으로 다시 풀어 대조한다."""
        others = [m["id"] for m in self.c.registry.list("learning") if m["id"] != r["engine"] and m["status"] in ("active", "approved")]
        for e in others:
            try:
                x = self.c.infer.structure(r["specialist_id"], {"query": r["query"], "context": r.get("context")}, revision=r["revision"], engine=e)
            except HcmError:
                continue
            if x["status"] == "answered":
                return {"engine": e, "agree": x.get("value") == r["value"]}
            return {"engine": e, "agree": None, "note": f"대조 엔진은 지원하지 않음({x.get('reason')})"}
        return {"engine": None, "agree": None}
