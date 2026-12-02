#!/usr/bin/env python3
"""Pigpio soft-UART link to the servo bridge (no USB port required).

The Pi's 3.5" screen covers GPIO14/15, so the hardware UART is unavailable and
every USB port is in use. This drives the bridge over two spare header pins
using pigpio's bit-banged serial:

    Pi pin 13 (GPIO27) TX  ->  Wemos D6 (GPIO12) RX
    Pi pin 15 (GPIO22) RX  <-  Wemos D7 (GPIO13) TX
    Pi pin 14 or 34 GND    --  Wemos GND

    Pin history, so this is not rediscovered:
      * 36/GPIO16 and 37/GPIO26 came first; both were then measured
        electrically damaged - header bare, pull-up enabled, line still low,
        while control pins read high. Do not use them.
      * 16/GPIO23 was tried next but never carried a signal.
      * 13/GPIO27 verified: ping returns pong and the neck moves.

Measured on this robot: 9600 8N1, clean JSON both ways, ping round-trip ~30 ms.
The protocol and the bridge's safety state machine are unchanged - this class
only replaces the transport, so it exposes the same surface as ServoLink
(set / enable / disable / estop / reset / close).

Requires pigpiod running:
    sudo systemctl start pigpiod
"""
import json
import threading
import time

try:
    import pigpio
except ImportError:  # pragma: no cover
    pigpio = None

TX_GPIO = 27   # header pin 13
RX_GPIO = 22   # header pin 15
BAUD = 9600


