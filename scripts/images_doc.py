#!/usr/bin/env python3
"""빌드에 쓴 베이스 이미지의 digest 를 docker 에서 읽어 docs/IMAGES.md 에 적는다. 확인하지 못한 값은 적지 않는다."""
import json
import pathlib
import platform
import subprocess
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
IMAGES = {"python:3.12-slim-bookworm": "Core·worker·모듈·엔진", "nginx:1.28-alpine": "web", "node:22-bookworm-slim": "sandbox-node(profile code)", "eclipse-temurin:21-jdk": "sandbox-java(profile code)", "mcr.microsoft.com/dotnet/sdk:8.0-bookworm-slim": "sandbox-csharp(profile code)"}
rows = []
for i, use in IMAGES.items():
    r = subprocess.run(["docker", "buildx", "imagetools", "inspect", i, "--format", "{{json .Manifest}}"], capture_output=True, text=True)
    if r.returncode:
        rows.append(f"| `{i}` | {use} | 확인하지 못함 | |")
        continue
    m = json.loads(r.stdout)
    plats = sorted({f"{x['platform']['os']}/{x['platform']['architecture']}" for x in m.get("manifests", []) if x.get("platform", {}).get("os") == "linux"} & {"linux/amd64", "linux/arm64"})
    rows.append(f"| `{i}` | {use} | `{m['digest']}` | {', '.join(plats)} |")
(ROOT / "docs/IMAGES.md").write_text(f"""# 베이스 이미지

{time.strftime('%Y-%m-%d', time.gmtime())} 에 레지스트리에서 직접 읽은 값입니다(`python3 scripts/images_doc.py`, {platform.machine()}).

| 이미지 | 쓰는 곳 | digest(다중 아키텍처 색인) | 제공 플랫폼 |
|---|---|---|---|
{chr(10).join(rows)}

태그는 계속 갱신됩니다. 똑같은 이미지로 고정하려면 빌드 인자로 digest 를 지정하세요.

```bash
docker compose build --build-arg PYTHON_IMAGE=python@sha256:…
```

Python 패키지는 각 폴더의 `requirements.lock` 에 해시까지 고정돼 있고, `scripts/lock.sh` 로 다시 만듭니다.
""")
print("\n".join(rows))
