// Rumah Guard (Home Guard Prototype) — firmware Arduino Uno R3 untuk plugin
// `body-home-guard-prototype` (MonoHarness).
//
// Konfigurasi Hardware (Arduino Uno R3 / ATmega328P, daya USB 5V):
//   HC-SR04 TRIG   -> D9       (VCC 5V, GND)
//   HC-SR04 ECHO   -> D10
//   Servo SG90     -> D6       (Oranye=Signal, Merah=5V, Cokelat=GND)
//   LED Merah      -> D4 -> Resistor 220R -> Anoda LED -> Katoda GND
//   LED Hijau      -> D5 -> Resistor 220R -> Anoda LED -> Katoda GND
//   Buzzer Aktif 5V-> D7 (+)   (GND -)
//   LCD 16x2 I2C   -> SDA A4, SCL A5 (auto-scan 0x27 / 0x3F)
//
// Catatan Timer ATmega328P:
//   - Servo.h menggunakan Timer1 (menonaktifkan analogWrite PWM pada D9/D10;
//     HC-SR04 pada D9/D10 hanya memakai digitalWrite/pulseIn sehingga aman).
//   - Buzzer aktif 5V dikendalikan via digitalWrite HIGH/LOW (tanpa tone()/Timer2).
//
// Library: Servo (bawaan), Wire (bawaan), LiquidCrystal_I2C (Frank de Brabander).
//
// Protokol serial 115200 baud, satu baris teks per pesan ('\n'):
//   Arduino -> laptop : HELLO guard-uno 2 | MOTION 1 <cm|-1> | MOTION 0 | DOOR OPEN |
//                       DOOR CLOSED | OK <cmd> | ERR <pesan> | PONG | STATUS ...
//   Laptop -> Arduino : PING | OPEN | CLOSE | BEEP <ms> | ALARM <ms> | LCD <baris1>|<baris2> |
//                       CFG <kunci> <nilai> | STATUS
//   Kunci CFG: sample_ms, confirm_ms, clear_ms, max_cm, open_deg, close_deg

#include <Servo.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>

// Definisi Pin
constexpr uint8_t PIN_TRIG      = 9;
constexpr uint8_t PIN_ECHO      = 10;
constexpr uint8_t PIN_SERVO     = 6;
constexpr uint8_t PIN_LED_RED   = 4;
constexpr uint8_t PIN_LED_GREEN = 5;
constexpr uint8_t PIN_BUZZER    = 7;

constexpr uint8_t PIN_LCD_SDA   = A4;
constexpr uint8_t PIN_LCD_SCL   = A5;

// Konstanta Default & Batas Sensor
constexpr uint32_t SERIAL_BAUD          = 115200UL;
constexpr unsigned long ECHO_TIMEOUT_US = 30000UL;
constexpr int MIN_VALID_CM              = 2;
constexpr int MAX_VALID_CM              = 400;
constexpr int HYSTERESIS_CM             = 1;
constexpr uint8_t INVALID_CLEAR_COUNT   = 3;

LiquidCrystal_I2C lcd27(0x27, 16, 2);
LiquidCrystal_I2C lcd3F(0x3F, 16, 2);
LiquidCrystal_I2C *lcd = &lcd27;
uint8_t lcdAddr = 0x27;
bool lcdAvailable = false;

Servo door;

// Parameter deteksi (dapat diubah dari host lewat CFG).
unsigned long sampleMs  = 100;   // interval sampling sensor 100 ms
unsigned long confirmMs = 500;   // deteksi bertahan 500 ms sebelum dianggap tamu
unsigned long clearMs   = 10000; // tahan status tamu 10 dtk setelah terdeteksi
int maxCm               = 10;    // ambang jarak deteksi 10 cm (lantai 12-15 cm pasti clear -> MOTION 0)
int openDeg             = 60;    // sudut servo terbuka (tidak terlalu lebar)
int closeDeg            = 0;     // sudut servo tertutup

// State mesin & aktuator
enum PresenceState : uint8_t {
  STATE_IDLE = 0,
  STATE_CONFIRMING = 1,
  STATE_PRESENT = 2
};

PresenceState presenceState = STATE_IDLE;
bool doorOpen = false;
int currentServoDeg = -1;

// Filter median 3-sampel + pelacak pembacaan invalid
int distWindow[3] = { -1, -1, -1 };
uint8_t distCount = 0;
uint8_t distIdx = 0;
uint8_t consecutiveInvalid = 0;
int filteredCm = -1;
bool rawObjectPresent = false;

