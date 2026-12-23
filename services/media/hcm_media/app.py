import base64
import io
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import time
import wave

from fastapi import File, Form, UploadFile

from hcm_common import INTERFACE_VERSION
from hcm_common.errors import HcmError
from hcm_common.svc import make_app

from . import VERSION

app = make_app("media", VERSION)
MODELS = pathlib.Path(os.environ.get("HCM_MEDIA_MODELS", "/models"))
_whisper, _voices, started = {}, {}, time.time()


def whisper_file():
    return next(iter(sorted((MODELS / "whisper").glob("ggml-*.bin"))), None)


def voices():
    return {p.name[:-5]: p for p in sorted((MODELS / "piper").glob("*.onnx")) if p.with_name(p.name + ".json").exists()}


def espeak():
    return shutil.which(os.environ.get("HCM_ESPEAK", "espeak-ng"))


def wav_info(data):
    try:
        with wave.open(io.BytesIO(data)) as w:
            return {"rate": w.getframerate(), "channels": w.getnchannels(), "seconds": round(w.getnframes() / w.getframerate(), 3)}
    except (wave.Error, EOFError, ZeroDivisionError):
        raise HcmError("bad_audio", "WAV(PCM) 로 해석할 수 없습니다", 422)


def speak_espeak(text, voice="ko", speed=160):
    if not voice.replace("-", "").replace("+", "").isalnum():
        raise HcmError("bad_request", "음성 이름이 올바르지 않습니다")
    r = subprocess.run([espeak(), "-v", voice, "-s", str(int(speed)), "--stdin", "--stdout"], input=text.encode(), capture_output=True, timeout=60)
    if r.returncode or len(r.stdout) < 100:
        raise HcmError("engine_error", f"합성 실패: {r.stderr.decode(errors='replace')[:200]}", 502)
    # 파이프로 받은 WAV 는 길이 칸이 비어 있어 다시 쓴다
    with wave.open(io.BytesIO(r.stdout)) as w:
        p, fr = w.getparams(), w.readframes(1 << 30)
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(p.nchannels), w.setsampwidth(p.sampwidth), w.setframerate(p.framerate), w.writeframes(fr)
    return b.getvalue()


def speak_piper(text, voice):
    from piper import PiperVoice
    v = voices()
    voice = voice or next(iter(v), None)
    if voice not in v:
        raise HcmError("no_voice", f"설치된 음성이 아닙니다: {voice}. 설치됨: {', '.join(v)}", 404)
    if voice not in _voices:
        _voices[voice] = PiperVoice.load(str(v[voice]))
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        _voices[voice].synthesize_wav(text, w)
    return b.getvalue()


def transcribe(data, lang):
    from pywhispercpp.model import Model
    f = whisper_file()
    if str(f) not in _whisper:
        _whisper[str(f)] = Model(str(f), print_progress=False, print_realtime=False, n_threads=max(1, (os.cpu_count() or 2) - 1))
    with tempfile.TemporaryDirectory() as d:
        a, b = os.path.join(d, "a.wav"), os.path.join(d, "b.wav")
        open(a, "wb").write(data)
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-protocol_whitelist", "file", "-i", a, "-ar", "16000", "-ac", "1", b], capture_output=True, timeout=300)
        if r.returncode:
            raise HcmError("bad_audio", "음성을 변환할 수 없습니다", 422)
        seg = _whisper[str(f)].transcribe(b, language=lang or "auto")
    return {"text": " ".join(s.text.strip() for s in seg).strip(), "segments": [{"start": s.t0 / 100, "end": s.t1 / 100, "text": s.text} for s in seg], "model": f.name}


def status():
    w, v = whisper_file(), voices()
    out = {"stt.transcribe": {"available": bool(w) and bool(shutil.which("ffmpeg")), "reason": None if w else "가중치 없음: scripts/download_media_models.sh whisper 로 받으세요"}, "tts.piper": {"available": bool(v), "reason": None if v else "음성 없음: scripts/download_media_models.sh piper 로 받으세요", "voices": list(v)}}
    try:
        ok = bool(espeak()) and wav_info(speak_espeak("시험", "ko"))["seconds"] > 0
        out["tts.espeak"] = {"available": ok, "reason": None if ok else "espeak-ng 이 없습니다"}
    except (HcmError, OSError, subprocess.TimeoutExpired, TypeError) as e:
        out["tts.espeak"] = {"available": False, "reason": str(e)[:200] if espeak() else "espeak-ng 이 없습니다"}
    return out


@app.get("/health")
def health():
    return {"status": "ok", "module": "media", "version": VERSION, "interface_version": INTERFACE_VERSION, "uptime": round(time.time() - started, 1)}


@app.get("/capabilities")
def capabilities():
    s = status()
    return {"capabilities": [k for k, v in s.items() if v["available"]], "operations": s, "devices": ["cpu"], "cost": "무료(로컬)"}


@app.post("/validate_input")
def validate_input(op: str = Form(), file: UploadFile | None = File(None), params: str = Form("{}")):
    if op == "stt.transcribe":
        if file is None:
            raise HcmError("bad_request", "음성 파일이 필요합니다")
        return {"ok": True, **wav_info(file.file.read())}
    t = json.loads(params).get("text") or ""
    if not 0 < len(t) <= 5000:
        raise HcmError("bad_request", "text 는 1~5,000자여야 합니다")
    return {"ok": True}


@app.post("/execute")
def execute(op: str = Form(), params: str = Form("{}"), file: UploadFile | None = File(None)):
    s = status().get(op)
    if not s:
        raise HcmError("unsupported", f"지원하지 않는 작업: {op}", 422)
    if not s["available"]:
        raise HcmError("engine_unavailable", s["reason"], 409)
    validate_input(op, file, params)
    p, t0 = json.loads(params), time.monotonic()
    if op == "stt.transcribe":
        file.file.seek(0)
        r, arts = transcribe(file.file.read(), p.get("language")), []
    else:
        d = speak_espeak(p["text"], p.get("voice") or "ko", p.get("speed", 160)) if op == "tts.espeak" else speak_piper(p["text"], p.get("voice"))
        r, arts = {**wav_info(d), "voice": p.get("voice")}, [{"name": "speech.wav", "mime": "audio/wav", "data": base64.b64encode(d).decode()}]
    return {"result": r, "artifacts": arts, "ms": round((time.monotonic() - t0) * 1000, 1), "device": "cpu", "engine": op, "version": VERSION}


def edit_rate(a, b):
    """편집 거리 / 기준 길이."""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1] / len(a) if a else float(bool(b))


@app.post("/evaluate")
def evaluate(req: dict):
    """STT 채점: WER(단어)·CER(문자). 발음·자연스러움은 사람 평가가 필요해 점수를 내지 않는다."""
    ref, hyp = req["reference"], req["hypothesis"]
    return {"wer": round(edit_rate(ref.split(), hyp.split()), 4), "cer": round(edit_rate(list(ref.replace(" ", "")), list(hyp.replace(" ", ""))), 4), "naturalness": None, "note": "자연스러움은 사람 평가가 필요합니다"}
