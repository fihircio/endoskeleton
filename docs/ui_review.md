# Audit — Elberr web console (`ui_server.py` + `ui.html`) and the FAULT symptom

Reviewer: `ui-reviewer` · 2026-12-01 20:20 · against live Pi `pi@192.168.50.13`
(`humanoid-pi1`), `elberr-voice` running, fastening in use:
`WIP/firmware/wemos/servo_bridge_orig_pins/servo_bridge_orig_pins.ino`.

Deployed code audited (md5 of `/home/pi/*` == workspace copy, verified):

| file | md5 |
|---|---|
| `/home/pi/ui.html` | `04a09df8468181156486a8caa7ebd69b` |
| `/home/pi/ui_server.py` | `4e7d486f1e157e440c2cc1954009f0e5` |
| `/home/pi/voice_loop.py` | `fbf0382873caf407e3946a0632353e83` |
| `/home/pi/servo_link_pigpio.py` | `662f09fe8a669b5bfd0ff607b9c90734` |

---

## 1. Verdict

The console does the **architecturally important thing right**: it is a thread inside
`elberr-voice`, never opens the servo link itself, and routes typed text through
`ui_server.take_job()` → the loop → `handle_command()`, so typed and spoken commands
share one code path and cannot race for the servos. It also reports real telemetry
(brain/TTS target and ms, RSSI, SoC temp, uptime) and can move both neck axes.

As a *reflection of the robot's capabilities* it is only half honest. It shows a
scary `FAULT` state and a flatly wrong diagnosis (`no ack — check Pi TX wire`) for a
condition that is the bridge's normal idle state plus a firmware RX problem — and
that wrong diagnosis is baked into `ui_plan.md` as "blocked on hardware", including an
instruction to move a wire onto an I²C pin that would break the robot. It exposes
roughly: motion (mostly), brain, TTS, time/status, telemetry. It silently omits
memory beyond a count, all 12 expressions, the entire photo/VLM/preview path as UI,
and eye selection; the "photo" chip and the `/api/photo` endpoints are currently dead
because `fswebcam` cannot load on the Pi. Most seriously, its **Stop button is not
trustworthy**: it is one fire-and-forget serial frame, it reports "latched" without
verification, I observed it fail once, and after the failure the very next typed
command moved the neck. The console is a useful typed remote; it is not yet a
capability-faithful or safety-faithful console.

---

## 2. Root cause of `FAULT` + "no movement"

**There is no broken Pi→ESP link and no dead TX wire.** Four independent measurements:

1. **Standalone ping, service stopped** — `{"ping":7}`, `{"ping":8}`, `{"ping":9}` each
   returned `{"pong":N}` (3/3). The original `pi_ping_test.py` result claimed 0 pongs;
   that was measured while the service was running (see defect D4).
2. **Rate/length stress** — 62-byte pings at 5 Hz: **15/15 pongs**; 62-byte pings at
   1 Hz: 8/8; 62-byte pings at 5 Hz phase-locked after a status frame: 15/15. So the
   "5 Hz keepalive collides with the 1 Hz status TX" hypothesis is **disproved** —
   SoftwareSerial half-duplex loss is ≈10 %/s at worst, not the ≈90 % seen below.
3. **The service's own bytes, decoded off GPIO26** with a pigpio edge callback
   (read-only tap, no wave calls): 21 bursts over 3 s, each an exact clean
   9600 8N1 frame —
   `'{"joints": {"left_neck_pan": 0.6}}\n'`, 35 bytes, period ≈250 ms, no truncation.
   `_write()`'s sleep (`servo_link_pigpio.py:123`, `len*10/baud + 0.01` = **68 ms for
   the 56-byte two-joint frame** vs 58 ms of wire time) is sufficient, and the next
   `wave_clear()` is ≥250 ms later, so it cannot truncate. **TX is fine.**
4. **Commands do move the robot** — through the console: `look up` → `up_neck_tilt`
   1.57→**2.10**; `look down` → **0.90**; `look right` → `left_neck_pan` 0.634→**2.458**;
   `look left` → back to **0.634**. The reported 1.57→0.95 move earlier today was the
   same mechanism (target 0.60, deadband 0.05).

### Why the 19:42 `look left` moved nothing

