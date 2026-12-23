"""실행·평가 엔진과 선택 엔진 어댑터 (A24)."""
import base64
import io
import json
import shutil
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from conftest_int import OBJ
from dev_stack import free_port
from nvidia_fake import SOLUTIONS

A = pytest.mark.a

PY = """import sys, json, math
for line in sys.stdin:
    a, b = json.loads(line)
    print(json.dumps(math.gcd(a, b)))
"""
NODE = """const L=require('fs').readFileSync(0,'utf8').split('\\n').filter(x=>x);
const g=(a,b)=>b?g(b,a%b):a;for(const l of L){const [a,b]=JSON.parse(l);console.log(JSON.stringify(g(a,b)));}"""
JAVA = """import java.util.*;
public class Main{static int g(int a,int b){return b==0?a:g(b,a%b);}
public static void main(String[] x){Scanner s=new Scanner(System.in);while(s.hasNextLine()){String[] p=s.nextLine().replaceAll("[\\\\[\\\\] ]","").split(",");System.out.println(g(Integer.parseInt(p[0]),Integer.parseInt(p[1])));}}}"""


def png(lab, i=0):
    from hcm_common import datasets
    from hcm_engines_cpu import image
    return image.synth(datasets.rng_for("image_shapes", "validation", 5, i))


def up(h, name, data, ok=True):
    return h.req("POST", "/api/files", ok=ok, files={"file": (name, data)})


@A("A24")
def test_image_analysis_real_result_and_evaluation(lab):
    from hcm_engines_cpu import image
    data, truth = png(lab)
    a = up(lab.h, "x.png", data)
    r = lab.job("/api/engines/engines-cpu/execute", {"op": "image.analyze", "artifact_id": a["id"]})["result"]["result"]
    assert (r["width"], r["height"], r["count"]) == (320, 240, len(truth)) and image.score(r["objects"], truth)["f1"] == 1
    s = lab.spec("이미지", "도형 이미지 분석")
    e = lab.core.learning.evaluate(s, "image_shapes", n=20)
    assert e["accuracy"] >= 0.9 and e["detail"]["mean_f1"] >= 0.9


@A("A24")
def test_video_analysis_frames_and_scene_changes(lab):
    from hcm_common import datasets
    from hcm_engines_cpu import video
    data, cuts = video.synth(datasets.rng_for("video_scenes", "validation", 5, 1))
    a = up(lab.h, "x.mp4", data)
    r = lab.job("/api/engines/engines-cpu/execute", {"op": "video.analyze", "artifact_id": a["id"], "params": {"frames": 2}})["result"]["result"]
    assert [x["time"] for x in r["scene_changes"]] == pytest.approx(cuts, abs=0.11) and r["fps"] == 10 and r["segments"][0]["frame"]["background"]
    f = lab.job("/api/engines/engines-cpu/execute", {"op": "video.frame", "artifact_id": a["id"], "params": {"time": 0.2}})["result"]["artifacts"][0]
    assert f["mime"] == "image/png" and f["provenance"]["input"] == a["id"]
    d = lab.h.req("GET", f"/api/artifacts/{f['id']}/download")
    assert d.startswith(b"\x89PNG")
    r = lab.job("/api/collab", {"nodes": [{"id": "f", "kind": "engine", "op": "video.frame", "artifact_id": a["id"], "params": {"time": 0.2}}, {"id": "i", "kind": "engine", "op": "image.analyze", "input": "f"}]})["result"]
    assert r["status"] == "done" and r["results"]["i"]["result"]["width"] == 160


