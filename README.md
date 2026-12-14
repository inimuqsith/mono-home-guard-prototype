# Rumah Guard (`mono-home-guard-prototype`)

`body-home-guard-prototype` is a Waist-2 (`monoharness.body.v1`) door guard plugin based on `MonoHarness-education/plugins/guard`, adapted for an **Arduino Uno R3 (ATmega328P)** physical prototype powered solely via USB from the host laptop (no external battery/adapter, no PIR, no relay, no Wi-Fi module).

It owns the place `guard:door` and preserves the security model: object detection never opens the door automatically; it emits a `percept/emit` so the agent greets the visitor, asks the owner for approval, and only calls `guard.door_open` after explicit owner consent.

## 1. Hardware & Wiring Configuration

### Power Distribution
- Arduino `5V` → Breadboard positive rail (`+`)
- Arduino `GND` → Breadboard negative rail (`−`)
- Common ground across all components; powered exclusively via USB from the laptop.

### Pin Mapping

| Component | Arduino Uno R3 Pin | Notes |
|---|---|---|
| HC-SR04 Ultrasonic | `TRIG` → **D9**, `ECHO` → **D10** | VCC → 5V rail, GND → GND rail; front of house |
| Servo SG90 | Signal (Orange) → **D6** | VCC (Red) → 5V, GND (Brown) → GND; near door hinge |
| LCD 16×2 I2C | `SDA` → **A4**, `SCL` → **A5** | VCC → 5V, GND → GND; auto-scans `0x27` / `0x3F`; front wall |
| Red LED | **D4** → `220Ω` → Anode (+) | Cathode (−) → GND rail (on breadboard) |
| Green LED | **D5** → `220Ω` → Anode (+) | Cathode (−) → GND rail (on breadboard) |
| Active 5V Buzzer | Positive (+) → **D7** | Negative (−) → GND rail; top of house |

### Timer & Pin Conflict Audit (ATmega328P)
- `Servo.h` uses **Timer1**, disabling hardware PWM (`analogWrite`) on **D9** and **D10**. HC-SR04 on D9/D10 only uses `digitalWrite` and `pulseIn`, so there is no conflict.
- Active 5V buzzer on **D7** is driven via `digitalWrite(HIGH/LOW)` rather than `tone()`, avoiding **Timer2** usage entirely.
- `Wire.h` uses hardware TWI on **A4/A5**, with no pin conflicts.

## 2. Firmware (`firmware/guard_uno/guard_uno.ino`)

Required Arduino libraries:
- `Servo` (built-in)
- `Wire` (built-in)
- `LiquidCrystal_I2C` (Frank de Brabander)

Key firmware behavior and defaults:
- **Serial baud rate:** `115200` (`HELLO guard-uno 2`)
- **Detection threshold:** `20 cm` (`max_cm = 20`)
- **Sampling interval:** `100 ms` (`sample_ms = 100`)
- **Ultrasonic echo timeout:** `30,000 µs` (invalid/out-of-range `< 2 cm` or `> 400 cm` returns `-1`; 3 consecutive invalid readings clear filtered distance)
- **Filtering & hysteresis:** 3-sample median filter + `4 cm` hysteresis (`<= 20 cm` to trigger, `> 24 cm` to clear)
- **Non-blocking FSM:** `millis()`-based `IDLE` → `CONFIRMING` (`confirm_ms = 2000`) → `PRESENT` (`clear_ms = 8000`)
- **Servo guard:** `close_deg = 0`, `open_deg = 90`; `door.write()` is only called when the target angle changes
- **Flicker-free LCD:** Caches both 16-char padded lines and updates only changed rows without `lcd.clear()`

### Serial Protocol (`115200` baud, newline-delimited)
- Arduino → Host: `HELLO guard-uno 2`, `MOTION 1 <cm|-1>`, `MOTION 0`, `DOOR OPEN`, `DOOR CLOSED`, `OK <cmd>`, `ERR <msg>`, `PONG`, `STATUS ...`
- Host → Arduino: `PING`, `OPEN`, `CLOSE`, `BEEP <ms>`, `ALARM <ms>`, `LCD <line1>|<line2>`, `CFG <key> <value>`, `STATUS`

## 3. Build, Test & Conformance

```bash
cargo test
cargo clippy --all-targets
cargo build --release
MONOHARNESS_DIR=/path/to/MonoHarness ./scripts/conformance.sh
```

Offline / simulator mode:

```bash
./target/release/body-home-guard-prototype --serial sim --baud 115200
```

## 4. Quick Start (1-Command Live Runner)

Run both the local Voice Call Sidecar (`Faster-Whisper large-v3-turbo` on CUDA + `Piper ID` local TTS at `http://127.0.0.1:18090/`) and `monoharness serve` (WhatsApp + Arduino `/dev/ttyUSB0`) with one command:

```bash
rumah-guard          # normal start (preserves hot.db)
rumah-guard --fresh  # clean start (resets hot.db and plugin idempotency cache)
```

(Symlinked from `scripts/run.sh` to `~/.local/bin/rumah-guard`; press `Ctrl+C` to cleanly stop both services. Sensor wakes remain disarmed until **Mulai Call** is clicked in the browser UI.)

