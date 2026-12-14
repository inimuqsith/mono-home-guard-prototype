#!/usr/bin/env bash
# Single-command runner for Rumah Guard (Voice Call Sidecar + MonoHarness).
# Usage:
#   rumah-guard          # start voice sidecar (Whisper GPU + Piper ID) + monoharness serve
#   rumah-guard --fresh  # also reset hot.db and plugin idempotency cache before starting
set -euo pipefail

ROOT="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
MONOHARNESS_BIN="${MONOHARNESS_BIN:-${ROOT}/../MonoHarness/target/debug/monoharness}"
if [[ ! -x "$MONOHARNESS_BIN" ]]; then
  MONOHARNESS_BIN="monoharness"
fi
ENV_FILE="${GEMINI_ENV_FILE:-${ROOT}/.env}"
DATA_DIR="${HOME}/.local/share/monoharness"
FRESH=0

for arg in "$@"; do
  case "$arg" in
    --fresh) FRESH=1 ;;
    -h|--help)
      echo "Usage: rumah-guard [--fresh]"
      echo "  --fresh  Clear hot.db and plugin idempotency cache before starting"
      exit 0
      ;;
  esac
done

if [[ -z "${GEMINI_API_KEY:-}" && -f "$ENV_FILE" ]]; then
  export GEMINI_API_KEY="$(grep '^GEMINI_API_KEY=' "$ENV_FILE" | cut -d= -f2- | tr -d '\r"')"
fi

if [[ "$FRESH" -eq 1 ]]; then
  rm -f "$DATA_DIR/hot.db" "$DATA_DIR/hot.db-wal" "$DATA_DIR/hot.db-shm"
  rm -f "$DATA_DIR"/plugins/*/waist2_body_state.json
fi

export LD_LIBRARY_PATH="${ROOT}/.venv-tts/lib/python3.12/site-packages/nvidia/cublas/lib:${ROOT}/.venv-tts/lib/python3.12/site-packages/nvidia/cuda_nvrtc/lib:${LD_LIBRARY_PATH:-}"

VOICE_PID=""
cleanup() {
  echo ""
  echo "[rumah-guard] Stopping services..."
  if [[ -n "$VOICE_PID" ]] && kill -0 "$VOICE_PID" 2>/dev/null; then
    kill "$VOICE_PID" 2>/dev/null || true
    wait "$VOICE_PID" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

echo "[rumah-guard] Starting Voice Call Sidecar (http://127.0.0.1:18090/)..."
(
  cd "$ROOT"
  exec .venv-tts/bin/python -u tools/realtime_voice_sidecar.py \
    --port 18090 \
    --whisper-model large-v3-turbo \
    --piper-model models/piper/id_ID-news_tts-medium.onnx \
    --silence-ms 900
) &
VOICE_PID=$!

sleep 2
echo "[rumah-guard] Starting MonoHarness (WhatsApp + Rumah Guard)..."
"$MONOHARNESS_BIN" serve
