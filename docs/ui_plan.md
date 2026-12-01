# UI plan — typed console for Elberr

Design decisions are locked by `ui_brief.md`. This is the build plan.

## Approach (brief §3, design A)

The HTTP server runs **inside** `elberr-voice`, as a thread. It never opens the
pigpio link and never calls the servos itself. That keeps exactly one owner of
the servo link, and typed commands go through `handle_command()` — the same
router voice uses — so the two can never drift.

## Concurrency

Typed text is queued (`ui_server.take_job()`) and executed by the main loop,
the thread that already runs speech and motion. The HTTP thread blocks on an
event until the loop answers.

Consequences, accepted:

- A typed line waits behind a spoken turn (a few seconds at most).
- A typed line **preempts a half-captured voice command** — otherwise typing
  would appear dead while the loop sat in the armed state.
- The echo guard still mutes the mic while the reply plays; typed input is
  unaffected.

## Files

| File | Role |
|---|---|
| `scripts/ui_server.py` | new — stdlib HTTP server, JSON API, serves `ui.html` |
| `scripts/ui.html` | new — the page (no build step, no deps) |
| `scripts/voice_loop.py` | patched — start server, typed-text path, telemetry |

## Deploy

`scp` to `/home/pi/`, then `sudo systemctl restart elberr-voice`. Pi filesystem
reports ext4 bitmap errors but writes succeed; keep durable state out of the new
code (config lives in `voice_loop.py` locals, nothing new is persisted).

## Acceptance

1. `curl -X POST .../api/text -d '{"text":"look left"}'` → `reply: "Looking left."`, `source: "command"`, neck moves.
2. Same for right / up / down / straight ahead / nod.
3. `"stop"` then anything → refused until `"resume"`.
4. A free-form line routes to the brain and the Pi speaks it.
5. `GET /api/state` reports `ACTIVE` after a move.
6. Page loads at `http://humanoid-pi1.local:8090/`, chips work, state polls.

## Not in this version

Voice audio streamed to the browser (brief: answer (a), Pi speaks) · auth
(LAN-only, same trust boundary as the voice loop) · persistent chat history
across reloads (the loop's `brain/chats.log` remains the record).

## Status 2026-12-01 19:05

Built and deployed. Console live at `http://humanoid-pi1.local:8090/`.

Verified end to end: typing `look left` returns `{"reply":"Looking left.",
"source":"command","ms":1454}`, the robot speaks it, and the page renders the
turn with a COMMAND badge. `nod` routes the same way. Free-form lines go to the
brain. Stop/Resume latch through `/api/estop` / `/api/resume`.

> **CORRECTION (2026-12-01, verified): the link is NOT broken and the wire must
> NOT be moved.** This section originally concluded the Pi->Wemos direction was
> dead and recommended moving the Pi TX wire to D1. That conclusion was wrong.
>
> - The board runs `servo_bridge_orig_pins.ino` (its banner proves it):
>   link RX = D6/GPIO12, link TX = D7/GPIO13, I2C SDA/SCL = D2/D1, OE = D5.
>   The `servo_bridge_ss.ino` pin map quoted below does not apply.
> - D1 is the PCA9685 I2C **clock**. Moving the Pi TX onto it would break the
>   servo driver outright.
> - Measured with the service stopped: `{"ping":N}` -> `{"pong":N}` 3/3;
>   62-byte frames at 5 Hz -> 15/15; 56-byte at 4 Hz -> 29/30. The Pi TX path
>   works.
> - `POST /api/text` moves the neck: tilt 1.57 -> 2.10 -> 0.90, pan
>   0.634 -> 2.458 -> 0.634.
> - The 19:42 "look left" moved nothing because the pan was already at 0.634 rad
>   against a 0.60 rad target — inside the firmware's `deadbandRad = 0.05`.
>   That is a correct no-op, not a fault.
> - `FAULT` is the **normal idle state**: the Pi sends nothing until a target
>   exists, so the bridge times out 2 s after boot.
>
> See `docs/ui_review.md` for the full evidence. Do not act on the paragraph
> that follows; it is kept only as a record of the incorrect reasoning.

