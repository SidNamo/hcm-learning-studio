# HCM Learning Studio

[한국어](README.md) | [English](README.en.md)

A self-hosted AI learning and research platform that verifies answers from external LLMs and stores them as facts, rules and executable skills.

## Purpose

LLMs cost money on every call, even for a problem they have already solved, and their reasoning is hard to check. This project treats an LLM's answer only as a candidate. Knowledge is stored only after it passes checks based on inputs and criteria the system creates. Problems within the learned scope are solved without calling an LLM, and the proof is shown with the answer.

## Features

- Specialist models, curricula and automatic learning
- Knowledge verification, model branching and merging, and point-in-time restore
- NVIDIA and OpenAI-compatible LLM providers
- REST, an OpenAI-compatible API and MCP tools
- A code execution sandbox with no network access
- Backup and restore, plus tools for adding and replacing modules

## Tech stack

Python, FastAPI, SQLite, MCP, Docker Compose, nginx, JavaScript

## Status

- [x] Core learning and inference engines with a web UI
- [x] Provider registration, backup and restore, and module replacement
- [x] Unit and integration tests
- [x] Verified under ARM64 emulation

## TODO

- [ ] Evaluate learning quality with real LLM providers
- [ ] Benchmark LLM-only, RAG and hybrid approaches
- [ ] Verify on real ARM64 and GPU hardware
- [ ] Verify continuous operation for more than a day

The [requirements traceability table](docs/TRACEABILITY.md) lists the status of each item. AI coding tools were used during development. The linked documents are in Korean.

## Getting started

You need Docker Engine and Docker Compose. At least 2 CPU cores and 4 GB of memory are recommended. No GPU is required.

```bash
git clone https://github.com/SidNamo/hcm-learning-studio && cd hcm-learning-studio
scripts/install.sh                                # First time only: prepares .env (secret token) and data/. Does not run docker
docker compose up -d                              # The first run takes a few minutes to build images
docker compose exec core hcm admin-token          # Shows the admin token
```

The setup script is optional. Without it, a token is generated automatically in `data/secrets`. **Everything worth keeping is in `./data`**, so it survives deleting containers, images and volumes. **After updating the code**, rebuild with `docker compose up -d --build`. If you use the old `docker-compose` (v1), [run `down` first](docs/OPERATIONS.md#설치와-업데이트).

1. Open `http://<server address>:4000` (or <http://127.0.0.1:4000> on the same computer) and sign in with the token. **By default the service listens on all networks without encryption.** Use it only inside a VPN, and block other access with a firewall or a narrower bind address ([access and security](docs/OPERATIONS.md#다른-기기에서-접속하기)).
2. To use an LLM, open **AI 공급자 → 공급자 추가** (AI providers → Add provider), choose NVIDIA or an OpenAI-compatible server such as Ollama or LM Studio, enter a key or address, test the connection and register it. Keys do not need to go in `.env`. Learned models and the UI work without a provider.
3. In the model list on the same screen, record evidence for models you have confirmed to be free on the provider's official page. Automatic selection and autonomous learning use only models with evidence. Other models can be used only by picking them in a chat and acknowledging that they may cost money.
4. In **전문 모델 → 새 모델** (Specialist models → New model), describe what to learn in natural language.
5. Turn on global automatic learning in **학습 현황** (Learning status), then start it in the model's **학습** (Learning) tab. Both are off by default.

## Documentation

| Document | Contents |
|---|---|
| [Installation, operation, backup, migration and restore](docs/OPERATIONS.md) | Settings, updates, backups, public access and troubleshooting |
| [API and MCP](docs/API.md) | REST, OpenAI-compatible API and MCP tools |
| [Managing learning models](docs/LEARNING_MODEL_GUIDE.md) | Specialist models, curricula, verification criteria, datasets, branching, merging and restore |
| [Module development](docs/MODULE_GUIDE.md) | Adding learning and execution engines |
| [Security and limits](docs/SECURITY_LIMITS.md) | What is and is not prevented, and technical limits |
| [Verification on real hosts](docs/VERIFY_ON_HOST.md) | Commands for items not verified in the development environment |
| [Requirements traceability](docs/TRACEABILITY.md) | Implementation and verification status of A01 to A38, with evidence |

## Architecture

```text
Browser · MCP · OpenAI clients ─▶ web (nginx, :4000) ─▶ core
core ─▶ llm-nvidia ─▶ registered AI providers (the only external connection)
core ─▶ learning-hcm-1-0 / 1-1 (stateless inference and learning)
core ─▶ engines-cpu (OpenCV, FFmpeg)
core ─▶ SQLite and blobs (single writer)
core ─▶ sandbox (Unix socket, no network)
learning-worker ◀─ job lease from core
```

`HCM/` contains the design specification. For development, see `python scripts/dev_stack.py --help`. For testing, see `docs/VERIFY_ON_HOST.md`.
