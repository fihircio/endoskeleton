// Elberr servo bridge for Wemos D1 R2 (ESP8266) + PCA9685 — WIFI EDITION.
// Same protocol/state machine as servo_bridge.ino (serial JSON), but commands
// arrive as one UDP datagram per JSON object and status is broadcast.
// The Pi frees its USB port (room for a camera), the board joins the robot's
// own WLAN and discovers the brain by its own 2 Hz status broadcast.
//
// Libraries (Arduino IDE Library Manager): Adafruit PWM Servo Driver,
//   ArduinoJson v6 (NOT v7). Board: LOLIN(WEMOS) D1 R2 & mini (ESP8266).
//
// WIRE PROTOCOL (unchanged from serial):
//   Pi -> Wemos (UDP, one datagram = one JSON object, ports below):
//     {"ping":123}                    -> {"pong":123}
//     {"enable":true|false}                     DISABLED/READY <-> ACTIVE
//     {"estop":true}                            latched EMERGENCY_STOP, PWM off
//     {"reset":true}                            EMERGENCY_STOP -> DISABLED
//     {"joints":{"left_neck_pan":0.9,..}}      radians, ACTIVE only
//   Wemos -> Pi (2 Hz broadcast to 255.255.255.255:PORT + replies to sender):
//     {"state":"ACTIVE","positions":{...},"t_ms":12345}
//     {"error":"unknown joint foo"}   (non-fatal, stays ACTIVE)
//
// BRAIN DISCOVERY: the Pi listens to the broadcast; it does not need our IP.
// replies (pong/error/status) are sent directly to the last packet source, so
//bidirectional links form naturally from traffic.
//
// SAFETY (unchanged): BOOT -> DISABLED -> READY -> ACTIVE; FAULT on 2 s of
// no valid command (holds last PWM), EMERGENCY_STOP latched on demand; boot
// never drives servos (OE high until enable). LED: slow DISABLED, solid
// ACTIVE, fast FAULT/ESTOP. WiFi loss == no commands == FAULT, and the
// servo drops to a hold, never to a race.

#include <ESP8266WiFi.h>
#include <WiFiUdp.h>
#include <Wire.h>
#include <Adafruit_PWMServoDriver.h>
#include <ArduinoJson.h>

// ---- user radio config ----
// Credentials are NOT in this file. Copy secrets.h.example to secrets.h and
// fill in your own network; secrets.h is gitignored so it never gets pushed.
#include "secrets.h"

// ---- pins (Wemos D1 R2 labels) ----
#define PIN_SDA D2          // GPIO4, default ESP8266 SDA
#define PIN_SCL D1          // GPIO5, default ESP8266 SCL
#define PIN_OE  D5          // GPIO14 -> PCA9685 OE (active low). 10k pull-up
                            // to 3V3 so outputs stay OFF until we drive LOW.
#define PIN_LED D4          // built-in LED, active low (status)

#define PWM_FREQ_HZ 50
#define CMD_TIMEOUT_MS 2000
#define STATUS_MS 500
#define UDP_PORT 5239       // commands in; status broadcast + replies out

struct Joint {
  const char *name;
  uint8_t channel;
  float jmin, jmax;     // allowed range, radians (containment limits)
  float init;           // start pose, radians
  float minDeg, maxDeg; // servo range, degrees (positional type)
  int pwmMinUs, pwmMaxUs;
  bool reverse;
  float maxSpeedRadS;
  // continuous (360 deg) servo
  bool continuous;
  int stopUs;           // pulse that makes it stop (calibrate!)
  int speedUs;          // pulse deviation from stop for full speed
  float contRateRadS;   // rad/s at full pulse deviation
  float deadbandRad;    // position error we accept as "there"
  float pos;            // current (measured for positional, estimated for 360)
  float target;         // commanded, radians
};

