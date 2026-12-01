// I2C pin scanner for the Elberr servo bridge.
//
// There is exactly one PCA9685 on the bus, at address 0x40. The Wemos
// silkscreen on this board does not match the standard D1 mappings (we have
// measured D0/D1 behaving as GPIO16/GPIO5, and D4/D3 finding no device), so
// instead of guessing, this sketch tries every plausible SDA/SCL pair and
// prints which one answers.
//
// Flash once, open the serial monitor at 115200, press reset, and read the
// result. GPIO1/GPIO3 are deliberately avoided - they are the USB UART.
//
// Safety: this sketch never touches the PCA9685 OE line or any PWM register.
// It only probes. Servo outputs stay as the module's own pull-up leaves them.

#include <Wire.h>

#define PCA_ADDR 0x40

struct Pair {
  uint8_t sda;
  uint8_t scl;
  const char *label;
};

// ESP8266 pin numbers (D-numbers are the board's silkscreen, which is suspect).
const Pair PAIRS[] = {
  {4,  5,  "D2 / D1   (library default)"},
  {2,  0,  "D4 / D3   (what we tried)"},
  {5,  4,  "D1 / D2   (reversed)"},
  {0,  2,  "D3 / D4   (reversed)"},
  {14, 12, "D5 / D6"},
  {12, 14, "D6 / D5   (reversed)"},
  {13, 12, "D7 / D6"},
  {12, 13, "D6 / D7   (reversed)"},
  {4,  12, "D2 / D6"},
  {2,  12, "D4 / D6"},
  {4,  13, "D2 / D7"},
  {2,  13, "D4 / D7"},
  {5,  12, "D1 / D6"},
  {14, 13, "D5 / D7"},
};
const int NPAIRS = sizeof(PAIRS) / sizeof(PAIRS[0]);

int scanBus(uint8_t sda, uint8_t scl) {
  Wire.begin(sda, scl);
  Wire.beginTransmission(PCA_ADDR);
  uint8_t err = Wire.endTransmission();
  Wire.end();
  return err;
}

void setup() {
  Serial.begin(115200);
  delay(300);
  Serial.println();
  Serial.println(F("=== Elberr I2C scan for PCA9685 @ 0x40 ==="));

  int found = 0;
  for (int i = 0; i < NPAIRS; i++) {
    int err = scanBus(PAIRS[i].sda, PAIRS[i].scl);
    Serial.print(F("  sda=GPIO"));
    Serial.print(PAIRS[i].sda);
    Serial.print(F(" scl=GPIO"));
    Serial.print(PAIRS[i].scl);
    Serial.print(F("  "));
    Serial.print(PAIRS[i].label);
    Serial.print(F("  -> "));
    if (err == 0) {
      Serial.println(F("FOUND  <-- use this pair"));
      found++;
    } else if (err == 2) {
      Serial.println(F("no device (bus OK)"));
    } else {
      Serial.println(err == 3 ? F("NACK data") : F("bus error"));
    }
    delay(120);
  }

  Serial.println();
  if (found == 0) {
    Serial.println(F("RESULT: PCA9685 not found on any pair."));
    Serial.println(F("  -> check PCA VCC and GND first, then the SDA/SCL wires."));
  } else if (found == 1) {
    Serial.println(F("RESULT: exactly one pair works - report that line."));
  } else {
    Serial.println(F("RESULT: several pairs respond - report all of them."));
  }
  Serial.println(F("=== scan complete; reset to run again ==="));
}

void loop() {
  delay(1000);
}