It was already there. The bridge's own joint table
(`servo_bridge_orig_pins.ino:96`) gives `left_neck_pan` `deadbandRad = 0.05`; the pan
was at **0.634 rad** and the "look left" target is **0.60** → error 0.034 < deadband,
so `driveContinuous()` commands `stopUs` and the bridge correctly does nothing. The pan
screw is also too tight to see the small remaining movement (owner-confirmed). Nothing
had regressed; the observation was misread as a link failure.

### Why `state` still reads `FAULT` (and flips ACTIVE↔FAULT)

- After a service restart the link is `enabled=False, target={}`, and the keepalive only
  sends when both are set (`servo_link_pigpio.py:163-171`), so the Pi transmits nothing
  and the bridge times out into `FAULT` after 2 s. `FAULT` is therefore the **normal
  idle state** of this robot, not an error — the journal shows it immediately at every
  boot: `servo link up (pigpio soft UART TX=26 RX=16 @9600), state=FAULT`.
- When a `joints` frame *is* accepted the bridge goes `ACTIVE` and its `loop()` runs the
  motion block unthrottled (`driveContinuous` → `pwm.setPWM` every iteration, firmware
  `loop()`). During that window **the bridge's own 1 Hz status cadence becomes ragged**
  — measured `t_ms` gaps of 114, 137, 194, 292, 602, 1005 ms — and its SoftwareSerial
  RX loses most of the Pi's 4 Hz keepalive. After 2 s without a valid line it drops back
  to `FAULT`; that stops the motion load, RX recovers, the next keepalive is accepted,
  and the cycle repeats ~ every 1–2 s.
- **Reproduced standalone** by replaying the service's exact 56-byte frame at 4 Hz with
  the service stopped: 37 frames → bridge status sequence
  `AFAAFFAFFAFAFAFFAF` (8 ACTIVE / 10 FAULT). The *same* bytes as `ping` frames →
  **29/30 pongs with a clean 1 s status cadence** (no FAULT). So the loss is not the
  payload, not the rate, and not the Pi's transmitter; it happens only while the bridge
  is in `ACTIVE`.
- Mechanism (inferred — there is no way to instrument the ESP without freeing a USB
  port): the bridge's ACTIVE-state motion loop starves its own bit-banged
  SoftwareSerial receiver. What is *measured* is the correlation: RX is perfect in
  FAULT/DISABLED, status timing is clean there, and both degrade together in ACTIVE.

**Conclusion: the "Pi TX wire is dead" diagnosis in `ui_plan.md:64-81` is wrong and must
be retracted before anyone follows it.** The firmware in use is `orig_pins`: ESP RX =
D6 (GPIO12), ESP TX = D7 (GPIO13), OE = D5, I²C SDA/SCL = D2/D1. Moving the Pi's TX wire
to **D1** would connect it to **I²C SCL**, killing the PCA9685 bus and still never
reaching the ESP's RX. The plan's quoted `servo_bridge_ss.ino` pin map is a *different*
firmware.

---

## 3. Feature matrix (brief §2 → exposed? → works?)

