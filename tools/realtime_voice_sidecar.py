#!/usr/bin/env python3
"""Mono Live — Real-Time Full-Duplex Voice Call Sidecar for body-home-guard-prototype.

Architecture (aligned with Voice Agent Framework principles):
  - Transport: Local WebSocket + Browser WebRTC AEC/NS/AGC (`http://127.0.0.1:18090/`)
    so Windows Firefox/Chrome/Edge handles Acoustic Echo Cancellation, Noise
    Suppression, Auto Gain Control, and smooth native WASAPI playback with zero
    WSLg PulseAudio stuttering.
  - VAD: Streaming stateful Silero VAD v6 ONNX (`silero_vad_v6.onnx` bundled in
    faster-whisper, <0.5ms/frame, zero PyTorch dependency).
  - Interruption (Barge-in): Instant playback abort in browser + `/barge_in` to
    `body-home-guard-prototype` without cancelling in-flight MonoHarness tools.
  - STT: faster-whisper (`base`, `language="id"`, CPU `int8`) with anti-hallucination
    filtering, forwarding transcripts to the visitor console (`127.0.0.1:7878`).
  - TTS: `edge-tts` (`id-ID-GadisNeural`) played in browser WebAudio OR instant
    0ms Browser SpeechSynthesis (selectable in UI), with Windows `ffplay.exe`
    fallback when no browser tab is open.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import ctypes
import glob
import io
import json
import os
import socket
import subprocess
import sys
import time
import wave
from pathlib import Path
from typing import Any

import aiohttp
import edge_tts
import numpy as np
from aiohttp import WSMsgType, web
from faster_whisper import WhisperModel
from faster_whisper.vad import get_vad_model

try:
    from piper_tts.voice import PiperVoice
except ImportError:
    from piper.voice import PiperVoice

SAMPLE_RATE = 16000
SILERO_CHUNK = 512      # 32 ms at 16 kHz
SILERO_CTX = 64

INDONESIAN_STT_PROMPT = (
    "Halo, permisi, selamat pagi, selamat siang, selamat sore, assalamualaikum. "
    "Nama saya Budi, Puti, Muqsith, Andi. Keperluan saya mau antar paket, "
    "bertamu, ketemu pemilik rumah, ngajak mancing, mau ambil barang."
)


def _preload_cuda_libs() -> None:
    """Preload pip-installed NVIDIA cuBLAS libraries so CTranslate2 finds CUDA without LD_LIBRARY_PATH."""
    venv_root = Path(sys.executable).resolve().parent.parent
    patterns = [
        str(venv_root / "lib" / "python*" / "site-packages" / "nvidia" / "cublas" / "lib" / "libcublas*.so.12"),
        str(venv_root / "lib" / "python*" / "site-packages" / "nvidia" / "cudnn" / "lib" / "libcudnn*.so.9"),
    ]
    for pat in patterns:
        for so_path in sorted(glob.glob(pat)):
            try:
                ctypes.CDLL(so_path, mode=ctypes.RTLD_GLOBAL)
            except OSError:
                pass
WIN_FFPLAY = "/mnt/c/ProgramData/chocolatey/bin/ffplay.exe"

HALLUCINATION_PHRASES = {
    "terima kasih telah menonton",
    "terima kasih sudah menonton",
    "jangan lupa subscribe",
    "like, comment, and subscribe",
    "thank you for watching",
    "subtitle oleh",
}

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Mono Live — Rumah Guard Voice Call</title>
<style>
  :root { --bg:#0b1020; --card:#141b33; --muted:#8fa0c9; --text:#eef3ff; --green:#22c55e; --amber:#f59e0b; --blue:#38bdf8; --red:#ef4444; }
  * { box-sizing:border-box; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  body { margin:0; background:var(--bg); color:var(--text); min-height:100vh; display:flex; align-items:center; justify-content:center; padding:16px; }
  .card { width:100%; max-width:560px; background:var(--card); border:1px solid #243055; border-radius:18px; padding:22px; box-shadow:0 20px 50px rgba(0,0,0,.45); }
  h1 { margin:0 0 4px; font-size:20px; }
  .sub { color:var(--muted); font-size:13px; margin-bottom:16px; }
  .orb-wrap { display:flex; align-items:center; gap:16px; background:#0f162b; border:1px solid #222e52; border-radius:14px; padding:16px; margin-bottom:14px; }
  .orb { width:54px; height:54px; border-radius:50%; background:#334155; flex:none; transition:all .2s; box-shadow:0 0 0 0 rgba(56,189,248,.4); }
  .orb.listening { background:var(--green); box-shadow:0 0 24px rgba(34,197,94,.55); }
  .orb.thinking { background:var(--amber); box-shadow:0 0 24px rgba(245,158,11,.55); }
  .orb.speaking { background:var(--blue); box-shadow:0 0 24px rgba(56,189,248,.6); }
  .state-title { font-weight:700; font-size:17px; }
  .state-detail { color:var(--muted); font-size:12px; margin-top:3px; }
  .meter { height:6px; background:#1e293b; border-radius:99px; overflow:hidden; margin-top:8px; }
  .meter > div { height:100%; width:0%; background:var(--green); transition:width 60ms linear; }
  .row { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; }
  button, select, input { border-radius:10px; border:1px solid #2c3b68; background:#192342; color:var(--text); padding:9px 13px; font-size:13px; }
  button { cursor:pointer; font-weight:600; }
  button.primary { background:#2563eb; border-color:#3b82f6; }
  button.danger { background:#991b1b; border-color:#dc2626; }
  button:disabled { opacity:.45; cursor:not-allowed; }
  .log { height:230px; overflow-y:auto; background:#0a0f1f; border:1px solid #222e52; border-radius:12px; padding:12px; font-size:13px; line-height:1.45; }
  .msg { margin-bottom:8px; }
  .msg.visitor { color:#86efac; }
  .msg.mono { color:#7dd3fc; }
  .msg.sys { color:#94a3b8; font-size:12px; }
  .send-row { display:flex; gap:8px; margin-top:10px; }
  .send-row input { flex:1; }
</style>
</head>
<body>
<div class="card">
  <h1>Mono Live — Rumah Guard</h1>
  <div class="sub">Full-Duplex WebRTC AEC · Silero VAD v6 · Faster-Whisper · Instant Barge-In</div>

  <div class="orb-wrap">
    <div id="orb" class="orb"></div>
    <div style="flex:1">
      <div id="stateTitle" class="state-title">Siap Memulai Call</div>
      <div id="stateDetail" class="state-detail">Klik "Mulai Call" agar browser mengaktifkan Mic dengan Echo Cancellation (AEC).</div>
      <div class="meter"><div id="meterBar"></div></div>
    </div>
  </div>

  <div class="row">
    <button id="btnStart" class="primary">Mulai Call (Mic + Speaker)</button>
    <button id="btnStop" disabled>Akhiri</button>
    <select id="ttsMode" title="Mode TTS">
      <option value="piper">Piper Lokal ID (~180ms)</option>
      <option value="gemini">Gemini Neural TTS (id)</option>
      <option value="edge">Edge Neural (id-ID-Gadis)</option>
      <option value="browser">Browser Instant (0ms)</option>
    </select>
    <select id="sttMode" title="Mode STT">
      <option value="whisper">Whisper Turbo GPU (Lokal)</option>
      <option value="gemini">Gemini 3.5 Flash Lite STT</option>
    </select>
  </div>

  <div id="log" class="log"></div>

  <form id="textForm" class="send-row">
    <input id="textInput" placeholder="Atau ketik ucapan tamu di sini..." autocomplete="off" />
    <button type="submit">Kirim</button>
  </form>
</div>

<script>
const orb = document.getElementById('orb');
const stateTitle = document.getElementById('stateTitle');
const stateDetail = document.getElementById('stateDetail');
const meterBar = document.getElementById('meterBar');
const logEl = document.getElementById('log');
const btnStart = document.getElementById('btnStart');
const btnStop = document.getElementById('btnStop');
const ttsModeEl = document.getElementById('ttsMode');
const sttModeEl = document.getElementById('sttMode');
const textForm = document.getElementById('textForm');
const textInput = document.getElementById('textInput');

let ws = null;
let audioCtx = null;
let mediaStream = null;
let processor = null;
let activeSource = null;
let activeEpoch = 0;
let thinkingTimer = null;

function addLog(cls, text) {
  const div = document.createElement('div');
  div.className = 'msg ' + cls;
  div.textContent = `[${new Date().toLocaleTimeString()}] ${text}`;
  logEl.appendChild(div);
  logEl.scrollTop = logEl.scrollHeight;
}

function setUIState(st, detail) {
  orb.className = 'orb ' + st;
  if (thinkingTimer) { clearTimeout(thinkingTimer); thinkingTimer = null; }
  if (st === 'thinking') {
    thinkingTimer = setTimeout(() => setUIState('listening', 'Mono mendengarkan...'), 10000);
  }
  const labels = {
    idle: 'Siap Memulai Call',
    standby: 'Menunggu tamu di depan pintu',
    door_open: 'Pintu Terbuka — Silakan Masuk!',
    listening: 'Mono sedang mendengarkan',
    thinking: 'Mono sedang berpikir...',
    speaking: 'Mono sedang berbicara (langsung bicara untuk menyela)'
  };
  stateTitle.textContent = labels[st] || st;
  if (detail) stateDetail.textContent = detail;
}

function stopPlayback() {
  activeEpoch++;
  if (activeSource) {
    try { activeSource.stop(); } catch (_) {}
    try { activeSource.disconnect(); } catch (_) {}
    activeSource = null;
  }
  if ('speechSynthesis' in window) {
    try { window.speechSynthesis.cancel(); } catch (_) {}
  }
}

async function playMp3Base64(b64, epoch) {
  stopPlayback();
  activeEpoch = epoch;
  if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  if (audioCtx.state === 'suspended') await audioCtx.resume();
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const buf = await audioCtx.decodeAudioData(bytes.buffer.slice(0));
  if (activeEpoch !== epoch) return;
  const src = audioCtx.createBufferSource();
  src.buffer = buf;
  src.connect(audioCtx.destination);
  activeSource = src;
  src.onended = () => {
    if (activeSource === src) activeSource = null;
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'playback_done', epoch }));
    }
  };
  src.start(0);
}

function playBrowserTTS(text, epoch) {
  stopPlayback();
  activeEpoch = epoch;
  if (!('speechSynthesis' in window)) return;
  const u = new SpeechSynthesisUtterance(text);
  u.lang = 'id-ID';
  u.rate = 1.08;
  u.onend = () => {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'playback_done', epoch }));
    }
  };
  window.speechSynthesis.speak(u);
}

function downsampleTo16k(float32, inRate) {
  if (inRate === 16000) {
    const out = new Int16Array(float32.length);
    for (let i = 0; i < float32.length; i++) {
      const s = Math.max(-1, Math.min(1, float32[i]));
      out[i] = s < 0 ? s * 32768 : s * 32767;
    }
    return out;
  }
  const ratio = inRate / 16000;
  const outLen = Math.floor(float32.length / ratio);
  const out = new Int16Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const idx = Math.floor(i * ratio);
    const s = Math.max(-1, Math.min(1, float32[idx]));
    out[i] = s < 0 ? s * 32768 : s * 32767;
  }
  return out;
}

async function startCall() {
  btnStart.disabled = true;
  try {
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1
      }
    });
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') await audioCtx.resume();

    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.binaryType = 'arraybuffer';

    ws.onopen = () => {
      btnStop.disabled = false;
      ws.send(JSON.stringify({ type: 'tts_mode', mode: ttsModeEl.value }));
      ws.send(JSON.stringify({ type: 'stt_mode', mode: sttModeEl.value }));
      setUIState('standby', 'Mic siaga (WebRTC AEC). Mendengarkan otomatis saat sensor HC-SR04 mendeteksi tamu.');
      addLog('sys', 'Call terhubung (WebRTC AEC + Auto-Interrupt + Sensor Gate aktif).');

      const src = audioCtx.createMediaStreamSource(mediaStream);
      processor = audioCtx.createScriptProcessor(2048, 1, 1);
      processor.onaudioprocess = (ev) => {
        if (!ws || ws.readyState !== WebSocket.OPEN) return;
        const inp = ev.inputBuffer.getChannelData(0);
        let sum = 0;
        for (let i = 0; i < inp.length; i++) sum += inp[i] * inp[i];
        const rms = Math.sqrt(sum / inp.length);
        meterBar.style.width = Math.min(100, Math.round(rms * 450)) + '%';
        const pcm16 = downsampleTo16k(inp, audioCtx.sampleRate);
        ws.send(pcm16.buffer);
      };
      src.connect(processor);
      processor.connect(audioCtx.destination);
    };

    ws.onmessage = async (ev) => {
      const msg = JSON.parse(ev.data);
      if (msg.type === 'state') {
        setUIState(msg.state, msg.detail);
      } else if (msg.type === 'transcript') {
        if (msg.role === 'sys') {
          addLog('sys', msg.text);
        } else {
          addLog(msg.role === 'visitor' ? 'visitor' : 'mono',
                 (msg.role === 'visitor' ? 'Tamu: ' : 'Mono: ') + msg.text);
        }
      } else if (msg.type === 'interrupt') {
        stopPlayback();
        addLog('sys', '⚡ Interruption / barge-in — audio dihentikan.');
      } else if (msg.type === 'audio_mp3') {
        await playMp3Base64(msg.b64, msg.epoch);
      } else if (msg.type === 'speak_browser') {
        playBrowserTTS(msg.text, msg.epoch);
      }
    };

    ws.onclose = () => stopCall();
  } catch (err) {
    addLog('sys', 'Gagal buka mic: ' + err);
    btnStart.disabled = false;
  }
}

function stopCall() {
  stopPlayback();
  if (processor) { try { processor.disconnect(); } catch (_) {} processor = null; }
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null; }
  if (ws) { try { ws.close(); } catch (_) {} ws = null; }
  btnStart.disabled = false;
  btnStop.disabled = true;
  meterBar.style.width = '0%';
  setUIState('idle', 'Call diakhiri.');
}

btnStart.onclick = startCall;
btnStop.onclick = stopCall;
ttsModeEl.onchange = () => {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'tts_mode', mode: ttsModeEl.value }));
  }
};
sttModeEl.onchange = () => {
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'stt_mode', mode: sttModeEl.value }));
  }
};
textForm.onsubmit = (e) => {
  e.preventDefault();
  const txt = textInput.value.trim();
  if (!txt) return;
  textInput.value = '';
  if (ws && ws.readyState === WebSocket.OPEN) {
    ws.send(JSON.stringify({ type: 'text', text: txt }));
  } else {
    fetch('/visitor_text', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: txt })
    });
    addLog('visitor', 'Tamu: ' + txt);
  }
};
</script>
</body>
</html>
"""


