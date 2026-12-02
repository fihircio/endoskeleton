#!/usr/bin/env python3
"""Voice loop for humanoid-pi1: mic (USB camera) -> Vosk STT -> Qwen LLM -> espeak.

Listens in 6s windows (blip announces each window), decodes with Vosk,
asks llama.cpp (Qwen2.5-0.5B), speaks the reply, and steers the face
(/tmp/face_mood read by emo_eyes.py --mood-file).

  python3 voice_loop.py
  python3 voice_loop.py --once "hello robot"   # text-only round trip (no mic)

Files (all under ~/brain): models/qwen25-05b-q4km.gguf,
  models/vosk-model-small-en-us-0.15, voice_loop.py. LLM binary from llama.app.
"""
import argparse
import datetime
import glob
import json
import math
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time

HOME = os.path.expanduser("~")
BRAIN = os.path.join(HOME, "brain")
MODEL = os.path.join(BRAIN, "models", "qwen25-05b-q4km.gguf")
VOSK_DIR = os.path.join(BRAIN, "models", "vosk-model-small-en-us-0.15")
LLAMA = os.path.join(HOME, ".llama-app", "llama")
MOOD_FILE = "/tmp/face_mood"
LOG = os.path.join(BRAIN, "chats.log")
PERSONALITY = os.path.join(BRAIN, "personality.md")
PIPER = os.path.join(BRAIN, "piper", "piper")
PIPER_VOICE = os.path.join(BRAIN, "voices", "en_US-ryan-medium.onnx")

# The two OV9726 USB eyes. /dev/videoN shifts when a camera is replugged, so
# resolve each eye by its USB hub port (sysfs path usb1/1-1/1-1.N), the same
# way find_mic_card() resolves the mic by VID/PID.
CAM_PORTS = {
    "a": os.environ.get("ELBERR_CAM_A", "1-1.3"),
    "b": os.environ.get("ELBERR_CAM_B", "1-1.4"),
}
# Physical side of each port. Confirmed 2026-11-12: port 1-1.3 (A) is the
# robot's left eye, port 1-1.4 (B) is its right eye. Swap if remounted.
CAM_SIDE = {"left": "a", "right": "b"}
DEFAULT_EYE = "right"

# Thinking happens on the Mac when it is reachable: the M2 runs circles
# around the Pi 4 (120 tok/s vs 3 tok/s). A small bridge on the Mac exposes
# its loopback-only Ollama to the LAN. Set ELBERR_BRAIN_URL="" to force the
# Pi's local model (e.g. when the Mac is away).
MAC_BRAIN_URL = os.environ.get(
    "ELBERR_BRAIN_URL", "http://FIHIRs-MacBook-Pro.local:11435")
MAC_BRAIN_MODEL = os.environ.get("ELBERR_BRAIN_MODEL", "qwen2.5:3b")
LOCAL_BRAIN_URL = "http://localhost:11434"
LOCAL_BRAIN_MODEL = "qwen2.5:0.5b"
_MAC_BRAIN_RETRY_AT = 0.0  # cooldown after a failed Mac attempt

# Speaking is synthesised on the Mac too: a resident Piper model returns a
# sentence in ~0.1 s, against ~4 s for the Pi's own Piper (raspberry-pi 4
# onnxruntime is slow). The Pi still does the playback, and falls back to
# its local Piper - then espeak-ng - if the Mac is away.
MAC_TTS_URL = os.environ.get(
    "ELBERR_TTS_URL", "http://FIHIRs-MacBook-Pro.local:11436")
TTS_LENGTH_SCALE = 1.15
_MAC_TTS_RETRY_AT = 0.0  # cooldown after a failed Mac attempt

# Scene description is a VLM call to the same Mac Ollama. Moondream is small
# enough to stay resident beside the 3B chat model; the Pi's classical CV
# (faces/brightness/colours) remains the fallback when the Mac is away.
MAC_VLM_MODEL = os.environ.get("ELBERR_VLM_MODEL", "moondream")
_MAC_VLM_RETRY_AT = 0.0  # cooldown after a failed Mac attempt

MIC = os.environ.get("MIC", "plughw:CARD=Device")  # USB mic (resolved by
                                                   # VID/PID - see find_mic_card)
                                                   # plughw: the PCM2902 opens
                                                   # at 44.1 kHz, so ALSA must
                                                   # resample to our 16 kHz
SPK = "plughw:CARD=CD002AUDIO"  # USB speaker via plug (mono/stereo + rate convert)
RATE = 16000
LISTEN_S = 6
# Echo guard: while the robot speaks, its own voice dominates the mic. Drop
# input during synthesis + playback and for a short tail, so it cannot wake
# itself or transcribe its own reply. Trade-off: no barge-in mid-sentence.
ECHO_TAIL_S = float(os.environ.get("ELBERR_ECHO_TAIL", "0.6"))
_SPEAKING = threading.Event()
_LAST_AUDIO_END = 0.0

# --- web console ------------------------------------------------------
# The console is a thread, not a process: exactly one process may own the
# servo link (pigpio's RX is daemon-wide). It queues typed lines and this
# loop runs them, so typed and spoken commands share one code path.
try:
    import ui_server
except Exception as _ui_error:  # the console is optional; voice always runs
    ui_server = None
    print(f"ui server unavailable: {_ui_error}", flush=True)

_TELEMETRY = {"brain_where": None, "brain_ms": None,
              "tts_where": None, "tts_ms": None}
_LAST_REPLY = {"text": ""}   # what speak() last said, for the console's answer


def set_mood(mood):
    """Write the mood atomically.

    A plain truncate-then-write leaves a window where the file is empty, and
    the face renderer reads it every frame: it crashed with
    IndexError: list index out of range. Write a temp file and rename it.
    """
    try:
        temporary = MOOD_FILE + ".tmp"
        with open(temporary, "w") as handle:
            handle.write(mood + "\n")
        os.replace(temporary, MOOD_FILE)
    except OSError:
        pass


def log(who, text):
    line = f"{datetime.datetime.now():%H:%M:%S} {who}: {text}"
    print(line, flush=True)
    try:
        open(LOG, "a").write(line + "\n")
    except OSError:
        pass


# The idle loop re-asserts "listening"/"sleep" every iteration, which used to
# wipe any mood set from the web console within ~200 ms. A held mood wins for
# a while, then normal idle behaviour resumes.
_MOOD_HOLD_UNTIL = 0.0


def hold_mood(mood, seconds=25.0):
    """Show a mood and stop the idle loop from overwriting it."""
    global _MOOD_HOLD_UNTIL
    set_mood(mood)
    _MOOD_HOLD_UNTIL = time.time() + seconds
    log("ELBERR", f"mood -> {mood} (held {seconds:.0f}s)")


def _play_wav(path, device=SPK, attempts=2):
    """Play through a file lock: concurrent speakers (loop blips vs polls
    vs --once tests) queue instead of colliding on the USB device.

    The USB speaker occasionally refuses the first open after a hotplug,
    so retry once before giving up.
    """
    for attempt in range(attempts):
        try:
            subprocess.run(["flock", "/tmp/elberr-audio.lock",
                            "aplay", "-q", "-D", device, path],
                           check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            return
        except subprocess.CalledProcessError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.4)


def blip(freq=880, ms=80):
    tone = os.path.join("/tmp", "blip.wav")
    subprocess.run(
        ["python3", "-c",
         f"import wave,struct,math;w=wave.open('{tone}','wb');"
         "w.setnchannels(1);w.setsampwidth(2);w.setframerate(16000);"
         f"w.writeframes(b''.join(struct.pack('<h',int(9000*math.sin(2*math.pi*{freq}*i/16000))) for i in range(int(16000*{ms}/1000))))"],
        check=True)
    try:
        _play_wav(tone)
    except Exception:
        pass


def _rms(samples):
    import math as _math
    return _math.sqrt(sum(s * s for s in samples) / max(len(samples), 1))


_ARECORD = None  # current recorder, so signals never orphan it
_STREAM = None    # capture window on the mic (owned by _capture_loop)
_STOP = threading.Event()
# Audio queue: the capture thread drains the USB mic into this queue and the
# main thread does the STT. Without this split, Vosk's per-chunk decoding
# (which can take longer than real time) makes ALSA overrun the capture
# buffer -> "overrun!!!" -> the mic stream dies.
_AUDIO_Q = queue.Queue(maxsize=25)   # command audio only; newest wins
_WAKE_Q = queue.Queue(maxsize=1)     # wake events are latency-critical
_COMMAND_MODE = threading.Event()    # capture routes audio after a wake
_COMMAND_START_AT = 0.0              # ignore wake tail + blip before command audio
_lag_samples = []
_stats = {"peak": 0.0}   # mutable: no `global` needed to update
_reopen_failures = 0
CHUNK_BYTES = RATE * 2 // 5        # 0.2 s command-STT chunk
WAKE_FRAME_BYTES = RATE * 2 // 50  # 20 ms wake-detector frame


