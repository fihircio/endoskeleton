#!/usr/bin/env python3
"""Find and test the UART link between the Pi and the Wemos servo bridge.

The Pi has no free hardware UART (GPIO14/15 are under the 3.5" screen), so the
link is bit-banged on two spare pins via pigpio: one pin receives, the other
transmits. This tool discovers which is which and at what baud rate.

  python3 uart_probe.py            # listen on both pins, then ping
  python3 uart_probe.py --reset    # also power-cycle nothing, just restart pigpiod

What it does, in order:
  1. makes sure pigpiod is running;
  2. listens on each candidate pin at each baud rate and prints anything that
     decodes as text (the bridge sends JSON status at 2 Hz and a boot line at
     startup, so a wired, powered board is immediately visible);
  3. tries {"ping":N} out of the other pin at each baud and waits for
     {"pong":N}, which proves the link works in both directions.

If step 2 shows nothing at any baud on any pin, the board is not transmitting:
check its power, its ground, and that the servo_bridge sketch is flashed.
"""
import argparse
import subprocess
import sys
import time

CANDIDATE_PINS = [16, 26]     # Pi GPIO16 = header pin 36, GPIO26 = pin 37
BAUD_RATES = [19200, 115200, 9600, 38400]


def ensure_pigpiod():
    state = subprocess.run(["systemctl", "is-active", "pigpiod"],
                           capture_output=True, text=True).stdout.strip()
    if state == "active":
        return True
    subprocess.run(["sudo", "-n", "systemctl", "start", "pigpiod"],
                   capture_output=True)
    time.sleep(2)
    state = subprocess.run(["systemctl", "is-active", "pigpiod"],
                           capture_output=True, text=True).stdout.strip()
    return state == "active"


def printable(data):
    """Text if the bytes look like our JSON protocol, else None."""
    if not data:
        return None
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return None
    good = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    if good / max(len(text), 1) < 0.9:
        return None
    return text.strip()


def listen(pi, gpio, baud, seconds=4.0):
    try:
        pi.bb_serial_read_close(gpio)
    except Exception:
        pass
    try:
        pi.bb_serial_read_open(gpio, baud, 8)
    except Exception as error:
        print(f"  GPIO{gpio} @ {baud}: cannot open ({error})")
        return b""
    collected = bytearray()
    deadline = time.time() + seconds
    try:
        while time.time() < deadline:
            time.sleep(0.2)
            count, data = pi.bb_serial_read(gpio)
            if count and data:
                collected.extend(data)
    finally:
        try:
            pi.bb_serial_read_close(gpio)
        except Exception:
            pass
    return bytes(collected)


def send(pi, gpio, baud, text):
    """Bit-bang TX with a pigpio wave, adapting to either API signature."""
    payload = text.encode()
    # wave_add_serial needs the pin in OUTPUT mode and no pending wave.
    try:
        pi.wave_clear()
        pi.set_mode(gpio, pigpio.OUTPUT)
    except Exception:
        pass
    pid = None
    try:
        pid = pi.wave_add_serial(gpio, 8, baud, payload)
    except TypeError:
        try:
            pid = pi.wave_add_serial(gpio, baud, payload)
        except Exception as error:
            print(f"  TX on GPIO{gpio} @ {baud} failed: {error}")
            return False
    except Exception as error:
        print(f"  TX on GPIO{gpio} @ {baud} failed: {error}")
        return False
    if pid is None or pid < 0:
        print(f"  TX on GPIO{gpio} @ {baud}: wave_add_serial returned {pid}")
        return False
    pi.wave_send_once(pid)
    time.sleep(max(0.05, len(payload) * 10.0 / baud))
    try:
        pi.wave_delete(pid)
    except Exception:
        pass
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-seconds", type=float, default=4.0)
    ap.add_argument("--pins", default=",".join(str(p) for p in CANDIDATE_PINS))
    args = ap.parse_args()

    pins = [int(p) for p in args.pins.split(",") if p.strip()]
    if not ensure_pigpiod():
        print("pigpiod is not running and could not be started")
        return 2
    global pigpio
    import pigpio
    pi = pigpio.pi()
    if not pi.connected:
        print("cannot connect to pigpiod")
        return 2

    print("Pin levels before testing:")
    for gpio in pins:
        print(f"  GPIO{gpio}: level={pi.read(gpio)} "
              f"(an idle UART TX from a powered board reads 1)")
    print()

    found = []
    print(f"Listening on {pins} for {args.listen_seconds:.0f}s per baud ...")
    for gpio in pins:
        for baud in BAUD_RATES:
            raw = listen(pi, gpio, baud, args.listen_seconds)
            text = printable(raw)
            if raw:
                print(f"  GPIO{gpio} @ {baud}: {len(raw)} bytes")
                if text:
                    print(f"    text: {text[:300]!r}")
                    found.append((gpio, baud))
            else:
                print(f"  GPIO{gpio} @ {baud}: nothing")
    print()

    if found:
        print("Received data, so this pin is the RX line.")
    else:
        print("No bytes decoded at any baud on any pin.")
        print("The board is not transmitting: check power, ground, "
              "and that the sketch is running.")

    # Ping test: transmit out of one pin, listen on the other.
    print("\nPing test:")
    working = None
    for tx_pin in pins:
        rx_pin = [p for p in pins if p != tx_pin][0]
        for baud in BAUD_RATES:
            if not send(pi, tx_pin, baud, '{"ping":42}\n'):
                continue
            raw = listen(pi, rx_pin, baud, 2.0)
            text = printable(raw) or ""
            if "pong" in text:
                print(f"  TX GPIO{tx_pin} -> RX GPIO{rx_pin} @ {baud}: PONG "
                      f"({text[:120]!r})")
                working = (rx_pin, tx_pin, baud)
                break
            elif raw:
                print(f"  TX GPIO{tx_pin} -> RX GPIO{rx_pin} @ {baud}: "
                      f"{len(raw)} bytes, no pong ({text[:80]!r})")
        if working:
            break

    pi.stop()
    print()
    if working:
        rx_pin, tx_pin, baud = working
        print(f"WORKING LINK: RX=GPIO{rx_pin} TX=GPIO{tx_pin} baud={baud}")
        print(f"Use: ELBERR_SERVO_RX={rx_pin} ELBERR_SERVO_TX={tx_pin} "
              f"ELBERR_SERVO_BAUD={baud}")
        return 0
    print("No working link found.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
