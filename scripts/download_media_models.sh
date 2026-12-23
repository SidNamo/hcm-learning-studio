#!/usr/bin/env bash
# 음성 엔진 가중치를 내려받는다(승인 명령). 크기와 라이선스를 보여 주고 확인을 받는다.
#   scripts/download_media_models.sh whisper [base|small|…]
#   scripts/download_media_models.sh piper <음성 파일 URL 의 앞부분, 예: en/en_US/lessac/medium/en_US-lessac-medium>
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib.sh
d="$(mktemp -d)"; trap 'rm -rf "$d"' EXIT
ask() { read -r -p "$1 계속할까요? (yes 입력) " a; [ "$a" = yes ] || { echo "취소했습니다"; exit 1; }; }
get() { mkdir -p "$(dirname "$2")"; curl -fL --proto '=https' --retry 3 -o "$2.part" "$1"; mv "$2.part" "$2"; chmod 644 "$2"; sha256sum "$2"; }
case "${1:-}" in
  whisper) m="${2:-base}"; [[ "$m" =~ ^[a-z0-9._-]+$ ]] || exit 1
    ask "Whisper $m (MIT, Hugging Face ggerganov/whisper.cpp, base 약 150MB)."
    get "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-$m.bin" "$d/whisper/ggml-$m.bin";;
  piper) v="${2:?음성 경로가 필요합니다}"; [[ "$v" =~ ^[A-Za-z0-9_/.-]+$ ]] || exit 1
    ask "Piper 음성 $v (음성마다 라이선스가 다릅니다. 같은 폴더의 MODEL_CARD 를 확인하세요)."
    for e in onnx onnx.json; do get "https://huggingface.co/rhasspy/piper-voices/resolve/main/$v.$e" "$d/piper/$(basename "$v").$e"; done;;
  *) sed -n 2,5p "$0"; exit 1;;
esac
chmod -R a+rX "$d"
# 내려받은 파일을 data/media-models 에 넣는다
tar -C "$d" -cf - . | dc run --rm -T --no-deps init tar -C /data/media-models --no-same-owner -xf -
dc --profile media restart media 2>/dev/null || true
echo "웹의 엔진 화면에서 '검사' 를 누르면 사용 가능 여부가 바뀝니다"
