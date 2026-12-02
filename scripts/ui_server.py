#!/usr/bin/env python3
"""HTTP API + web console for Elberr, served from inside elberr-voice.

Why inside: exactly one process may own the servo link (pigpio's RX is
daemon-wide, so a second opener goes silent). This module is therefore a
thread, not a server process. It reuses the loop's SERVO object and its
intent router, and it never talks to hardware itself.

Typed text goes onto a queue (`take_job()`), which the voice loop drains on
the same thread that runs spoken commands. So "look left" takes exactly the
same path either way, and a typed line can never race a spoken turn for the
servos or the speaker. The HTTP thread parks on an event until the loop
answers.

  GET    /                   the console
  POST   /api/text           {"text": "look left"} -> {ok, reply, source, ms}
  GET    /api/state          servo, brain, mic, host
  GET    /api/telemetry      brain / tts timings and link counters
  POST   /api/estop          latched stop
  POST   /api/resume         clear the latch
  GET    /api/memory         saved facts
  DELETE /api/memory/{i}     forget one
  POST   /api/photo          {"eye": "left|right|both"} -> path + description
  GET    /api/photo/latest   newest JPEG
  POST   /api/mood           {"mood": "happy"}
  GET    /api/health         liveness only

LAN-only, no auth: the same trust boundary the voice loop already has.
"""
import json
import os
import queue
import hmac
import re
import secrets
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = int(os.environ.get("ELBERR_UI_PORT", "8090"))
HERE = os.path.dirname(os.path.abspath(__file__))
PAGE_FILE = os.path.join(HERE, "ui.html")
PHOTOS = os.path.expanduser("~/brain/photos")
TEXT_TIMEOUT_S = float(os.environ.get("ELBERR_UI_TEXT_TIMEOUT", "45"))
ACK_TIMEOUT_S = 4.0    # total budget to get an estop/resume confirmed
ACK_RETRY_S = 0.45     # re-send interval while unconfirmed
MAX_BODY = 64 * 1024
# A typed line older than this must NOT execute: the browser may have given up
# and the user has moved on. Without this a slow turn could run a stale
# command long after the console stopped waiting (observed ~15 s late).
# A motion command is still meaningful after a few seconds, and a user often
# clicks centre/down/left/right in quick succession - each one speaks a short
# reply, so the last can wait ~15 s. 8 s dropped those; 20 s keeps a burst
# intact while still discarding genuinely stale intent.
MAX_JOB_AGE_S = float(os.environ.get("ELBERR_UI_JOB_MAX_AGE", "20"))
QUEUE_MAX = 4          # keep the newest lines; a backlog is never useful
TOKEN_FILE = os.path.expanduser("~/brain/ui_token")
UI_TOKEN = os.environ.get("ELBERR_UI_TOKEN", "")

MOODS = ("normal", "happy", "sleepy", "surprised", "sleep", "listening",
         "photo", "angry", "tired", "curious", "laugh", "confused")

_ctx = {}
_queue = queue.Queue(maxsize=QUEUE_MAX)
_photo_lock = threading.Lock()


class TextJob:
    """One typed line, handed to the loop and answered in place."""

    __slots__ = ("text", "event", "result", "created", "cancelled")

    def __init__(self, text):
        self.text = text
        self.event = threading.Event()
        self.result = None
        self.created = time.time()
        self.cancelled = False

    def age(self):
        return time.time() - self.created

    def stale(self):
        return self.cancelled or self.age() > MAX_JOB_AGE_S

    def finish(self, result):
        if not self.event.is_set():
            self.result = result
            self.event.set()


def enqueue(job):
    """Queue a typed line, keeping only the newest QUEUE_MAX."""
    try:
        _queue.put_nowait(job)
    except queue.Full:
        try:
            dropped = _queue.get_nowait()
            dropped.finish({"ok": False, "expired": True,
                            "error": "superseded by a newer command",
                            "text": dropped.text})
        except queue.Empty:
            pass
        try:
            _queue.put_nowait(job)
        except queue.Full:
            job.finish({"ok": False, "expired": True,
                        "error": "console busy", "text": job.text})