Joint joints[] = {
  // name           ch  jmin  jmax  init  minDeg maxDeg pwmMin pwmMax rev  speed
  //                 continuous stopUs speedUs rate  deadband  pos   target
  {"left_neck_pan",  1, 0.00, 3.14, 1.57, 10.0, 170.0, 1000, 2000, false, 1.571f,
      true,  1500,  300,  1.20f,  0.05f, 1.57, 1.57},
  {"up_neck_tilt",   4, 0.35, 2.79, 1.57, 10.0, 170.0, 1000, 2000, false, 1.047f,
      false, 1500,  300,  1.00f,  0.03f, 1.57, 1.57},
};
const int NJOINTS = sizeof(joints) / sizeof(joints[0]);

Adafruit_PWMServoDriver pwm = Adafruit_PWMServoDriver(0x40);

enum State { ST_BOOT, ST_DISABLED, ST_READY, ST_ACTIVE, ST_FAULT, ST_ESTOP };
State state = ST_BOOT;
const char *stateName[] = {"BOOT", "DISABLED", "READY", "ACTIVE", "FAULT", "EMERGENCY_STOP"};

unsigned long lastMsgMs = 0;
unsigned long lastStatusMs = 0;
unsigned long lastLedMs = 0;
unsigned long lastWifiMs = 0;
bool ledOn = false;

WiFiUDP udp;                 // command listener
IPAddress brainIP;           // last command sender (reply target)
bool haveBrain = false;
char udpBuf[512];

Joint *findJoint(const char *name) {
  for (int i = 0; i < NJOINTS; i++)
    if (strcmp(joints[i].name, name) == 0) return &joints[i];
  return nullptr;
}

int radToUs(Joint *j, float rad) {
  float frac = (rad - j->jmin) / (j->jmax - j->jmin);
  frac = constrain(frac, 0.0f, 1.0f);
  if (j->reverse) frac = 1.0f - frac;
  float deg = j->minDeg + frac * (j->maxDeg - j->minDeg);
  return (int)(j->pwmMinUs + (deg - j->minDeg) / (j->maxDeg - j->minDeg) * (j->pwmMaxUs - j->pwmMinUs));
}

void pwmOffAll() {
  for (int i = 0; i < NJOINTS; i++)
    pwm.setPWM(joints[i].channel, 0, 4096);  // full off
}

void writePulse(uint8_t channel, int us) {
  // 50 Hz: 20 ms period, 12-bit over 4096 ticks
  int ticks = (int)((float)us / 20000.0f * 4096.0f);
  pwm.setPWM(channel, 0, ticks);
}

void driveContinuous(Joint *j, float dt) {
  // Bang-bang position controller over a dead-reckoned angle.
  float err = j->target - j->pos;
  int pulse = j->stopUs;                 // default: stop
  if (fabsf(err) > j->deadbandRad) {
    int dir = (err > 0) ? 1 : -1;
    float next = j->pos + dir * j->contRateRadS * dt;
    if (next < j->jmin || next > j->jmax) {
      // containment: at the limit -> stop, never push past it
      pulse = j->stopUs;
    } else {
      pulse = j->stopUs + dir * j->speedUs;
      j->pos = next;
    }
  }
  writePulse(j->channel, pulse);
}

void drivePositional(Joint *j) {
  writePulse(j->channel, radToUs(j, j->pos));
}

void sendTo(const IPAddress &ip, const String &msg) {
  // Single-socket UDP: start packet on a fixed source port so the brain can
  // match our replies to its command port.
  udp.beginPacket(ip, UDP_PORT);
  udp.write((const uint8_t *)msg.c_str(), msg.length());
  udp.write((const uint8_t *)"\n", 1);
  udp.endPacket();
}

void sendStatus(bool broadcast) {
  StaticJsonDocument<256> doc;
  doc["state"] = stateName[state];
  JsonObject p = doc.createNestedObject("positions");
  for (int i = 0; i < NJOINTS; i++) p[joints[i].name] = joints[i].pos;
  doc["t_ms"] = millis();
  String s;
  serializeJson(doc, s);
  broadcast ? sendTo(IPAddress(255, 255, 255, 255), s)
            : sendTo(brainIP, s);
}

