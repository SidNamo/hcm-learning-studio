# 베이스 이미지

2026-12-23 에 레지스트리에서 직접 읽은 값입니다(`python3 scripts/images_doc.py`, x86_64).

| 이미지 | 쓰는 곳 | digest(다중 아키텍처 색인) | 제공 플랫폼 |
|---|---|---|---|
| `python:3.12-slim-bookworm` | Core·worker·모듈·엔진 | `sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2` | linux/amd64, linux/arm64 |
| `nginx:1.28-alpine` | web | `sha256:a8b39bd9cf0f83869a2162827a0caf6137ddf759d50a171451b335cecc87d236` | linux/amd64, linux/arm64 |
| `node:22-bookworm-slim` | sandbox-node(profile code) | `sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e` | linux/amd64, linux/arm64 |
| `eclipse-temurin:21-jdk` | sandbox-java(profile code) | `sha256:a23dfdaf46f0fed2a5332565fe504fc02cfe0149ca68f6a58722ab96020cf68d` | linux/amd64, linux/arm64 |
| `mcr.microsoft.com/dotnet/sdk:8.0-bookworm-slim` | sandbox-csharp(profile code) | `sha256:1b955f179b02df4f0eb5fadedaa898cbe44d620a64aab52eec72c8e91d1355b5` | linux/amd64, linux/arm64 |

태그는 계속 갱신됩니다. 똑같은 이미지로 고정하려면 빌드 인자로 digest 를 지정하세요.

```bash
docker compose build --build-arg PYTHON_IMAGE=python@sha256:…
```

Python 패키지는 각 폴더의 `requirements.lock` 에 해시까지 고정돼 있고, `scripts/lock.sh` 로 다시 만듭니다.
