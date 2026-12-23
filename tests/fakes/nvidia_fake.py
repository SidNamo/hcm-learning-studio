"""결정적 가짜 LLM 서버(NVIDIA 또는 임의의 OpenAI 호환 서버). 실제 모델이 아니다. 재시도·스트림 끊김·교사 후보 흐름을 재현한다.

GET  /v1/models               POST /v1/chat/completions
POST /_ctl {"script": [...], "reset": true, "knowledge": {...}}   GET /_ctl → 받은 요청 기록
script 항목(요청마다 하나씩 소비): {"status":503,"retry_after":2} | {"drop_after":2} | {"delay":0.5} | {"text":"..."} | {"ok":true}
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODELS = ["fake/teacher-a", "fake/teacher-b", "fake/chat-small", "fake/paid-model"]

SOLUTIONS = {
    "gcd": "fn gcd(a: int, b: int) -> int = if b == 0 then a else gcd(b, a % b)",
    "lcm": "fn lcm(a: int, b: int) -> int = let g = (for i in range(1, a + 1) with g = 1 do if a % i == 0 and b % i == 0 then i else g) in a // g * b",
    "factorial": "fn factorial(n: int) -> int = for i in range(1, n + 1) with acc = 1 do acc * i",
    "fibonacci": "fn fibonacci(n: int) -> int = (for i in range(n) with p = [0, 1] do [p[1], p[0] + p[1]])[0]",
    "is_prime": "fn is_prime(n: int) -> bool = n > 1 and len(filter(range(2, isqrt(max(n, 0)) + 1), d => n % d == 0)) == 0",
    "digit_sum": "fn digit_sum(n: int) -> int = fold(chars(to_str(n)), 0, (a, c) => a + to_int(c))",
    "power_mod": "fn power_mod(a: int, b: int, m: int) -> int = for i in range(b) with r = 1 % m do r * a % m",
    "triangular": "fn triangular(n: int) -> int = n * (n + 1) // 2",
    "count_divisors": "fn count_divisors(n: int) -> int = len(filter(range(1, n + 1), d => n % d == 0))",
    "collatz_steps": "fn collatz_steps(n: int) -> int = (for i in range(200) with s = [n, 0] do if s[0] == 1 then s else [if s[0] % 2 == 0 then s[0] // 2 else 3 * s[0] + 1, s[1] + 1])[1]",
    "sum_list": "fn sum_list(xs: list[int]) -> int = fold(xs, 0, (a, x) => a + x)",
    "max_list": "fn max_list(xs: list[int]) -> int = fold(xs, xs[0], (a, x) => max(a, x))",
    "min_list": "fn min_list(xs: list[int]) -> int = fold(xs, xs[0], (a, x) => min(a, x))",
    "sort_asc": "fn sort_asc(xs: list[int]) -> list[int] = fold(xs, [], (acc, x) => filter(acc, y => y <= x) + [x] + filter(acc, y => y > x))",
    "sort_desc": "fn sort_desc(xs: list[int]) -> list[int] = fold(xs, [], (acc, x) => filter(acc, y => y >= x) + [x] + filter(acc, y => y < x))",
    "reverse_list": "fn reverse_list(xs: list[int]) -> list[int] = fold(xs, [], (a, x) => [x] + a)",
    "dedupe": "fn dedupe(xs: list[int]) -> list[int] = fold(xs, [], (a, x) => if len(filter(a, y => y == x)) > 0 then a else a + [x])",
    "count_occurrences": "fn count_occurrences(xs: list[int], v: int) -> int = len(filter(xs, x => x == v))",
    "second_largest": "fn second_largest(xs: list[int]) -> int = let m = fold(xs, xs[0], (a, x) => max(a, x)) in let r = filter(xs, x => x < m) in fold(r, r[0], (a, x) => max(a, x))",
    "running_sum": "fn running_sum(xs: list[int]) -> list[int] = fold(xs, [], (a, x) => a + [x + (if len(a) == 0 then 0 else a[len(a) - 1])])",
    "evens": "fn evens(xs: list[int]) -> list[int] = filter(xs, x => x % 2 == 0)",
    "squares": "fn squares(xs: list[int]) -> list[int] = map(xs, x => x * x)",
    "is_sorted": "fn is_sorted(xs: list[int]) -> bool = len(filter(range(1, len(xs)), i => xs[i - 1] > xs[i])) == 0",
    "merge_sorted": "fn merge_sorted(a: list[int], b: list[int]) -> list[int] = fold(a, b, (acc, x) => filter(acc, y => y <= x) + [x] + filter(acc, y => y > x))",
    "histogram": "fn histogram(xs: list[int]) -> map[int, int] = fold(xs, {}, (m, x) => put(m, x, lookup(m, x, 0) + 1))",
    "reverse_string": "fn reverse_string(s: str) -> str = fold(chars(s), \"\", (a, c) => c + a)",
    "is_palindrome": "fn is_palindrome(s: str) -> bool = len(filter(range(len(s) // 2), i => s[i] != s[len(s) - 1 - i])) == 0",
    "count_vowels": "fn count_vowels(s: str) -> int = len(filter(chars(s), c => len(split(\"aeiou\", c)) > 1))",
    "caesar": "fn caesar(s: str, k: int) -> str = join(map(chars(s), c => chr((ord(c) - 97 + k) % 26 + 97)), \"\")",
    "word_count": "fn word_count(s: str) -> int = len(filter(split(s, \" \"), w => len(w) > 0))",
}
WRONG = {"gcd": "fn gcd(a: int, b: int) -> int = min(a, b)", "sort_asc": "fn sort_asc(xs: list[int]) -> list[int] = xs",
         "is_prime": "fn is_prime(n: int) -> bool = n % 2 == 1"}
RULES = {
    "father": ["father(X,Y) :- parent(X,Y), male(X)."], "mother": ["mother(X,Y) :- parent(X,Y), female(X)."], "child": ["child(X,Y) :- parent(Y,X)."],
    "grandparent": ["grandparent(X,Z) :- parent(X,Y), parent(Y,Z)."], "grandchild": ["grandchild(X,Z) :- parent(Y,X), parent(Z,Y)."],
    "ancestor": ["ancestor(X,Y) :- parent(X,Y).", "ancestor(X,Z) :- parent(X,Y), ancestor(Y,Z)."],
    "descendant": ["descendant(X,Y) :- parent(Y,X).", "descendant(X,Z) :- parent(Y,X), descendant(Y,Z)."],
    "sibling": ["sibling(X,Y) :- parent(P,X), parent(P,Y), X != Y."],
    "uncle": ["uncle(X,Y) :- parent(P,Y), parent(G,P), parent(G,X), X != P, male(X)."],
    "aunt": ["aunt(X,Y) :- parent(P,Y), parent(G,P), parent(G,X), X != P, female(X)."],
    "cousin": ["cousin(X,Y) :- parent(P,X), parent(Q,Y), parent(G,P), parent(G,Q), P != Q."],
    "reachable": ["reachable(X,Y) :- edge(X,Y).", "reachable(X,Z) :- edge(X,Y), reachable(Y,Z)."],
    "two_step": ["two_step(X,Z) :- edge(X,Y), edge(Y,Z)."], "mutual": ["mutual(X,Y) :- edge(X,Y), edge(Y,X)."],
    "co_target": ["co_target(X,Y) :- edge(X,Z), edge(Y,Z), X != Y."],
}
WRONG_RULES = {"grandparent": ["grandparent(X,Z) :- parent(Z,Y), parent(Y,X)."], "sibling": ["sibling(X,Y) :- parent(P,X), parent(P,Y)."]}


class State:
    def __init__(self, models=None, key=None):
        self.models, self.key = models or MODELS, key
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.script, self.log, self.default = [], [], {"ok": True}
        self.wrong_models, self.paid = set(), {"fake/paid-model"}
        self.expect_key = getattr(self, "key", None)


def answer(st: State, model: str, messages: list) -> str:
    """프롬프트에 든 기계 판독용 표시(<<HCM:...>>)를 보고 정해진 답을 준다."""
    text = "\n".join(m["content"] for m in messages if isinstance(m.get("content"), str))
    m = re.findall(r"<<HCM:(\w+)(?::([^>]*))?>>", text)
    kind, arg = m[-1] if m else ("chat", "")
    wrong = model in st.wrong_models
    if kind == "teach":
        out = []
        for t in arg.split(","):
            if t in SOLUTIONS:
                src = WRONG.get(t, SOLUTIONS[t]) if wrong else SOLUTIONS[t]
                out.append({"kind": "capability", "body": {"source": src, "implements": t, "description": "가짜 교사 후보"}, "claim": f"{t} 구현", "tests": []})
            for r in ((WRONG_RULES if wrong else {}).get(t) or RULES.get(t) or []):
                out.append({"kind": "rule", "body": {"text": r}, "claim": f"{t} 규칙"})
        if not out:
            out = [{"kind": "fact", "body": {"text": "capital_of(france, paris)."}, "claim": "교사가 주장한 세계 사실"}]
        return "```json\n" + json.dumps({"candidates": out}, ensure_ascii=False) + "\n```"
    if kind == "critic":
        return json.dumps({"issues": [], "counterexamples": []})
    if kind == "curriculum":
        fams = arg.split(",")
        obj = [{"id": f"o{i+1}", "title": f"{f} 익히기", "stage": "기초" if i == 0 else "중급", "evaluator": f, "prerequisites": [f"o{i}"] if i else [], "weight": 1 + i % 2} for i, f in enumerate(fams[:4]) if f]
        obj.append({"id": "ox", "title": "평가기를 지어낸 목표", "stage": "고급", "evaluator": "no_such_evaluator", "prerequisites": []})
        return json.dumps({"domain": "가짜 교사 분야", "objectives": obj}, ensure_ascii=False)
    if kind == "to_dsl":
        q = re.search(r"질문:\s*(.+)", text)
        s = q.group(1) if q else ""
        if n := re.findall(r"-?\d+", s):
            if "큰 공통" in s and len(n) == 2:
                return json.dumps({"query": {"kind": "call", "expr": f"gcd({n[0]}, {n[1]})"}})
            if "정돈" in s:
                return json.dumps({"query": {"kind": "call", "expr": f"sort_asc([{', '.join(n)}])"}})
        return json.dumps({"query": None})
    if kind == "verbalize":
        v = re.search(r"결과:\s*(.+)", text)
        return f"풀이 결과는 {v.group(1).strip()} 입니다." if v else "결과입니다."
    if kind == "dag":
        return json.dumps({"nodes": [{"id": "a", "kind": "infer", "text": "gcd(84, 36) 계산", "output_type": "number"},
                                     {"id": "b", "kind": "infer", "text": "gcd({{a}}, 18) 계산", "output_type": "number", "depends_on": ["a"]}]}, ensure_ascii=False)
    last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    return f"[가짜 {model}] {str(last)[:200]}"


def make_server(port=0, state: State | None = None):
    st = state or State()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _json(self, code, obj, headers=()):
            b = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            for k, v in headers:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == "/_ctl":
                return self._json(200, {"log": st.log, "script_left": len(st.script)})
            if self.path == "/v1/models":
                if st.expect_key and self.headers.get("Authorization") != f"Bearer {st.expect_key}":
                    return self._json(401, {"error": f"bad key: {self.headers.get('Authorization')}"})
                return self._json(200, {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "fake", **({"pricing": {"prompt": "0.01"}} if m in st.paid else {})} for m in st.models]})
            self._json(404, {"error": "not found"})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/_ctl":
                with st.lock:
                    if body.get("reset"):
                        st.reset()
                    st.script += body.get("script", [])
                    st.default = body.get("default", st.default)
                    st.wrong_models = set(body.get("wrong_models", st.wrong_models))
                    st.expect_key = body.get("expect_key", st.expect_key)
                return self._json(200, {"ok": True})
            if self.path != "/v1/chat/completions":
                return self._json(404, {"error": "not found"})
            with st.lock:
                step = st.script.pop(0) if st.script else dict(st.default)
                st.log.append({"headers": {k.lower(): v for k, v in self.headers.items()}, "t": time.time(), "model": body.get("model"), "stream": body.get("stream"), "step": step, "messages": body.get("messages")})
            if st.expect_key and self.headers.get("Authorization") != f"Bearer {st.expect_key}":
                return self._json(401, {"error": f"bad key: {self.headers.get('Authorization')}"})
            if step.get("delay"):
                time.sleep(step["delay"])
            if step.get("status"):
                return self._json(step["status"], {"error": step.get("message", "scripted")}, [("Retry-After", str(step["retry_after"]))] if "retry_after" in step else [])
            if body.get("model") not in st.models:
                return self._json(404, {"error": "no such model"})
            text = step.get("text") or answer(st, body["model"], body["messages"])
            usage = {"prompt_tokens": sum(len(str(m.get("content"))) for m in body["messages"]) // 4, "completion_tokens": max(1, len(text) // 4)}
            usage["total_tokens"] = sum(usage.values())
            if not body.get("stream"):
                return self._json(200, {"id": "x", "model": body["model"], "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}], "usage": usage})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            parts = re.findall(r"\S+\s*", text) or [text]
            try:
                for i, p in enumerate(parts):
                    if step.get("drop_after") == i:
                        return
                    self.wfile.write(f"data: {json.dumps({'model': body['model'], 'choices': [{'index': 0, 'delta': {'content': p}, 'finish_reason': None}]}, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
                    if step.get("token_delay"):
                        time.sleep(step["token_delay"])
                self.wfile.write(f"data: {json.dumps({'model': body['model'], 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': usage})}\n\ndata: [DONE]\n\n".encode())
            except (BrokenPipeError, ConnectionResetError):
                pass

    s = ThreadingHTTPServer(("0.0.0.0" if port else "127.0.0.1", port), H)
    s.daemon_threads = True
    s.state = st
    return s


if __name__ == "__main__":
    # 인자: [포트] [모델 목록(쉼표)] [기대하는 키]
    a = sys.argv[1:]
    srv = make_server(int(a[0]) if a else 8099, State(a[1].split(",") if len(a) > 1 else None, a[2] if len(a) > 2 else None))
    print(f"가짜 LLM 서버: :{srv.server_address[1]}", flush=True)
    srv.serve_forever()