class ConsoleSender:
    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.sock: socket.socket | None = None

    def send_line(self, line: str) -> None:
        for _ in range(2):
            if self.sock is None:
                try:
                    s = socket.create_connection((self.host, self.port), timeout=2.0)
                    s.settimeout(0.05)
                    try:
                        s.recv(4096)
                    except OSError:
                        pass
                    self.sock = s
                except OSError as err:
                    print(f"[voice] console {self.host}:{self.port} unavailable: {err}", file=sys.stderr, flush=True)
                    return
            try:
                self.sock.sendall((line + "\n").encode("utf-8"))
                return
            except OSError:
                try:
                    self.sock.close()
                except OSError:
                    pass
                self.sock = None


class StreamingSileroVad:
    """Stateful Silero VAD v6 over 512-sample (32ms) chunks using onnxruntime."""

    def __init__(self) -> None:
        self.model = get_vad_model()
        self.reset()

    def reset(self) -> None:
        self.h = np.zeros((1, 1, 128), dtype=np.float32)
        self.c = np.zeros((1, 1, 128), dtype=np.float32)
        self.ctx = np.zeros((1, SILERO_CTX), dtype=np.float32)

    def prob(self, chunk_f32: np.ndarray) -> float:
        x = chunk_f32.reshape(1, SILERO_CHUNK)
        inp = np.concatenate([self.ctx, x], axis=1)
        out, self.h, self.c = self.model.session.run(
            None,
            {"input": inp, "h": self.h, "c": self.c},
        )
        self.ctx = x[:, -SILERO_CTX:]
        return float(np.asarray(out).reshape(-1)[0])