unsigned long lastSample = 0;
unsigned long motionSince = 0;
unsigned long lastMotion = 0;
unsigned long buzzerUntil = 0;
bool alarmMode = false;
unsigned long alarmUntil = 0;
bool lastAlarmPhase = false;

char lastLcd1[17] = "";
char lastLcd2[17] = "";
char lineBuf[72];
uint8_t lineLen = 0;

void formatLcdLine(char *dst, const char *src) {
  uint8_t i = 0;
  if (src != nullptr) {
    while (i < 16 && src[i] != '\0') {
      char c = src[i];
      dst[i] = (c >= 32 && c <= 126) ? c : ' ';
      i++;
    }
  }
  while (i < 16) {
    dst[i++] = ' ';
  }
  dst[16] = '\0';
}

// Perbarui LCD tanpa lcd.clear() berulang agar layar tidak berkedip.
void lcdShow(const char *l1, const char *l2) {
  if (!lcdAvailable) return;
  char buf1[17];
  char buf2[17];
  formatLcdLine(buf1, l1);
  formatLcdLine(buf2, l2);

  if (strcmp(buf1, lastLcd1) != 0) {
    lcd->setCursor(0, 0);
    lcd->print(buf1);
    strcpy(lastLcd1, buf1);
  }
  if (strcmp(buf2, lastLcd2) != 0) {
    lcd->setCursor(0, 1);
    lcd->print(buf2);
    strcpy(lastLcd2, buf2);
  }
}

uint8_t detectLcdAddress() {
  Wire.beginTransmission(0x27);
  if (Wire.endTransmission() == 0) {
    lcdAvailable = true;
    return 0x27;
  }
  Wire.beginTransmission(0x3F);
  if (Wire.endTransmission() == 0) {
    lcdAvailable = true;
    return 0x3F;
  }
  lcdAvailable = false;
  return 0x27;
}

void writeServoAngle(int deg) {
  int clamped = constrain(deg, 0, 180);
  if (clamped != currentServoDeg) {
    door.write(clamped);
    currentServoDeg = clamped;
  }
}

void setLeds(bool green) {
  digitalWrite(PIN_LED_GREEN, green ? HIGH : LOW);
  digitalWrite(PIN_LED_RED, green ? LOW : HIGH);
}

void setBuzzer(bool on) {
  digitalWrite(PIN_BUZZER, on ? HIGH : LOW);
}

void beep(unsigned long ms) {
  setBuzzer(true);
  buzzerUntil = millis() + ms;
}

int readDistanceCmRaw() {
  // Hindari membaca pulsa ECHO yang masih tertahan HIGH dari siklus sebelumnya.
  if (digitalRead(PIN_ECHO) == HIGH) {
    return -1;
  }
  digitalWrite(PIN_TRIG, LOW);
  delayMicroseconds(2);
  digitalWrite(PIN_TRIG, HIGH);
  delayMicroseconds(10);
  digitalWrite(PIN_TRIG, LOW);

  unsigned long us = pulseIn(PIN_ECHO, HIGH, ECHO_TIMEOUT_US);
  if (us == 0) {
    return -1;
  }
  long cm = (long)(us / 58UL);
  if (cm < MIN_VALID_CM || cm > MAX_VALID_CM) {
    return -1;
  }
  return (int)cm;
}

int median3(int a, int b, int c) {
  if (a > b) { int t = a; a = b; b = t; }
  if (b > c) { int t = b; b = c; c = t; }
  if (a > b) { int t = a; a = b; b = t; }
  return b;
}

int updateFilteredDistance() {
  int raw = readDistanceCmRaw();
  if (raw < 0) {
    if (consecutiveInvalid < 255) consecutiveInvalid++;
    if (consecutiveInvalid >= INVALID_CLEAR_COUNT) {
      distCount = 0;
      distIdx = 0;
      filteredCm = -1;
    }
    return filteredCm;
  }

  consecutiveInvalid = 0;
  distWindow[distIdx] = raw;
  distIdx = (distIdx + 1) % 3;
  if (distCount < 3) distCount++;

  if (distCount == 1) {
    filteredCm = distWindow[0];
  } else if (distCount == 2) {
    filteredCm = (distWindow[0] + distWindow[1]) / 2;
  } else {
    filteredCm = median3(distWindow[0], distWindow[1], distWindow[2]);
  }
  return filteredCm;
}

