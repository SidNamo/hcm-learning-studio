#!/usr/bin/env bash
# requirements.in -> 해시 포함 requirements.lock (AMD64/ARM64 공통, Python 3.12)
set -euo pipefail
cd "$(dirname "$0")/.."
find services modules tests -name requirements.in | sort | while read -r f; do
  uv pip compile --quiet --universal --python-version 3.12 --generate-hashes --no-header "$f" -o "${f%.in}.lock"
  echo "잠금: ${f%.in}.lock"
done