MIC_VID, MIC_PID = "08bb", "2902"   # TI PCM2902 USB mic (C-Media PnP)


def find_mic_card(vid=MIC_VID, pid=MIC_PID):
    """Find the ALSA card name of the USB mic by USB VID/PID.

    The card index moves whenever another USB device re-enumerates, so we
    resolve it by identity instead of hard-coding 'hw:0,4'.
    """
    import glob
    for card in glob.glob("/sys/class/sound/card*"):
        try:
            name = open(os.path.join(card, "id")).read().strip()
            dev = os.path.realpath(os.path.join(card, "device"))
            # walk up to the USB device node that carries idVendor
            node = dev
            for _ in range(6):
                node = os.path.dirname(node)
                vfile = os.path.join(node, "idVendor")
                pfile = os.path.join(node, "idProduct")
                if os.path.exists(vfile) and os.path.exists(pfile):
                    v = open(vfile).read().strip().lower()
                    p = open(pfile).read().strip().lower()
                    if v == vid.lower() and p == pid.lower():
                        # plughw, not hw: the PCM2902 runs at 44.1 kHz and
                        # ALSA has to resample down to our 16 kHz stream.
                        return f"plughw:CARD={name}"
                    break
        except OSError:
            continue
    return None


_HPF_STATE = None


def _hp_filter(samples):
    """2nd-order Butterworth high-pass (250 Hz) + peak-safe normalisation.

    The USB mic has a big low-frequency noise floor (DC + 20-50 Hz rumble)
    that masks speech. Removing it lifts the SNR before STT; the result is
    then scaled to a healthy level so Vosk always gets a good input.
    """
    global _HPF_STATE
    fc, fs, Q = 250.0, 16000.0, 0.7071
    w0 = 2 * math.pi * fc / fs
    alpha = math.sin(w0) / (2 * Q)
    c = math.cos(w0)
    a0 = 1 + alpha
    b0, b1, b2 = ((1 + c) / 2) / a0, (-(1 + c)) / a0, ((1 + c) / 2) / a0
    a1, a2 = (-2 * c) / a0, (1 - alpha) / a0
    x1 = x2 = y1 = y2 = 0.0
    if _HPF_STATE:
        x1, x2, y1, y2 = _HPF_STATE
    out = []
    for x in samples:
        y = b0 * x + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1 = x1, x
        y2, y1 = y1, y
        out.append(y)
    _HPF_STATE = (x1, x2, y1, y2)
    peak = max((abs(v) for v in out), default=1.0)
    if peak > 1.0:
        g = min(6.0, 8000.0 / peak)   # up to +15 dB, no clipping
        out = [v * g for v in out]
    return out


def _mic_device_path(vid=MIC_VID, pid=MIC_PID):
    """USB device path of the mic (e.g. 1-1.3) for reset purposes."""
    import glob
    for vfile in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            if open(vfile).read().strip().lower() == vid.lower():
                node = os.path.dirname(vfile)
                if open(os.path.join(node, "idProduct")).read().strip().lower() == pid.lower():
                    return os.path.basename(node)
        except OSError:
            continue
    return None