FILLER_ONLY = {
    "um", "umm", "em", "emm", "hm", "hmm", "eh", "ehh", "uh", "uhh", "ah", "ahh", "oh", "ohh",
    "amin", "aamiin", "selamat menikmati",
}

WHISPER_NOISE_PHRASES = {
    "sampai jumpa", "selamat menikmati", "terima kasih", "amin", "aamiin",
    "selamat tinggal", "selamat pagi", "selamat malam",
}

TRAILING_CONNECTORS = (
    "adalah", "yaitu", "untuk", "mau", "ingin", "yang", "dan", "atau",
    "tapi", "tetapi", "karena", "jadi", "itu", "ini", "saya", "nama saya",
    "keperluannya", "keperluan saya", "soal", "tentang", "dengan", "ke", "di",
)


def looks_incomplete(text: str) -> bool:
    cleaned = text.lower().strip(".,!? ")
    if not cleaned:
        return False
    for tail in TRAILING_CONNECTORS:
        if cleaned == tail or cleaned.endswith(" " + tail):
            return True
    return False


class VoiceHub:
    def __init__(
        self,
        voice: str,
        rate: str,
        console: ConsoleSender,
        gemini_key: str,
        stt_model: str,
        silence_ms: int,
        piper_voice: PiperVoice | None = None,
        whisper_model: WhisperModel | None = None,
    ) -> None:
        self.voice = voice
        self.rate = rate
        self.console = console
        self.gemini_key = gemini_key
        self.stt_model = stt_model
        self.silence_ms = silence_ms
        self.piper_voice = piper_voice
        self.whisper_model = whisper_model
        self.clients: set[web.WebSocketResponse] = set()
        self.tts_mode = "piper" if piper_voice is not None else "browser"
        self.stt_mode = "whisper" if whisper_model is not None else "gemini"
        self.visitor_present = False
        self.door_open_ui = False
        self.epoch = 0
        self.speaking = False
        self.last_lcd_state: str | None = None
        self.fallback_proc: subprocess.Popen[bytes] | None = None
        self.recent_texts: collections.deque[tuple[float, str]] = collections.deque(maxlen=6)

    def is_self_echo(self, text: str) -> bool:
        now = time.time()
        words = set(text.lower().split())
        if len(words) < 2:
            return False
        for ts, spoken in self.recent_texts:
            if now - ts > 15.0:
                continue
            sp_words = set(spoken.lower().split())
            if sp_words and len(words & sp_words) / len(words) >= 0.6:
                return True
        return False

    async def broadcast(self, payload: dict[str, Any]) -> None:
        if payload.get("type") == "state":
            st = payload.get("state")
            if st and st != self.last_lcd_state:
                self.last_lcd_state = st
                lcd_map = {
                    "standby": "Rumah Guard|Menunggu tamu...",
                    "listening": "Status: Mono|Listening...",
                    "thinking": "Status: Mono|Reasoning...",
                    "speaking": "Status: Mono|Speaking...",
                    "door_open": "Pintu Terbuka|Silakan Masuk!",
                }
                if st in lcd_map:
                    self.console.send_line(f"/lcd {lcd_map[st]}")
        dead: list[web.WebSocketResponse] = []
        raw = json.dumps(payload)
        for ws in list(self.clients):
            try:
                await ws.send_str(raw)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def interrupt(self, notify_console: bool = True) -> None:
        self.epoch += 1
        self.speaking = False
        if self.fallback_proc is not None and self.fallback_proc.poll() is None:
            try:
                self.fallback_proc.kill()
            except OSError:
                pass
            self.fallback_proc = None
        await self.broadcast({"type": "interrupt"})
        await self.broadcast({"type": "state", "state": "listening", "detail": "Disela — Mono mendengarkan Anda."})
        if notify_console:
            self.console.send_line("/barge_in")

    async def set_presence(
        self,
        present: bool,
        ui_state: str | None = None,
        detail: str | None = None,
    ) -> dict[str, Any]:
        changed = (self.visitor_present != present)
        self.visitor_present = present
        self.door_open_ui = (ui_state == "door_open")
        print(f"[voice-presence] visitor_present={present} ui_state={ui_state}", file=sys.stderr, flush=True)
        if present:
            await self.broadcast({
                "type": "state",
                "state": "listening",
                "detail": detail or "Tamu terdeteksi di depan pintu — Mono mendengarkan.",
            })
            if changed:
                await self.broadcast({"type": "transcript", "role": "sys", "text": "Sensor pintu: tamu terdeteksi (mic aktif)."})
        elif ui_state == "door_open":
            await self.broadcast({
                "type": "state",
                "state": "door_open",
                "detail": detail or "Pintu terbuka — silakan masuk!",
            })
            await self.broadcast({"type": "transcript", "role": "sys", "text": "Pintu dibuka oleh pemilik rumah — silakan masuk!"})
        else:
            if not self.speaking:
                await self.broadcast({
                    "type": "state",
                    "state": "standby",
                    "detail": detail or "Sesi selesai / tidak ada tamu — mic standby menunggu sensor HC-SR04.",
                })
            if changed:
                await self.broadcast({"type": "transcript", "role": "sys", "text": "Sensor pintu: sesi dikunci / tamu pergi (mic standby)."})
        return {"ok": True, "present": present, "state": ui_state}

    async def speak(self, text: str) -> dict[str, Any]:
        self.epoch += 1
        my_epoch = self.epoch
        self.recent_texts.append((time.time(), text))
        if self.fallback_proc is not None and self.fallback_proc.poll() is None:
            try:
                self.fallback_proc.kill()
            except OSError:
                pass
            self.fallback_proc = None

        await self.broadcast({"type": "transcript", "role": "mono", "text": text})
        await self.broadcast({"type": "state", "state": "speaking", "detail": text[:80]})

        if self.tts_mode == "piper" and self.piper_voice is not None:
            asyncio.create_task(self._synth_piper_and_send(text, my_epoch))
            return {"ok": True, "mode": "piper"}

        if self.clients and self.tts_mode == "browser":
            self.speaking = True
            await self.broadcast({"type": "speak_browser", "text": text, "epoch": my_epoch})
            return {"ok": True, "mode": "browser"}

        if self.tts_mode == "gemini":
            asyncio.create_task(self._synth_gemini_and_send(text, my_epoch))
            return {"ok": True, "mode": "gemini_tts"}

        asyncio.create_task(self._synth_and_send(text, my_epoch))
        return {"ok": True, "mode": "edge_stream" if self.clients else "win_ffplay"}

    def _piper_synth_wav(self, text: str) -> bytes:
        assert self.piper_voice is not None
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            self.piper_voice.synthesize_wav(text, wf)
        return buf.getvalue()

    async def _synth_piper_and_send(self, text: str, my_epoch: int) -> None:
        t0 = time.time()
        try:
            wav_bytes = await asyncio.to_thread(self._piper_synth_wav, text)
            if my_epoch != self.epoch or not wav_bytes:
                return
            dt = (time.time() - t0) * 1000.0
            print(f"[voice-tts] piper-id ready in {dt:.0f}ms ({len(wav_bytes)} bytes)", file=sys.stderr, flush=True)
            if self.clients:
                self.speaking = True
                await self.broadcast({
                    "type": "audio_mp3",
                    "b64": base64.b64encode(wav_bytes).decode("ascii"),
                    "epoch": my_epoch,
                })
            else:
                self.speaking = True
                proc = subprocess.Popen(
                    [WIN_FFPLAY, "-nodisp", "-autoexit", "-loglevel", "quiet", "-f", "wav", "-i", "pipe:0"],
                    cwd="/mnt/c",
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.fallback_proc = proc
                assert proc.stdin is not None
                proc.stdin.write(wav_bytes)
                proc.stdin.close()
                await asyncio.to_thread(proc.wait)
                if my_epoch == self.epoch:
                    self.speaking = False
        except Exception as err:
            print(f"[voice-tts] piper error: {err}", file=sys.stderr, flush=True)
            if self.clients and my_epoch == self.epoch:
                self.speaking = True
                await self.broadcast({"type": "speak_browser", "text": text, "epoch": my_epoch})
            elif my_epoch == self.epoch:
                self.speaking = False

    async def _synth_gemini_and_send(self, text: str, my_epoch: int) -> None:
        t0 = time.time()
        url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-3.8-flash-lite-tts:generateContent?key={self.gemini_key}"
        payload = {
            "contents": [{"parts": [{"text": text}]}],
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "Kore"}}},
            },
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                    if my_epoch != self.epoch:
                        return
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}")
                    data = await resp.json()
                    b64 = data["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
                    print(f"[voice-tts] gemini-3.8-flash-lite-tts ready in {time.time() - t0:.2f}s", file=sys.stderr, flush=True)
                    if self.clients:
                        self.speaking = True
                        await self.broadcast({"type": "audio_mp3", "b64": b64, "epoch": my_epoch})
        except Exception as err:
            print(f"[voice-tts] gemini-tts error: {err}", file=sys.stderr, flush=True)
            if self.clients and my_epoch == self.epoch:
                self.speaking = True
                await self.broadcast({"type": "speak_browser", "text": text, "epoch": my_epoch})

    async def _synth_and_send(self, text: str, my_epoch: int) -> None:
        t0 = time.time()
        try:
            comm = edge_tts.Communicate(text, self.voice, rate=self.rate)
            chunks: list[bytes] = []
            async for chunk in comm.stream():
                if my_epoch != self.epoch:
                    return
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            if my_epoch != self.epoch or not chunks:
                return
            mp3_bytes = b"".join(chunks)
            dt = time.time() - t0
            print(f"[voice-tts] edge-tts ready in {dt:.2f}s ({len(mp3_bytes)} bytes)", file=sys.stderr, flush=True)

            if self.clients:
                self.speaking = True
                await self.broadcast({
                    "type": "audio_mp3",
                    "b64": base64.b64encode(mp3_bytes).decode("ascii"),
                    "epoch": my_epoch,
                })
            else:
                # Fallback to native Windows ffplay.exe when no browser call page is open.
                self.speaking = True
                proc = subprocess.Popen(
                    [WIN_FFPLAY, "-nodisp", "-autoexit", "-loglevel", "quiet", "-f", "mp3", "-i", "pipe:0"],
                    cwd="/mnt/c",
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.fallback_proc = proc
                assert proc.stdin is not None
                proc.stdin.write(mp3_bytes)
                proc.stdin.close()
                await asyncio.to_thread(proc.wait)
                if my_epoch == self.epoch:
                    self.speaking = False
        except Exception as err:
            print(f"[voice-tts] error: {err}", file=sys.stderr, flush=True)
            if self.clients and my_epoch == self.epoch:
                # Fallback to instant browser speechSynthesis if edge-tts fails on hotspot.
                self.speaking = True
                await self.broadcast({"type": "speak_browser", "text": text, "epoch": my_epoch})
            elif my_epoch == self.epoch:
                self.speaking = False

    def _whisper_transcribe_sync(self, audio_f32: np.ndarray) -> str:
        assert self.whisper_model is not None
        dur_s = len(audio_f32) / float(SAMPLE_RATE)
        segments, _info = self.whisper_model.transcribe(
            audio_f32,
            language="id",
            beam_size=1,
            vad_filter=False,
            condition_on_previous_text=False,
            no_speech_threshold=0.50,
            initial_prompt=INDONESIAN_STT_PROMPT,
        )
        parts: list[str] = []
        for seg in segments:
            nsp = getattr(seg, "no_speech_prob", 0.0)
            alp = getattr(seg, "avg_logprob", 0.0)
            if nsp >= 0.45 or alp < -0.75:
                continue
            t = seg.text.strip()
            low = t.lower().strip(".,!? ")
            if low in WHISPER_NOISE_PHRASES and (dur_s < 1.3 or alp < -0.35 or nsp >= 0.25):
                continue
            if t:
                parts.append(t)
        return " ".join(parts).strip()

    async def transcribe_audio(self, audio_f32: np.ndarray) -> str:
        peak = float(np.max(np.abs(audio_f32))) if len(audio_f32) else 0.0
        if peak < 0.02:
            return ""
        if peak < 0.45:
            audio_f32 = np.clip(audio_f32 * (0.65 / peak), -1.0, 1.0)

        if self.stt_mode == "whisper" and self.whisper_model is not None:
            try:
                return await asyncio.to_thread(self._whisper_transcribe_sync, audio_f32)
            except Exception as err:
                print(f"[voice-stt] Whisper GPU error (falling back to Gemini): {err}", file=sys.stderr, flush=True)

        if not self.gemini_key:
            return ""
        pcm16 = (audio_f32 * 32767.0).astype(np.int16).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm16)
        wav_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.stt_model}:generateContent?key={self.gemini_key}"
        payload = {
            "contents": [{
                "parts": [
                    {
                        "text": (
                            "Transkripsikan ucapan bahasa Indonesia dalam audio ini persis seperti yang diucapkan "
                            "(konteks: tamu berbicara di depan pintu rumah). Jangan tambahkan komentar atau penjelasan. "
                            "Jika hanya noise, hening, atau tidak ada ucapan manusia yang jelas, balas persis: EMPTY"
                        )
                    },
                    {"inline_data": {"mime_type": "audio/wav", "data": wav_b64}},
                ]
            }],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 120},
        }
        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status != 200:
                        err = await resp.text()
                        print(f"[voice-stt] Gemini HTTP {resp.status}: {err[:160]}", file=sys.stderr, flush=True)
                        return ""
                    data = await resp.json()
                    parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
                    txt = "".join(p.get("text", "") for p in parts).strip()
                    if not txt or txt.upper() == "EMPTY":
                        return ""
                    return txt
        except Exception as err:
            print(f"[voice-stt] Gemini STT error: {err}", file=sys.stderr, flush=True)
            return ""


