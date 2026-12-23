"""자연어 목표 → 커리큘럼(목표 DAG). 진행률은 통과 가중치/전체 가중치로만 계산하고 분모 0 은 N/A."""
from __future__ import annotations

import json
import re

from hcm_common import datasets, tasks
from hcm_common.errors import HcmError

STAGES = ["기초", "중급", "고급", "응용", "연구"]
STATES = ("pending", "passed", "regressed", "excluded", "manual")
# 목표 문장의 낱말 → HCM 이 채점할 수 있는 평가 계열. 전문 분야 목록이 아니라 평가 도구 색인이다.
HINTS = [
    (r"가족|친족|족보|kinship|family", ["kinship"]), (r"그래프|네트워크|인프라|경로|토폴로지|graph|network|infra", ["graph", "graph_path"]),
    (r"단위|환산|측정|물리|과학|unit|science|physics", ["unit_convert"]), (r"산술|수학|정수|수열|수론|math|arithmetic", ["arithmetic", "expression"]),
    (r"정렬|리스트|목록|배열|자료구조|알고리즘|algorithm|sort|array|list", ["list"]), (r"문자열|텍스트 처리|string", ["string"]),
    (r"코딩|프로그래밍|개발자|코드|coding|programming|c#|csharp|java|python|파이썬|자바", ["list", "string", "arithmetic"]), (r"논리|추론|규칙|logic|reasoning", ["rule_combo", "kinship", "graph"]),
    (r"이미지 분석|영상처리|컴퓨터 비전|도형|image analysis|vision", ["image_shapes"]), (r"영상 분석|비디오 분석|장면|video analysis", ["video_scenes"]),
]
LANGS = [(r"c#|csharp|씨샵|닷넷|\.net", "csharp"), (r"(?<![a-z])java(?!script)|자바(?!스크립트)", "java"), (r"node|javascript|자바스크립트", "node"), (r"python|파이썬", "python")]
ENGINE_FAMILIES = {"image_shapes": "engines-cpu", "video_scenes": "engines-cpu"}