def _set_mic_gain(pct=None):
    """Set the mic capture level. USB re-enumeration restores the 95%
    default (clipping), so this runs at startup and after every reset."""
    try:
        card = ""
        with open("/proc/asound/cards") as f:
            for line in f:
                if "USB PnP" in line or "PSE0510" in line:
                    card = line.split()[0].rstrip(":")
                    break
        if not card:
            log("ELBERR", "mic gain: no USB capture card found")
            return
        if pct is None:
            pct = 88
        subprocess.run(["amixer", "-c", card, "set", "Mic", f"{pct}%"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=10)
        log("ELBERR", f"mic gain: {pct}% on card {card}")
    except Exception as e:
        log("ELBERR", f"mic gain failed: {e}")


def _open_stream():
    """Open a capture window on the mic.

    The current USB mic (TI PCM2902) streams continuously and happily, so
    this is one long arecord that we read progressively. The old Philips
    camera-mic died on reopen, which is why the code still knows how to
    re-enumerate a USB audio device - now only as a fallback.
    """
    global _STREAM
    _close_stream()
    err = open("/tmp/arecord_err.log", "ab")
    _STREAM = subprocess.Popen(
        ["arecord", "-q", "-D", MIC, "-f", "S16_LE", "-r", str(RATE),
         "-c", "1", "-d", "3600", "-t", "raw"],
        stdout=subprocess.PIPE, stderr=err)
    return _STREAM


def _close_stream():
    global _STREAM
    if _STREAM is not None:
        try:
            _STREAM.kill()
            _STREAM.wait(timeout=3)
        except OSError:
            pass
        _STREAM = None


def _read_exact(proc, nbytes, timeout_s=LISTEN_S + 8):
    """Blocking read of exactly nbytes (or b'' on EOF/timeout)."""
    import select as _select
    out, deadline = bytearray(), time.time() + timeout_s
    fd = proc.stdout.fileno()
    while len(out) < nbytes:
        remaining = deadline - time.time()
        if remaining <= 0:
            break
        r, _, _ = _select.select([fd], [], [], remaining)
        if not r:
            break
        chunk = proc.stdout.read(nbytes - len(out))
        if not chunk:
            break
        out += chunk
    return bytes(out)


def _reset_mic():
    """Re-enumerate the USB mic device (fallback for wedged USB audio).

    The current mic streams fine, so this is only used if the stream keeps
    dying. The device must be released before the unbind, or it fails.
    """
    _close_stream()
    time.sleep(0.5)
    dev = _mic_device_path() or "auto"
    try:
        p = subprocess.run(["sudo", "-n", "/usr/local/bin/usb-audio-reset", dev],
                           capture_output=True, text=True, timeout=90)
        log("ELBERR", f"mic reset: rc={p.returncode} "
                      f"{(p.stdout or '').strip()} {(p.stderr or '').strip()}")
    except Exception as e:
        log("ELBERR", f"mic reset failed: {e}")
    time.sleep(2)
    # Re-enumeration resets the ALSA mixer to its 95% clipping default and
    # the card index can shift, so re-apply the sane gain before listening.
    _set_mic_gain()


# Wake phrases. IMPORTANT: every word must exist in the Vosk model's
# vocabulary or it is silently dropped from the grammar ("elberr" is NOT in
# it, so a wake phrase like "hey elberr" cannot work). Keep plain English.
# Override with ELBERR_WAKE="hey dude,hey man".
WAKE_PHRASES = [p.strip() for p in os.environ.get(
    "ELBERR_WAKE", "hey dude,hey man,hey buddy,hello").split(",")
    if p.strip()]
# Set ELBERR_NO_WAKE=1 to disable wake gating (always listening).
NO_WAKE = os.environ.get("ELBERR_NO_WAKE", "") == "1"
# Chunks (0.2s each) the STT partial must stay identical before we treat the
# utterance as finished and start thinking. 3 = 0.6s of stillness.
STABLE_CHUNKS = 3
CHUNK_S = 0.2
SILENCE_CHUNKS_TO_ABANDON = 60  # 12 s of silence after wake -> give up
                                # (the human needs time to speak the command)


def _wake_match(text):
    """True if the STT output starts one of the wake phrases.

    Vosk's grammar recogniser returns partial matches ("hey" while the
    speaker is still saying "hey dude"), so we accept any word-prefix of
    a wake phrase rather than requiring the complete phrase.
    """
    words = text.lower().split()
    if not words:
        return False
    for phrase in WAKE_PHRASES:
        pw = phrase.split()
        if len(words) <= len(pw) and pw[:len(words)] == words:
            return True
    return False


class Ears:
    """Two parallel Vosk recognizers over one audio stream.

    rec_wake is grammar-constrained to the wake phrases; rec_cmd is free-form.
    The wake recognizer is cheap to poll and tells us when to start capturing
    a command. rec_cmd's partial results let us start thinking while the
    user is still finishing their sentence.
    """

    def __init__(self):
        from vosk import KaldiRecognizer, Model
        try:
            from vosk import SetLogLevel
            SetLogLevel(-1)  # silence Vosk's INFO spam (it floods the journal)
        except Exception:
            pass
        self.model = Model(VOSK_DIR)
        self.rec_wake = KaldiRecognizer(self.model, RATE)
        self.rec_wake.SetGrammar(json.dumps(WAKE_PHRASES + ["[unk]"]))
        self.rec_cmd = KaldiRecognizer(self.model, RATE)
        self.rec_cmd.SetWords(False)
        self.last_partial = ""
        self.stable = 0
        self.since_flush = 0.0
        self.chunk_s = 0.2
        # A recogniser that never finalises grows an unbounded lattice and
        # eventually spends MINUTES in lattice determinisation (Vosk warns
        # "size exceeds maximum 50000000 bytes"). We therefore force a
        # flush if an utterance has been open for this long.
        self.max_utterance_s = 8.0
        # Vosk-small decodes at ~75% of real time on this Pi, so decoding
        # silence would build an ever-growing backlog (and delay every
        # reply). We only feed the recognisers when there is speech.
        # The cut-off adapts to the room: this mic's noise floor is ~125
        # while speech is 330+, and a quiet voice can be ~190, so a fixed
        # threshold is not safe across mics and rooms.
        # The floor moves a lot between sessions (hum, AGC, USB resets), so
        # the hard minimum stays low and the adaptive part does the work.
        self.speech_level = 25
        self.noise_floor = 60.0
        self.gate = 60.0
        self.loud_chunks = 0
        self.silent_chunks = 0

    def _update_noise(self, level):
        """Slow-moving noise floor estimate (fast down, slow up).

        The gate is the floor plus a small margin: this mic's noise floor
        is ~78 rms and a normal voice is 130-190, so a multiplicative
        margin (noise*1.45) would cut most of the speech away.
        """
        if level < self.noise_floor:
            self.noise_floor = level          # new minimum: track instantly
        else:
            self.noise_floor += (level - self.noise_floor) * 0.01
        self.gate = max(self.speech_level, self.noise_floor + 25.0)
        return self.gate

    def reset_cmd(self):
        self.rec_cmd.Reset()
        self.last_partial = ""
        self.stable = 0
        self.since_flush = 0.0
        self.loud_chunks = 0
        self.silent_chunks = 0

    def feed(self, pcm, level, armed=False):
        """Feed one chunk. Returns (kind, text).

        kind: 'wake'   -> wake phrase spotted
              'stable' -> command text looks complete (partial unchanged)
              'final'  -> recognizer finalised a phrase
              None     -> nothing yet
        """
        # The audio is ALWAYS fed to the recogniser: skipping silence breaks
        # the stream and the recogniser can never complete a phrase. Measured
        # on this Pi the grammar recogniser runs at ~9x real time, so there
        # is plenty of headroom for continuous decoding.
        #
        # Only ONE recogniser runs at a time:
        #   waiting for the wake -> only the (cheaper) grammar recogniser
        #   armed (capturing a command) -> only the free-form recogniser
        if armed:
            self.rec_cmd.AcceptWaveform(pcm)
        else:
            self.rec_wake.AcceptWaveform(pcm)
        self.since_flush += self.chunk_s
        gate = self._update_noise(level)
        quiet = level < gate            # adaptive, not an absolute level
        overdue = self.since_flush > self.max_utterance_s

        if not NO_WAKE and not armed:
            w = json.loads(self.rec_wake.PartialResult()).get("partial", "")
            if _wake_match(w):
                # Reset the wake recogniser, otherwise it keeps re-matching
                # the phrase in its buffer and every later chunk is
                # classified "wake" (the command would never be heard).
                self.rec_wake.Reset()
                self.rec_cmd.Reset()
                return ("wake", w.strip())
            if quiet or overdue:
                # Vosk emits the COMPLETED phrase in Result(), not in the
                # partials - so the final result has to be checked too.
                wf = json.loads(self.rec_wake.Result()).get("text", "").strip()
                if _wake_match(wf):
                    self.rec_wake.Reset()
                    self.rec_cmd.Reset()
                    return ("wake", wf)
                if quiet:
                    self.since_flush = 0.0
            return (None, w.strip())
        p = json.loads(self.rec_cmd.PartialResult()).get("partial", "")
        if p.strip():
            if p == self.last_partial:
                self.stable += 1
            else:
                self.stable = 0
                self.last_partial = p
            if self.stable >= STABLE_CHUNKS and len(p.split()) >= 2:
                # only fire the early trigger on a multi-word partial: a
                # one-word partial is usually a fragment of a longer phrase
                return ("stable", p.strip())
            return (None, p.strip())
        if quiet or overdue:
            # only finalise on silence (or when the utterance is overdue) —
            # calling Result() mid-utterance would cut the state short
            final = json.loads(self.rec_cmd.Result()).get("text", "").strip()
            self.since_flush = 0.0
            if final:
                return ("final", final)
        return (None, "")


class WakeListener:
    """Small, dedicated wake recognizer fed directly by the capture thread."""

    def __init__(self, model):
        from vosk import KaldiRecognizer
        self.recognizer = KaldiRecognizer(model, RATE)
        self.recognizer.SetGrammar(json.dumps(WAKE_PHRASES + ["[unk]"]))
        self.frames = 0

    def reset(self):
        try:
            self.recognizer.Reset()
        except Exception:
            pass
        self.frames = 0

    def feed(self, pcm):
        self.frames += 1
        complete = self.recognizer.AcceptWaveform(pcm)
        partial = json.loads(self.recognizer.PartialResult()).get("partial", "")
        if _wake_match(partial):
            self.recognizer.Reset()
            self.frames = 0
            return partial.strip()
        if complete:
            final = json.loads(self.recognizer.Result()).get("text", "")
            if _wake_match(final):
                self.recognizer.Reset()
                self.frames = 0
                return final.strip()
        if self.frames >= 100:  # discard stale grammar state every two seconds
            self.recognizer.Reset()
            self.frames = 0
        return ""


def _capture_loop(wake_listener):
    """Owns the microphone.

    Opens a capture window, drains it into _AUDIO_Q as fast as the device
    delivers, and reopens (or re-enumerates) when the window ends. This
    thread must never block on STT - that is the whole point of the queue.
    """
    global _reopen_failures
    while not _STOP.is_set():
        try:
            proc = _open_stream()
            command_pcm = bytearray()
            command_levels = []
            was_command_mode = False
            was_muted = False
            while not _STOP.is_set() and proc.poll() is None:
                raw = _read_exact(proc, WAKE_FRAME_BYTES, timeout_s=2.0)
                if not raw:
                    continue
                # Echo guard: discard the robot's own voice. Reset the wake
                # recognizer at both boundaries so a phrase cannot span the
                # muted window, and drop any audio queued before we spoke.
                if (_SPEAKING.is_set()
                        or time.time() - _LAST_AUDIO_END < ECHO_TAIL_S):
                    if not was_muted:
                        wake_listener.reset()
                        _drain_wake_events()
                        _drop_stale_audio()
                        _COMMAND_MODE.clear()
                        command_pcm.clear()
                        command_levels.clear()
                        was_muted = True
                        log("ELBERR", "echo guard: mic muted while speaking")
                    continue
                if was_muted:
                    wake_listener.reset()
                    was_muted = False
                    log("ELBERR", "echo guard: mic listening again")
                samples = struct.unpack(f"<{len(raw) // 2}h", raw)
                filtered = _hp_filter(samples)
                level = _rms(filtered)
                pcm = struct.pack(f"<{len(filtered)}h", *[
                    int(max(-32000, min(32000, sample))) for sample in filtered])

                if not _COMMAND_MODE.is_set():
                    if was_command_mode:
                        command_pcm.clear()
                        command_levels.clear()
                        was_command_mode = False
                    phrase = wake_listener.feed(pcm)
                    if phrase:
                        _COMMAND_MODE.set()
                        try:
                            _WAKE_Q.put_nowait((time.time(), phrase))
                        except queue.Full:
                            pass
                    continue

                if time.time() < _COMMAND_START_AT:
                    command_pcm.clear()
                    command_levels.clear()
                    continue
                was_command_mode = True
                command_pcm.extend(pcm)
                command_levels.append(level)
                if len(command_pcm) < CHUNK_BYTES:
                    continue
                timestamp = time.time()
                item = (timestamp, bytes(command_pcm[:CHUNK_BYTES]),
                        sum(command_levels) / len(command_levels))
                del command_pcm[:CHUNK_BYTES]
                command_levels.clear()
                try:
                    _AUDIO_Q.put_nowait(item)
                except queue.Full:
                    # keep the freshest audio: drop the oldest
                    try:
                        _AUDIO_Q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        _AUDIO_Q.put_nowait(item)
                    except queue.Full:
                        pass
        except Exception as e:
            log("ELBERR", f"capture error: {e}")
        finally:
            _close_stream()
        if _STOP.is_set():
            break
        log("ELBERR", "mic window ended, reopening.")
        # The current mic streams continuously, so a plain reopen is enough.
        # Only if that keeps failing do we re-enumerate the USB device.
        try:
            _reopen_failures += 1
        except Exception:
            pass
        if _reopen_failures >= 3:
            _reopen_failures = 0
            log("ELBERR", "mic stream keeps dying, re-enumerating USB audio.")
            _reset_mic()
        time.sleep(1)


def _cleanup(signum=None, frame=None):
    _STOP.set()
    _close_stream()
    raise SystemExit(0)




MEMORY_FILE = os.path.join(BRAIN, "memories.json")
MAX_MEMORIES = 50
MAX_FACT_CHARS = 240


def _load_memories():
    """Saved facts, oldest first. Never raises: a bad file means no memory."""
    try:
        with open(MEMORY_FILE) as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data
            if isinstance(item, dict) and str(item.get("text", "")).strip()]


