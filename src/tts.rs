//! Speech output for the visitor (Libra-TTS sidecar, a local command, or a log line).

use std::process::Command;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{self, Sender};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use crate::config::{GuardConfig, TtsBackend};

/// Speaks text to the visitor; returns once playback finished (or queued).
pub trait Speaker: Send {
    fn speak(&mut self, text: &str) -> Result<(), String>;
    fn interrupt(&mut self) {}
}

/// Logs utterances to stderr only.
#[derive(Debug, Default)]
pub struct LogSpeaker;

impl Speaker for LogSpeaker {
    fn speak(&mut self, text: &str) -> Result<(), String> {
        eprintln!("[body-home-guard-prototype tts] {text}");
        Ok(())
    }
}

/// Collects utterances in memory (tests).
#[derive(Debug, Default, Clone)]
pub struct MemorySpeaker {
    pub spoken: std::sync::Arc<std::sync::Mutex<Vec<String>>>,
}

impl Speaker for MemorySpeaker {
    fn speak(&mut self, text: &str) -> Result<(), String> {
        self.spoken
            .lock()
            .map_err(|_| "speaker lock poisoned".to_owned())?
            .push(text.to_owned());
        Ok(())
    }
}

/// Runs an argv template with `{text}` substituted (no shell involved).
#[derive(Debug)]
pub struct CommandSpeaker {
    argv: Vec<String>,
}

impl Speaker for CommandSpeaker {
    fn speak(&mut self, text: &str) -> Result<(), String> {
        let Some((prog, args)) = self.argv.split_first() else {
            return Err("tts_command is empty".to_owned());
        };
        let status = Command::new(prog)
            .args(args.iter().map(|a| a.replace("{text}", text)))
            .status()
            .map_err(|e| format!("tts command '{prog}' failed to start: {e}"))?;
        if status.success() {
            Ok(())
        } else {
            Err(format!("tts command '{prog}' exited with {status}"))
        }
    }
}

/// POSTs `{text, voice, style}` to the Libra-TTS sidecar, which synthesizes and plays.
pub struct HttpSpeaker {
    client: reqwest::blocking::Client,
    url: String,
    voice: String,
    style: String,
}

impl Speaker for HttpSpeaker {
    fn speak(&mut self, text: &str) -> Result<(), String> {
        let resp = self
            .client
            .post(&self.url)
            .json(&serde_json::json!({
                "text": text,
                "voice": self.voice,
                "style": self.style,
                "lang": "id",
            }))
            .send()
            .map_err(|e| format!("tts sidecar unreachable at {}: {e}", self.url))?;
        if resp.status().is_success() {
            Ok(())
        } else {
            Err(format!("tts sidecar returned HTTP {}", resp.status()))
        }
    }
}

/// Non-blocking, interruptible (barge-in) speaker wrapper for real-time call-like turns.
pub struct AsyncSpeaker {
    tx: Sender<(u64, String)>,
    epoch: Arc<AtomicU64>,
    interrupt_url: Option<String>,
    http: Option<reqwest::blocking::Client>,
}

impl AsyncSpeaker {
    /// Spawns a dedicated background thread that drains queued utterances sequentially,
    /// dropping stale items whenever [`Self::interrupt`] bumps `epoch`.
    #[must_use]
    pub fn spawn(mut inner: Box<dyn Speaker>, interrupt_url: Option<String>) -> Self {
        let (tx, rx) = mpsc::channel::<(u64, String)>();
        let epoch = Arc::new(AtomicU64::new(0));
        let worker_epoch = Arc::clone(&epoch);
        let _worker = thread::Builder::new()
            .name("guard-tts-worker".to_owned())
            .spawn(move || {
                for (item_epoch, text) in rx {
                    if item_epoch != worker_epoch.load(Ordering::Acquire) {
                        continue;
                    }
                    if let Err(err) = inner.speak(&text) {
                        eprintln!("[body-home-guard-prototype tts] {err}");
                    }
                }
            });
        let http = interrupt_url.as_ref().and_then(|_| {
            reqwest::blocking::Client::builder()
                .timeout(Duration::from_secs(2))
                .build()
                .ok()
        });
        Self {
            tx,
            epoch,
            interrupt_url,
            http,
        }
    }

    /// Returns a thread-safe handle that can interrupt active playback from any thread (e.g. mic VAD).
    #[must_use]
    pub fn interrupter(&self) -> SpeechInterrupter {
        SpeechInterrupter {
            epoch: Arc::clone(&self.epoch),
            interrupt_url: self.interrupt_url.clone(),
            http: self.http.clone(),
        }
    }
}

impl Speaker for AsyncSpeaker {
    fn speak(&mut self, text: &str) -> Result<(), String> {
        let cur = self.epoch.load(Ordering::Acquire);
        self.tx
            .send((cur, text.to_owned()))
            .map_err(|_| "tts worker stopped".to_owned())
    }

    fn interrupt(&mut self) {
        self.interrupter().interrupt();
    }
}

/// Thread-safe handle to cancel queued/playing TTS audio on visitor barge-in.
#[derive(Clone)]
pub struct SpeechInterrupter {
    epoch: Arc<AtomicU64>,
    interrupt_url: Option<String>,
    http: Option<reqwest::blocking::Client>,
}

impl SpeechInterrupter {
    /// Drops locally queued TTS items without calling back into the voice sidecar.
    pub fn interrupt_local(&self) {
        self.epoch.fetch_add(1, Ordering::AcqRel);
    }

    pub fn interrupt(&self) {
        self.interrupt_local();
        if let (Some(client), Some(url)) = (&self.http, &self.interrupt_url) {
            let _ = client.post(url).send();
        }
    }
}

/// Builds the configured speaker.
pub fn build_speaker(cfg: &GuardConfig) -> Result<Box<dyn Speaker>, String> {
    Ok(match cfg.tts_backend {
        TtsBackend::Log => Box::new(LogSpeaker),
        TtsBackend::Command => Box::new(CommandSpeaker {
            argv: cfg.tts_command.clone(),
        }),
        TtsBackend::Http => Box::new(HttpSpeaker {
            client: reqwest::blocking::Client::builder()
                .timeout(Duration::from_secs(cfg.tts_timeout_secs.max(1)))
                .build()
                .map_err(|e| format!("tts http client: {e}"))?,
            url: cfg.tts_url.clone(),
            voice: cfg.tts_voice.clone(),
            style: cfg.tts_style.clone(),
        }),
    })
}