@A("A24", "A19")
def test_upload_checks_content_not_name(lab):
    lab.h.patch("/api/settings", {"limits.image_bytes": 2000})
    assert up(lab.h, "big.png", png(lab)[0] + b"0" * 3000, ok=False).status_code == 413
    lab.h.patch("/api/settings", {"limits.image_bytes": 20 << 20})
    for name, d in (("a.png", b"#!/bin/sh\nid"), ("a.png", b"<svg onload=x>"), ("a.txt", b"hello")):
        assert up(lab.h, name, d, ok=False).status_code == 415
    assert up(lab.h, "broken.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100, ok=False).status_code == 422
    assert up(lab.h, "list.mp4", b"\0\0\0\x18ftypmp42" + b"file:///etc/passwd" * 4, ok=False).status_code == 200  # 형식만 맞는 파일은 저장되지만
    a = up(lab.h, "list.mp4", b"\0\0\0\x18ftypmp42" + b"file:///etc/passwd" * 4)
    assert lab.job("/api/engines/engines-cpu/execute", {"op": "video.analyze", "artifact_id": a["id"]})["status"] == "failed"  # 분석은 실패로 끝난다
    u, v = lab.key("user"), lab.key("user")
    a = up(u, "x.png", png(lab)[0])
    assert v.code("GET", f"/api/artifacts/{a['id']}/download")[0] == 404
    assert v.code("POST", "/api/engines/engines-cpu/execute", {"op": "image.analyze", "artifact_id": a["id"]})[0] == 404


@A("A24")
@pytest.mark.parametrize("lang,src", [("python", PY), ("node", NODE), ("java", JAVA)])
def test_code_is_really_compiled_and_tested(lab, lang, src):
    if lab.core.engines.row(f"code-{lang}")["status"] != "available":
        pytest.skip(f"{lang} 실행 환경 없음")
    s = lab.spec()
    r = lab.h.post(f"/api/specialists/{s}/teach", {"kind": "program", "body": {"lang": lang, "implements": "gcd", "source": src}})
    assert r["status"] == "verified" and r["evidence"]["passed"] == 40, r
    bad = src.replace("math.gcd(a, b)", "a + b").replace("g(b,a%b):a", "a+b:a").replace("g(b,a%b)", "a+b")
    r = lab.h.post(f"/api/specialists/{s}/teach", {"kind": "program", "body": {"lang": lang, "implements": "lcm", "source": bad}})
    assert r["status"] == "rejected" and r["evidence"]["counterexample"]
    assert lab.h.get(f"/api/specialists/{s}")["supports"]["programs"] == 1


@A("A24")
def test_compile_error_is_reported(lab):
    if lab.core.engines.row("code-java")["status"] != "available":
        pytest.skip("Java 없음")
    e = lab.core.engines.verify_program({"lang": "java", "implements": "gcd", "source": "public class Main { int x = ; }"}, 1)
    assert e["verdict"] == "fail" and e["reason"] == "compile_error"


@A("A24")
def test_missing_engine_is_unavailable_never_faked(lab):
    es = {e["id"]: e for e in lab.h.get("/api/engines")["items"]}
    for i in ("stt-whisper", "tts-piper", "tts-espeak", "gen-comfyui"):
        assert es[i]["status"] == "unavailable" and es[i]["reason"]
    assert lab.h.code("POST", "/api/engines/gen-comfyui/execute", {"op": "image.generate", "params": {"text": "고양이"}})[1] == "engine_unavailable"
    n = len(lab.h.get("/api/artifacts")["items"])
    s = lab.spec("C#", "너는 C# 코딩에 특화된 모델이다", exec_engines=["code-csharp"])
    v = lab.h.get(f"/api/specialists/{s}")
    if es["code-csharp"]["status"] != "available":
        assert v["supports"]["engines"][0]["status"] == "unavailable"
        r = lab.h.post(f"/api/specialists/{s}/teach", {"kind": "program", "body": {"lang": "csharp", "implements": "gcd", "source": "class P{}"}})
        assert r["status"] == "candidate" and r["evidence"]["reason"] == "engine_unavailable"
        assert lab.h.post(f"/api/specialists/{s}/teach", {"kind": "capability", "body": {"implements": "gcd", "source": SOLUTIONS["gcd"]}})["status"] == "verified"  # 알고리즘 지식은 배울 수 있다
    assert len(lab.h.get("/api/artifacts")["items"]) == n


@A("A19", "A24")
def test_sandbox_isolation(lab, mods, monkeypatch):
    run = lambda src, **k: lab.core.engines.execute("code-python", "code.run", {"source": src, "stdin": "", **k})["result"]
    r = run("import socket\nfor f in (lambda: socket.socket(), lambda: socket.create_connection(('127.0.0.1', 80))):\n  try: f(); print('open')\n  except OSError as e: print('blocked')")
    assert r["stdout"].split() == ["blocked", "blocked"]
    r = run("import os\nprint({k: v for k, v in os.environ.items() if 'TOKEN' in k or 'KEY' in k})\ntry: print(open(f'/proc/{os.getppid()}/environ').read()[:50])\nexcept OSError: print('no')\ntry: os.kill(os.getppid(), 9)\nexcept OSError: print('no kill')")
    assert r["stdout"].startswith("{}") and "no kill" in r["stdout"] and mods.internal not in r["stdout"]
    assert run("while True: pass", seconds=1)["timeout"] and "MemoryError" in run("x = 'a' * 10**10")["stderr"] and run("while 1: print('x' * 999)")["output_limited"]
    r = run("import os\nopen('a.txt', 'w').write('x'); print(os.getcwd(), os.listdir('.'))")
    d = r["stdout"].split()[0]
    assert "a.txt" in r["stdout"] and not __import__("os").path.exists(d)
    r = run("import os\nif os.fork() == 0:\n  try: os.setsid(); print('escaped')\n  except OSError: print('kept')")
    assert "kept" in r["stdout"] and "escaped" not in r["stdout"]


@A("A19")
def test_code_exec_is_off_by_default(mods, tmp_path):
    from dev_stack import Stack
    s = Stack(tmp_path, services=["sandbox"], internal=mods.internal).start()
    try:
        u, h = f"http://127.0.0.1:{s.p['sandbox']}", {"x-hcm-internal": mods.internal}
        assert not httpx.get(u + "/capabilities", headers=h, trust_env=False).json()["languages"]["python"]["available"]
        assert httpx.post(u + "/exec", json={"lang": "python", "source": "print(1)"}, headers=h, trust_env=False).status_code == 409
        r = httpx.post(u + "/dsl", json={"sources": [SOLUTIONS["gcd"]], "name": "gcd", "args": [12, 18]}, headers=h, trust_env=False).json()
        assert r["value"] == 6  # DSL 은 항상 된다
    finally:
        s.stop()


def comfy(port, nodes):
    """가짜 ComfyUI. 생성 모델이 아니라 연결·결과 파일 처리 경로만 확인한다."""
    class H(BaseHTTPRequestHandler):
        got = []

        def log_message(self, *a):
            pass

        def _s(self, b, ct="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            if self.path == "/system_stats":
                self._s(b"{}")
            elif self.path == "/object_info":
                self._s(json.dumps({n: {} for n in nodes}).encode())
            elif self.path.startswith("/history/"):
                self._s(json.dumps({"p1": {"outputs": {"9": {"images": [{"filename": "hcm_1.png", "subfolder": "", "type": "output"}]}}}}).encode())
            else:
                self._s(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="), "image/png")

        def do_POST(self):
            H.got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self._s(b'{"prompt_id":"p1"}')
    s = ThreadingHTTPServer(("127.0.0.1", port), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, H


@A("A24")
def test_generation_adapter_contract(lab, mods, tmp_path):
    from dev_stack import ROOT
    cp, gp = free_port(), free_port()
    mods.spawn("gen", mods.uv("hcm_gen.app:app", gp), COMFYUI_URL=f"http://127.0.0.1:{cp}", HCM_WORKFLOWS=str(ROOT / "config/workflows"))
    mods.p["gen"] = gp
    mods.wait("gen")
    lab.core.engines.seed({**{e["id"]: e["url"] for e in lab.core.engines.list()}, "gen-comfyui": f"http://127.0.0.1:{gp}"})
    assert "연결할 수 없습니다" in lab.core.engines.probe("gen-comfyui")["reason"]
    s, H = comfy(cp, ["KSampler"])
    assert "없는 노드" in lab.core.engines.probe("gen-comfyui")["reason"]
    s.shutdown(), s.server_close()
    s, H = comfy(cp, ["KSampler", "CheckpointLoaderSimple", "EmptyLatentImage", "CLIPTextEncode", "VAEDecode", "SaveImage"])
    e = lab.core.engines.probe("gen-comfyui")
    assert e["status"] == "available" and lab.core.engines.available("gen-comfyui", "video.generate")  # 영상 워크플로는 없다
    r = lab.job("/api/engines/gen-comfyui/execute", {"op": "image.generate", "params": {"text": "빨간 \"원\"", "seed": 7}})["result"]
    assert H.got[0]["prompt"]["6"]["inputs"]["text"] == "빨간 \"원\"" and H.got[0]["prompt"]["3"]["inputs"]["seed"] == 7
    assert r["artifacts"][0]["mime"] == "image/png" and r["result"]["quality"] is None
    s.shutdown()
    mods.stop_service("gen")


@A("A24")
def test_media_adapter(lab, mods, tmp_path):
    """eSpeak NG 가 있으면 실제 음성을 만든다. Whisper·Piper 는 가중치가 없으면 unavailable 이어야 한다."""
    p = free_port()
    mods.spawn("media", mods.uv("hcm_media.app:app", p), HCM_MEDIA_MODELS=str(tmp_path))
    mods.p["media"] = p
    mods.wait("media")
    try:
        u = {e["id"]: e["url"] for e in lab.core.engines.list()}
        lab.core.engines.seed({**u, **{k: f"http://127.0.0.1:{p}" for k in ("stt-whisper", "tts-piper", "tts-espeak")}})
        st = {k: lab.core.engines.probe(k) for k in ("stt-whisper", "tts-piper", "tts-espeak")}
        assert "download_media_models" in st["stt-whisper"]["reason"] and "download_media_models" in st["tts-piper"]["reason"]
        e = httpx.post(f"http://127.0.0.1:{p}/evaluate", json={"reference": "오늘 날씨 좋다", "hypothesis": "오늘 날씨 나쁘다"}, headers={"x-hcm-internal": mods.internal}, trust_env=False).json()
        assert e["wer"] == pytest.approx(1 / 3, abs=1e-3) and e["naturalness"] is None
        if not shutil.which("espeak-ng"):
            assert st["tts-espeak"]["status"] == "unavailable"
            pytest.skip("espeak-ng 이 없어 실제 합성은 확인하지 못함")
        r = lab.job("/api/engines/tts-espeak/execute", {"op": "tts.espeak", "params": {"text": "안녕하세요 반갑습니다", "voice": "ko"}})["result"]
        d = lab.h.req("GET", f"/api/artifacts/{r['artifacts'][0]['id']}/download")
        with wave.open(io.BytesIO(d)) as w:
            assert w.getnframes() / w.getframerate() > 0.5
    finally:
        mods.stop_service("media")


@A("A24")
def test_learning_programs_through_cycle(lab, mods):
    """교사가 준 실제 프로그램을 격리 실행으로 검증해 배우고 홀드아웃으로 평가한다."""
    from conftest_int import fake_ctl
    s = lab.spec("파이썬", "파이썬 코딩", objectives=[{"id": "p", "title": "gcd 프로그램", "evaluator": "code:python:gcd"}])
    fake_ctl(mods, script=[{"text": json.dumps({"candidates": [{"kind": "program", "body": {"lang": "python", "implements": "gcd", "source": PY}}]})}])
    j = lab.learn(s, "p")
    assert j["result"]["before"]["accuracy"] == 0 and j["result"]["passed"], j
    assert OBJ and sys.version