def _save_memories(items):
    try:
        os.makedirs(BRAIN, exist_ok=True)
        temporary = MEMORY_FILE + ".tmp"
        with open(temporary, "w") as handle:
            json.dump(items, handle, indent=2)
        os.chmod(temporary, 0o600)
        os.replace(temporary, MEMORY_FILE)
    except OSError as error:
        log("ELBERR", f"memory save failed: {error}")


def _memory_prompt():
    """Facts injected into the LLM system prompt, so Elberr can use them."""
    items = _load_memories()
    if not items:
        return ""
    facts = "\n".join(f"- {item['text']}" for item in items)
    return ("\n\n## Saved memories\n"
            "The user explicitly asked you to remember these facts. Use them "
            "naturally when relevant. Never claim to remember anything that "
            "is not listed here.\n" + facts)


def _remember_fact(fact):
    """Returns 'saved', 'duplicate' or 'empty'."""
    fact = " ".join(fact.split()).strip(" .")
    if not fact:
        return "empty"
    fact = fact[:MAX_FACT_CHARS]
    items = _load_memories()
    if any(fact.lower() == item["text"].lower() for item in items):
        return "duplicate"
    items.append({
        "text": fact,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
    })
    _save_memories(items[-MAX_MEMORIES:])
    return "saved"


def _forget_fact(fact):
    """Remove the closest matching fact(s). Returns how many were removed."""
    import difflib
    fact = " ".join(fact.split()).strip(" .").lower()
    if not fact:
        return 0
    items = _load_memories()
    kept, removed = [], 0
    for item in items:
        text = item["text"].lower()
        similar = (fact in text or text in fact
                   or difflib.SequenceMatcher(None, fact, text).ratio() >= 0.7)
        if similar:
            removed += 1
        else:
            kept.append(item)
    if removed:
        _save_memories(kept)
    return removed


def _memory_summary():
    items = _load_memories()
    if not items:
        return "I do not have anything saved yet."
    facts = [item["text"] for item in items]
    shown = "; ".join(facts[:5])
    if len(facts) > 5:
        shown += f"; and {len(facts) - 5} more"
    noun = "thing" if len(facts) == 1 else "things"
    return f"I remember {len(facts)} {noun}: {shown}."


def _brain_chat(url, model, messages, timeout, keep_alive="30m"):
    """One non-streaming Ollama chat turn. Returns the API response."""
    import json as _json
    import urllib.request as _url
    body = _json.dumps({
        "model": model,
        "messages": messages,
        "stream": False,
        # keep the model resident: otherwise Ollama unloads it after 5 min
        # idle and the next turn pays a reload.
        "keep_alive": keep_alive,
        "options": {
            "num_predict": 16,
            "temperature": 0.7,
        },
    }).encode()
    req = _url.Request(url.rstrip("/") + "/api/chat", data=body,
                       headers={"Content-Type": "application/json"})
    with _url.urlopen(req, timeout=timeout) as r:
        return _json.load(r)


def _warm_local_brain():
    """Load the Pi's fallback model once, so a Mac miss costs ~3 s not 76 s."""
    try:
        _brain_chat(LOCAL_BRAIN_URL, LOCAL_BRAIN_MODEL,
                    [{"role": "user", "content": "hi"}], 120,
                    keep_alive="24h")
        log("ELBERR", "local brain warmed for fallback")
    except Exception as error:
        log("ELBERR", f"local brain warm failed: {error}")


def _mac_brain_ready(timeout=2.5, attempts=2):
    """Probe the Mac, retrying once.

    A single 1.5 s shot was too brittle right after a Pi reboot: one lost
    Wi-Fi packet sent the next turn to the cold local model (76 s).
    """
    import urllib.request as _url
    for attempt in range(attempts):
        try:
            with _url.urlopen(MAC_BRAIN_URL.rstrip("/") + "/api/tags",
                              timeout=timeout):
                return True
        except Exception:
            if attempt == attempts - 1:
                return False
            time.sleep(0.4)
    return False


def ask_llm(user_text):
    """Think on the Mac when it is reachable, else fall back to the Pi.

    The Mac's M2 does ~120 tok/s vs the Pi's ~3 tok/s, so this path turns a
    ~3.5 s reply into ~0.2 s. STT and TTS stay on the Pi: audio never leaves
    the robot, and the Mac only sees text.
    """
    global _MAC_BRAIN_RETRY_AT
    try:
        personality = open(PERSONALITY).read().strip()
    except OSError:
        personality = "You are Elberr, a cute desk robot. One short sentence."
    messages = [
        {"role": "system", "content": personality + _memory_prompt()},
        {"role": "user", "content": user_text},
    ]
    if (MAC_BRAIN_URL and time.time() >= _MAC_BRAIN_RETRY_AT
            and _mac_brain_ready()):
        try:
            started = time.time()
            data = _brain_chat(MAC_BRAIN_URL, MAC_BRAIN_MODEL, messages, 15)
            reply = (data.get("message") or {}).get("content", "").strip()
            if reply:
                elapsed = 1000 * (time.time() - started)
                _TELEMETRY.update(brain_where="mac", brain_ms=round(elapsed))
                log("ELBERR",
                    f"brain: mac {elapsed:.0f}ms "
                    f"({MAC_BRAIN_MODEL})")
                return " ".join(reply.split())[:280]
        except Exception as e:
            # Sleep, Wi-Fi drop or a missing model: don't pay the 15 s
            # timeout again for the next minute.
            _MAC_BRAIN_RETRY_AT = time.time() + 30
            log("ELBERR", f"mac brain unavailable: {e}; using local")
    elif MAC_BRAIN_URL and time.time() >= _MAC_BRAIN_RETRY_AT:
        _MAC_BRAIN_RETRY_AT = time.time() + 30
        log("ELBERR", "mac brain not reachable; using local")
    try:
        started = time.time()
        data = _brain_chat(LOCAL_BRAIN_URL, LOCAL_BRAIN_MODEL, messages, 120,
                           keep_alive="24h")
        reply = (data.get("message") or {}).get("content", "").strip()
        elapsed = 1000 * (time.time() - started)
        _TELEMETRY.update(brain_where="pi", brain_ms=round(elapsed))
        log("ELBERR", f"brain: pi {elapsed:.0f}ms")
        return " ".join(reply.split())[:280] or "Hmm."
    except Exception as e:  # both down? log and stay charming
        log("ELBERR", f"brain unreachable: {e}")
        return "Hmm."


def _speak_mac(text, timeout=2.5):
    """Synthesise on the Mac and cache the WAV. False if unavailable."""
    import urllib.parse as _parse
    import urllib.request as _url
    query = _parse.urlencode({"text": text,
                              "length_scale": TTS_LENGTH_SCALE})
    url = MAC_TTS_URL.rstrip("/") + "/tts?" + query
    started = time.time()
    with _url.urlopen(url, timeout=timeout) as response:
        audio = response.read()
    if not audio or audio[:4] != b"RIFF":
        raise RuntimeError("mac tts returned no wav")
    with open("/tmp/elberr-say.wav", "wb") as handle:
        handle.write(audio)
    elapsed = 1000 * (time.time() - started)
    _TELEMETRY.update(tts_where="mac", tts_ms=round(elapsed))
    log("ELBERR", f"tts: mac {elapsed:.0f}ms")
    return True


def _speak_piper(text):
    """Speak with Ryan: Mac when reachable, else the Pi, else espeak-ng."""
    global _MAC_TTS_RETRY_AT
    mac_wav = False
    if MAC_TTS_URL and time.time() >= _MAC_TTS_RETRY_AT:
        try:
            mac_wav = _speak_mac(text)
        except Exception as error:
            # Network/model failure: back off for a minute, then go local.
            _MAC_TTS_RETRY_AT = time.time() + 60
            log("ELBERR", f"mac tts unavailable: {error}; using local")
    if mac_wav:
        try:
            _play_wav("/tmp/elberr-say.wav")
            return
        except Exception as error:
            # Synthesis succeeded; only playback failed, so do NOT disable
            # the Mac voice - fall through and re-synthesise locally.
            log("ELBERR", f"playback failed: {error}; re-synthesising locally")
    started = time.time()
    try:
        subprocess.run(
            [PIPER, "--model", PIPER_VOICE, "--length_scale",
             str(TTS_LENGTH_SCALE), "--sentence_silence", "0.15",
             "--output_file", "/tmp/elberr-say.wav", "--quiet"],
            input=text.encode(), stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, check=True)
        elapsed = 1000 * (time.time() - started)
        _TELEMETRY.update(tts_where="pi", tts_ms=round(elapsed))
        log("ELBERR", f"tts: pi {elapsed:.0f}ms")
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        log("ELBERR", f"Piper unavailable, using espeak-ng: {error}")
        subprocess.run(["espeak-ng", "-w", "/tmp/elberr-say.wav",
                        "-s", "170", "-p", "58", "-v", "en-us", text],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=True)
        _TELEMETRY.update(tts_where="espeak", tts_ms=None)
    _play_wav("/tmp/elberr-say.wav")