bool evaluatePresenceWithHysteresis(int cm) {
  if (cm <= 0) {
    rawObjectPresent = false;
    return false;
  }
  if (rawObjectPresent) {
    rawObjectPresent = (cm <= (maxCm + HYSTERESIS_CM));
  } else {
    rawObjectPresent = (cm <= maxCm);
  }
  return rawObjectPresent;
}

void openDoor() {
  writeServoAngle(openDeg);
  doorOpen = true;
  alarmMode = false;
  setBuzzer(false);
  buzzerUntil = 0;
  setLeds(true);
  beep(600);
  lcdShow("Pintu TERBUKA", "Silakan masuk");
  Serial.println(F("DOOR OPEN"));
}

void closeDoor() {
  writeServoAngle(closeDeg);
  doorOpen = false;
  if (!alarmMode) {
    setLeds(false);
    lcdShow("Home Guard", "Pintu terkunci");
  }
  Serial.println(F("DOOR CLOSED"));
}

void printStatus() {
  Serial.print(F("STATUS door="));
  Serial.print(doorOpen ? F("open") : F("closed"));
  Serial.print(F(" visitor="));
  Serial.print(presenceState == STATE_PRESENT ? 1 : 0);
  Serial.print(F(" dist_cm="));
  Serial.print(filteredCm);
  Serial.print(F(" invalid="));
  Serial.print(consecutiveInvalid);
  Serial.print(F(" lcd=0x"));
  Serial.print(lcdAddr, HEX);
  Serial.print(F(" sample_ms="));
  Serial.print(sampleMs);
  Serial.print(F(" confirm_ms="));
  Serial.print(confirmMs);
  Serial.print(F(" clear_ms="));
  Serial.print(clearMs);
  Serial.print(F(" max_cm="));
  Serial.print(maxCm);
  Serial.print(F(" open_deg="));
  Serial.print(openDeg);
  Serial.print(F(" close_deg="));
  Serial.println(closeDeg);
}

void handleCfg(char *args) {
  char *key = strtok(args, " ");
  char *val = strtok(NULL, " ");
  if (!key || !val) {
    Serial.println(F("ERR cfg butuh <kunci> <nilai>"));
    return;
  }
  long v = atol(val);
  if (strcmp(key, "sample_ms") == 0) sampleMs = (unsigned long)constrain(v, 50, 5000);
  else if (strcmp(key, "confirm_ms") == 0) confirmMs = (unsigned long)constrain(v, 0, 30000);
  else if (strcmp(key, "clear_ms") == 0) clearMs = (unsigned long)constrain(v, 1000, 120000);
  else if (strcmp(key, "max_cm") == 0) maxCm = (int)constrain(v, 5, 400);
  else if (strcmp(key, "open_deg") == 0) openDeg = (int)constrain(v, 0, 180);
  else if (strcmp(key, "close_deg") == 0) closeDeg = (int)constrain(v, 0, 180);
  else {
    Serial.println(F("ERR kunci cfg tidak dikenal"));
    return;
  }
  Serial.print(F("OK CFG "));
  Serial.println(key);
}

void handleLine(char *line) {
  if (strcmp(line, "PING") == 0) {
    Serial.println(F("PONG"));
    return;
  }
  if (strcmp(line, "OPEN") == 0) {
    openDoor();
    Serial.println(F("OK OPEN"));
    return;
  }
  if (strcmp(line, "CLOSE") == 0) {
    closeDoor();
    Serial.println(F("OK CLOSE"));
    return;
  }
  if (strcmp(line, "STATUS") == 0) {
    printStatus();
    return;
  }
  if (strncmp(line, "BEEP ", 5) == 0) {
    beep((unsigned long)constrain(atol(line + 5), 10, 5000));
    Serial.println(F("OK BEEP"));
    return;
  }
  if (strncmp(line, "ALARM ", 6) == 0) {
    alarmMode = true;
    lastAlarmPhase = false;
    alarmUntil = millis() + (unsigned long)constrain(atol(line + 6), 100, 30000);
    lcdShow("!! PERINGATAN !!", "Akses ditolak");
    Serial.println(F("OK ALARM"));
    return;
  }
  if (strncmp(line, "LCD ", 4) == 0) {
    char *text = line + 4;
    char *sep = strchr(text, '|');
    char l1[17] = {0};
    char l2[17] = {0};
    if (sep) {
      *sep = 0;
      strncpy(l2, sep + 1, 16);
    }
    strncpy(l1, text, 16);
    lcdShow(l1, l2);
    Serial.println(F("OK LCD"));
    return;
  }
  if (strncmp(line, "CFG ", 4) == 0) {
    handleCfg(line + 4);
    return;
  }
  Serial.print(F("ERR perintah tidak dikenal: "));
  Serial.println(line);
}