| # | Brief capability | Exposed in UI | Works | Evidence |
|---|---|---|---|---|
| 1a | Voice: wake phrases | No (no wake indicator; `mic` row is a guess from `speaking`, `ui.html:364`) | Yes, by voice only | journal `wake phrase heard (hey)`, `wake acknowledgement lag=0.757s` |
| 1b | STT (Vosk on Pi) | Indirect only (typed); UI never shows what it heard | Yes | journal `YOU: what time is it`, `mic level rms=159` |
| 1c | Brain: Mac + local fallback | Yes — `running on: Mac / Pi (fallback)` + model + ms (`ui.html:357-360`) | Yes | `/api/state` → `brain.url=http://FIHIRs-MacBook-Pro.local:11435`, `model=qwen2.5:3b`; journal `brain: mac 647ms` |
| 1d | TTS (Piper, fallback) | Yes — `tts mac · 252ms` (`ui.html:362-363`) | Yes | journal `tts: mac 287ms`; screenshot shows `mac · 252ms` |
| 1e | Echo guard (mic muted while speaking) | Partially — mic row `muted (speaking)` (`ui.html:364`) | Yes | journal `echo guard: mic muted while speaking` / `mic listening again`; **not** in `/api/telemetry` as the brief's API table requires |
| 2a | Vision: two cameras, left/right/both | **No** (no eye selector, no photo button that uses `/api/photo`; only a text chip) | **No — broken at OS level** | `POST /api/photo {"eye":"both"}` → `{"ok":false,"error":"no frame from /dev/video0"}`; `fswebcam` → `/lib/aarch64-linux-gnu/libnuma.so.1: unsupported version ... Verneed record` |
| 2b | Photo capture | Chip types "take a photo" (`ui.html:222`) | No | `POST /api/text "take a photo"` → `"My camera did not cooperate."` (3483 ms) |
| 2c | VLM description (Moondream) | No | Not reachable while capture fails | `/api/photo` never called by the page (`ui.html` has no fetch to it) |
| 2d | Photo preview | **No `<img>` at all**; `/api/photo/latest` unused by the page | Endpoint serves a **stale** file | `GET /api/photo/latest` → 200 `image/jpeg`, 27411 B = `IMG_20261113_225358.jpg` (Nov 13), not a fresh capture |
| 3 | Memory: remember / recall / forget / forget-all | Recall only (chip + `1 fact` count); no list, no forget, no forget-all | Yes by text/voice | `/api/memory` → `[{"text":"my name is Fihir",...}]`; `POST /api/text "what do you remember"` → `"I remember 1 thing: my name is Fihir."`; `DELETE /api/memory/99` → 404 works but no UI |
| 4 | Math calculator | No chip; typing works | Yes | `POST /api/text "what is 12 times 7"` → `"12 times 7 is 84."` |
| 5a | Motion: look L/R/up/down/centre, nod | Yes, 6 chips (`ui.html:216-221`) | Yes | tilt 2.10 / 0.90, pan 2.458 / 0.634 measured after commands |
| 5b | E-stop (latched) | Yes, `Stop` (`ui.html:166,385-388`) | **No — unreliable, not verified** | see D1: one observed failure, next command moved the robot |
| 5c | Resume | Yes, `Resume` | Yes | `POST /api/resume` → state leaves `EMERGENCY_STOP`; `enabled=true` |
| 6 | Expressions — 12 moods | **No mood controls at all** | **API is effectively a no-op** | `POST /api/mood {"mood":"happy"}` → `{"ok":true}` but `/tmp/face_mood` is `listening` **150 ms later** (idle loop rewrites it every 200 ms) |
| 7a | Time / date | Yes, chip | Yes | `/api/text "what time"` (journal 19:39 `It is Tuesday, December 1st, 7:39 PM.`) |
| 7b | Weather (Kuala Lumpur) | No chip (typing only) | Yes | `POST /api/text "weather"` → `"In Kuala Lumpur it is 26 degrees and light drizzle."` |
| 7c | Status (uptime, temp, mem %) | Yes, chip | Yes | journal 19:39 `I am fine. Up 5 hours, 35 minutes, 67.2'C, memory 32 percent full.` |
| 8 | Telemetry: brain ms, tts ms, echo guard, RSSI, CPU temp | Mostly — brain/tts temp/rssi on the page; echo guard only as mic label | Yes, except `/api/telemetry` contract | `/api/telemetry` returns only `{servo, telemetry:{brain_where,brain_ms,tts_where,tts_ms}}` — no RSSI/temp/echo guard (`ui_server.py:245-247`) |
| 9 | "Not implemented — do not show" list | Correct — no stereo depth, eyelids, arms, cloud shown | n/a | `ui.html` aside has only Neck/Brain/Voice/Host |

---

## 4. Defects

### D1 — BLOCKER: `Stop` is a single unacknowledged frame; the UI claims "latched" regardless
`_servo_action()` ignores the write result and reports success using the *last reported*
state (`ui_server.py:298-312`); `PigpioServoLink.estop()` ignores `_write()`'s return
(`servo_link_pigpio.py:184-187`); the page prints "Emergency stop latched…" purely on
`data.ok` (`ui.html:387`). There is no ack, no retry, no state verification.