def speak(text):
    """Say text with the echo guard up: the mic ignores us while we talk."""
    global _LAST_AUDIO_END
    _LAST_REPLY["text"] = text   # the console reads this back as the answer
    _SPEAKING.set()
    try:
        _speak_piper(text)
    finally:
        _LAST_AUDIO_END = time.time()
        _SPEAKING.clear()


def round_trip(user_text, logged=False):
    if not logged:  # typed turns already logged themselves
        log("YOU", user_text)
    set_mood("sleepy")  # small thinking eyes
    reply = ask_llm(user_text)
    log("ELBERR", reply)
    set_mood("happy")   # ^ ^ while speaking
    speak(reply)
    set_mood("normal")  # big idle eyes
    return reply


def _typed_turn(text):
    """Run one typed line exactly like a spoken one.

    Returns (verdict, result): verdict is handle_command()'s return value so
    the caller can honour sleep/wake, result is the console's JSON answer.
    The mood is left to handle_command()/round_trip() - resetting it here
    would undo "look happy" and friends.
    """
    started = time.time()
    _LAST_REPLY["text"] = ""
    log("YOU", text)
    verdict = handle_command(text)
    if verdict:
        reply, source = _LAST_REPLY["text"], "command"
    else:
        reply, source = round_trip(text, logged=True), "brain"
    _drop_stale_audio()  # the reply's own audio is stale, as after a voice turn
    return verdict, {
        "ok": True,
        "text": text,
        "reply": reply,
        "source": source,
        "ms": round(1000 * (time.time() - started)),
        "servo_state": (SERVO.state if SERVO is not None else None),
    }


def _drain_wake_events():
    """Discard queued wake events (e.g. the robot's own voice)."""
    dropped = 0
    while True:
        try:
            _WAKE_Q.get_nowait()
            dropped += 1
        except queue.Empty:
            break
    return dropped


def _drop_stale_audio():
    """Discard queued audio.

    The reply (LLM + TTS) blocks the main thread, so the capture thread
    keeps queueing audio while we speak. That backlog is stale (and mostly
    the robot's own voice leaking into the mic), so it is dropped instead
    of being decoded later - otherwise the next command is transcribed from
    misaligned audio and the response drifts further behind.
    """
    dropped = 0
    while True:
        try:
            _AUDIO_Q.get_nowait()
            dropped += 1
        except queue.Empty:
            break
    return dropped


# --- structured commands: deterministic intents the tiny LLM must never
# improvise (spec section 47: the control layer owns the vocabulary, the
# model only chats). Keyword fast-path; everything else falls to chat. ---

# --- place this robot lives (set on first run; ask the human) ---
# Used for local time (via system timezone) and Open-Meteo weather.
# Kuala Lumpur default; correct me and I'll move it.
PLACE_NAME = "Kuala Lumpur"
PLACE_LAT, PLACE_LON = 3.1390, 101.6869
PLACE_TZ = "Asia/Kuala_Lumpur"
PHOTOS = os.path.join(BRAIN, "photos")
_LAST_PAIR = {"left": None, "right": None}  # last both-eyes capture

# --- servo link (Wemos bridge over USB serial) ---
# Neck joint targets in radians. Centre = 1.57 (90 deg servo = centred).
SERVO = None


def _servo_connect():
    """Connect to the servo bridge.

    Tried in order:
      1. pigpio soft UART on GPIO26/16 (pins 37/36) - needs no USB port, which
         matters because all four are taken by the cameras, mic and speaker;
      2. the USB serial bridge, if a Wemos happens to be plugged in.
    """
    global SERVO
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        try:
            from servo_link_pigpio import PigpioServoLink
            link = PigpioServoLink()
            link._log = log            # surface bridge errors in the journal
            link.connect()
            # The bridge reports status at 1 Hz, so wait for the first message
            # before deciding it is silent (0.5 s was too short and closed a
            # perfectly good link).
            for _ in range(25):
                if link.is_alive():
                    break
                time.sleep(0.1)
            if link.is_alive():
                log("ELBERR",
                    f"servo link up (pigpio soft UART TX={link.tx} RX={link.rx} "
                    f"@{link.baud}), state={link.state}")
                return link
            link.close()
            log("ELBERR", "pigpio servo link opened but the bridge is silent")
        except Exception as e:
            log("ELBERR", f"pigpio servo link unavailable: {e}")

        from servo_link import ServoLink, find_wemos_port
        port = find_wemos_port()
        if not port:
            return None
        link = ServoLink(port=port)
        link.connect()
        log("ELBERR", f"servo link up on {port} (USB serial).")
        return link
    except Exception as e:
        log("ELBERR", f"servo link unavailable: {e}")
        return None


SERVO = None
if os.environ.get("ELBERR_NO_SERVO") == "1":
    # Debug: the Wemos shares the USB hub with the mic and reboots when we
    # open its serial port, which can disturb the mic's audio endpoint.
    log("ELBERR", "servo link disabled (ELBERR_NO_SERVO=1).")
else:
    SERVO = _servo_connect()


def _fuzzy_has(text, keywords, cutoff=0.85):
    """True if any keyword appears in the text (exact or near-exact).

    Small STT models produce systematic mishearings, so the keyword lists
    carry the known phonetic variants ("look left" -> "lord let", "luck
    left", ...). The fuzzy pass is only for typos, hence the high cutoff.
    """
    import difflib
    words = text.split()
    for kw in keywords:
        if kw in text:
            return True
        target = kw.split()
        for i in range(len(words) - len(target) + 1):
            window = " ".join(words[i:i + len(target)])
            if difflib.SequenceMatcher(None, window, kw).ratio() >= cutoff:
                return True
    return False


# Known mishearings of the neck commands (Vosk small model).
NECK_LEFT = ["look left", "lord let", "luck left", "look lat",
             "turn left", "turn loft", "go left"]
NECK_RIGHT = ["look right", "lord right", "look write", "look rite",
              "turn right", "go right"]
NECK_UP = ["look up", "look of", "look above", "tilt up", "go up"]
NECK_DOWN = ["look down", "look town", "tilt down", "go down"]
NECK_FWD = ["look at me", "look straight ahead", "face forward",
            "center your head", "look ahead", "look forward", "come forward"]


def _servo_cmd(joints, reply):
    """Send joint targets to the Wemos bridge. Returns True if handled."""
    global SERVO
    if SERVO is None:
        SERVO = _servo_connect()  # try to (re)connect
    if SERVO is None:
        speak("My neck is offline right now.")
        return True
    try:
        sent = SERVO.set(joints)
    except Exception as e:
        log("ELBERR", f"servo send failed: {e}")
        SERVO = None
        speak("My neck stopped listening.")
        return True
    if sent is False:
        # Latched e-stop: do not claim the neck moved.
        log("ELBERR", "servo refused: emergency stop latched")
        speak("I am stopped. Say resume first.")
        return True
    speak(reply)
    return True



def _sys_status():
    import re as _re
    up = subprocess.run(["uptime", "-p"], capture_output=True,
                        text=True).stdout.strip().replace("up ", "")
    t = subprocess.run(["vcgencmd", "measure_temp"], capture_output=True,
                       text=True).stdout.strip().replace("temp=", "")
    mem = subprocess.run(["free", "-m"], capture_output=True,
                         text=True).stdout.splitlines()[1].split()
    pct = int(mem[2]) * 100 // int(mem[1])
    return f"I am fine. Up {up}, {t}, memory {pct} percent full."


def _usb_port(sysfs_video):
    """Hub port ('1-1.3') for a /sys/class/video4linux entry."""
    real = os.path.realpath(os.path.join(sysfs_video, "device"))
    ports = re.findall(r"/(\d+-\d+(?:\.\d+)?):", real)
    return ports[-1] if ports else None


def _camera_nodes():
    """{port: /dev/videoN} for the UVC capture node of each eye."""
    found = {}
    for sysfs in glob.glob("/sys/class/video4linux/video*"):
        try:
            name = open(os.path.join(sysfs, "name")).read().strip()
            index = int(open(os.path.join(sysfs, "index")).read().strip())
        except OSError:
            continue
        # UVC exposes a capture node (index 0) plus a metadata node (index 1)
        if not name.lower().startswith("hd camera") or index != 0:
            continue
        port = _usb_port(sysfs)
        if port in CAM_PORTS.values():
            found[port] = "/dev/" + os.path.basename(sysfs)
    return found


def _capture_frame(node, path, warmup=15):
    """Grab one 720p JPEG. OV9726 needs warm-up frames for auto-exposure."""
    subprocess.run(["fswebcam", "-q", "-d", node, "-r", "1280x720",
                    "--no-banner", "--jpeg", "85", "-F", str(warmup), path],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=60)
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError(f"no frame from {node}")
    return path


