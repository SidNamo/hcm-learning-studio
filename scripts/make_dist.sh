#!/usr/bin/env bash
# 배포 ZIP 을 만든다: dist/hcm-studio-<버전>.zip (+ .sha256). git 이 추적하는 파일만 넣으므로 .env·data·key·backup 은 들어가지 않는다.
set -euo pipefail
cd "$(dirname "$0")/.."
v="$(python3 -c 'import re;print(re.search(r"\"(.+?)\"", open("services/core/hcm_core/__init__.py").read())[1])')"
[ -z "$(git status --porcelain -- . ':!dist')" ] || { echo "커밋하지 않은 변경이 있습니다. 먼저 커밋하세요"; git status --short -- . ':!dist'; exit 1; }
mkdir -p dist
python3 - "$v" <<'P'
import hashlib, pathlib, re, stat, subprocess, sys, zipfile
v = sys.argv[1]
top, out = f"hcm-studio-{v}", pathlib.Path(f"dist/hcm-studio-{v}.zip")
files = [f for f in subprocess.run(["git", "ls-files", "-z"], capture_output=True, check=True).stdout.decode().split("\0") if f and not f.startswith("dist/")]
bad = [f for f in files if re.search(r"(^|/)(\.env|data|key|backup)(/|$)", f) or f.endswith((".db", ".sqlite3", ".pem"))]
assert not bad, f"넣으면 안 되는 파일: {bad}"
pat = re.compile(rb"nvapi-[A-Za-z0-9_\-]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----\n|gh[pousr]_[A-Za-z0-9]{36}")
rev = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
when = subprocess.run(["git", "log", "-1", "--format=%cd", "--date=format:%Y %m %d %H %M %S"], capture_output=True, text=True, check=True).stdout.split()
t = tuple(map(int, when))
need = ["docker-compose.yml", ".env.example", "README.md", "scripts/install.sh", "services/web/static/index.html", "services/core/hcm_core/mcp_server.py", "docs/API.md", "docs/MODULE_GUIDE.md", "docs/LEARNING_MODEL_GUIDE.md", "docs/TRACEABILITY.md", "docs/SECURITY_LIMITS.md", "docs/OPERATIONS.md", "benchmarks/run.py", "services/core/requirements.lock"]
assert not set(need) - set(files), set(need) - set(files)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    def put(n, d, mode=0o644):
        i = zipfile.ZipInfo(f"{top}/{n}", t)
        i.compress_type, i.external_attr = zipfile.ZIP_DEFLATED, (stat.S_IFREG | mode) << 16
        z.writestr(i, d)
    for f in sorted(files):
        d = pathlib.Path(f).read_bytes()
        assert not pat.search(d), f"비밀로 보이는 내용: {f}"
        put(f, d, 0o755 if pathlib.Path(f).stat().st_mode & 0o111 else 0o644)
    put("BUILD_INFO.txt", f"version {v}\nsource commit {rev}\n")
h = hashlib.sha256(out.read_bytes()).hexdigest()
pathlib.Path(f"{out}.sha256").write_text(f"{h}  {out.name}\n")
print(f"{out} ({out.stat().st_size:,} 바이트, 파일 {len(files) + 1}개)\nsha256 {h}\n원본 커밋 {rev}")
P
