#!/usr/bin/env python3
"""Elberr's Mac compute node: Ollama bridge + Piper TTS.

The Pi 4 is the robot; the Mac is the muscle. Two services share this one
process so a single LaunchAgent keeps both alive:

  * Ollama bridge  127.0.0.1:11434 -> :11435
    The Ollama GUI app only binds loopback, so the Pi cannot reach it. This
    relays traffic without touching Ollama's own configuration, and it keeps
    working when the GUI app is restarted or updated.

  * Piper TTS      :11436
    Loads the voice once (0.9 s) and then synthesises a sentence in ~0.12 s,
    against ~4 s when the Pi runs Piper itself.

Endpoints:
  GET  /health                      -> {"ok": true, "tts": true}
  GET  /tts?text=hello&length_scale=1.15   -> audio/wav bytes
  POST /tts  {"text": "...", ...}          -> audio/wav bytes

Run directly for testing, or via the LaunchAgent (see install_mac_agent.sh).
"""
import io
import json
import os
import socket
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BRIDGE_PORT = int(os.environ.get("ELBERR_BRIDGE_PORT", "11435"))
TTS_PORT = int(os.environ.get("ELBERR_TTS_PORT", "11436"))
OLLAMA = ("127.0.0.1", 11434)

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)  # WIP/
VOICE = os.environ.get(
    "ELBERR_VOICE", os.path.join(ROOT, "mac", "voices", "en_US-ryan-medium.onnx"))
DEFAULT_LENGTH_SCALE = float(os.environ.get("ELBERR_LENGTH_SCALE", "1.15"))
MAX_CHARS = 600

_voice = None
_voice_lock = threading.Lock()
_synth_config = None
_synthesis_config_class = None


def log(message):
    print(message, flush=True)


# --- Piper TTS --------------------------------------------------------
def load_voice():
    """Load once at startup; the model stays resident for fast turns."""
    global _voice, _synth_config, _synthesis_config_class
    from piper import PiperVoice, SynthesisConfig
    started = __import__("time").time()
    _voice = PiperVoice.load(VOICE)
    _synthesis_config_class = SynthesisConfig
    _synth_config = SynthesisConfig(length_scale=DEFAULT_LENGTH_SCALE, volume=1.0)
    log(f"piper voice ready in {__import__('time').time() - started:.2f}s: "
        f"{os.path.basename(VOICE)}")


def synth_wav(text, length_scale=None):
    """Synthesise text to WAV bytes. Raises if the voice is not loaded."""
    if _voice is None:
        raise RuntimeError("voice not loaded")
    config = _synth_config
    if length_scale and abs(length_scale - DEFAULT_LENGTH_SCALE) > 1e-6:
        config = _synthesis_config_class(length_scale=length_scale, volume=1.0)
    buffer = io.BytesIO()
    with _voice_lock:  # onnxruntime session is not reentrant
        with wave.open(buffer, "wb") as handle:
            _voice.synthesize_wav(text, handle, syn_config=config)
    return buffer.getvalue()


class TtsHandler(BaseHTTPRequestHandler):
    server_version = "ElberrTts/1.0"

    def log_message(self, fmt, *args):  # keep the agent log readable
        pass

    def _send(self, code, body, content_type, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, payload):
        self._send(code, json.dumps(payload).encode(), "application/json")

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            return self._json(200, {"ok": True, "tts": _voice is not None})
        if parsed.path == "/tts":
            params = parse_qs(parsed.query)
            text = (params.get("text") or [""])[0]
            scale = params.get("length_scale")
            try:
                scale = float(scale[0]) if scale else None
            except (TypeError, ValueError):
                scale = None
            return self._synthesize(text, scale)
        self._json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path != "/tts":
            return self._json(404, {"error": "not found"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError):
            return self._json(400, {"error": "bad json"})
        return self._synthesize(payload.get("text", ""),
                                payload.get("length_scale"))

    def _synthesize(self, text, length_scale):
        text = " ".join((text or "").split())[:MAX_CHARS]
        if not text:
            return self._json(400, {"error": "empty text"})
        if _voice is None:
            return self._json(503, {"error": "voice not loaded"})
        try:
            audio = synth_wav(text, length_scale)
        except Exception as error:  # never kill the server over one phrase
            log(f"tts error: {error}")
            return self._json(500, {"error": str(error)})
        self._send(200, audio, "audio/wav")


# --- Ollama bridge ----------------------------------------------------
def _relay(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for sock in (src, dst):
            try:
                sock.close()
            except OSError:
                pass


def serve_bridge():
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("0.0.0.0", BRIDGE_PORT))
    server.listen(32)
    log(f"ollama bridge 0.0.0.0:{BRIDGE_PORT} -> {OLLAMA[0]}:{OLLAMA[1]}")
    while True:
        client, _ = server.accept()
        try:
            upstream = socket.create_connection(OLLAMA, timeout=5)
        except OSError:
            client.close()
            continue
        # Drop the connect timeout: it would otherwise apply to every relay
        # read and kill the stream while Ollama is busy loading a model.
        upstream.settimeout(None)
        threading.Thread(target=_relay, args=(client, upstream), daemon=True).start()
        threading.Thread(target=_relay, args=(upstream, client), daemon=True).start()


def main():
    threading.Thread(target=serve_bridge, daemon=True).start()
    try:
        load_voice()
    except Exception as error:
        # TTS down, but keep the brain bridge alive: the Pi falls back to
        # its own Piper, and /health reports tts=false.
        log(f"piper unavailable, TTS disabled: {error}")
    server = ThreadingHTTPServer(("0.0.0.0", TTS_PORT), TtsHandler)
    log(f"tts server 0.0.0.0:{TTS_PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
