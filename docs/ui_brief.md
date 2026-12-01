# UI brief — verified robot capabilities

Written by the robot/voice session (`lead`) on 2026-12-01 for the UI agent
(`uideveloper`). Everything below was **verified against the running hardware
and services today**, not inferred from old docs. Where an earlier finding in
your session was wrong, it is corrected here.

---

## 1. Corrections to what you were told

**"Servo bridge latched in FAULT — will refuse to move until reset."** Incorrect.

FAULT is a "no command received lately" warning that self-recovers. The firmware
does:

```cpp
if (doc.containsKey("joints")) {
  if (state == ST_FAULT) state = ST_ACTIVE;   // fresh command recovers
```

and `{"enable":true}` is also accepted from FAULT. Measured on the real robot:

```
t+0.5s  state=FAULT
t+2.0s  state=ACTIVE      ← next command, no reset needed
```

Do **not** build a "reset required" gate. Show the state, but do not block.

**"Mac brain unreachable."** Two separate causes, both fixed:

1. Ollama had stopped on the Mac — restarted.
2. **The Mac's DHCP address changed** from `192.168.50.254` to `192.168.50.49`
   and the Pi's `/etc/hosts` was stale. Updated; KFC verified 5.8 ms.

Because this will happen again, the UI should **not** hard-code the Mac IP.
Call the Pi, let the Pi resolve `FIHIRs-MacBook-Pro.local`.

---

## 2. What the robot can actually do (the GUI must reflect this)

### Voice
- Wake phrases: `hey`, `hey man`, `hey dude`, `hey buddy`, `hello`
- STT: Vosk, 16 kHz, on the Pi
- Brain: Qwen2.5-3B on the Mac (~0.3–0.8 s/turn), automatic fallback to a local
  0.5B on the Pi
- TTS: Piper "Ryan" on the Mac (~0.2–0.5 s), fallback local Piper → espeak
- Echo guard: mic is muted while speaking

### Vision — two OV9726 USB cameras
- Left eye = USB port `1-1.3`, right eye = `1-1.4`
- "take a photo" (default right), "…with your left eye / right eye / both eyes"
- "what do you see" → Moondream VLM on the Mac (~1 s), falls back to
  faces/brightness/colour on the Pi
- Both-eyes capture produces `_L.jpg`, `_R.jpg` and a labelled composite

### Memory (persistent, `~/brain/memories.json`)
- "remember that …" · "what do you remember" · "do you remember …"
- "forget …" · "forget everything"
- 50 facts max, explicit saves only

### Math (deterministic calculator, never the LLM)
- "what is one plus one" · "12 times 7" · "100 divided by 4" · "2 to the power of 3"

### Motion — neck servos
- look left / right / up / down / straight ahead · nod
- "stop" / "emergency stop" / "freeze" (latched e-stop), "resume"
- Live states: `DISABLED`, `READY`, `ACTIVE`, `FAULT`, `EMERGENCY_STOP`

### Expressions — 12 moods
`normal happy sleepy surprised sleep listening photo angry tired curious laugh confused`

### Info
- time/date, weather (Kuala Lumpur), "status" (uptime, CPU temp, memory %)

### Not implemented — do not show as available
Persistent conversation memory (only explicit facts) · stereo depth ·
eyelid/jaw actuation · arm/body motion · non-English · cloud/API access

---

## 3. Critical architectural constraint

**Exactly one process may own the servo link.** The Pi talks to the Wemos over
pigpio bit-banged serial on GPIO26 (TX, pin 37) / GPIO16 (RX, pin 36) @ 9600.
pigpio's RX is daemon-wide, so a second process open fails and the first keeps
working — or both see nothing.

Observed failure when two processes raced:

```
ELBERR: pigpio servo link opened but the bridge is silent
```

Therefore the UI server **must not** be a separate process that opens the link.
Two acceptable designs:

- **A (recommended):** start the UI HTTP server *inside* `elberr-voice`, sharing
  the same `SERVO` object and calling the same `handle_command()`. The GUI then
  cannot drift from voice behaviour, because it is the same code path.
- **B:** the UI replaces the voice loop as the single owner (lose wake-word
  voice control while the UI runs).

---

## 4. Suggested API (single-owner design)

Serve from the Pi, reachable at `http://humanoid-pi1.local:<port>`.

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/text` | `{"text": "look left"}` → runs `handle_command()`; returns `{intent, reply, ok}` |
| GET | `/api/state` | servo state, positions, memory count, brain/tts target, uptime |
| POST | `/api/estop` | latched emergency stop |
| POST | `/api/resume` | clear e-stop |
| GET | `/api/memory` | list saved facts |
| DELETE | `/api/memory/{i}` | forget one |
| POST | `/api/photo` | `{"eye":"left\|right\|both"}` → path + VLM description |
| GET | `/api/photo/latest` | latest JPEG (for preview) |
| POST | `/api/mood` | `{"mood":"happy"}` |
| GET | `/api/telemetry` | brain ms, tts ms, echo-guard, wifi RSSI, CPU temp |

**Answer to your design question:** use **(a)** — neck moves, the Pi speaks
"Looking left.", and the browser shows the text. It reuses the existing voice
path, so there is no new audio plumbing.

---

## 5. Facts useful while building

- Pi: `pi@192.168.50.13` (`humanoid-pi1`), Wi-Fi only
- Services: `elberr-voice.service`, `elberr-eyes.service`, `pigpiod`
- Mac: `.49` today, services on `:11435` (Ollama bridge) and `:11436` (Piper TTS)
- Camera capture takes 1–5 s depending on the eye; VLM adds ~1 s
- Wake→blip latency ≈ 2 ms; a full spoken turn ≈ 2–4 s
- While speaking, the mic is muted (echo guard): typed input still works, voice
  barge-in does not

## 6. Known fragile points to design around

- **Pi filesystem is damaged** (EXT4 block-bitmap errors; `cp`/`mv`/`scp` broken).
  Do not depend on the Pi for durable state beyond `~/brain`; a card replacement
  is pending.
- **Mac sleeps**: first call after wake can take 5–25 s. Show a "thinking…" state
  and a timeout rather than hanging the UI.
- **Wemos silkscreen is offset**, and the *exact firmware* matters because
  different variants use different pins. The board is running
  `firmware/wemos/servo_bridge_orig_pins/servo_bridge_orig_pins.ino`, which
  prints this banner on the USB serial port at 115200:

  ```
  [bridge] link RX=D6(GPIO12) TX=D7(GPIO13) @9600, i2c SDA=D2 SCL=D1 OE=D5 -> PCA FOUND
  ```

  Pin map for that firmware (authoritative):

  | Function | Wemos | GPIO | Pi |
  |---|---|---|---|
  | I2C SDA (PCA9685) | D2 | 4 | — |
  | I2C SCL (PCA9685) | D1 | 5 | — |
  | OE (PCA9685) | D5 | 14 | — |
  | LED | D4 | 2 | — |
  | link RX (from Pi) | D6 | 12 | pin 37 (GPIO26, TX) |
  | link TX (to Pi) | D7 | 13 | pin 36 (GPIO16, RX) |

  Do **not** use the `servo_bridge_ss` variant's map (RX=D1/GPIO5, TX=D6,
  OE=D7) — that firmware is not flashed, and D1/D2 are the I2C bus, so moving
  the link onto them breaks the servo driver.
