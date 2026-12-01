
#!/usr/bin/env python3
"""
Elberr Neck Servo Test
======================

Tests six named neck positions:

PAN:
    CENTER -> LEFT -> CENTER -> RIGHT -> CENTER

TILT:
    CENTER -> UP -> CENTER -> DOWN -> CENTER

Usage:
    python3 scripts/test_servos.py
    python3 scripts/test_servos.py --port /dev/cu.usbserial-1120
    python3 scripts/test_servos.py --udp 192.168.1.100
    python3 scripts/test_servos.py --dwell 1.0

Ctrl-C requests an emergency stop from the bridge.

IMPORTANT:
- Targets are logical radians interpreted by your firmware.
- Verify actual physical directions before running a full test.
- Dwell controls the pause between commands, not servo motor speed.
"""

import argparse
import glob
import json
import socket
import sys
import threading
import time

# ------------------------------------------------------------
# CONFIGURATION
# ------------------------------------------------------------

SERIAL_BAUD = 115200
UDP_PORT = 5239

# Joint name -> (servo channel, label)
PAN_JOINT = ("left_neck_pan", 1, "Neck Pan")
TILT_JOINT = ("up_neck_tilt", 4, "Neck Tilt")

# Initial logical targets in radians.
# Calibrate these against your actual mechanical mounting.

PAN_CENTER = 1.57
PAN_LEFT = 2.00
PAN_RIGHT = 1.14

TILT_CENTER = 1.40
TILT_UP = 2.00
TILT_DOWN = 0.80

# Pause after each command.
DEFAULT_DWELL = 0.8

# Target sequences. Each endpoint returns to center.
PAN_TARGETS = [
    ("CENTER", PAN_CENTER),
    ("LEFT", PAN_LEFT),
    ("CENTER", PAN_CENTER),
    ("RIGHT", PAN_RIGHT),
    ("CENTER", PAN_CENTER),
]

TILT_TARGETS = [
    ("CENTER", TILT_CENTER),
    ("UP", TILT_UP),
    ("CENTER", TILT_CENTER),
    ("DOWN", TILT_DOWN),
    ("CENTER", TILT_CENTER),
]


# ------------------------------------------------------------
# BRIDGE TRANSPORT
# ------------------------------------------------------------

class Bridge:
    """Serial or UDP JSON transport for the servo bridge."""

    def __init__(self, serial_port=None, udp_ip=None):
        self.mode = "serial" if serial_port else "udp"

        self._ser = None
        self._udp = None
        self._udp_addr = None
        self._pending = b""

        self._write_lock = threading.Lock()
        self._stop_keepalive = threading.Event()
        self._keepalive = None

        if serial_port:
            import serial

            print(
                f"Opening {serial_port} "
                f"at {SERIAL_BAUD} baud..."
            )

            self._ser = serial.Serial(
                port=serial_port,
                baudrate=SERIAL_BAUD,
                timeout=0.1,
                write_timeout=1.0,
            )

            # Opening a serial port may reset the microcontroller.
            time.sleep(2.0)
            self._ser.reset_input_buffer()

        else:
            self._udp = socket.socket(
                socket.AF_INET,
                socket.SOCK_DGRAM,
            )
            self._udp.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_BROADCAST,
                1,
            )
            self._udp.bind(("", UDP_PORT))

            self._udp_addr = (
                (udp_ip, UDP_PORT)
                if udp_ip
                else ("<broadcast>", UDP_PORT)
            )

        # The keepalive sends only; the main thread reads responses.
        self._keepalive = threading.Thread(
            target=self._keepalive_loop,
            daemon=True,
        )
        self._keepalive.start()

    def send(self, obj):
        """Send a JSON command."""
        message = json.dumps(
            obj,
            separators=(",", ":"),
        )

        try:
            with self._write_lock:
                if self.mode == "serial":
                    if self._ser is None or not self._ser.is_open:
                        raise RuntimeError("Serial port is closed")

                    self._ser.write(
                        (message + "\n").encode("utf-8")
                    )
                    self._ser.flush()

                else:
                    self._udp.sendto(
                        message.encode("utf-8"),
                        self._udp_addr,
                    )

            return True

        except (OSError, RuntimeError) as exc:
            print(
                f"\n[Send error] {exc}",
                file=sys.stderr,
            )
            return False

    def read_line(self, timeout=0.2):
        """Read one JSON line from serial or one UDP datagram."""
        if self.mode == "serial":
            return self._line_from_serial(timeout)

        try:
            self._udp.settimeout(timeout)
            data, _address = self._udp.recvfrom(4096)
            return data.decode("utf-8", "replace").strip()

        except socket.timeout:
            return None

        except OSError as exc:
            print(
                f"\n[UDP read error] {exc}",
                file=sys.stderr,
            )
            return None

    def _line_from_serial(self, timeout):
        """Preserve additional complete lines received in one read."""
        deadline = time.monotonic() + max(0.0, timeout)

        while True:
            if b"\n" in self._pending:
                line, _, remainder = self._pending.partition(b"\n")
                self._pending = remainder

                return line.decode(
                    "utf-8",
                    "replace",
                ).strip()

            remaining = deadline - time.monotonic()

            if remaining <= 0:
                return None

            try:
                if self._ser.in_waiting:
                    data = self._ser.read(self._ser.in_waiting)
                    self._pending += data
                else:
                    time.sleep(min(0.01, remaining))

            except OSError as exc:
                print(
                    f"\n[Serial read error] {exc}",
                    file=sys.stderr,
                )
                return None

    def _keepalive_loop(self):
        """Periodically ping the bridge to maintain its connection."""
        sequence = 0

        while not self._stop_keepalive.is_set():
            self.send({"ping": sequence})
            sequence += 1

            if self._stop_keepalive.wait(0.7):
                break

    def close(self):
        """Stop keepalive and release resources."""
        self._stop_keepalive.set()

        if self._keepalive is not None:
            self._keepalive.join(timeout=1.5)

        if self._ser is not None:
            try:
                if self._ser.is_open:
                    self._ser.close()
            except OSError:
                pass

        if self._udp is not None:
            try:
                self._udp.close()
            except OSError:
                pass