class Curriculum:
    def __init__(self, core):
        self.c, self.db, self.store = core, core.db, core.store

    def valid_evaluator(self, ev) -> bool:
        if not isinstance(ev, str):
            return False
        if ev.startswith("dataset:"):
            _, n, p = (ev.split(":") + ["", ""])[:3]
            d = self.c.learning.dataset(n)
            return bool(d) and p in d.get("closed", [])
        if ev.startswith("code:"):
            _, l, t = (ev.split(":") + ["", ""])[:3]
            return l in ("python", "node", "java", "csharp") and (t in tasks.TASKS or t in tasks.FAMILIES)
        return ev in ENGINE_FAMILIES or datasets.known_family(ev)

    def evaluators(self) -> list[dict]:
        out = [{"id": k, "title": v} for k, v in datasets.FAMILY_INFO.items() if k != "task"]
        out += [{"id": f"{w}:{r}", "title": d} for w, W in datasets.WORLDS.items() for r, d in W.doc.items() if r not in W.base]
        out += [{"id": f"task:{t.id}", "title": f"{t.title}: {t.desc}"} for t in tasks.TASKS.values()]
        out += [{"id": f"dataset:{d['name']}:{p}", "title": f"승인 데이터셋 {d['name']} 의 {p}"} for d in self.c.learning.datasets() for p in d.get("closed", [])]
        out += [{"id": k, "title": t, "engine": "engines-cpu"} for k, t in (("image_shapes", "합성 도형 이미지 분석"), ("video_scenes", "합성 영상 장면 전환 검출"))]
        out += [{"id": f"code:{l}:{f}", "title": f"{l} 프로그램 작성({v})", "engine": f"code-{l}"} for l in ("python", "node", "java", "csharp") for f, v in tasks.FAMILIES.items()]
        return out

    # ---- 만들기
    def local(self, goal: str, exclusions=()) -> list[dict]:
        """교사 없이 만드는 초안. 채점 도구가 없는 부분은 평가기 없는 목표(manual)로 남긴다."""
        g, fams = goal.lower(), []
        for pat, fs in HINTS:
            if re.search(pat, g):
                fams += [f for f in fs if f not in fams]
        obj = []
        for f in fams:
            if f in ("arithmetic", "list", "string"):
                ts = [t for t in tasks.TASKS.values() if t.family == f]
                k = max(1, len(ts) // 3)
                for i in range(3):
                    part = ts[i * k:(i + 1) * k] if i < 2 else ts[2 * k:]
                    for t in part:
                        obj.append({"id": f"{f}-{t.id}", "title": t.title, "stage": STAGES[i], "evaluator": f"task:{t.id}", "prerequisites": [], "weight": 1 + i})
            elif f in datasets.WORLDS:
                w = datasets.WORLDS[f]
                rel = [r for r in w.doc if r not in w.base]
                simple = rel[:3]
                obj += [{"id": f"{f}-{r}", "title": f"{w.labels.get(r, r)} 관계 추론", "stage": STAGES[0 if r in simple else 1], "evaluator": f"{f}:{r}",
                         "prerequisites": [] if r in simple else [f"{f}-{simple[0]}"], "weight": 1 if r in simple else 2} for r in rel]
            else:
                obj.append({"id": f, "title": datasets.FAMILY_INFO.get(f) or {"image_shapes": "도형 이미지 분석", "video_scenes": "장면 전환 검출"}.get(f, f), "stage": STAGES[0], "evaluator": f, "prerequisites": [], "weight": 1})
        if any(o["evaluator"].startswith("task:") and "list" in o["id"] for o in obj):
            obj.append({"id": "compose", "title": "배운 능력의 조합", "stage": STAGES[3], "evaluator": "compose", "prerequisites": ["list-sort_asc"] if any(o["id"] == "list-sort_asc" for o in obj) else [], "weight": 3})
        for pat, l in LANGS:
            if re.search(pat, g):
                obj += [{"id": f"code-{l}-{f}", "title": f"{l} 로 {v} 프로그램 작성", "stage": STAGES[1], "evaluator": f"code:{l}:{f}", "prerequisites": [], "weight": 2} for f, v in (("arithmetic", "산술"), ("list", "리스트"))]
        if not obj:
            parts = [p.strip() for p in re.split(r"[.,;\n]|그리고|및", goal) if len(p.strip()) >= 2][:6]
            obj = [{"id": f"topic-{i+1}", "title": p[:80], "stage": STAGES[min(i, 1)], "evaluator": None, "prerequisites": [], "weight": 1} for i, p in enumerate(parts)]
        return self.clean(obj, exclusions)[0]

    def clean(self, objs, exclusions=(), known=()) -> tuple[list[dict], list[str]]:
        """교사 제안·사용자 입력을 검사한다. 모르는 평가기는 지우고(manual), 범위 밖·순환은 거부한다."""
        if not isinstance(objs, list) or len(objs) > 200:
            raise HcmError("bad_curriculum", "목표 목록 형식이 올바르지 않습니다")
        out, notes, ids = [], [], set(known)
        for o in objs:
            if not isinstance(o, dict) or not str(o.get("title") or "").strip():
                notes.append("제목 없는 목표를 버림")
                continue
            oid = re.sub(r"[^\w\-]", "-", str(o.get("id") or o["title"]))[:60]
            ev = o.get("evaluator") or None
            text = f"{oid} {o['title']} {ev or ''}".lower()
            if any(x.strip() and x.strip().lower() in text for x in exclusions):
                notes.append(f"제외 범위: {o['title']}")
                continue
            if oid in ids:
                notes.append(f"중복 목표: {oid}")
                continue
            if ev and not self.valid_evaluator(ev):
                notes.append(f"없는 평가기를 지움: {ev}")
                ev = None
            ids.add(oid)
            pc = o.get("pass_criteria") or {}
            num = lambda v, d, lo, hi: min(max(float(v), lo), hi) if isinstance(v, (int, float)) and not isinstance(v, bool) else d
            out.append({"key": oid, "title": str(o["title"])[:200], "stage": o["stage"] if o.get("stage") in STAGES else STAGES[0], "evaluator": ev, "skills": [str(s)[:60] for s in o.get("skills") or []][:10],
                        "prerequisites": [re.sub(r"[^\w\-]", "-", str(p))[:60] for p in o.get("prerequisites") or []], "weight": num(o.get("weight"), 1.0, 0.0, 100.0), "priority": num(o.get("priority"), 0.5, 0.0, 1.0),
                        "pass_criteria": {"metric": "holdout_accuracy", "threshold": num(pc.get("threshold"), 0.9, 0.5, 1.0), "min_samples": int(num(pc.get("min_samples"), 20, 5, 500))},
                        "verification": "독립 홀드아웃 평가" if ev else "관리자 확인", "state": "pending" if ev else "manual", "evidence": None})
        for o in out:
            bad = [p for p in o["prerequisites"] if p not in ids or p == o["key"]]
            if bad:
                notes.append(f"{o['key']}: 없는 선행 조건 제거 {bad}")
                o["prerequisites"] = [p for p in o["prerequisites"] if p not in bad]
        self.check_dag({o["key"]: o["prerequisites"] for o in out})
        return out, notes

    @staticmethod
    def check_dag(g: dict):
        state = {}

        def go(n, path):
            if state.get(n) == 1:
                raise HcmError("cyclic_prerequisites", f"선행 조건이 순환합니다: {' → '.join(path + [n])}")
            if state.get(n) == 2:
                return
            state[n] = 1
            for m in g.get(n, ()):
                go(m, path + [n])
            state[n] = 2
        for n in g:
            go(n, [])

    def teacher_prompt(self, sp) -> list[dict]:
        ev = "\n".join(f"- {e['id']}: {e['title']}" for e in self.evaluators() if not e["id"].startswith("code:") or any(re.search(p, sp["goal"].lower()) and l in e["id"] for p, l in LANGS))[:9000]
        fams = ",".join(dict.fromkeys(o["evaluator"] for o in self.local(sp["goal"], sp["exclusions"]) if o["evaluator"]))
        return [{"role": "system", "content": "학습 목표를 단계별 커리큘럼으로 나눠 JSON 하나만 출력하라. evaluator 는 아래 목록의 id 이거나 null 이다. 목록에 없는 평가기를 지어내지 마라.\n"
                 '형식: {"domain":"…","objectives":[{"id":"영문","title":"…","stage":"기초|중급|고급|응용|연구","skills":["…"],"evaluator":"…|null","prerequisites":["id"],"weight":1}]}\n평가기:\n' + ev},
                {"role": "user", "content": f"학습 방향: {sp['goal']}\n대분류: {sp['category'] or '-'} / 소분류: {sp['subcategory'] or '-'}\n제외 범위: {', '.join(sp['exclusions']) or '없음'}\n<<HCM:curriculum:{fams}>>"}]

    def apply(self, sid, objectives, *, source, actor, notes=(), goal=None) -> dict:
        """새 curriculum revision. 이미 통과한 같은 목표의 상태와 배운 능력은 그대로 둔다."""
        sp = self.store.spec(sid)
        cur = self.get(sid)
        old = {o["key"]: o for o in cur["objectives"]}
        rev = cur["revision"] + 1
        ch = []
        for o in objectives:
            p = old.get(o["key"])
            if p and p["evaluator"] == o["evaluator"] and p["state"] in ("passed", "regressed"):
                o = {**o, "state": p["state"], "evidence": p["evidence"]}
            ch.append({"op": "put", "kind": "objective", "status": "verified", "body": {**o, "added_in": p.get("added_in", rev) if p else rev}})
        keep = {o["key"] for o in objectives}
        ch += [{"op": "delete", "id": o["_id"]} for k, o in old.items() if k not in keep]
        ch.append({"op": "put", "kind": "curriculum", "status": "verified", "body": {"key": "curriculum", "revision": rev, "goal": goal or sp["goal"], "source": source, "notes": list(notes)[:50], "created_at": self.c.clock.iso(),
                                                                                    "total_weight": sum(o["weight"] for o in objectives if o["state"] != "excluded")}})
        self.store.commit(sid, ch, actor=actor, reason=f"커리큘럼 revision {rev}")
        self.c.event("curriculum.revision", f"커리큘럼 {rev}판: 목표 {len(objectives)}개({source})", sid)
        return self.get(sid)

    # ---- 조회·수정
    def get(self, sid, records=None) -> dict:
        rs = records if records is not None else self.store.records(sid, ("curriculum", "objective"))
        cur = next((r["body"] for r in rs if r["kind"] == "curriculum"), {"revision": 0, "goal": None, "source": None, "notes": []})
        ob = [{**r["body"], "_id": r["id"]} for r in rs if r["kind"] == "objective"]
        ob.sort(key=lambda o: (STAGES.index(o["stage"]), o["key"]))
        live = [o for o in ob if o["state"] != "excluded"]
        den, num = sum(o["weight"] for o in live), sum(o["weight"] for o in live if o["state"] == "passed")
        return {**{k: cur.get(k) for k in ("revision", "goal", "source", "notes", "created_at")}, "objectives": ob, "progress": {
            "value": round(num / den, 4) if den else None, "passed_weight": num, "total_weight": den, "passed": sum(o["state"] == "passed" for o in live), "total": len(live),
            "note": "이 커리큘럼 revision 의 목표 대비 비율입니다. 분야 전체의 완성도가 아닙니다" if den else "N/A (목표 없음)"}, "stage": self.stage(live)}

    @staticmethod
    def stage(live):
        """앞 단계 목표가 모두 통과해야 다음 단계로 간다."""
        for s in STAGES:
            if any(o["stage"] == s and o["state"] != "passed" for o in live):
                return s
        return max((o["stage"] for o in live), key=STAGES.index) if live else None

    def ready(self, cur) -> list[dict]:
        passed = {o["key"] for o in cur["objectives"] if o["state"] == "passed"}
        excl = {o["key"] for o in cur["objectives"] if o["state"] == "excluded"}
        ok = [o for o in cur["objectives"] if o["state"] in ("pending", "regressed") and o["evaluator"] and set(o["prerequisites"]) <= passed | excl]
        # 단계 승급: 같은 갈래(평가 계열)의 앞 단계를 모두 통과해야 다음 단계를 시작한다
        low = {}
        for o in cur["objectives"]:
            if o["evaluator"] and o["state"] in ("pending", "regressed"):
                t = self.track(o["evaluator"])
                low[t] = min(low.get(t, 99), STAGES.index(o["stage"]))
        return [o for o in ok if STAGES.index(o["stage"]) <= low[self.track(o["evaluator"])]]

    @staticmethod
    def track(ev):
        h, _, s = ev.partition(":")
        return tasks.TASKS[s].family if h == "task" and s in tasks.TASKS else h

    def set_state(self, sid, key, state, evidence, *, actor="system", job_id=None):
        o = next((o for o in self.get(sid)["objectives"] if o["key"] == key), None)
        if o and (o["state"] != state or evidence):
            b = {k: v for k, v in o.items() if k != "_id"}
            self.store.commit(sid, [{"op": "put", "kind": "objective", "status": "verified", "body": {**b, "state": state, "evidence": evidence or o["evidence"]}}], actor=actor, job_id=job_id, reason=f"목표 {key}: {state}")

    def edit(self, sid, body, actor) -> dict:
        """목표 추가·수정·제외·우선순위. 목표 구성이 바뀌면 새 revision(분모 변경)이 된다."""
        cur = self.get(sid)
        ob = {o["key"]: {k: v for k, v in o.items() if k != "_id"} for o in cur["objectives"]}
        for k in body.get("remove") or []:
            ob.pop(k, None)
        for k, v in (body.get("update") or {}).items():
            if k not in ob:
                raise HcmError("not_found", f"목표가 없습니다: {k}", 404)
            allowed = {x: v[x] for x in ("title", "stage", "weight", "priority", "prerequisites", "pass_criteria", "evaluator") if x in v}
            n, _ = self.clean([{**ob[k], "id": k, **allowed}], known=[x for x in ob if x != k])
            if not n:
                raise HcmError("bad_objective", "목표가 올바르지 않습니다")
            st = ob[k]["state"] if n[0]["evaluator"] == ob[k]["evaluator"] else n[0]["state"]
            if "excluded" in v:
                st = "excluded" if v["excluded"] else ("pending" if n[0]["evaluator"] else "manual")
            if v.get("manual_pass") and not n[0]["evaluator"]:
                st = "passed"
                ob[k]["evidence"] = {"by": actor, "method": "관리자 확인", "ts": self.c.clock.iso()}
            ob[k] = {**ob[k], **n[0], "state": st, "evidence": ob[k]["evidence"]}
        if body.get("add"):
            n, notes = self.clean(body["add"], self.store.spec(sid)["exclusions"], known=ob)
            if not n:
                raise HcmError("bad_objective", "; ".join(notes) or "추가할 목표가 없습니다")
            ob.update({o["key"]: o for o in n})
        self.check_dag({k: o["prerequisites"] for k, o in ob.items()})
        return self.apply(sid, list(ob.values()), source="manual", actor=actor)

    def parse_teacher(self, text) -> list:
        m = re.search(r"\{.*\}", text, re.S)
        try:
            return json.loads(m.group())["objectives"]
        except (AttributeError, ValueError, KeyError, TypeError):
            raise HcmError("bad_teacher_output", "교사가 만든 커리큘럼의 형식이 올바르지 않습니다")
