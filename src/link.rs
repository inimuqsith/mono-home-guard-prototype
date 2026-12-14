//! Transport to the Arduino: a real serial port (`serialport`) or a built-in simulator.

use std::io::{BufRead, BufReader, Write};
use std::sync::mpsc::Sender;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use crate::proto::{ArduinoCommand, ArduinoEvent};

/// Sends commands to the Arduino. Replies arrive asynchronously as [`ArduinoEvent`]s.
pub trait ArduinoLink: Send + Sync {
    fn send(&self, cmd: &ArduinoCommand) -> Result<(), String>;
    fn describe(&self) -> String;
}

type SharedPort = Arc<Mutex<Option<Box<dyn serialport::SerialPort>>>>;

/// Real USB serial link with automatic reconnect (unplug / board reset tolerant).
pub struct SerialLink {
    path: String,
    writer: SharedPort,
}

impl SerialLink {
    /// Spawns the reader thread and returns the link. Events go to `events`.
    #[must_use]
    pub fn spawn(path: String, baud: u32, events: Sender<ArduinoEvent>) -> Arc<Self> {
        let writer: SharedPort = Arc::new(Mutex::new(None));
        let link = Arc::new(Self {
            path: path.clone(),
            writer: Arc::clone(&writer),
        });
        let _reader = thread::Builder::new()
            .name("guard-serial".to_owned())
            .spawn(move || serial_reader_loop(&path, baud, &writer, &events));
        link
    }
}

fn serial_reader_loop(path: &str, baud: u32, writer: &SharedPort, events: &Sender<ArduinoEvent>) {
    loop {
        let opened = serialport::new(path, baud)
            .timeout(Duration::from_millis(500))
            .open()
            .and_then(|port| port.try_clone().map(|w| (port, w)));
        let (reader_port, writer_port) = match opened {
            Ok(pair) => pair,
            Err(err) => {
                eprintln!(
                    "[body-home-guard-prototype] serial {path} unavailable ({err}); retry in 2 s"
                );
                thread::sleep(Duration::from_secs(2));
                continue;
            }
        };
        eprintln!("[body-home-guard-prototype] serial {path} opened @ {baud} baud");
        if let Ok(mut w) = writer.lock() {
            *w = Some(writer_port);
        }
        let mut reader = BufReader::new(reader_port);
        let mut line = String::new();
        loop {
            line.clear();
            match reader.read_line(&mut line) {
                Ok(0) => break,
                Ok(_) => {
                    let trimmed = line.trim();
                    if trimmed.is_empty() {
                        continue;
                    }
                    if events.send(ArduinoEvent::parse(trimmed)).is_err() {
                        return;
                    }
                }
                Err(err) if err.kind() == std::io::ErrorKind::TimedOut => {}
                Err(err) => {
                    eprintln!("[body-home-guard-prototype] serial read error: {err}");
                    break;
                }
            }
        }
        if let Ok(mut w) = writer.lock() {
            *w = None;
        }
        thread::sleep(Duration::from_secs(1));
    }
}

impl ArduinoLink for SerialLink {
    fn send(&self, cmd: &ArduinoCommand) -> Result<(), String> {
        let mut guard = self
            .writer
            .lock()
            .map_err(|_| "serial lock poisoned".to_owned())?;
        let port = guard
            .as_mut()
            .ok_or_else(|| format!("Arduino not connected on {}", self.path))?;
        let line = format!("{}\n", cmd.encode());
        port.write_all(line.as_bytes())
            .and_then(|()| port.flush())
            .map_err(|e| format!("serial write failed: {e}"))
    }

    fn describe(&self) -> String {
        format!("serial:{}", self.path)
    }
}

/// In-process Arduino simulator answering like the firmware (for tests and demos without hardware).
pub struct SimLink {
    events: Mutex<Sender<ArduinoEvent>>,
}

impl SimLink {
    /// Creates the simulator and emits the firmware `HELLO` line.
    #[must_use]
    pub fn new(events: Sender<ArduinoEvent>) -> Arc<Self> {
        let _ = events.send(ArduinoEvent::Hello("guard-uno-sim 2".to_owned()));
        Arc::new(Self {
            events: Mutex::new(events),
        })
    }

    fn emit(&self, ev: ArduinoEvent) {
        if let Ok(tx) = self.events.lock() {
            let _ = tx.send(ev);
        }
    }
}

impl ArduinoLink for SimLink {
    fn send(&self, cmd: &ArduinoCommand) -> Result<(), String> {
        eprintln!("[body-home-guard-prototype sim] <- {}", cmd.encode());
        match cmd {
            ArduinoCommand::Ping => self.emit(ArduinoEvent::Pong),
            ArduinoCommand::Open => {
                self.emit(ArduinoEvent::Door { open: true });
                self.emit(ArduinoEvent::Ack("OPEN".to_owned()));
            }
            ArduinoCommand::Close => {
                self.emit(ArduinoEvent::Door { open: false });
                self.emit(ArduinoEvent::Ack("CLOSE".to_owned()));
            }
            ArduinoCommand::Status => self.emit(ArduinoEvent::Status("sim".to_owned())),
            ArduinoCommand::Beep(_)
            | ArduinoCommand::Alarm(_)
            | ArduinoCommand::Lcd(_, _)
            | ArduinoCommand::Cfg(_, _) => {
                let head = cmd.encode();
                let head = head
                    .split_whitespace()
                    .next()
                    .unwrap_or_default()
                    .to_owned();
                self.emit(ArduinoEvent::Ack(head));
            }
        }
        Ok(())
    }

    fn describe(&self) -> String {
        "sim".to_owned()
    }
}
