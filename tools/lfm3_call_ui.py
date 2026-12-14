#!/usr/bin/env python3
"""Browser Realtime Call UI for local LFM3-Audio-2B via llama.cpp `/v1/realtime`.

Runs Silero VAD v6 on the browser's WebRTC-AEC 16kHz PCM stream to drive
automatic `input_audio_buffer.commit` + `response.create` and instant
auto-interrupt (`response.cancel` + browser audio stop).
"""

from __future__ import annotations

import asyncio
import base64
import collections
import json
import sys

import aiohttp
import numpy as np
from aiohttp import WSMsgType, web
from faster_whisper.vad import get_vad_model

LLAMA_WS = "ws://127.0.0.1:8080/v1/realtime"
SILERO_CHUNK = 512  # 32 ms at 16 kHz
SILERO_CTX = 64

HTML = r"""<!DOCTYPE html>
<html lang="id">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>LFM3-Audio-2B — Local RTX 4060 Realtime Call</title>
<style>
  :root { --bg:#0b1020; --card:#141b33; --muted:#8fa0c9; --text:#eef3ff; --green:#22c55e; --amber:#f59e0b; --blue:#38bdf8; }
  * { box-sizing:border-box; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; }
  body { margin:0; background:var(--bg); color:var(--text); min-height:100vh; display:flex; align-items:center; justify-content:center; padding:16px; }
  .card { width:100%; max-width:580px; background:var(--card); border:1px solid #243055; border-radius:18px; padding:22px; box-shadow:0 20px 50px rgba(0,0,0,.45); }
  h1 { margin:0 0 4px; font-size:20px; }
  .sub { color:var(--muted); font-size:13px; margin-bottom:16px; }
  .orb-wrap { display:flex; align-items:center; gap:16px; background:#0f162b; border:1px solid #222e52; border-radius:14px; padding:16px; margin-bottom:14px; }
  .orb { width:54px; height:54px; border-radius:50%; background:#334155; flex:none; transition:all .2s; }
  .orb.listening { background:var(--green); box-shadow:0 0 24px rgba(34,197,94,.55); }
  .orb.thinking { background:var(--amber); box-shadow:0 0 24px rgba(245,158,11,.55); }
  .orb.speaking { background:var(--blue); box-shadow:0 0 24px rgba(56,189,248,.6); }
  .state-title { font-weight:700; font-size:17px; }
  .state-detail { color:var(--muted); font-size:12px; margin-top:3px; }
  .meter { height:6px; background:#1e293b; border-radius:99px; overflow:hidden; margin-top:8px; }
  .meter > div { height:100%; width:0%; background:var(--green); transition:width 60ms linear; }
  .row { display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; }
  button, input { border-radius:10px; border:1px solid #2c3b68; background:#192342; color:var(--text); padding:9px 14px; font-size:13px; }
  button { cursor:pointer; font-weight:600; }
  button.primary { background:#2563eb; border-color:#3b82f6; }
  button:disabled { opacity:.45; cursor:not-allowed; }
  .log { height:250px; overflow-y:auto; background:#0a0f1f; border:1px solid #222e52; border-radius:12px; padding:12px; font-size:13px; line-height:1.5; white-space:pre-wrap; }
  .msg { margin-bottom:8px; }
  .msg.ai { color:#7dd3fc; }
  .msg.sys { color:#94a3b8; font-size:12px; }
  .send-row { display:flex; gap:8px; margin-top:10px; }
  .send-row input { flex:1; }
</style>
</head>
<body>
<div class="card">
  <h1>LFM3-Audio-2B — Local Realtime Call</h1>
  <div class="sub">100% Lokal di RTX 4060 · llama.cpp /v1/realtime · Silero VAD Auto-Commit & Auto-Interrupt</div>

  <div class="orb-wrap">
    <div id="orb" class="orb"></div>
    <div style="flex:1">
      <div id="stateTitle" class="state-title">Siap Memulai Call</div>
      <div id="stateDetail" class="state-detail">Klik "Mulai Call" untuk bicara langsung dengan LFM3-Audio-2B di GPU lokal.</div>
      <div class="meter"><div id="meterBar"></div></div>
    </div>
  </div>

  <div class="row">
    <button id="btnStart" class="primary">Mulai Call</button>
    <button id="btnStop" disabled>Akhiri</button>
  </div>

  <div id="log" class="log"></div>

  <form id="textForm" class="send-row">
    <input id="textInput" placeholder="Atau tes ketik pesan (LFM3 balas pakai suara)..." autocomplete="off" />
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
const textForm = document.getElementById('textForm');
const textInput = document.getElementById('textInput');

let ws = null;
let audioCtx = null;
let mediaStream = null;
let processor = null;
let nextPlayTime = 0;
let activeSources = [];
let curAiDiv = null;

function setState(st, detail) {
  orb.className = 'orb ' + st;
  const labels = {
    idle: 'Siap Memulai Call',
    listening: 'Mendengarkan (Silero VAD + AEC aktif)',
    thinking: 'LFM3-Audio-2B memproses di RTX 4060...',
    speaking: 'LFM3-Audio-2B berbicara (langsung sela untuk interrupt)'
  };
  stateTitle.textContent = labels[st] || st;
  if (detail) stateDetail.textContent = detail;
}

function addSys(text) {
  const div = document.createElement('div');
  div.className = 'msg sys';
  div.textContent = `[${new Date().toLocaleTimeString()}] ${text}`;
  logEl.appendChild(div);
  logEl.scrollTop = logEl.scrollHeight;
}

function appendAiText(delta) {
  if (!curAiDiv) {
    curAiDiv = document.createElement('div');
    curAiDiv.className = 'msg ai';
    curAiDiv.textContent = `[${new Date().toLocaleTimeString()}] LFM3: `;
    logEl.appendChild(curAiDiv);
  }
  curAiDiv.textContent += delta;
  logEl.scrollTop = logEl.scrollHeight;
}

function stopAudioPlayback() {
  for (const s of activeSources) {
    try { s.stop(); } catch (_) {}
    try { s.disconnect(); } catch (_) {}
  }
  activeSources = [];
  if (audioCtx) nextPlayTime = audioCtx.currentTime;
}

function schedulePcm24k(b64) {
  if (!audioCtx) return;
  if (audioCtx.state === 'suspended') audioCtx.resume();
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
  const int16 = new Int16Array(bytes.buffer);
  if (int16.length === 0) return;
  const float32 = new Float32Array(int16.length);
  for (let i = 0; i < int16.length; i++) float32[i] = int16[i] / 32768.0;

  const buf = audioCtx.createBuffer(1, float32.length, 24000);
  buf.getChannelData(0).set(float32);
  const src = audioCtx.createBufferSource();
  src.buffer = buf;
  src.connect(audioCtx.destination);
  const now = audioCtx.currentTime;
  if (nextPlayTime < now) nextPlayTime = now + 0.02;
  src.start(nextPlayTime);
  nextPlayTime += buf.duration;
  activeSources.push(src);
  src.onended = () => {
    activeSources = activeSources.filter(x => x !== src);
    if (activeSources.length === 0 && ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'local.playback_done' }));
      setState('listening', 'Mendengarkan...');
    }
  };
}

function downsampleTo16k(float32, inRate) {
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
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 }
    });
    audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') await audioCtx.resume();
    nextPlayTime = audioCtx.currentTime;

    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    ws = new WebSocket(`${proto}://${location.host}/realtime`);
    ws.binaryType = 'arraybuffer';

    ws.onopen = () => {
      btnStop.disabled = false;
      addSys('Terhubung ke LFM3-Audio-2B (RTX 4060). Silakan bicara!');
      setState('listening', 'WebRTC AEC + Silero VAD aktif. Langsung bicara!');

      const src = audioCtx.createMediaStreamSource(mediaStream);
      processor = audioCtx.createScriptProcessor(2048, 1, 1);
      processor.onaudioprocess = (ev) => {
        if (!ws || ws.readyState !== WebSocket.OPEN) return;
        const inp = ev.inputBuffer.getChannelData(0);
        let sum = 0;
        for (let i = 0; i < inp.length; i++) sum += inp[i] * inp[i];
        meterBar.style.width = Math.min(100, Math.round(Math.sqrt(sum / inp.length) * 450)) + '%';
        const pcm16 = downsampleTo16k(inp, audioCtx.sampleRate);
        ws.send(pcm16.buffer);
      };
      src.connect(processor);
      processor.connect(audioCtx.destination);
    };

    ws.onmessage = (ev) => {
      const msg = JSON.parse(ev.data);
      const t = msg.type || '';
      if (t === 'local.interrupt') {
        stopAudioPlayback();
        curAiDiv = null;
        addSys('⚡ Auto-interrupt — mendengarkan Anda...');
        setState('listening', 'Mendeteksi suara Anda...');
      } else if (t === 'local.speech_started') {
        setState('listening', 'Mendeteksi suara Anda...');
      } else if (t === 'local.thinking') {
        curAiDiv = null;
        setState('thinking', 'LFM3-Audio-2B memproses di RTX 4060...');
      } else if (t === 'response.output_audio.delta' || t === 'response.audio.delta') {
        if (msg.delta) {
          setState('speaking', 'Berbicara...');
          schedulePcm24k(msg.delta);
        }
      } else if (t === 'response.output_text.delta' || t === 'response.text.delta' || t === 'response.output_audio_transcript.delta') {
        if (msg.delta) appendAiText(msg.delta);
      } else if (t === 'response.done') {
        curAiDiv = null;
      } else if (t === 'error') {
        addSys('Error: ' + JSON.stringify(msg.error || msg));
      }
    };

    ws.onclose = () => stopCall();
  } catch (err) {
    addSys('Gagal: ' + err);
    btnStart.disabled = false;
  }
}

function stopCall() {
  stopAudioPlayback();
  if (processor) { try { processor.disconnect(); } catch (_) {} processor = null; }
  if (mediaStream) { mediaStream.getTracks().forEach(t => t.stop()); mediaStream = null; }
  if (ws) { try { ws.close(); } catch (_) {} ws = null; }
  btnStart.disabled = false;
  btnStop.disabled = true;
  meterBar.style.width = '0%';
  setState('idle', 'Call diakhiri.');
}

btnStart.onclick = startCall;
btnStop.onclick = stopCall;
textForm.onsubmit = (e) => {
  e.preventDefault();
  const txt = textInput.value.trim();
  if (!txt || !ws || ws.readyState !== WebSocket.OPEN) return;
  textInput.value = '';
  addSys('Anda: ' + txt);
  ws.send(JSON.stringify({ type: 'local.text', text: txt }));
};
</script>
</body>
</html>
"""