def take_job():
    """Called by the voice loop each iteration. None when nobody is typing.

    Stale jobs are discarded here, never executed: if the caller already
    timed out (or the line waited too long) running it would move the robot
    on an intent the user has forgotten about.
    """
    while True:
        try:
            job = _queue.get_nowait()
        except queue.Empty:
            return None
        if job.stale():
            job.finish({"ok": False, "expired": True,
                        "error": f"dropped: {job.age():.1f}s old",
                        "text": job.text})
            try:
                _ctx["log"]("ELBERR",
                            f"ui: dropped stale command ({job.age():.1f}s old)")
            except Exception:
                pass
            continue
        return job


# --- host facts -------------------------------------------------------
def _read(path, default=""):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return default


def _uptime_s():
    try:
        return float(_read("/proc/uptime").split()[0])
    except (ValueError, IndexError):
        return 0.0


def _cpu_temp():
    """SoC temperature. Cheap enough to read on every poll."""
    raw = _read("/sys/class/thermal/thermal_zone0/temp")
    try:
        return round(int(raw) / 1000.0, 1)
    except (TypeError, ValueError):
        return None


def _wifi_dbm():
    try:
        out = subprocess.run(["iw", "dev", "wlan0", "link"],
                             capture_output=True, text=True, timeout=2).stdout
        match = re.search(r"signal:\s*(-\d+)\s*dBm", out)
        if match:
            return int(match.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _latest_photo():
    best = None
    try:
        for name in os.listdir(PHOTOS):
            if not name.lower().endswith((".jpg", ".jpeg")):
                continue
            path = os.path.join(PHOTOS, name)
            try:
                stamp = os.path.getmtime(path)
            except OSError:
                continue
            if best is None or stamp > best[0]:
                best = (stamp, path)
    except OSError:
        return None
    return best[1] if best else None


def _servo_snapshot():
    link = _ctx["servo"]()
    if link is None:
        return {"connected": False, "state": "OFFLINE", "positions": {},
                "alive": False, "enabled": False}
    positions = {}
    try:
        positions = {str(joint): round(float(value), 3)
                     for joint, value in (link.positions or {}).items()}
    except (TypeError, ValueError):
        pass
    return {
        "connected": True,
        "alive": bool(link.is_alive()),
        "state": link.state or "UNKNOWN",
        "enabled": bool(getattr(link, "enabled", False)),
        # We are pushing targets but the bridge keeps reporting FAULT: the
        # command direction (Pi TX) is not arriving. Status still comes back,
        # so "alive" alone would look healthy.
        "sending": bool(getattr(link, "enabled", False)
                        and getattr(link, "target", None)),
        "positions": positions,
        "link": f"pigpio TX={getattr(link, 'tx', '?')} "
                f"RX={getattr(link, 'rx', '?')}",
        "error": getattr(link, "last_error", None),
        "age_s": round(time.time() - (getattr(link, "last_status_at", 0) or 0), 1),
    }


def _state():
    telemetry = _ctx["telemetry"]
    brain_last = telemetry.get("brain_where")
    return {
        "ok": True,
        "now": time.strftime("%H:%M:%S"),
        "uptime_s": round(_uptime_s()),
        "temp_c": _cpu_temp(),
        "rssi_dbm": _wifi_dbm(),
        "servo": _servo_snapshot(),
        "speaking": bool(_ctx["speaking"]()),
        "brain": {
            "url": _ctx["brain"][0] or "local only",
            "model": _ctx["brain"][1],
            "last": brain_last,
            "ms": telemetry.get("brain_ms"),
        },
        "tts": {
            "url": _ctx["tts"][0] or "local only",
            "last": telemetry.get("tts_where"),
            "ms": telemetry.get("tts_ms"),
        },
        "memory_count": len(_ctx["memory"]()),
        "photo": os.path.basename(_latest_photo() or "") or None,
        "queue": _queue.qsize(),
    }


# --- auth -------------------------------------------------------------
def _load_or_create_token():
    """A per-install secret so the LAN API is not open to any browser."""
    try:
        with open(TOKEN_FILE) as handle:
            existing = handle.read().strip()
        if len(existing) >= 16:
            return existing
    except OSError:
        pass
    token = secrets.token_urlsafe(24)
    try:
        os.makedirs(os.path.dirname(TOKEN_FILE), exist_ok=True)
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(token)
    except OSError as error:
        print(f"ui: cannot persist token: {error}", flush=True)
    return token


# --- HTTP -------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "ElberrUI/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    # -- plumbing ------------------------------------------------------
    def _send(self, code, body, content_type, extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, code, payload):
        self._send(code, json.dumps(payload), "application/json")

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > MAX_BODY:
            return {}
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError):
            return {}

    def _authorized(self):
        """Same-origin AND a matching token.

        The token stops another page on the LAN from driving the robot; the
        Origin check stops a browser from another site POSTing here with the
        user's implicit access.
        """
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://{host}", f"https://{host}"):
            return False
        supplied = self.headers.get("X-Elberr-Token", "")
        if not supplied:
            supplied = (parse_qs(urlparse(self.path).query).get("token") or [""])[0]
        return bool(UI_TOKEN) and hmac.compare_digest(supplied, UI_TOKEN)

    def _page(self):
        try:
            with open(PAGE_FILE, "r", encoding="utf-8") as handle:
                page = handle.read().replace("__ELBERR_TOKEN__", UI_TOKEN)
            self._send(200, page.encode(), "text/html; charset=utf-8")
        except OSError as error:
            self._send(500, f"ui.html missing: {error}", "text/plain")

    # -- routes --------------------------------------------------------
    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path.startswith("/api/") and not self._authorized():
            return self._json(403, {"ok": False, "error": "forbidden"})
        if path in ("/", "/index.html"):
            return self._page()
        if path == "/api/health":
            return self._json(200, {"ok": True})
        if path == "/api/state":
            return self._json(200, _state())
        if path == "/api/telemetry":
            telemetry = dict(_ctx["telemetry"])
            speaking = bool(_ctx["speaking"]())
            return self._json(200, {
                "ok": True,
                "uptime_s": round(_uptime_s()),
                "temp_c": _cpu_temp(),
                "rssi_dbm": _wifi_dbm(),
                "memory_count": len(_ctx["memory"]()),
                "queue": _queue.qsize(),
                "max_job_age_s": MAX_JOB_AGE_S,
                "echo_guard": {"mic_muted": speaking,
                               "state": "muted (speaking)" if speaking else "listening"},
                "servo": _servo_snapshot(),
                "telemetry": telemetry,
            })
        if path == "/api/memory":
            return self._json(200, {"ok": True, "facts": _ctx["memory"]()})
        if path == "/api/photo/latest":
            latest = _latest_photo()
            if not latest:
                return self._json(404, {"ok": False, "error": "no photo yet"})
            try:
                with open(latest, "rb") as handle:
                    data = handle.read()
            except OSError as error:
                return self._json(500, {"ok": False, "error": str(error)})
            return self._send(200, data, "image/jpeg")
        return self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path.startswith("/api/") and not self._authorized():
            return self._json(403, {"ok": False, "error": "forbidden"})
        payload = self._body()
        if path == "/api/text":
            return self._text(payload)
        if path == "/api/estop":
            return self._servo_action("estop", "Stopped.")
        if path == "/api/resume":
            return self._servo_action("resume", "Moving again.")
        if path == "/api/mood":
            return self._mood(payload)
        if path == "/api/photo":
            return self._photo(payload)
        return self._json(404, {"ok": False, "error": "not found"})

    def do_DELETE(self):
        path = urlparse(self.path).path
        match = re.fullmatch(r"/api/memory/(\d+)", path.rstrip("/"))
        if not match:
            return self._json(404, {"ok": False, "error": "not found"})
        return self._forget(int(match.group(1)))

    # -- handlers ------------------------------------------------------
    def _text(self, payload):
        text = " ".join(str(payload.get("text") or "").split())
        if not text:
            return self._json(400, {"ok": False, "error": "empty text"})
        job = TextJob(text[:500])
        enqueue(job)
        if not job.event.wait(TEXT_TIMEOUT_S):
            # Mark it cancelled so the loop will not run it later.
            job.cancelled = True
            return self._json(504, {"ok": False,
                                    "error": "timed out; command cancelled",
                                    "text": job.text})
        return self._json(200, job.result)

    def _servo_action(self, action, reply):
        """Latch or clear the e-stop, and only report success if the bridge
        actually acknowledged it.

        The bridge reports status at 1 Hz, so firing the frame and returning
        immediately reported "ok" while the neck was still moving - the Stop
        button could not be trusted. We now wait for the reported state to
        change, and return ok:false when it does not.
        """
        link = _ctx["servo"]()
        if link is None:
            return self._json(503, {"ok": False, "error": "servo link offline"})
        try:
            if action == "estop":
                wanted = ("EMERGENCY_STOP",)
                send = lambda: link.estop()
            else:
                wanted = ("DISABLED", "READY", "ACTIVE")
                def send():
                    link.reset()
                    link.enable()
            # A single frame can be lost: the ESP cannot receive while it is
            # transmitting its 1 Hz status, and udp-less serial has no ack.
            # For a safety command, retry until the bridge confirms.
            deadline = time.time() + ACK_TIMEOUT_S
            attempt = 0
            while time.time() < deadline:
                if link.state in wanted:
                    break
                send()
                attempt += 1
                step = time.time() + ACK_RETRY_S
                while time.time() < step and link.state not in wanted:
                    time.sleep(0.02)
            if attempt:
                _ctx["log"]("ELBERR",
                            f"ui: {action} sent {attempt}x, state={link.state}")
        except Exception as error:  # keep the server alive
            return self._json(500, {"ok": False, "error": str(error)})
        confirmed = link.state in wanted
        _ctx["log"]("ELBERR",
                    f"ui: {action} -> {link.state} "
                    f"({'confirmed' if confirmed else 'NOT acknowledged'})")
        if not confirmed:
            return self._json(200, {
                "ok": False,
                "error": f"{action} not acknowledged by the bridge",
                "state": link.state,
                "reply": "",
                "ms": round(ACK_TIMEOUT_S * 1000),
            })
        return self._json(200, {"ok": True, "reply": reply,
                                "state": link.state})

    def _mood(self, payload):
        mood = str(payload.get("mood") or "").strip().lower()
        if mood not in MOODS:
            return self._json(400, {"ok": False, "error": "unknown mood",
                                    "moods": list(MOODS)})
        _ctx["mood"](mood)
        _ctx["log"]("ELBERR", f"ui: mood -> {mood}")
        return self._json(200, {"ok": True, "mood": mood})

    def _photo(self, payload):
        eye = str(payload.get("eye") or "right").strip().lower()
        if eye not in ("left", "right", "both"):
            eye = "right"
        take, describe = _ctx["photo"]
        if not _photo_lock.acquire(timeout=20):
            return self._json(503, {"ok": False, "error": "camera busy"})
        try:
            path = take(eye)
            description = ""
            try:
                description = describe(path, both=(eye == "both"))
            except Exception as error:
                description = f"(no description: {error})"
        except Exception as error:
            return self._json(500, {"ok": False, "error": str(error)})
        finally:
            _photo_lock.release()
        return self._json(200, {"ok": True, "eye": eye,
                                "path": path, "description": description,
                                "url": "/api/photo/latest"})

    def _forget(self, index):
        save = _ctx["memory_save"]
        facts = _ctx["memory"]()
        if index < 0 or index >= len(facts):
            return self._json(404, {"ok": False, "error": "no such fact"})
        removed = facts.pop(index)
        save(facts)
        _ctx["log"]("ELBERR", f"ui: forgot {removed.get('text', '')[:60]}")
        return self._json(200, {"ok": True, "forgot": removed.get("text", "")})


def start(ctx):
    """Start the console on a daemon thread. Called once from the loop."""
    global _ctx, UI_TOKEN
    _ctx = ctx
    if not UI_TOKEN:
        UI_TOKEN = _load_or_create_token()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="ui-http",
                     daemon=True).start()
    _ctx["log"]("ELBERR", f"ui: http://0.0.0.0:{PORT}/")
    return server