def _compose_pair(left_path, right_path, out_path):
    """Side-by-side pair so the face screen can show both eyes at once."""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    left = cv2.imread(left_path)
    right = cv2.imread(right_path)
    if left is None or right is None:
        return None
    # 1080x720 is 3:2, the face screen's aspect, so nothing gets cropped.
    left = cv2.resize(left, (540, 720))
    right = cv2.resize(right, (540, 720))
    canvas = np.hstack([left, right])
    cv2.putText(canvas, "L", (20, 45), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
                (0, 0, 255), 2)
    cv2.putText(canvas, "R", (560, 45), cv2.FONT_HERSHEY_SIMPLEX, 1.0,
                (0, 0, 255), 2)
    if not cv2.imwrite(out_path, canvas):
        return None
    return out_path


def _take_photo(eye=DEFAULT_EYE):
    """Capture one eye (or both). Returns the path the face should display."""
    os.makedirs(PHOTOS, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    nodes = _camera_nodes()
    if not nodes:
        raise RuntimeError("no USB cameras found")
    if eye == "both":
        if len(nodes) < 2:
            raise RuntimeError("both eyes requested, only one camera found")
        paths = {}
        for side in ("left", "right"):
            node = nodes[CAM_PORTS[CAM_SIDE[side]]]
            path = os.path.join(PHOTOS, f"IMG_{stamp}_{side[0].upper()}.jpg")
            _capture_frame(node, path)
            paths[side] = path
        _LAST_PAIR.update(paths)
        log("ELBERR",
            f"both eyes captured: L={paths['left']} R={paths['right']}")
        out = os.path.join(PHOTOS, f"IMG_{stamp}_both.jpg")
        return _compose_pair(paths["left"], paths["right"], out) or paths["right"]
    port = CAM_PORTS[CAM_SIDE.get(eye, CAM_SIDE[DEFAULT_EYE])]
    node = nodes.get(port)
    if node is None:  # requested eye unplugged: use whichever eye is present
        node = next(iter(nodes.values()))
        log("ELBERR", f"eye {eye} missing, using {node}")
    path = os.path.join(PHOTOS, f"IMG_{stamp}.jpg")
    _capture_frame(node, path)
    log("ELBERR", f"{eye} eye captured from {node}: {path}")
    return path


def _eye_from_text(text):
    if "both eye" in text or "both camera" in text:
        return "both"
    if "left eye" in text or "left camera" in text:
        return "left"
    if "right eye" in text or "right camera" in text:
        return "right"
    return None


def _say_datetime():
    import datetime as _dt
    now = _dt.datetime.now()
    day = now.day
    suf = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return now.strftime(f"%A, %B {day}{suf}, %I:%M %p").replace(" 0", " ")


_WMO = [(0, "clear sky"), (1, "mostly clear"), (2, "partly cloudy"),
        (3, "overcast"), (45, "foggy"), (48, "foggy"), (51, "light drizzle"),
        (53, "drizzle"), (55, "heavy drizzle"), (61, "light rain"),
        (63, "rain"), (65, "heavy rain"), (71, "light snow"),
        (73, "snow"), (75, "heavy snow"), (80, "light showers"),
        (81, "showers"), (82, "heavy showers"), (95, "thunderstorms")]


def _wmo_word(code):
    best = "unsettled"
    for c, w in sorted(_WMO):
        if code >= c:
            best = w
    return best


# --- arithmetic: a deterministic calculator, not a language-model guess ---
# A 3B model can often do 1+1, but it is not reliable, and the Pi's Vosk
# sometimes hears the question badly. A safe AST evaluator gives exact
# answers for sums regardless of what the model would have said.
_MATH_INTENT = ("what is", "what's", "whats", "calculate", "compute",
                "how much is", "solve")
_NUMBER_WORDS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
    "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90,
}


def _words_to_numbers(text):
    """'twenty one plus three hundred' -> '21 + 300'."""
    words = text.split()
    output, index = [], 0
    while index < len(words):
        if words[index] in _NUMBER_WORDS or words[index] in ("hundred", "thousand"):
            total = current = 0
            while index < len(words):
                word = words[index]
                if word == "hundred":
                    current = max(current, 1) * 100
                elif word == "thousand":
                    total += max(current, 1) * 1000
                    current = 0
                elif word in _NUMBER_WORDS:
                    current += _NUMBER_WORDS[word]
                else:
                    break
                index += 1
            output.append(str(total + current))
        else:
            output.append(words[index])
            index += 1
    return " ".join(output)


def _safe_math(expression):
    """Evaluate +,-,*,/,%,** over numeric literals only. No names/calls."""
    import ast
    import operator
    operators = {ast.Add: operator.add, ast.Sub: operator.sub,
                 ast.Mult: operator.mul, ast.Div: operator.truediv,
                 ast.Mod: operator.mod, ast.Pow: operator.pow}

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            raise ValueError("not a number")
        if isinstance(node, ast.BinOp):
            function = operators.get(type(node.op))
            if function is None:
                raise ValueError("operator")
            left, right = evaluate(node.left), evaluate(node.right)
            if isinstance(node.op, ast.Pow) and abs(right) > 10:
                raise ValueError("exponent")
            if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
                raise ValueError("divide by zero")
            value = function(left, right)
            if abs(value) > 1e12:
                raise ValueError("too large")
            return value
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = evaluate(node.operand)
            return +value if isinstance(node.op, ast.UAdd) else -value
        raise ValueError("unsupported")

    return evaluate(ast.parse(expression, mode="eval"))


def _format_math(value):
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(round(value, 6))
    return str(value)


def _math_reply(text):
    """Return a spoken answer for a recognised arithmetic question, else None."""
    lower = text.lower().strip(" ?.")
    spoken_operator = any(word in lower for word in
                          ("plus", "minus", "times", "divided by",
                           "multiplied by", "power of"))
    if not (any(intent in lower for intent in _MATH_INTENT) or spoken_operator):
        return None
    expression = lower
    for phrase, symbol in (("to the power of", " ** "),
                           ("multiplied by", " * "),
                           ("divided by", " / "),
                           ("plus", " + "), ("minus", " - "),
                           ("times", " * ")):
        expression = expression.replace(phrase, symbol)
    expression = _words_to_numbers(expression)
    expression = re.sub(r"(\d)\s*x\s*(\d)", r"\1 * \2", expression)
    # Keep only characters arithmetic can use; intent words become spaces.
    expression = re.sub(r"[^0-9+\-*/%(). ]", " ", expression)
    expression = " ".join(expression.split()).strip(" +-*/%.")
    if len(expression) > 40:
        return None
    if not re.search(r"[0-9]", expression):
        return None
    if not re.search(r"[+\-*/%]", expression):
        return None
    try:
        value = _safe_math(expression)
    except Exception:
        return None
    spoken = (expression.replace("**", " to the power of ")
              .replace("*", " times ").replace("/", " divided by ")
              .replace("%", " percent ").replace("+", " plus ")
              .replace("-", " minus "))
    spoken = " ".join(spoken.split())
    log("ELBERR", f"math: {expression} = {_format_math(value)}")
    return f"{spoken} is {_format_math(value)}."


def _say_weather():
    import json as _json
    import urllib.request as _url
    q = (f"https://api.open-meteo.com/v1/forecast?latitude={PLACE_LAT}"
         f"&longitude={PLACE_LON}&current=temperature_2m,weather_code")
    with _url.urlopen(q, timeout=20) as r:
        cur = _json.load(r)["current"]
    temp = round(cur["temperature_2m"])
    cond = _wmo_word(int(cur["weather_code"]))
    return f"In {PLACE_NAME} it is {temp} degrees and {cond}."


def _color_name(b, g, r):
    import cv2 as _cv2
    import numpy as _np
    h, s, v = _cv2.cvtColor(
        _np.uint8([[[b, g, r]]]), _cv2.COLOR_BGR2HSV)[0][0].tolist()
    if v < 50:
        return "black"
    if s < 40:
        return "white" if v > 180 else "gray"
    if h < 10 or h >= 160:
        return "red"
    if h < 25:
        return "orange"
    if h < 35:
        return "yellow"
    if h < 85:
        return "green"
    if h < 130:
        return "blue"
    return "purple"


def _first_sentence(text, limit=140):
    text = " ".join(text.split())
    cut = text.find(". ")
    if cut != -1:
        text = text[:cut + 1]
    return text[:limit]