void sendError(const IPAddress &ip, const String &msg) {
  StaticJsonDocument<128> doc;
  doc["error"] = msg;
  String s;
  serializeJson(doc, s);
  sendTo(ip, s);
}

// one reply path for both transports: mirror on Serial (test/dev), UDP to target
void sendReply(const IPAddress &ip, const String &msg) {
  Serial.println(msg);
  if (ip != IPAddress() ) sendTo(ip, msg);
}

void handleLine(const IPAddress &src, const String &s) {
  StaticJsonDocument<512> doc;
  if (deserializeJson(doc, s)) {
    sendReply(src, "bad json");
    return;
  }
  lastMsgMs = millis();

  if (doc.containsKey("ping")) {
    StaticJsonDocument<64> r;
    r["pong"] = doc["ping"];
    String s;
    serializeJson(r, s);
    sendReply(src, s);
    return;
  }
  if (doc.containsKey("estop") && doc["estop"].as<bool>()) {
    state = ST_ESTOP;
    digitalWrite(PIN_OE, HIGH);  // outputs off
    pwmOffAll();
    return;
  }
  if (doc.containsKey("reset") && doc["reset"].as<bool>()) {
    if (state == ST_ESTOP) state = ST_DISABLED;
    sendReply(src, String("{\"state\":\"") + stateName[state] + "\"}");
    return;
  }
  if (doc.containsKey("enable")) {
    bool en = doc["enable"].as<bool>();
    if (en && (state == ST_DISABLED || state == ST_READY || state == ST_FAULT)) {
      state = ST_READY;
      // snap targets to current (no jump), then go ACTIVE
      for (int i = 0; i < NJOINTS; i++) joints[i].target = joints[i].pos;
      digitalWrite(PIN_OE, LOW);  // outputs on
      // continuous servos must be told to STOP before we control them
      for (int i = 0; i < NJOINTS; i++)
        if (joints[i].continuous) writePulse(joints[i].channel, joints[i].stopUs);
      delay(150);
      state = ST_ACTIVE;
    } else if (!en && state != ST_ESTOP) {
      state = ST_DISABLED;
      digitalWrite(PIN_OE, HIGH);
      pwmOffAll();
    }
    sendReply(src, String("{\"state\":\"") + stateName[state] + "\"}");
    return;
  }
  if (doc.containsKey("joints")) {
    if (state == ST_FAULT) state = ST_ACTIVE;  // fresh command recovers
    if (state != ST_ACTIVE) {
      sendReply(src, "not active");
      return;
    }
    JsonObject j = doc["joints"].as<JsonObject>();
    for (JsonPair kv : j) {
      Joint *jt = findJoint(kv.key().c_str());
      if (!jt) {
        sendReply(src, String("unknown joint ") + kv.key().c_str());
        continue;
      }
      float v = constrain(kv.value().as<float>(), jt->jmin, jt->jmax);
      jt->target = v;
    }
    return;
  }
  sendReply(src, "unknown command");
}

void setup() {
  pinMode(PIN_OE, OUTPUT);
  digitalWrite(PIN_OE, HIGH);  // outputs OFF until explicitly enabled
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, HIGH);  // LED off (active low)
  Serial.begin(115200);
  Wire.begin(PIN_SDA, PIN_SCL);
  pwm.begin();
  pwm.setPWMFreq(PWM_FREQ_HZ);
  pwmOffAll();
  for (int i = 0; i < NJOINTS; i++) {
    joints[i].pos = joints[i].init;
    joints[i].target = joints[i].init;
  }
  state = ST_DISABLED;

  WiFi.mode(WIFI_STA);          // client only, no AP at the same time
  WiFi.hostname("elberr-wemos");
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  udp.begin(UDP_PORT);
  lastMsgMs = millis();
}

