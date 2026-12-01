// Minimal link test: proves the SoftSerial wire to the Pi works, with no I2C,
// no PWM and no servo code in the way.
//
// Flash this, open the monitor at 115200, press reset.
// The Pi should receive "HELLO elberr N" twice a second on pin 36.
//
// If the Pi receives these lines, the wire and both UARTs are fine and the
// problem is inside the full bridge (it hangs before transmitting).
// If the Pi receives nothing while the LED is blinking, the wire is on the
// wrong pin or the pin cannot drive.
//
// The LED blinks a distinctive double-flash so you can tell this sketch is
// running rather than the bridge.

#include <SoftwareSerial.h>

// Same pins as servo_bridge_orig_pins.ino: RX = D6 (GPIO12), TX = D7 (GPIO13).
#define SS_RX_PIN 12
#define SS_TX_PIN 13
SoftwareSerial link(SS_RX_PIN, SS_TX_PIN);

#define PIN_LED D4   // GPIO2, active low
#define LED_MS 60

unsigned long counter = 0;
unsigned long lastSend = 0;
unsigned long lastBlink = 0;
int blinkPhase = 0;

void setup() {
  pinMode(PIN_LED, OUTPUT);
  digitalWrite(PIN_LED, HIGH);      // off
  Serial.begin(115200);             // USB monitor only
  link.begin(9600);                 // the wire to the Pi
  Serial.println();
  Serial.println(F("=== link test: TX=D7(GPIO13) @9600, 2 Hz ==="));
  Serial.println(F("If the Pi sees HELLO lines, the wire is good."));
  delay(200);
}

void loop() {
  unsigned long now = millis();

  // 2 Hz: one short line, small enough that SoftwareSerial cannot stall us.
  if (now - lastSend >= 500) {
    lastSend = now;
    counter++;
    link.print(F("HELLO elberr "));
    link.println(counter);
    Serial.print(F("sent HELLO "));
    Serial.println(counter);
  }

  // Double-blink heartbeat, so it is obvious which sketch is running.
  if (now - lastBlink >= LED_MS) {
    lastBlink = now;
    blinkPhase = (blinkPhase + 1) % 20;
    // phases 0 and 2 go low (LED on), everything else high (off)
    digitalWrite(PIN_LED, (blinkPhase == 0 || blinkPhase == 2) ? LOW : HIGH);
  }
}