Observed failure (journal + API, same second):
```
20:13:28 ELBERR: ui: estop
POST /api/estop -> {"ok": true, "reply": "Stopped.", "state": "FAULT"}   # state is the stale pre-write value
GET /api/state (t+2s) -> state=FAULT  enabled=false                     # bridge never latched
POST /api/text {"text":"look up"} -> {"ok":true,"reply":"Looking up.",...}
GET /api/state (t+1s) -> ACTIVE  positions tilt 0.9 -> 2.1              # robot moved after "latched" stop
```
A second/third attempt did latch (`state=EMERGENCY_STOP`), so the fault is *message
loss* — which makes an unacknowledged e-stop unacceptable.

### D2 — BLOCKER: the command path reports success when the bridge refuses the move
`_servo_cmd()` only checks that `SERVO.set()` did not raise (`voice_loop.py:1110-1127`);
`set()` re-sends `enable` then `joints` and cannot tell that the ESP stayed in
`EMERGENCY_STOP` (`servo_link_pigpio.py:194-198`). The API then returns the spoken
script as if it happened.
```
(latched) POST /api/text {"text":"look down"} ->
{"ok": true, "reply": "Looking down.", "source": "command", "ms": 1189, "servo_state": "EMERGENCY_STOP"}
positions unchanged (tilt stayed 2.1)
```
So "Looking down." is a lie, in the console and out loud. The firmware latch itself is
correct and does refuse the joints (`not active`).

### D3 — MAJOR: wrong on-screen diagnosis `no ack — check Pi TX wire`
`ui.html:345-348` shows it whenever `sending && state in (FAULT, EMERGENCY_STOP)`, and
because FAULT is the bridge's idle state it is showing almost permanently (visible in
`WIP/docs/ui_console.png`: state `FAULT`, "no ack — check Pi TX wire", pan 0.95 rad). It
is wrong (see §2) and it also fires on a legitimate e-stop. The same wrong conclusion is
in `ui_plan.md:64-81` ("Blocked on hardware, not code… move the wire to D1"), which
would put Pi TX on I²C SCL (D1) and break the PCA9685 bus.
*Root-cause/reporting defect, not cosmetic: it is the only guidance the console gives.*

### D4 — MAJOR: the plan's evidence is invalid, and a second link opener is still shipped
`pi_tx_check.py`/`pi_ping_test.py` call `pi.wave_clear()`/`bb_serial_read_open()` from a
second process. pigpio's wave pool and bit-bang RX are daemon-wide, so run against the
running service they make **both** streams garbled — which is exactly what produced the
"0 pongs / 872 bytes of status" result the plan is based on. The scripts are correct only
with the service stopped, which the plan does mention, but the conclusion drawn from the
bad run was not. This is also the only way the UI design could double-open the link: it
doesn't (`ui_server` never touches pigpio — correct), but the on-disk scripts remain a
live footgun.

### D5 — MAJOR: vision is dead and the UI shows/offers it as if it worked
`POST /api/photo` → `{"ok":false,"error":"no frame from /dev/video0"}`;
`fswebcam` fails at loader level (`libnuma.so.1: unsupported version ... Verneed record`
— corrupt library, consistent with the damaged SD card). Through the voice path:
`"My camera did not cooperate."` Meanwhile `ui.html` advertises "Try … what do you see"
(`ui.html:174`) and a `photo` chip. `/api/photo/latest` then serves the **newest file in
`~/brain/photos`**, which is a Nov 13 image (`ui_server.py:115-131, 250-259`) — so a
future preview would show an unrelated stale photo with no timestamp/warning.

### D6 — MAJOR: expressions cannot be set; the 12-mood API is a no-op
Because the idle loop now polls at 0.2 s instead of 2 s (`voice_loop.py:1830,1861`) it
re-runs `set_mood("sleep"/"listening")` ~5×/s, overwriting any mood within one tick.
Measurements: `POST /api/mood {"mood":"happy"}` → `ok:true`; `/tmp/face_mood` =
`listening` after **150 ms**. `MOODS` lists 12 (`ui_server.py:47-48`) but `ui.html` has
no mood control, and the voice router only knows 9 phrase-moods (`voice_loop.py`
mood table; `listening`/`photo`/`sleep` are internal states).