# ------------------------------------------------------------
# RESPONSE HANDLING
# ------------------------------------------------------------

def parse_json(line):
    """Parse a JSON object, or return None."""
    if not line:
        return None

    try:
        result = json.loads(line)
        return result if isinstance(result, dict) else None
    except (ValueError, TypeError):
        return None


def wait_for_pong(bridge, expected, timeout=2.0):
    """Confirm the board returns the matching ping identifier."""
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()

        line = bridge.read_line(
            timeout=min(0.2, remaining)
        )

        frame = parse_json(line)

        if frame is not None and frame.get("pong") == expected:
            return True

    return False


def read_status(bridge, timeout=0.5):
    """Read status frames, ignoring pong and unrelated messages."""
    deadline = time.monotonic() + timeout
    latest = None

    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()

        line = bridge.read_line(
            timeout=min(0.15, remaining)
        )

        frame = parse_json(line)

        if frame is None:
            continue

        if any(
            key in frame
            for key in ("state", "positions", "error")
        ):
            latest = frame

    return latest


# ------------------------------------------------------------
# POSITION TESTING
# ------------------------------------------------------------

def move_joint(
    bridge,
    joint_name,
    channel,
    label,
    targets,
    dwell=DEFAULT_DWELL,
):
    """Visit labelled positions in sequence."""

    print(f"\n--- {label} | Channel {channel} ---")

    for index, (point_name, target) in enumerate(targets, start=1):
        degrees = target * 57.2957795

        print(
            f"[{index}/{len(targets)}] "
            f"{point_name:>6} | "
            f"{target:.2f} rad | "
            f"{degrees:.0f} logical degrees"
        )

        if not bridge.send(
            {"joints": {joint_name: target}}
        ):
            raise RuntimeError(
                f"Failed to send {point_name} target "
                f"for {joint_name}"
            )

        # Pause at the commanded point before the next command.
        time.sleep(dwell)

    print(f"Completed {label} sequence.")