class StreamingSileroVad:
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


async def index(_req: web.Request) -> web.Response:
    return web.Response(text=HTML, content_type="text/html")


async def ws_proxy(req: web.Request) -> web.WebSocketResponse:
    browser_ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
    await browser_ws.prepare(req)

    vad = StreamingSileroVad()
    pcm_buf = bytearray()
    pre_roll: collections.deque[bytes] = collections.deque(maxlen=10)  # ~320ms
    in_speech = False
    speech_streak = 0
    silence_streak = 0
    hangover_chunks = 18  # ~576 ms
    ai_speaking = False

    async with aiohttp.ClientSession() as session:
        async with session.ws_connect(LLAMA_WS, max_msg_size=16 * 1024 * 1024) as llama_ws:
            # Wait for session.created and configure session.
            await llama_ws.receive()
            await llama_ws.send_json({
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "instructions": "Respond with interleaved text and audio. Answer the user's question directly and concisely in 1-2 sentences.",
                    "output_modalities": ["text", "audio"],
                    "audio": {
                        "input": {"format": {"type": "audio/pcm", "rate": 16000}},
                        "output": {"format": {"type": "audio/pcm", "rate": 24000}, "voice": "female", "language": "en"},
                    },
                },
            })

            async def l2b() -> None:
                nonlocal ai_speaking
                async for msg in llama_ws:
                    if msg.type == WSMsgType.TEXT:
                        d = json.loads(msg.data)
                        t = d.get("type", "")
                        if t in ("response.output_audio.delta", "response.audio.delta"):
                            ai_speaking = True
                        await browser_ws.send_str(msg.data)
                    elif msg.type == WSMsgType.CLOSE:
                        break

            async def b2l() -> None:
                nonlocal in_speech, speech_streak, silence_streak, ai_speaking
                chunk_bytes = SILERO_CHUNK * 2
                utt_chunks: list[np.ndarray] = []
                async for msg in browser_ws:
                    if msg.type == WSMsgType.TEXT:
                        d = json.loads(msg.data)
                        if d.get("type") == "local.playback_done":
                            ai_speaking = False
                        elif d.get("type") == "local.text":
                            txt = str(d.get("text", "")).strip()
                            if txt:
                                if ai_speaking:
                                    ai_speaking = False
                                    await llama_ws.send_json({"type": "response.cancel"})
                                    await browser_ws.send_json({"type": "local.interrupt"})
                                await browser_ws.send_json({"type": "local.thinking"})
                                await llama_ws.send_json({
                                    "type": "conversation.item.create",
                                    "item": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": txt}]},
                                })
                                await llama_ws.send_json({"type": "response.create"})
                    elif msg.type == WSMsgType.BINARY:
                        pcm_buf.extend(msg.data)
                        while len(pcm_buf) >= chunk_bytes:
                            raw = bytes(pcm_buf[:chunk_bytes])
                            del pcm_buf[:chunk_bytes]
                            f32 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                            prob = vad.prob(f32)
                            rms = float(np.sqrt(np.mean(f32 * f32)))

                            active = (prob >= 0.55 and rms >= 0.018) if ai_speaking else (prob >= 0.45 and rms >= 0.010)

                            if not in_speech:
                                pre_roll.append(f32)
                                if active:
                                    speech_streak += 1
                                    if speech_streak >= 2:
                                        in_speech = True
                                        silence_streak = 0
                                        utt_chunks = list(pre_roll)
                                        if ai_speaking:
                                            ai_speaking = False
                                            await llama_ws.send_json({"type": "response.cancel"})
                                            await browser_ws.send_json({"type": "local.interrupt"})
                                        else:
                                            await browser_ws.send_json({"type": "local.speech_started"})
                                else:
                                    speech_streak = 0
                            else:
                                utt_chunks.append(f32)
                                if prob >= 0.35 and rms >= 0.008:
                                    silence_streak = 0
                                else:
                                    silence_streak += 1

                                if silence_streak >= hangover_chunks or len(utt_chunks) >= 300:
                                    in_speech = False
                                    speech_streak = 0
                                    audio_f32 = np.concatenate(utt_chunks)
                                    utt_chunks = []
                                    dur_s = len(audio_f32) / 16000.0
                                    peak = float(np.max(np.abs(audio_f32))) if len(audio_f32) else 0.0
                                    if dur_s >= 0.5 and peak >= 0.02:
                                        # Normalize quiet laptop mic so LFM3 audio encoder hears it clearly.
                                        if peak < 0.4:
                                            audio_f32 = np.clip(audio_f32 * (0.6 / peak), -1.0, 1.0)
                                        pcm16 = (audio_f32 * 32767.0).astype(np.int16).tobytes()
                                        print(f"[lfm3-call] commit audio dur={dur_s:.2f}s peak={peak:.3f} bytes={len(pcm16)}", file=sys.stderr, flush=True)
                                        await browser_ws.send_json({"type": "local.thinking"})
                                        await llama_ws.send_json({"type": "input_audio_buffer.clear"})
                                        await llama_ws.send_json({
                                            "type": "input_audio_buffer.append",
                                            "audio": base64.b64encode(pcm16).decode("ascii"),
                                        })
                                        await llama_ws.send_json({"type": "input_audio_buffer.commit"})
                                        await llama_ws.send_json({"type": "response.create"})
                    elif msg.type == WSMsgType.CLOSE:
                        break

            t1 = asyncio.create_task(b2l())
            t2 = asyncio.create_task(l2b())
            _, pending = await asyncio.wait([t1, t2], return_when=asyncio.FIRST_COMPLETED)
            for p in pending:
                p.cancel()
    return browser_ws


def main() -> None:
    get_vad_model()
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_get("/realtime", ws_proxy)
    print("[lfm3-call] Silero VAD + LFM3-Audio-2B UI ready at http://127.0.0.1:18091/", file=sys.stderr, flush=True)
    web.run_app(app, host="127.0.0.1", port=18091, print=None)


if __name__ == "__main__":
    main()