### D7 — MAJOR: typed commands execute long after the browser gave up
`_queue` is unbounded and jobs are never cancelled; `_text()` waits 45 s then returns
504 (`ui_server.py:44,285-296`) while the job stays queued and the loop runs it later.
Observed: a `POST /api/text` from my client timed out at 10 s; the command was executed
**≈15 s later** (`journal 19:57:12 YOU: look left`, TTS followed) — the robot moved and
spoke for a client that was gone. The page's own abort is 60 s (`ui.html:270-271`), so
the 504 path is reachable and the late-execution window is unbounded.

### D8 — MAJOR: Mac-asleep / slow-turn handling is shallow
The Mac brain call has a 15 s timeout and then a **120 s** local fallback, all on the
main loop (`voice_loop.py` `_brain_chat(..., 120)`), while `/api/text` gives up at 45 s;
so a slow Mac can hold the only command pipeline for ~2 min and typed commands sit in the
queue. `_TELEMETRY` is only written on success (`voice_loop.py:102-103` and the
`brain_ms`/`tts_ms` updates), so the side panel keeps displaying the last successful
`Mac · 554 ms` with no "down/failed" state. The page does show a `thinking` bubble
(`ui.html:286-287`) and a 504 message (`ui.html:297-298`), so it does not hang — but it
cannot distinguish "thinking" from "Mac asleep".

### D9 — MINOR: `/api/telemetry` does not honour the brief's contract
Brief §4 line 123 asks for brain ms, tts ms, echo guard, wifi RSSI, CPU temp;
`ui_server.py:245-247` returns only the servo snapshot plus the telemetry dict. RSSI/temp
live only in `/api/state`, and the page never calls `/api/telemetry` at all.

### D10 — MINOR: memory endpoints are dead code / no forget UI
`GET /api/memory` (`ui_server.py:248-249`) and `DELETE /api/memory/{i}`
(`ui_server.py:277-282,345-353`) work but no page code calls them; `ui.html` shows only a
count. Note `_forget()` mutates the list returned by `_load_memories()` and re-saves —
fine today (fresh list each call, `voice_loop.py:675-687`) but it is a write from an HTTP
thread racing the loop's own memory reads; no lock.

### D11 — MINOR: unauthenticated + CSRF-able command channel, and a bookmarkable command URL
`start()` binds `0.0.0.0:8090` with no auth (`ui_server.py:356-365`) — accepted in the
plan — but `_body()` parses the body for any content type (`ui_server.py:217-227`), so a
cross-origin `fetch(..., {mode:"no-cors", body:'{"text":"emergency stop"}'})` from any
web page the operator visits is a simple request and will be executed. `?say=…` also
auto-executes a command on page load (`ui.html:398-400`), so a link can move the robot.
No CSRF token, no Origin check.

### D12 — MINOR: state presentation inaccuracies
`stateClass` lumps `FAULT`, `READY` and `DISABLED` together as warning (`ui.html:318-324`);
`pct()` maps 0…π to the bar ignoring the tilt's real range 0.35–2.79 rad
(`ui.html:326-330`); `mic: listening` is asserted whenever the loop is not speaking —
there is no wake/armed state in `/api/state`, so it cannot know; the side panel is
`display:none` under 820 px (`ui.html:150-156`), so on a phone/iPad all state and
telemetry disappear and only the chat remains.

### D13 — MINOR: servo telemetry semantics
`servo.sending` is `enabled and target` (`ui_server.py:152-153`) — a *local intention*
flag, not evidence of transmission, yet D3's diagnosis is derived from it. `servo.error`
is a sticky last-error with no timestamp (`ui_server.py:157`): it read
`"unknown command"` unchanged across 25 s of polling, and survives until another error
replaces it, so it cannot be used to judge current health.

### D14 — MINOR: per-poll subprocess spawn
Every `/api/state` (browser polls at 2 s, `ui.html:396`) runs `iw dev wlan0 link` as a
new process (`ui_server.py:103-112`). Measured ~0.5 Hz, so tolerable, but it is avoidable
work on a Pi whose SoC already reads 66–69 °C.

### D15 — MINOR: `/api/mood` accepts a mood it cannot display
`MOODS` includes `sleep`, `listening`, `photo` (`ui_server.py:47-48`) which are internal
loop states, so `POST /api/mood {"mood":"sleep"}` is accepted and immediately undone
(see D6). The contract advertises a capability that does not exist.

