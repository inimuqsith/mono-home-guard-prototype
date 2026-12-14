#!/usr/bin/env bash
# Speak text through Windows SAPI5 (System.Speech) from WSL2.
set -euo pipefail
TEXT="${1:-}"
[ -z "$TEXT" ] && exit 0
export WIN_TTS_TEXT="$TEXT"
export WSLENV="${WSLENV:+$WSLENV:}WIN_TTS_TEXT"
cd /mnt/c
timeout 15 /mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe \
  -NoProfile -NonInteractive \
  -Command 'Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.Rate = 0; $s.Speak($env:WIN_TTS_TEXT)' \
  < /dev/null