# ------------------------------------------------------------
# MAIN
# ------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="Elberr six-point neck positioning test"
    )

    parser.add_argument(
        "--port",
        help="Serial port, e.g. /dev/cu.usbserial-1120",
    )

    parser.add_argument(
        "--udp",
        metavar="IP",
        help="Board IP address for UDP/Wi-Fi mode",
    )

    parser.add_argument(
        "--dwell",
        type=float,
        default=DEFAULT_DWELL,
        help=(
            "Pause after each target in seconds "
            f"(default: {DEFAULT_DWELL})"
        ),
    )

    args = parser.parse_args()

    if args.dwell <= 0:
        parser.error("--dwell must be greater than zero")

    if args.port and args.udp:
        parser.error("Choose either --port or --udp, not both")

    # Select transport.
    if args.port:
        port = args.port
    elif args.udp:
        port = None
    else:
        available_ports = sorted(
            glob.glob("/dev/cu.usb*")
        )

        if not available_ports:
            print(
                "No USB serial device found. "
                "Use --udp IP for Wi-Fi mode."
            )
            return 1

        port = available_ports[0]

    transport = (
        f"serial {port}"
        if port
        else f"UDP {args.udp}:{UDP_PORT}"
    )

    print("=" * 55)
    print("ELBERR NECK POSITION TEST")
    print("=" * 55)
    print(f"Transport: {transport}")
    print(f"Dwell:     {args.dwell:.2f} seconds per target")
    print()
    print("PAN:")
    print("  CENTER -> LEFT -> CENTER -> RIGHT -> CENTER")
    print("TILT:")
    print("  CENTER -> UP -> CENTER -> DOWN -> CENTER")
    print()
    print("SAFETY CHECK:")
    print("- Clear the mechanism's range of movement.")
    print("- Keep hands and cables away from moving parts.")
    print("- Confirm the initial target range is mechanically safe.")
    print("- Have independent access to servo power.")
    print("=" * 55)

    bridge = None
    outputs_may_be_enabled = False

    try:
        bridge = Bridge(
            serial_port=port,
            udp_ip=args.udp,
        )

        # Step 1: Verify actual communication.
        print("\n[1/4] Checking board communication...")

        ping_id = 12345

        if not bridge.send({"ping": ping_id}):
            print("FAIL: Could not send ping.")
            return 1

        if not wait_for_pong(
            bridge,
            expected=ping_id,
            timeout=2.0,
        ):
            print("FAIL: No matching pong received.")
            print(
                "Check the firmware, serial port, "
                "and any other app using the port."
            )
            return 1

        print("PASS: Board returned the matching pong.")

        # Step 2: Enable the outputs.
        print("\n[2/4] Enabling servo outputs...")

        if not bridge.send({"enable": True}):
            raise RuntimeError("Could not send enable command")

        outputs_may_be_enabled = True

        status = read_status(bridge, timeout=0.8)

        if status is None:
            raise RuntimeError(
                "No status frame received after enabling. "
                "Stopping before movement."
            )

        print(
            f"Status received: state={status.get('state')}"
        )

        # Step 3: Test pan and tilt.
        print("\n[3/4] Running labelled positioning tests...")

        move_joint(
            bridge=bridge,
            joint_name=PAN_JOINT[0],
            channel=PAN_JOINT[1],
            label=PAN_JOINT[2],
            targets=PAN_TARGETS,
            dwell=args.dwell,
        )

        move_joint(
            bridge=bridge,
            joint_name=TILT_JOINT[0],
            channel=TILT_JOINT[1],
            label=TILT_JOINT[2],
            targets=TILT_TARGETS,
            dwell=args.dwell,
        )

        # Step 4: Disable outputs.
        print("\n[4/4] Disabling servo outputs...")

        if not bridge.send({"enable": False}):
            raise RuntimeError("Could not send disable command")

        outputs_may_be_enabled = False

        status = read_status(bridge, timeout=0.8)

        if status is not None:
            print(
                f"Final status: state={status.get('state')}"
            )
        else:
            print("Disable command sent; no final status received.")

        print("\nPosition test complete.")
        return 0

    except KeyboardInterrupt:
        print("\nInterrupted by user.")

        if bridge is not None:
            print("Requesting bridge emergency stop...")
            bridge.send({"estop": True})

        return 130

    except Exception as exc:
        print(f"\nERROR: {exc}", file=sys.stderr)

        if bridge is not None and outputs_may_be_enabled:
            print("Requesting bridge emergency stop...")
            bridge.send({"estop": True})

        return 1

    finally:
        if bridge is not None:
            bridge.close()


if __name__ == "__main__":
    sys.exit(main())