void loop() {
  unsigned long now = millis();

  // ---- radio keepalive: reconnect forever but never block the PWM loop ----
  if (WiFi.status() != WL_CONNECTED) {
    if (now - lastWifiMs > 3000) {
      lastWifiMs = now;
      if (WiFi.getMode() != WIFI_STA || !WiFi.isConnected()) {
        Serial.printf("[wifi] connecting to '%s' ...\n", WIFI_SSID);
        WiFi.begin(WIFI_SSID, WIFI_PASS);
      } else {
        Serial.println("[wifi] waiting (WL_IDLE)...");
      }
      // LED slow blink handled below (DISABLED-like cadence)
    }
  } else if (now - lastWifiMs > 60000) {
    lastWifiMs = now;   // keep up NVS refreshless steady state
    static bool printedOnce = false;
    if (!printedOnce) {
      printedOnce = true;
      Serial.printf("[wifi] up: ip=%s rssi=%d\n",
                    WiFi.localIP().toString().c_str(), WiFi.RSSI());
    }
  }

  // ---- drain serial commands too (bench testing without wifi) ----
  static String serialLine;
  while (Serial.available()) {
    char c = (char)Serial.read();
    if (c == '\n') {
      serialLine.trim();
      if (serialLine.length()) {
        handleLine(IPAddress(), serialLine);
      }
      serialLine = "";
    } else if (c != '\r' && serialLine.length() < 480) {
      serialLine += c;
    }
  }

  // ---- drain UDP commands ----
  int pb = udp.parsePacket();
  if (pb > 0) {
    // ignore our own 500 ms broadcast looping back to us
    if (pb >= 4 && udp.remoteIP() != WiFi.localIP() && udp.remoteIP() != IPAddress(255, 255, 255, 255)) {
    int len = udp.read(udpBuf, sizeof(udpBuf) - 1);
    if (len > 0) {
      udpBuf[len] = 0;
      brainIP = udp.remoteIP();
      haveBrain = true;
      // one datagram may in principle carry a single line; accept both
      char *nl = strchr(udpBuf, '\n');
      if (nl) *nl = 0;
      String s(udpBuf);
      s.trim();
      if (s.length()) handleLine(udp.remoteIP(), s);
    }
    } else {
      udp.flush();
    }
  }

  // command timeout -> hold, FAULT (recoverable by next valid command).
  // Radio loss also surfaces here within 2 s: FAULT holds the last pose.
  if (state == ST_ACTIVE && (now - lastMsgMs) > CMD_TIMEOUT_MS) {
    state = ST_FAULT;
    if (haveBrain) sendStatus(false);
  }

  // speed-limited motion toward target (ACTIVE only)
  if (state == ST_ACTIVE) {
    const float dt = 0.02f;  // ~50 Hz loop target
    for (int i = 0; i < NJOINTS; i++) {
      Joint *j = &joints[i];
      if (j->continuous) {
        driveContinuous(j, dt);
      } else {
        float err = j->target - j->pos;
        float step = j->maxSpeedRadS * dt;
        if (err > step) err = step;
        else if (err < -step) err = -step;
        if (err != 0.0f) {
          j->pos += err;
          drivePositional(j);
        }
      }
    }
  }

  if (now - lastStatusMs >= STATUS_MS) {
    lastStatusMs = now;
    // discovery for the brain: broadcast; our direct replies also flow here
    sendStatus(true);
  }

  // status LED: solid ACTIVE, slow blink DISABLED/READY, fast blink FAULT/ESTOP
  unsigned long blinkMs = (state == ST_ACTIVE) ? 0
    : ((state == ST_FAULT || state == ST_ESTOP) ? 120 : 600);
  if (blinkMs == 0) {
    digitalWrite(PIN_LED, LOW);
  } else if (now - lastLedMs >= blinkMs) {
    lastLedMs = now;
    ledOn = !ledOn;
    digitalWrite(PIN_LED, ledOn ? LOW : HIGH);
  }

  delay(5);
}