class PigpioServoLink:
    """Same interface as ServoLink, but over pigpio bit-banged serial."""

    def __init__(self, tx=TX_GPIO, rx=RX_GPIO, baud=BAUD, rate_hz=2.0,
                 status_timeout_s=3.0):
        # 2 Hz, not 5 Hz: the bridge is half-duplex (SoftwareSerial cannot
        # receive while it transmits its 1 Hz status), so every extra frame is
        # another chance of a collision, which the bridge reports as
        # "bad json". The 2 s command timeout is still met 4x over.
        self.tx = tx
        self.rx = rx
        self.baud = baud
        self.interval = 1.0 / rate_hz
        self.status_timeout_s = status_timeout_s

        self.pi = None
        self.target = {}
        self.enabled = False
        self.state = None            # last reported state string
        self.positions = {}          # last reported positions
        self.last_status_at = 0.0
        self.last_error = None

        self._send_lock = threading.Lock()
        self._stop = threading.Event()
        self._reader = None
        self._keepalive = None
        self._buffer = bytearray()
        self.error_count = 0
        self._log = None   # set by the owner, e.g. voice_loop.log

    # -- connection -----------------------------------------------------
    def connect(self, reset_wait=0.0):
        if pigpio is None:
            raise RuntimeError("pigpio module not installed")
        self.pi = pigpio.pi()
        if not self.pi.connected:
            raise RuntimeError("pigpiod not running (sudo systemctl start pigpiod)")

        pi = self.pi
        pi.set_mode(self.rx, pigpio.INPUT)
        pi.set_pull_up_down(self.rx, pigpio.PUD_OFF)
        pi.set_mode(self.tx, pigpio.OUTPUT)
        pi.write(self.tx, 1)  # idle high

        try:
            pi.bb_serial_read_close(self.rx)
        except Exception:
            pass
        pi.bb_serial_read_open(self.rx, self.baud, 8)

        self._stop.clear()
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._keepalive = threading.Thread(target=self._keepalive_loop, daemon=True)
        self._keepalive.start()
        return True

    def close(self):
        self._stop.set()
        if self.pi is not None:
            try:
                self.pi.bb_serial_read_close(self.rx)
            except Exception:
                pass
            try:
                self.pi.wave_clear()
            except Exception:
                pass
            try:
                self.pi.stop()
            except Exception:
                pass
            self.pi = None

    def is_alive(self):
        """True if the bridge has reported recently."""
        return (time.time() - self.last_status_at) < self.status_timeout_s

    # -- wire I/O -------------------------------------------------------
    def _write(self, obj):
        """Send one JSON line. Returns False if the transport failed."""
        if self.pi is None:
            return False
        text = json.dumps(obj) + "\n"
        try:
            with self._send_lock:
                self.pi.wave_clear()
                self.pi.wave_add_serial(self.tx, self.baud, text.encode())
                wave_id = self.pi.wave_create()
                if wave_id < 0:
                    raise RuntimeError(f"wave_create failed: {wave_id}")
                self.pi.wave_send_once(wave_id)
                # wave_send_once is asynchronous; give the bits time to leave
                # before the buffer is cleared by the next send.
                time.sleep(len(text) * 10.0 / self.baud + 0.01)
                self.pi.wave_delete(wave_id)
            return True
        except Exception as error:
            self.last_error = error
            return False

    def _read_loop(self):
        while not self._stop.is_set():
            try:
                count, data = self.pi.bb_serial_read(self.rx)
            except Exception as error:
                self.last_error = error
                time.sleep(0.5)
                continue
            if count and data:
                self._buffer.extend(data)
                while b"\n" in self._buffer:
                    line, _, rest = self._buffer.partition(b"\n")
                    self._buffer = bytearray(rest)
                    self._handle_line(line.decode("utf-8", "replace").strip())
            else:
                time.sleep(0.05)

    def _handle_line(self, line):
        if not line:
            return
        try:
            message = json.loads(line)
        except ValueError:
            return          # partial line or noise: ignore
        if "state" in message:
            self.state = message["state"]
            self.positions = message.get("positions", {})
            self.last_status_at = time.time()
            # A status means the link is healthy again: drop any stale error so
            # the console does not show a fault that already recovered.
            if self.last_error is not None and isinstance(self.last_error, str):
                self.last_error = None
        elif "pong" in message:
            self.last_status_at = time.time()
        elif "error" in message:
            self.last_error = message["error"]
            self.error_count = getattr(self, "error_count", 0) + 1
            try:
                self._log(f"bridge error: {message['error']} "
                          f"(#{self.error_count})")
            except Exception:
                pass

    def _keepalive_loop(self):
        """Re-send the target so the bridge's 2 s timeout never fires."""
        while not self._stop.is_set():
            try:
                if self.target and self.enabled:
                    self._write({"joints": dict(self.target)})
            except Exception:
                pass
            self._stop.wait(self.interval)

    # -- commands (same surface as ServoLink) ---------------------------
    def enable(self):
        self._write({"enable": True})
        self.enabled = True
        return True

    def disable(self):
        self._write({"enable": False})
        self.enabled = False
        self.target = {}

    def estop(self):
        self._write({"estop": True})
        self.enabled = False
        self.target = {}

    def reset(self):
        self._write({"reset": True})
        self.enabled = False
        self.target = {}

    def set(self, joints):
        """Send joint targets. Returns False if refused.

        A latched EMERGENCY_STOP refuses motion; the caller must say so
        instead of pretending the neck moved.
        """
        if self.state == "EMERGENCY_STOP":
            return False
        if not self.enabled:
            self.enable()
        self.target.update(joints)
        return self._write({"joints": dict(self.target)})

    def release(self, joint=None):
        if joint is None:
            self.target = {}
        else:
            self.target.pop(joint, None)
        if self.target:
            self._write({"joints": dict(self.target)})


if __name__ == "__main__":
    import sys
    link = PigpioServoLink()
    link.connect()
    time.sleep(0.6)
    print(f"state={link.state} positions={link.positions} alive={link.is_alive()}")
    print("pong test:", link._write({"ping": 1}))
    time.sleep(0.5)
    print(f"state={link.state} alive={link.is_alive()}")
    if len(sys.argv) > 1 and sys.argv[1] == "left":
        link.set({"left_neck_pan": 0.9})
        print("commanded look-left; ctrl-c to stop")
        try:
            while True:
                time.sleep(1)
                print(f"  state={link.state} pos={link.positions}")
        except KeyboardInterrupt:
            link.close()
    link.close()