def _describe_scene_vlm(path, both=False):
    """Rich one-sentence description from Moondream on the Mac."""
    import base64
    import json as _json
    import urllib.request as _url
    if both:
        # The composite confuses a small captioner. Use the two eye files
        # saved at capture time when available, so nothing is re-encoded.
        left_path = _LAST_PAIR.get("left")
        right_path = _LAST_PAIR.get("right")
        if (left_path and right_path and os.path.exists(left_path)
                and os.path.exists(right_path)):
            left = _first_sentence(_describe_scene_vlm(left_path))
            right = _first_sentence(_describe_scene_vlm(right_path))
            return f"Left eye: {left} Right eye: {right}"
        # Fall through and caption the composite as a single image.
    with open(path, "rb") as handle:
        image = base64.b64encode(handle.read()).decode()
    # Moondream is a small captioner: elaborate role prompts make it
    # hallucinate. A plain caption request gives short, accurate text.
    prompt = "Describe this image."
    body = _json.dumps({
        "model": MAC_VLM_MODEL,
        "messages": [{"role": "user", "content": prompt, "images": [image]}],
        "stream": False,
        "keep_alive": "30m",   # not the _brain_chat parameter
        "options": {"num_predict": 48, "temperature": 0.2},
    }).encode()
    started = time.time()
    request = _url.Request(MAC_BRAIN_URL.rstrip("/") + "/api/chat", data=body,
                           headers={"Content-Type": "application/json"})
    with _url.urlopen(request, timeout=12) as response:
        data = _json.load(response)
    reply = (data.get("message") or {}).get("content", "").strip()
    if not reply:
        raise RuntimeError("empty description")
    log("ELBERR", f"vision: mac {1000 * (time.time() - started):.0f}ms "
                  f"({MAC_VLM_MODEL})")
    return _first_sentence(reply, 160)


def _describe_scene(path, both=False):
    """Mac VLM when reachable, otherwise the Pi's classical CV."""
    global _MAC_VLM_RETRY_AT
    if MAC_BRAIN_URL and time.time() >= _MAC_VLM_RETRY_AT:
        try:
            return _describe_scene_vlm(path, both=both)
        except Exception as error:
            _MAC_VLM_RETRY_AT = time.time() + 60
            log("ELBERR", f"mac vision unavailable: {error}; using local cv")
    return _describe_scene_cv(path)


def _describe_scene_cv(path):
    import cv2 as _cv2
    img = _cv2.imread(path)
    if img is None:
        raise RuntimeError("unreadable photo")
    small = _cv2.resize(img, (320, 240))
    gray = _cv2.cvtColor(small, _cv2.COLOR_BGR2GRAY)
    nfaces = 0
    try:
        det = _cv2.FaceDetectorYN.create(
            os.path.join(BRAIN, "models", "yunet_2023mar.onnx"), "",
            (320, 240), score_threshold=0.6)
        _, faces = det.detect(small)
        nfaces = 0 if faces is None else len(faces)
    except Exception:
        nfaces = 0
    mean = float(gray.mean())
    light = "dark" if mean < 60 else ("dim" if mean < 120 else "bright")
    tiny = _cv2.resize(img, (32, 32)).reshape(-1, 3).astype("float32")
    _, _, centers = _cv2.kmeans(
        tiny, 3, None,
        (_cv2.TERM_CRITERIA_EPS + _cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0),
        2, _cv2.KMEANS_PP_CENTERS)
    names = []
    for b, g, r in centers.astype(int).tolist():
        name = _color_name(b, g, r)
        if name not in names:
            names.append(name)
    while len(names) < 2:  # dark rooms have one color: pad it
        names.append(names[0])
    if nfaces == 1:
        who = "I see you! "
    elif nfaces > 1:
        who = f"I see {nfaces} faces. "
    else:
        who = "I see no faces. "
    return f"{who}The room is {light}, mostly {names[0]} and {names[1]}."


