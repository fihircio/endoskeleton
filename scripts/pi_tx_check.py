#!/usr/bin/env python3
"""Diagnose the Pi -> ESP direction of the soft UART.

1. Reads GPIO26 as an input: if it floats, the TX wire is not connected to
   anything (the ESP's RX pin has a pull-up, so a connected wire reads high).
2. Sends several pings spaced out, to rule out collisions with the bridge's
   1 Hz status transmission (SoftwareSerial cannot receive while sending).
"""
import json
import time

import pigpio

# Follow the real link constants so a pin change cannot silently falsify a test.
try:
    from servo_link_pigpio import TX_GPIO as TX, RX_GPIO as RX, BAUD
except ImportError:
    TX, RX, BAUD = 23, 22, 9600


def send(pi, text):
    pi.wave_clear()
    pi.wave_add_serial(TX, BAUD, text.encode())
    wave_id = pi.wave_create()
    if wave_id < 0:
        raise RuntimeError(f"wave_create failed: {wave_id}")
    pi.wave_send_once(wave_id)
    time.sleep(len(text) * 10.0 / BAUD + 0.03)
    pi.wave_delete(wave_id)


def main():
    pi = pigpio.pi()

    # --- 1. is the TX wire connected at all? -------------------------
    pi.set_mode(TX, pigpio.INPUT)
    pi.set_pull_up_down(TX, pigpio.PUD_OFF)
    time.sleep(0.2)
    raw = pi.read(TX)
    pi.set_pull_up_down(TX, pigpio.PUD_DOWN)
    time.sleep(0.3)
    down = pi.read(TX)
    pi.set_pull_up_down(TX, pigpio.PUD_UP)
    time.sleep(0.3)
    up = pi.read(TX)
    pi.set_pull_up_down(TX, pigpio.PUD_OFF)
    if down == 0 and up == 1:
        verdict = "FLOATING - TX wire not connected to the ESP"
    elif down == 1:
        verdict = "DRIVEN high - connected (ESP RX pull-up)"
    else:
        verdict = "DRIVEN low - check for a short"
    print(f"GPIO26(TX) raw={raw} pulldown={down} pullup={up} -> {verdict}")

    # --- 2. listen while pinging several times ----------------------
    pi.set_mode(RX, pigpio.INPUT)
    pi.set_pull_up_down(RX, pigpio.PUD_OFF)
    try:
        pi.bb_serial_read_close(RX)
    except Exception:
        pass
    pi.bb_serial_read_open(RX, BAUD, 8)
    time.sleep(0.2)

    pi.set_mode(TX, pigpio.OUTPUT)
    pi.write(TX, 1)

    buffer = bytearray()
    for attempt in range(1, 6):
        payload = json.dumps({"ping": attempt}) + "\n"
        send(pi, payload)
        print(f"  sent {payload.strip()}")
        deadline = time.time() + 1.2
        while time.time() < deadline:
            time.sleep(0.02)
            count, data = pi.bb_serial_read(RX)
            if count and data:
                buffer.extend(data)
        time.sleep(0.4)

    try:
        pi.bb_serial_read_close(RX)
    except Exception:
        pass

    text = bytes(buffer).decode("utf-8", "replace")
    pongs = [l for l in text.splitlines() if '"pong"' in l]
    print(f"received {len(buffer)} bytes, {len(pongs)} pong(s)")
    for line in pongs[:5]:
        print("   ", line.strip()[:100])
    if not pongs:
        print("=> ESP never heard the Pi. TX path is broken.")


if __name__ == "__main__":
    main()
