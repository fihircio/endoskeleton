#!/usr/bin/env python3
"""Pi-side transport test: ping the servo bridge over the pigpio soft UART.

TX = GPIO26 (header pin 37), RX = GPIO16 (header pin 36), 9600 8N1.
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
    time.sleep(len(text) * 10.0 / BAUD + 0.02)
    pi.wave_delete(wave_id)


def main():
    pi = pigpio.pi()
    pi.set_mode(RX, pigpio.INPUT)
    pi.set_pull_up_down(RX, pigpio.PUD_OFF)
    pi.set_mode(TX, pigpio.OUTPUT)
    pi.write(TX, 1)

    try:
        pi.bb_serial_read_close(RX)
    except Exception:
        pass
    pi.bb_serial_read_open(RX, BAUD, 8)
    time.sleep(0.2)

    payload = json.dumps({"ping": 7}) + "\n"
    print("TX:", payload.strip())
    send(pi, payload)

    buffer = bytearray()
    deadline = time.time() + 3
    while time.time() < deadline:
        time.sleep(0.05)
        count, data = pi.bb_serial_read(RX)
        if count and data:
            buffer.extend(data)
    try:
        pi.bb_serial_read_close(RX)
    except Exception:
        pass

    text = bytes(buffer).decode("utf-8", "replace")
    print(f"received {len(buffer)} bytes")
    seen_pong = False
    for line in [l.strip() for l in text.splitlines() if l.strip()][:8]:
        print("   ", line[:120])
        if '"pong"' in line:
            seen_pong = True
    print("PONG RECEIVED" if seen_pong else "no pong found")


if __name__ == "__main__":
    main()
