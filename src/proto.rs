//! Line protocol between `body-home-guard-prototype` and the Arduino Uno R3 firmware (`firmware/guard_uno`).

/// One line received from the Arduino.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArduinoEvent {
    /// `HELLO guard-uno <ver>` — firmware booted.
    Hello(String),
    /// `MOTION 1 <cm|-1>` — presence confirmed (sustained for `confirm_ms`).
    VisitorArrived { distance_cm: Option<u32> },
    /// `MOTION 0` — no object detected for `clear_ms`.
    VisitorLeft,
    /// `DOOR OPEN` / `DOOR CLOSED`.
    Door { open: bool },
    /// `OK <cmd>`.
    Ack(String),
    /// `ERR <msg>`.
    Error(String),
    /// `PONG`.
    Pong,
    /// `STATUS ...` (raw key=value text).
    Status(String),
    /// Anything else (logged, ignored).
    Unknown(String),
}

impl ArduinoEvent {
    /// Parses one trimmed line from the serial port.
    #[must_use]
    pub fn parse(line: &str) -> Self {
        let line = line.trim();
        let (head, rest) = line.split_once(' ').unwrap_or((line, ""));
        let rest = rest.trim();
        match head {
            "HELLO" => Self::Hello(rest.to_owned()),
            "PONG" => Self::Pong,
            "OK" => Self::Ack(rest.to_owned()),
            "ERR" => Self::Error(rest.to_owned()),
            "STATUS" => Self::Status(rest.to_owned()),
            "DOOR" => match rest {
                "OPEN" => Self::Door { open: true },
                "CLOSED" => Self::Door { open: false },
                _ => Self::Unknown(line.to_owned()),
            },
            "MOTION" => {
                let mut parts = rest.split_whitespace();
                match parts.next() {
                    Some("1") => {
                        let distance_cm = parts
                            .next()
                            .and_then(|v| v.parse::<i64>().ok())
                            .filter(|v| *v > 0)
                            .and_then(|v| u32::try_from(v).ok());
                        Self::VisitorArrived { distance_cm }
                    }
                    Some("0") => Self::VisitorLeft,
                    _ => Self::Unknown(line.to_owned()),
                }
            }
            _ => Self::Unknown(line.to_owned()),
        }
    }
}

/// One command sent to the Arduino.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ArduinoCommand {
    Ping,
    Open,
    Close,
    Beep(u32),
    Alarm(u32),
    Lcd(String, String),
    Cfg(&'static str, u32),
    Status,
}

/// LCD is 16x2; the firmware also clips, but keep the wire short and ASCII-safe.
const LCD_COLS: usize = 16;

fn lcd_safe(text: &str) -> String {
    text.chars()
        .map(|c| match c {
            '|' | '\n' | '\r' => ' ',
            c if c.is_ascii() && !c.is_ascii_control() => c,
            _ => '?',
        })
        .take(LCD_COLS)
        .collect()
}

impl ArduinoCommand {
    /// Encodes the command as a single protocol line (without trailing newline).
    #[must_use]
    pub fn encode(&self) -> String {
        match self {
            Self::Ping => "PING".to_owned(),
            Self::Open => "OPEN".to_owned(),
            Self::Close => "CLOSE".to_owned(),
            Self::Beep(ms) => format!("BEEP {ms}"),
            Self::Alarm(ms) => format!("ALARM {ms}"),
            Self::Lcd(l1, l2) => format!("LCD {}|{}", lcd_safe(l1), lcd_safe(l2)),
            Self::Cfg(key, val) => format!("CFG {key} {val}"),
            Self::Status => "STATUS".to_owned(),
        }
    }
}

/// Splits free text into at most two 16-column LCD lines on word boundaries.
#[must_use]
pub fn wrap_lcd(text: &str) -> (String, String) {
    let mut lines = [String::new(), String::new()];
    let mut idx = 0;
    for word in text.split_whitespace() {
        let need = if lines[idx].is_empty() {
            word.len()
        } else {
            lines[idx].len() + 1 + word.len()
        };
        if need > LCD_COLS {
            if idx == 1 {
                break;
            }
            idx = 1;
        }
        if !lines[idx].is_empty() {
            lines[idx].push(' ');
        }
        lines[idx].push_str(word);
    }
    let [a, b] = lines;
    (lcd_safe(&a), lcd_safe(&b))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_motion_and_door_lines() {
        assert_eq!(
            ArduinoEvent::parse("MOTION 1 18"),
            ArduinoEvent::VisitorArrived {
                distance_cm: Some(18)
            }
        );
        assert_eq!(
            ArduinoEvent::parse("MOTION 1 -1\r"),
            ArduinoEvent::VisitorArrived { distance_cm: None }
        );
        assert_eq!(ArduinoEvent::parse("MOTION 0"), ArduinoEvent::VisitorLeft);
        assert_eq!(
            ArduinoEvent::parse("DOOR OPEN"),
            ArduinoEvent::Door { open: true }
        );
        assert_eq!(
            ArduinoEvent::parse("DOOR CLOSED"),
            ArduinoEvent::Door { open: false }
        );
        assert_eq!(
            ArduinoEvent::parse("OK OPEN"),
            ArduinoEvent::Ack("OPEN".to_owned())
        );
        assert!(matches!(
            ArduinoEvent::parse("garbage"),
            ArduinoEvent::Unknown(_)
        ));
    }

    #[test]
    fn encodes_lcd_safely() {
        let cmd = ArduinoCommand::Lcd("Halo | Budi é".to_owned(), "x".repeat(40));
        assert_eq!(
            cmd.encode(),
            format!("LCD Halo   Budi ?|{}", "x".repeat(16))
        );
    }

    #[test]
    fn wraps_two_lcd_lines() {
        let (a, b) = wrap_lcd("Selamat datang di rumah keluarga Muqsith");
        assert_eq!(a, "Selamat datang");
        assert_eq!(b, "di rumah");
        assert!(a.len() <= 16 && b.len() <= 16);
    }
}
