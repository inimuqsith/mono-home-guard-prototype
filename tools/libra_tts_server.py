#!/usr/bin/env python3
"""Libra-TTS sidecar for body-home-guard-prototype: POST /speak {"text","voice","style","lang"} -> synthesize + play.

The model (https://huggingface.co/Ekam/Libra-TTS, Apache-2.0, 16 languages incl. Indonesian)
is loaded once at startup, so each utterance only pays synthesis time.

Install (CPU / ONNX Runtime, Python >= 3.10):
    python3 -m venv .venv-tts && . .venv-tts/bin/activate
    pip install "libra-tts[onnx] @ https://github.com/ekambrar100/Libra-TTS/archive/refs/heads/main.zip"
  NVIDIA GPU: install torch for your CUDA first, then use the `[cuda]` extra instead of `[onnx]`.

Run:
    python3 libra_tts_server.py --port 18090 [--player "paplay {wav}"] [--dry-run]

body-home-guard-prototype config (plugins/home-guard-prototype.toml):
    tts_backend = "http"
    tts_url = "http://127.0.0.1:18090/speak"
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def default_player() -> str:
    for cmd in ("paplay {wav}", "aplay -q {wav}", "ffplay -nodisp -autoexit -loglevel quiet {wav}"):
        if shutil.which(cmd.split()[0]):
            return cmd
    return ""


class Engine:
    def __init__(self, dry_run: bool, player: str) -> None:
        self.dry_run = dry_run
        self.player = player
        self.lock = threading.Lock()
        self.tts = None
        if not dry_run:
            from libra_tts import LibraTTS  # imported lazily so --dry-run needs no model

            t0 = time.time()
            self.tts = LibraTTS()
            print(f"[libra-tts] model ready in {time.time() - t0:.1f}s", file=sys.stderr)

    def speak(self, text: str, voice: str, style: str | None, lang: str) -> dict:
        with self.lock:  # one utterance at a time: the door has one speaker
            if self.dry_run or self.tts is None:
                print(f"[libra-tts dry-run] ({voice}/{style}) {text}", file=sys.stderr)
                return {"ok": True, "dry_run": True}
            kwargs = {"voice": voice}
            if style:
                kwargs["style"] = style
            t0 = time.time()
            try:
                audio = self.tts.synthesize(text, lang=lang, **kwargs)
            except TypeError:
                audio = self.tts.synthesize(text, **kwargs)
            synth_s = time.time() - t0
            with tempfile.TemporaryDirectory() as tmp:
                wav = Path(tmp) / "utt.wav"
                self.tts.save(str(wav), audio)
                if self.player:
                    argv = [a.replace("{wav}", str(wav)) for a in shlex.split(self.player)]
                    subprocess.run(argv, check=False)
            return {"ok": True, "synth_s": round(synth_s, 3)}


def make_handler(engine: Engine):
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, code: int, body: dict) -> None:
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._reply(200, {"ok": True, "dry_run": engine.dry_run, "player": engine.player})
            else:
                self._reply(404, {"ok": False})

        def do_POST(self) -> None:  # noqa: N802
            if self.path != "/speak":
                self._reply(404, {"ok": False})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                req = json.loads(self.rfile.read(length) or b"{}")
                text = str(req.get("text", "")).strip()
                if not text:
                    self._reply(400, {"ok": False, "error": "empty text"})
                    return
                res = engine.speak(
                    text,
                    str(req.get("voice") or "nina"),
                    req.get("style") or None,
                    str(req.get("lang") or "id"),
                )
                self._reply(200, res)
            except Exception as exc:  # report, keep serving
                self._reply(500, {"ok": False, "error": str(exc)})

        def log_message(self, fmt: str, *args) -> None:
            print("[libra-tts] " + fmt % args, file=sys.stderr)

    return Handler


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18090)
    ap.add_argument("--player", default=default_player(), help='e.g. "paplay {wav}"; empty = no playback')
    ap.add_argument("--dry-run", action="store_true", help="do not load the model; just log text")
    args = ap.parse_args()
    engine = Engine(args.dry_run, args.player)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(engine))
    print(f"[libra-tts] listening on http://{args.host}:{args.port}/speak (player: {args.player or 'none'})",
          file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