def make_app(hub: VoiceHub) -> web.Application:
    app = web.Application()

    async def index(_req: web.Request) -> web.Response:
        return web.Response(text=HTML_PAGE, content_type="text/html")

    async def health(_req: web.Request) -> web.Response:
        return web.json_response({
            "ok": True,
            "voice": hub.voice,
            "speaking": hub.speaking,
            "browser_clients": len(hub.clients),
            "tts_mode": hub.tts_mode,
        })

    async def post_speak(req: web.Request) -> web.Response:
        body = await req.json()
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"ok": False, "error": "empty text"}, status=400)
        print(f"[voice-speak] mode={hub.tts_mode} clients={len(hub.clients)} text={text[:80]!r}", flush=True)
        res = await hub.speak(text)
        return web.json_response(res)

    async def post_interrupt(_req: web.Request) -> web.Response:
        await hub.interrupt(notify_console=False)
        return web.json_response({"ok": True, "interrupted": True})

    async def post_presence(req: web.Request) -> web.Response:
        body = await req.json()
        present = bool(body.get("present", False))
        ui_state = body.get("state")
        detail = body.get("detail")
        res = await hub.set_presence(present, ui_state=ui_state, detail=detail)
        return web.json_response(res)

    async def post_visitor_text(req: web.Request) -> web.Response:
        body = await req.json()
        text = str(body.get("text", "")).strip()
        if text:
            hub.console.send_line(text)
        return web.json_response({"ok": True})

    async def ws_handler(req: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024)
        await ws.prepare(req)
        hub.clients.add(ws)
        print(f"[voice-ws] browser call connected (clients={len(hub.clients)})", file=sys.stderr, flush=True)
        if len(hub.clients) == 1:
            hub.visitor_present = False
            hub.door_open_ui = False
            hub.console.send_line("/arm")
        if hub.visitor_present:
            await ws.send_str(json.dumps({
                "type": "state",
                "state": "listening",
                "detail": "Tamu terdeteksi di depan pintu — Mono mendengarkan.",
            }))

        vad = StreamingSileroVad()
        pcm_buf = bytearray()
        pre_roll: collections.deque[np.ndarray] = collections.deque(maxlen=14)  # ~448ms pre-roll
        utt_chunks: list[np.ndarray] = []
        in_speech = False
        speech_streak = 0
        silence_streak = 0
        hangover_chunks = max(4, hub.silence_ms // 32)
        max_utt_chunks = 380  # ~12s

        # Semantic continuation buffer: merges split phrases (e.g. "keperluannya adalah" + "ngajak mancing")
        # without ever blocking the WebSocket mic loop.
        pending_parts: list[str] = []
        flush_task: asyncio.Task[None] | None = None

        async def flush_pending(delay_s: float) -> None:
            nonlocal pending_parts
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            if not pending_parts:
                return
            combined = " ".join(pending_parts).strip()
            pending_parts = []
            if not combined:
                return
            print(f"[voice-stt] SEND -> {combined}", file=sys.stderr, flush=True)
            await hub.broadcast({"type": "transcript", "role": "visitor", "text": combined})
            await hub.broadcast({"type": "state", "state": "thinking", "detail": "MonoHarness memproses..."})
            hub.console.send_line(combined)

        async def process_utterance(audio_arr: np.ndarray) -> None:
            nonlocal flush_task
            t0 = time.time()
            text = await hub.transcribe_audio(audio_arr)
            dt = time.time() - t0
            low = text.lower().strip(".,!? ")
            if not text or len(low) < 2 or low in FILLER_ONLY or any(h in low for h in HALLUCINATION_PHRASES):
                if not pending_parts and not hub.speaking:
                    await hub.broadcast({"type": "state", "state": "listening", "detail": "Mono mendengarkan..."})
                return
            if hub.is_self_echo(text):
                print(f"[voice-stt] ignored self-echo ({dt:.2f}s): {text}", file=sys.stderr, flush=True)
                return

            print(f"[voice-stt] chunk ({dt:.2f}s) -> {text}", file=sys.stderr, flush=True)
            if flush_task is not None and not flush_task.done():
                flush_task.cancel()
            pending_parts.append(text)
            if looks_incomplete(text) and len(pending_parts) < 3:
                await hub.broadcast({"type": "state", "state": "listening", "detail": f"Mendengarkan lanjutan: \"{text}...\""})
                flush_task = asyncio.create_task(flush_pending(1.8))
            else:
                flush_task = asyncio.create_task(flush_pending(0.0))

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    kind = data.get("type")
                    if kind == "interrupt":
                        await hub.interrupt()
                    elif kind == "tts_mode":
                        hub.tts_mode = str(data.get("mode", "piper"))
                        print(f"[voice-ws] tts_mode={hub.tts_mode}", file=sys.stderr, flush=True)
                    elif kind == "stt_mode":
                        hub.stt_mode = str(data.get("mode", "whisper"))
                        print(f"[voice-ws] stt_mode={hub.stt_mode}", file=sys.stderr, flush=True)
                    elif kind == "playback_done":
                        if data.get("epoch") == hub.epoch:
                            hub.speaking = False
                            if hub.door_open_ui:
                                await hub.broadcast({"type": "state", "state": "door_open", "detail": "Pintu terbuka — silakan masuk!"})
                            elif hub.visitor_present:
                                await hub.broadcast({"type": "state", "state": "listening", "detail": "Mono mendengarkan..."})
                            else:
                                await hub.broadcast({"type": "state", "state": "standby", "detail": "Tidak ada tamu — mic standby menunggu sensor HC-SR04."})
                    elif kind == "text":
                        txt = str(data.get("text", "")).strip()
                        if txt:
                            await hub.interrupt()
                            await hub.broadcast({"type": "transcript", "role": "visitor", "text": txt})
                            await hub.broadcast({"type": "state", "state": "thinking", "detail": "Mengirim ke MonoHarness..."})
                            hub.console.send_line(txt)
                elif msg.type == WSMsgType.BINARY:
                    if not hub.visitor_present:
                        # Sensor HC-SR04 reports no visitor at the door: stay in standby without running STT.
                        pcm_buf.clear()
                        pre_roll.clear()
                        utt_chunks = []
                        in_speech = False
                        speech_streak = 0
                        silence_streak = 0
                        continue
                    pcm_buf.extend(msg.data)
                    chunk_bytes = SILERO_CHUNK * 2
                    while len(pcm_buf) >= chunk_bytes:
                        raw = bytes(pcm_buf[:chunk_bytes])
                        del pcm_buf[:chunk_bytes]
                        f32 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                        prob = vad.prob(f32)
                        rms = float(np.sqrt(np.mean(f32 * f32)))

                        # Require clear speech (avoid noise/breath false triggers & overly sensitive barge-in).
                        active = (prob >= 0.60 and rms >= 0.018) if not hub.speaking else (prob >= 0.78 and rms >= 0.035)
                        needed_streak = 6 if hub.speaking else 4  # ~192ms barge-in, ~128ms normal

                        if not in_speech:
                            pre_roll.append(f32)
                            if active:
                                speech_streak += 1
                                if speech_streak >= needed_streak:
                                    in_speech = True
                                    utt_chunks = list(pre_roll)
                                    silence_streak = 0
                                    if flush_task is not None and not flush_task.done():
                                        flush_task.cancel()
                                    if hub.speaking:
                                        print(f"[voice-vad] auto barge-in (prob={prob:.2f}, rms={rms:.3f})", file=sys.stderr, flush=True)
                                        await hub.interrupt()
                                    else:
                                        await hub.broadcast({"type": "state", "state": "listening", "detail": "Mendeteksi suara tamu..."})
                            else:
                                speech_streak = 0
                        else:
                            utt_chunks.append(f32)
                            if prob >= 0.40 and rms >= 0.01:
                                silence_streak = 0
                            else:
                                silence_streak += 1

                            if silence_streak >= hangover_chunks or len(utt_chunks) >= max_utt_chunks:
                                in_speech = False
                                speech_streak = 0
                                audio_arr = np.concatenate(utt_chunks)
                                utt_chunks = []
                                if len(audio_arr) >= int(SAMPLE_RATE * 0.45):
                                    # Run STT in background task so mic NEVER stops listening!
                                    asyncio.create_task(process_utterance(audio_arr))
        finally:
            hub.clients.discard(ws)
            print(f"[voice-ws] browser call disconnected (clients={len(hub.clients)})", file=sys.stderr, flush=True)
            if not hub.clients:
                hub.visitor_present = False
                hub.door_open_ui = False
                hub.console.send_line("/disarm")
        return ws

    app.router.add_get("/", index)
    app.router.add_get("/health", health)
    app.router.add_get("/ws", ws_handler)
    app.router.add_post("/speak", post_speak)
    app.router.add_post("/interrupt", post_interrupt)
    app.router.add_post("/presence", post_presence)
    app.router.add_post("/visitor_text", post_visitor_text)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18090)
    ap.add_argument("--voice", default="id-ID-GadisNeural")
    ap.add_argument("--rate", default="+15%")
    ap.add_argument("--console-host", default="127.0.0.1")
    ap.add_argument("--console-port", type=int, default=7878)
    ap.add_argument("--stt-model", default="gemini-3.5-flash-lite")
    ap.add_argument("--whisper-model", default="large-v3-turbo")
    ap.add_argument("--piper-model", default="models/piper/id_ID-news_tts-medium.onnx")
    ap.add_argument("--silence-ms", type=int, default=900)
    args = ap.parse_args()

    _preload_cuda_libs()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()

    piper_voice: PiperVoice | None = None
    piper_path = Path(args.piper_model)
    if piper_path.exists():
        t0 = time.time()
        piper_voice = PiperVoice.load(str(piper_path))
        print(f"[voice] loaded Piper ID TTS ({piper_path.name}) in {time.time() - t0:.2f}s", file=sys.stderr, flush=True)
    else:
        print(f"[voice] Piper model not found at {piper_path}; falling back to browser/edge TTS", file=sys.stderr, flush=True)

    whisper_model: WhisperModel | None = None
    if args.whisper_model and args.whisper_model != "none":
        try:
            t0 = time.time()
            whisper_model = WhisperModel(args.whisper_model, device="cuda", compute_type="float16")
            print(f"[voice] loaded Faster-Whisper {args.whisper_model} on CUDA float16 in {time.time() - t0:.2f}s", file=sys.stderr, flush=True)
        except Exception as err:
            print(f"[voice] Whisper CUDA load failed ({err}); using Gemini STT fallback", file=sys.stderr, flush=True)

    print(f"[voice] loading Silero VAD v6...", file=sys.stderr, flush=True)
    get_vad_model()
    console = ConsoleSender(args.console_host, args.console_port)
    hub = VoiceHub(
        args.voice,
        args.rate,
        console,
        gemini_key,
        args.stt_model,
        args.silence_ms,
        piper_voice=piper_voice,
        whisper_model=whisper_model,
    )
    print(f"[voice] Mono Live Voice Call UI ready at http://{args.host}:{args.port}/ (tts={hub.tts_mode}, stt={hub.stt_mode})", file=sys.stderr, flush=True)
    web.run_app(make_app(hub), host=args.host, port=args.port, print=None)


if __name__ == "__main__":
    main()
