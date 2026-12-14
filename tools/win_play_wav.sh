#!/usr/bin/env bash
# Play a WAV file through Windows Media.SoundPlayer from WSL2.
set -euo pipefail
WAV_LINUX="${1:-}"
[ -z "$WAV_LINUX" ] && exit 0
[ ! -f "$WAV_LINUX" ] && exit 1
WAV_WIN="$(wslpath -w "$WAV_LINUX")"
export WIN_WAV_PATH="$WAV_WIN"
export WSLENV="${WSLENV:+$WSLENV:}WIN_WAV_PATH"
cd /mnt/c
timeout 30 /mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe \
  -NoProfile -NonInteractive \
  -Command '(New-Object Media.SoundPlayer $env:WIN_WAV_PATH).PlaySync()' \
  < /dev/null