### D16 — MINOR: the echo guard/mic label and `speaking` are the only liveness signal
There is no `/api/state` field for wake-listener health, mic device, or last wake; if the
mic dies the console still says `mic: listening` and `live`.

---

## 5. Recommended fixes (do not implement here)

1. **Make the e-stop acknowledged and verified (D1).** After sending `estop`, poll the
   status until `state == EMERGENCY_STOP` (1–2 s budget), retry 2–3× on timeout, and only
   then return `ok:true`. Return `ok:false, state:<actual>` otherwise, and have the page
   show the actual state. Log the failure.
2. **Make `handle_command`/`/api/text` tell the truth about motion (D2).** Have `_servo_cmd`
   compare the bridge's reported positions/state after the move (or check
   `state == EMERGENCY_STOP`/`not active` error) and return a refusal reply
   ("I'm stopped — say resume") instead of "Looking down."
3. **Delete the `no ack — check Pi TX wire` hint and fix `ui_plan.md` (D3).** Replace it
   with the real reason: idle `FAULT` is normal; `ACTIVE` flapping is the bridge's RX
   starvation. Do not tell operators to move the Pi TX wire to D1.
4. **Fix the bridge's ACTIVE-state RX starvation (root cause of the flapping).** Add a
   `delay()`/rate limit to the firmware motion loop (or only write PWM when the pulse
   changes), and/or send the keepalive at 1–2 Hz with a length ≤64 bytes while blind
   issues are being chased. Then the console's state will read `ACTIVE` and stay there.
5. **Either fix `fswebcam` (repair/reinstall the corrupt lib), or make the UI honest
   (D5):** hide the photo/`what do you see` affordances while capture is unavailable, and
   have `/api/photo/latest` return the *just-captured* path only, with
   `mtime`/`age_s`, or 404 when nothing fresh exists.
6. **Give the mood API a fighting chance (D6) and expose it (brief §2.6):** stop
   rewriting the mood file on every idle tick (only write on change), and add the 12
   moods as console buttons — or drop the API and document that moods are voice-only.
7. **Bound the queue (D7):** cap `_queue` (e.g. 2) and drop/cancel jobs whose client has
   disconnected (check `job.event`/a deadline) so a timed-out line cannot move the robot
   minutes later.
8. **Add a real telemetry contract (D8/D9):** include `rssi_dbm`, `temp_c`, `speaking`,
   and `brain_ok`/`last_error_at` in `/api/telemetry`; set `_TELEMETRY` on failure as well
   as success; have the page show `Mac (asleep?)` / `unreachable` instead of a stale ms.
9. **Expose memory (D10):** render `GET /api/memory` with a forget button per fact and a
   "forget everything" button (the brief lists all four operations).
10. **Harden the HTTP surface (D11):** require `Content-Type: application/json`, check
    `Origin`/`Host`, and drop the auto-`?say=` execution (make it require a click).
11. **Small UI honesty (D12–D14):** state colors per real state; correct bar ranges;
    microphone row driven by a real wake/armed field; keep a compact status strip visible
    on narrow screens; cache the `iw` result.

---

## 6. What I could not verify (stated rather than guessed)

- **ESP internals.** All four Pi USB ports are in use, so the Wemos USB monitor is not
  reachable; the ACTIVE-state RX starvation is inferred from (a) RX being perfect in
  FAULT, (b) loss only starting when `joints` is accepted, (c) ragged `t_ms` cadence in
  ACTIVE. A USB-serial capture from the ESP would confirm it directly.
- **The estop failure rate.** I have one observed failure out of four attempts (25 %,
  n=4) — not a reliable rate estimate, but enough to prove the path is not guaranteed.
- **The exact historical cause of the first bad `pi_tx_check` run** (D4). The mechanism
  (daemon-wide waves/RX) is documented pigpio behaviour and matches the reported
  symptoms, but I cannot replay that session.
- **Whether the pan would visibly move with a looser screw.** The owner says the pan
  screw is too tight; the reported angle does move (0.634→2.458→0.634), so the servo and
  the dead-reckoning are driving correctly.