void pollSerial() {
  while (Serial.available() > 0) {
    char c = (char)Serial.read();
    if (c == '\r') continue;
    if (c == '\n') {
      lineBuf[lineLen] = 0;
      if (lineLen > 0) handleLine(lineBuf);
      lineLen = 0;
    } else if (lineLen < sizeof(lineBuf) - 1) {
      lineBuf[lineLen++] = c;
    }
  }
}

void pollSensor(unsigned long now) {
  if (now - lastSample < sampleMs) return;
  lastSample = now;

  int cm = updateFilteredDistance();
  bool present = evaluatePresenceWithHysteresis(cm);

  switch (presenceState) {
    case STATE_IDLE:
      if (present) {
        motionSince = now;
        lastMotion = now;
        if (confirmMs == 0) {
          presenceState = STATE_PRESENT;
          Serial.print(F("MOTION 1 "));
          Serial.println(cm);
          if (!doorOpen && !alarmMode) {
            lcdShow("Tamu terdeteksi", "Mohon tunggu...");
          }
        } else {
          presenceState = STATE_CONFIRMING;
        }
      }
      break;

    case STATE_CONFIRMING:
      if (present) {
        lastMotion = now;
        if (now - motionSince >= confirmMs) {
          presenceState = STATE_PRESENT;
          Serial.print(F("MOTION 1 "));
          Serial.println(cm);
          if (!doorOpen && !alarmMode) {
            lcdShow("Tamu terdeteksi", "Mohon tunggu...");
          }
        }
      } else {
        presenceState = STATE_IDLE;
        motionSince = 0;
      }
      break;

    case STATE_PRESENT:
      if (present) {
        lastMotion = now;
      } else if (now - lastMotion >= clearMs) {
        presenceState = STATE_IDLE;
        motionSince = 0;
        Serial.println(F("MOTION 0"));
        if (!doorOpen && !alarmMode) {
          lcdShow("Home Guard", "Pintu terkunci");
        }
      }
      break;
  }
}

void pollOutputs(unsigned long now) {
  if (!alarmMode && buzzerUntil != 0 && (long)(now - buzzerUntil) >= 0) {
    setBuzzer(false);
    buzzerUntil = 0;
  }

  if (alarmMode) {
    bool on = ((now / 250UL) % 2UL) == 0;
    if (on != lastAlarmPhase) {
      lastAlarmPhase = on;
      digitalWrite(PIN_LED_RED, on ? HIGH : LOW);
      digitalWrite(PIN_LED_GREEN, LOW);
      setBuzzer(on);
    }
    if ((long)(now - alarmUntil) >= 0) {
      alarmMode = false;
      setBuzzer(false);
      buzzerUntil = 0;
      setLeds(doorOpen);
      lcdShow("Home Guard", doorOpen ? "Pintu terbuka" : "Pintu terkunci");
    }
  }
}

void setup() {
  // Inisialisasi output dalam kondisi aman terlebih dahulu.
  pinMode(PIN_LED_RED, OUTPUT);
  pinMode(PIN_LED_GREEN, OUTPUT);
  pinMode(PIN_BUZZER, OUTPUT);
  digitalWrite(PIN_LED_RED, LOW);
  digitalWrite(PIN_LED_GREEN, LOW);
  setBuzzer(false);

  pinMode(PIN_TRIG, OUTPUT);
  digitalWrite(PIN_TRIG, LOW);
  pinMode(PIN_ECHO, INPUT);

  Serial.begin(SERIAL_BAUD);

  door.attach(PIN_SERVO);
  writeServoAngle(closeDeg);
  setLeds(false);

  Wire.begin();
  lcdAddr = detectLcdAddress();
  lcd = (lcdAddr == 0x3F) ? &lcd3F : &lcd27;
  if (lcdAvailable) {
    lcd->init();
    lcd->backlight();
    lcd->clear();
    lcdShow("Home Guard", "Pintu terkunci");
  }

  Serial.println(F("HELLO guard-uno 2"));
}

void loop() {
  unsigned long now = millis();
  pollSerial();
  pollSensor(now);
  pollOutputs(now);
}