def handle_command(text):
    """Returns True if text was a command (already executed)."""
    t = text.lower()
    # --- persistent memory (explicit save/recall only) ---
    if any(k in t for k in ("forget everything", "forget all memories",
                            "clear your memory", "erase your memory")):
        _save_memories([])
        speak("I forgot everything.")
        return True
    if ("what do you remember" in t or "what have you remembered" in t
            or "list your memories" in t
            or "tell me what you remember" in t):
        summary = _memory_summary()
        log("ELBERR", summary)
        speak(summary)
        return True
    if "do you remember" in t:
        key = re.sub(r".*do you remember", "", text, flags=re.I).strip(" ?.")
        words = [word for word in key.lower().split() if len(word) > 2]
        found = [item["text"] for item in _load_memories()
                 if words and any(word in item["text"].lower()
                                  for word in words)]
        answer = ("Yes. " + found[0] if found
                  else "I do not have that saved.")
        log("ELBERR", answer)
        speak(answer)
        return True
    remember_match = re.search(
        r"(?:please\s+)?remember(?:\s+that)?\s+(.+)", text, re.I)
    if remember_match:
        fact = remember_match.group(1).strip()
        result = _remember_fact(fact)
        answer = {"saved": "I will remember that.",
                  "duplicate": "I already remember that.",
                  "empty": "What should I remember?"}[result]
        log("ELBERR", f"memory: {result} ({fact})")
        speak(answer)
        return True
    forget_match = re.search(
        r"(?:please\s+)?forget(?:\s+that)?\s+(.+)", text, re.I)
    if forget_match:
        fact = forget_match.group(1).strip()
        removed = _forget_fact(fact)
        answer = "I forgot that." if removed else "I do not have that saved."
        log("ELBERR", f"memory forget: {removed} ({fact})")
        speak(answer)
        return True
    if any(k in t for k in ("take a photo", "take a picture", "selfie", "cheese")):
        set_mood("happy")
        eye = _eye_from_text(t) or DEFAULT_EYE
        want_desc = any(k in t for k in ("describe", "what do you see", "look at me",
                                         "do you see", "who is", "tell me about"))
        try:
            path = _take_photo(eye)
            log("ELBERR", f"photo saved {path}")
            open("/tmp/face_photo", "w").write(path + "\n")  # face shows it...
            set_mood("photo")
            if want_desc:
                try:
                    desc = _describe_scene(path, both=(eye == "both"))
                except Exception as e:
                    desc = "My eyes did not cooperate."
                    log("ELBERR", f"describe failed: {e}")
                log("ELBERR", desc)
                speak("Cheese! " + desc)  # ...while this plays
            else:
                speak("Cheese! Saved it.")  # ...while this plays (~4s)
            time.sleep(2.5)  # ...plus a beat, ~7s total
        except Exception as e:
            log("ELBERR", f"camera failed: {e}")
            speak("My camera did not cooperate.")
        finally:
            try:
                os.remove("/tmp/face_photo")  # ...then eyes return
            except OSError:
                pass
        set_mood("normal")
        return True
    if any(k in t for k in ("go to sleep", "sleep now", "good night")):
        speak("Sleeping now.")
        return "sleep"
    if any(k in t for k in ("wake up", "wake up elberr")):
        speak("I am awake.")
        return "wake"
    if any(k in t for k in ("status", "how are you", "system status")):
        set_mood("happy")
        status = _sys_status()
        log("ELBERR", status)
        speak(status)
        set_mood("normal")
        return True
    if any(k in t for k in ("help", "what can you do")):
        set_mood("happy")
        help_text = ("Try: take a photo with my left eye, right eye, or both "
                     "eyes. Ask me a sum, like what is one plus one. Remember "
                     "that my name is Fihir. Ask what I remember. Forget that. "
                     "Look left, right, up, down, or straight ahead. Nod. Stop. "
                     "Look happy, surprised, angry, tired, curious, or sleepy. "
                     "Status. What time is it. Go to sleep. Wake up. Or just "
                     "talk.")
        log("ELBERR", help_text)
        speak(help_text)
        set_mood("normal")
        return True
    if any(k in t for k in ("what time", "the time", "what date", "today's date",
                            "what day is", "day is it")):
        set_mood("happy")
        ans = "It is " + _say_datetime() + "."
        log("ELBERR", ans)
        speak(ans)
        set_mood("normal")
        return True
    if any(k in t for k in ("weather", "temperature outside", "is it raining",
                            "is it hot", "is it cold")):
        set_mood("happy")
        try:
            ans = _say_weather()
        except Exception as e:
            ans = "I could not reach the weather service."
            log("ELBERR", f"weather failed: {e}")
        log("ELBERR", ans)
        speak(ans)
        set_mood("normal")
        return True
    math_answer = _math_reply(text)
    if math_answer:
        set_mood("happy")
        speak(math_answer)
        set_mood("normal")
        return True
    # --- neck / servo commands (deterministic; the LLM never drives motors) ---
    # left_neck_pan is a 360 (continuous) servo: the bridge dead-reckons the
    # angle and contains it to 0-180 deg, so these are position targets.
    if _fuzzy_has(t, NECK_FWD):
        return _servo_cmd({"left_neck_pan": 1.57, "up_neck_tilt": 1.57},
                          "Looking straight ahead.")
    if _fuzzy_has(t, NECK_LEFT):
        return _servo_cmd({"left_neck_pan": 0.60}, "Looking left.")
    if _fuzzy_has(t, NECK_RIGHT):
        return _servo_cmd({"left_neck_pan": 2.50}, "Looking right.")
    if _fuzzy_has(t, NECK_UP):
        return _servo_cmd({"up_neck_tilt": 2.10}, "Looking up.")
    if _fuzzy_has(t, NECK_DOWN):
        return _servo_cmd({"up_neck_tilt": 0.90}, "Looking down.")
    if any(k in t for k in ("emergency stop", "stop everything", "stop moving",
                            "freeze", "halt")):
        if SERVO is not None:
            SERVO.estop()
            log("ELBERR", "e-stop sent to servo bridge.")
        speak("Stopping.")
        return True
    if any(k in t for k in ("resume", "clear the emergency stop", "reset the stop",
                            "start moving again")):
        if SERVO is not None:
            SERVO.reset()
            SERVO.enable()
            log("ELBERR", "e-stop cleared, bridge re-enabled.")
        speak("Moving again.")
        return True
    if any(k in t for k in ("nod", "shake your head", "say no")):
        if SERVO is not None:
            for i in range(3):
                SERVO.set({"up_neck_tilt": 1.35 if i % 2 == 0 else 1.75})
                time.sleep(0.18)
            SERVO.set({"up_neck_tilt": 1.57})
        speak("No no no.")
        return True

    for mood, keys, line in [        ("happy", ("look happy", "be happy", "smile", "seem happy"), "Yay!"),
        ("surprised", ("look surprised", "be surprised", "surprise me"), "Whoa!"),
        ("angry", ("look angry", "be angry", "act angry", "get angry"), "Grr."),
        ("tired", ("look tired", "be tired", "act tired"), "So sleepy."),
        ("curious", ("look curious", "be curious", "act curious"), "Hmm?"),
        ("sleepy", ("look sleepy", "be sleepy"), "Eyes heavy."),
        ("normal", ("look normal", "neutral face", "normal face", "calm down"), "Okay."),
        ("laugh", ("make me laugh", "be funny", "tell me a joke"), "Ha ha ha!"),
        ("confused", ("confused", "look confused", "are you confused"), "Huh?"),
    ]:
        if any(k in t for k in keys):
            set_mood(mood)
            log("ELBERR", f"mood -> {mood}")
            speak(line)
            set_mood("normal")
            return True
    if any(k in t for k in ("what do you see", "what can you see", "describe",
                            "look at me", "do you see me", "who is there",
                            "who is it")):
        path = None
        eye = _eye_from_text(t) or DEFAULT_EYE
        try:
            path = _take_photo(eye)
            desc = _describe_scene(path, both=(eye == "both"))
        except Exception as e:
            desc = "My eyes did not cooperate."
            log("ELBERR", f"describe failed: {e}")
        log("ELBERR", desc)
        if path is not None:
            open("/tmp/face_photo", "w").write(path + "\n")
            set_mood("photo")
        speak(desc)
        time.sleep(2.0)
        try:
            os.remove("/tmp/face_photo")
        except OSError:
            pass
        set_mood("normal")
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", default=None, help="text-only round trip, no mic")
    args = ap.parse_args()
    if args.once:
        if handle_command(args.once) is False:
            round_trip(args.once)
        return
    set_mood("normal")
    log("ELBERR", "voice loop online. Speak after the blip.")
    log("ELBERR", f"wake phrases: {', '.join(WAKE_PHRASES) if not NO_WAKE else 'DISABLED (always listening)'}")
    import math as _math
    import signal as _signal
    # clear any recorder orphaned by a previous killed loop (-x matches
    # the process name only, so it can never match our own shell)
    subprocess.run(["pkill", "-x", "arecord"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    _set_mic_gain()
    _signal.signal(_signal.SIGTERM, _cleanup)
    global MIC, _reopen_failures, _COMMAND_START_AT
    found = find_mic_card()
    if found:
        MIC = found
        log("ELBERR", f"mic card resolved: {MIC}")
    else:
        log("ELBERR", f"mic card not found by VID/PID, using {MIC}")
    cams = _camera_nodes()
    if cams:
        log("ELBERR", "camera nodes: " +
            ", ".join(f"{port}={node}" for port, node in sorted(cams.items())))
    else:
        log("ELBERR", "no USB cameras found")
    if MAC_BRAIN_URL:
        log("ELBERR", f"brain: mac {MAC_BRAIN_URL} ({MAC_BRAIN_MODEL}), "
                      "local fallback")
    else:
        log("ELBERR", "brain: local only")
    if MAC_TTS_URL:
        log("ELBERR", f"tts: mac {MAC_TTS_URL}, local fallback")
    else:
        log("ELBERR", "tts: local only")
    log("ELBERR", f"memory: {len(_load_memories())} saved")
    dead_streak, last_reset = 0, 0.0
    last_speech, sleeping = time.time(), False
    ears = Ears()
    wake_listener = WakeListener(ears.model)
    armed = NO_WAKE         # wake heard -> capturing a command
    if armed:
        _COMMAND_MODE.set()
    silence = 0            # chunks of silence while armed
    # Wake detection runs in the capture thread on 20 ms frames. Command STT
    # stays in this thread, so a slow command or LLM reply can never delay the
    # acknowledgement blip for a new wake phrase.
    cap = threading.Thread(target=_capture_loop, args=(wake_listener,), daemon=True)
    cap.start()
    threading.Thread(target=_warm_local_brain, daemon=True).start()
    if ui_server is not None:
        try:
            ui_server.start({
                "servo": lambda: SERVO,
                "speaking": lambda: _SPEAKING.is_set(),
                "telemetry": _TELEMETRY,
                "memory": _load_memories,
                "memory_save": _save_memories,
                "mood": hold_mood,
                "photo": (_take_photo, _describe_scene),
                "brain": (MAC_BRAIN_URL, MAC_BRAIN_MODEL),
                "tts": (MAC_TTS_URL,),
                "log": log,
            })
        except Exception as error:  # never take the voice loop down for this
            log("ELBERR", f"ui server failed: {error}")
    while True:
        try:
            # Typed input preempts a half-captured voice command: otherwise
            # the console looks dead while the loop waits for audio that is
            # never coming. Everything else about the turn is identical.
            job = ui_server.take_job() if ui_server is not None else None
            if job is not None:
                if armed:
                    armed = False
                    _COMMAND_MODE.clear()
                    ears.reset_cmd()
                verdict, result = _typed_turn(job.text)
                if verdict == "sleep":
                    sleeping = True
                elif verdict == "wake":
                    sleeping = False
                job.finish(result)
                continue
            if not armed:
                if time.time() >= _MOOD_HOLD_UNTIL:
                    set_mood("sleep" if sleeping else "listening")
                try:
                    wake_time, text = _WAKE_Q.get(timeout=0.2)
                except queue.Empty:
                    continue
                if sleeping:
                    sleeping = False
                    log("ELBERR", "woke up.")
                log("ELBERR", f"wake phrase heard ({text}).")
                log("ELBERR", f"wake acknowledgement lag={time.time() - wake_time:.3f}s")
                ears.reset_cmd()
                armed = True
                silence = 0
                # Barge-in: if a reply is still playing, stop it now so the
                # blip acknowledges immediately instead of waiting out the
                # whole sentence (this used to add seconds to wake latency).
                stopped = subprocess.run(
                    ["pkill", "-x", "aplay"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if stopped.returncode == 0:
                    log("ELBERR", "barge-in: stopped reply playback")
                blip()  # immediate acknowledgement; command audio is separate
                # The wake tail ("...man") and the blip itself were queued
                # as command audio; discard them so STT starts on the real
                # question instead of "man what is one plus one".
                _drop_stale_audio()
                _COMMAND_START_AT = time.time() + 0.05
                set_mood("listening")
                continue

            # The capture thread queues only post-wake command audio. It has
            # already filtered the samples and measured their level.
            try:
                ts, mono, level = _AUDIO_Q.get(timeout=0.2)
            except queue.Empty:
                continue
            dead_streak = 0

            lag = time.time() - ts
            _lag_samples.append(lag)
            _stats["peak"] = max(_stats["peak"], level)
            if len(_lag_samples) >= 25:
                avg = sum(_lag_samples) / len(_lag_samples)
                log("ELBERR", f"pipeline lag avg={avg:.1f}s queue={_AUDIO_Q.qsize()} "
                             f"peak={_stats['peak']:.0f} level={level:.0f} "
                             f"gate={ears.gate:.0f} noise={ears.noise_floor:.0f}")
                _lag_samples.clear()
                _stats["peak"] = 0.0

            kind, text = ears.feed(mono, level, armed=True)

            # ---- armed: capturing a command ----
            if kind in ("stable", "final") and text:
                log("ELBERR", f"mic level rms={level:.0f}.")
                cmd = handle_command(text)
                if cmd == "sleep":
                    sleeping = True
                elif cmd != "wake":
                    if not cmd:
                        round_trip(text)
                armed = False
                _COMMAND_MODE.clear()
                ears.reset_cmd()
                set_mood("normal")
                _drop_stale_audio()  # the reply's own audio is stale
                continue
            if not text:
                silence += 1
                if silence >= SILENCE_CHUNKS_TO_ABANDON:
                    log("ELBERR", "nothing after wake, back to idle.")
                    armed = False
                    _COMMAND_MODE.clear()
                    ears.reset_cmd()
                    set_mood("normal")
            else:
                silence = 0
        except KeyboardInterrupt:
            log("ELBERR", "going to sleep.")
            set_mood("sleep")
            _cleanup()
            break


if __name__ == "__main__":
    sys.exit(main())
