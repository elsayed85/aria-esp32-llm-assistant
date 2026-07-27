# Firmware — `firmware/voice_server.py` (MicroPython on the device)

Runs on the board as **`main.py`** (auto-starts at boot). It joins WiFi (from
`firmware/wifi_config.py`) and runs a **single-connection TCP server on port 8888**. It's
turn-based: the Mac server opens one connection per command. The board owns its ring
animation and its buttons; the Mac owns the AI brain. Its ring colours + auto-revert timers
come from **`firmware/states_gen.py`**, generated from the shared state contract
(`server/states.py`) — never hand-edit it; run `make check-states` to regenerate.

## TCP command protocol (`:8888`)
One line per command, `\n`-terminated. Text commands reply with one line.

| Command | Effect | Reply |
|---|---|---|
| `PLAY\n` + raw PCM | Play 16 kHz mono PCM out the speaker (reactive violet ring). Streamed. | — |
| `REC <secs> [beep]\n` | Beep (unless `beep`=`0`), then stream mic PCM back for up to `<secs>` (reactive green ring). Call mode sends `REC <secs> 0` (no per-turn cue). | PCM stream |
| `LED r g b\n` / `LED off\n` | Set ring solid (momentary — idle loop overwrites in ~40 ms). | `OK` |
| `MOOD r g b\n` | Hold a solid colour (survives the idle animation). | `OK` |
| `MOODOFF\n` | Clear mood → resume state animations. | `OK` |
| `BRIGHT 0-100\n` | Global ring brightness. | `OK` |
| `STATE <name>\n` | Set the ring **state** (see below). | `OK` |
| `TONE <hz> <ms>\n` | Beep. | `OK` |
| `VOL 0-100\n` | Speaker volume (ES8311). | `OK` |
| `GAIN 0-14\n` | Mic gain step (ES7210). | `OK` |
| `STATUS\n` | `{ip, rssi, freemem, uptime_ms}` | JSON |
| `SCAN\n` | I²C scan (addresses present) | JSON |
| `RTC\n` | `{time, date}` from PCF85063 | JSON |
| `BTN\n` | `{k1,k2,k3,boot}` instant states (1 = pressed) | JSON |
| `BTNGET\n` | `{btn:"k1"\|"k2"\|"k3"\|"call"\|"boot"\|null, vol}` newest **latched** press + current volume, then clears it | JSON |

## Ring state machine
A named `ui_state` drives the ring whenever nothing is actively playing/recording, so the device
**always shows it's alive** — even while the Mac is thinking. The server sets it via `STATE <name>`.
Transient states auto-revert to idle. The colours + revert timers below are **generated from the
state contract** into `firmware/states_gen.py` (`STATE_RGB` / `REVERT_MS` / `BOARD_STATES`), so the
device, server, and browser can't drift; an unknown `STATE <name>` is validated and ignored.

| State | Colour · motion | When |
|---|---|---|
| `idle` | RGB rainbow · slow rotate | waiting |
| `listening` | green · swell | you're talking (set instantly on K2 press; then real reactive green from `REC`) |
| `thinking` | amber · comet | LLM/tool working (the "not dead" cue) |
| `tool` | orange · comet | a tool / web-search is running |
| `connecting` | cyan · comet | linking · **or K2 held to start a call** |
| `ready` / `success` | green · swell | connected / done (auto-revert ~1.2 s) |
| `error` | red · blink | failed / didn't catch (auto-revert ~1.6 s) |
| `disconnecting` | dim white · fade → off | going offline |

**Reactive gradients** (the "voice waves" — driven live per audio chunk, loved feature):
`REC`/listening = green→mint reacting to mic loudness; `PLAY`/speaking = violet→pink reacting to
playback loudness. A held **`MOOD` colour overrides everything** (solid).

Implementation: `render_state(phase)` in the idle loop; primitives `_comet/_swell/_blink/_paint`;
every LED write goes through `_px(r,g,b)->(g,r,b)` to fix the board's swapped R/G channels.

## Buttons (on-board behaviour)
- The idle loop scans buttons every ~40 ms locally (`scan_buttons`) and **latches** the newest event for
  the server to fetch with `BTNGET` (so a press is never missed even on weak WiFi / slow polls). Every
  latched event (incl. K1/K3) is reported so the dashboard can reflect each press with a labelled toast.
- **K1 / K3 = volume** — handled entirely on-board (instant), including **live during playback**
  (`do_play` calls `_scan_vol` each chunk). Firmware owns volume via the `vol` global + `set_vol()`.
  Also latched (`"k1"`/`"k3"`) purely so the dashboard shows "🔉/🔊 volume → N%". `BTNGET` returns the
  current `vol` alongside the button.
- **K2 = talk (tap) vs call (hold).** Green `listening` shows instantly on press either way.
  - **Tap** (< `HOLD_MS` ≈ 700 ms) → latch `"k2"` on release → one talk turn.
  - **Hold** (≥ `HOLD_MS`) → latch `"call"`, ring flips to cyan `connecting` → server starts/stops a
    hands-free **call**. Detected in `scan_buttons` (idle) and inline in `do_record`/`do_play` (mid-call).
  - During `REC`: **tap = stop this turn** (→ `thinking`), **hold = hang up the call** (latch `"call"`,
    ring flips to `disconnecting` instantly for feedback).
  - During `PLAY`: **tap = barge-in** (stop speaking, latch `"k2"` to listen again), **hold = hang up**
    (→ `disconnecting`). The hold is detected even if K2 was **already down** when playback started
    (sustained-hold check per audio chunk), so "start holding while it's thinking" still hangs up mid-reply.
- **BOOT = new conversation** — latched; the server clears the LLM memory.

## Audio flow
- **Record (`REC`)**: plays a short **"go" beep** (`do_tone`, so the user knows when to talk — **suppressed
  in call mode** via `REC <secs> 0`), discards ~250 ms (beep tail + I2S settle), then streams mic PCM. The
  board mic is quiet → the **server normalizes** the level up before STT.
- **Play (`PLAY`)**: pre-buffers ~0.4 s then streams to I2S; reacts on the ring per chunk.
- Half-duplex: one I2S bus, so listening and speaking never overlap.

## WiFi resilience
- On boot (and after any drop) the board **reconnects forever with backoff** — it no longer gives up
  after ~25 s, so it self-heals when the AP comes back or you power-cycle the router. A **hardware
  watchdog** reboots the board if it wedges. The tunables (connect timeout, backoff, watchdog window)
  live in `config/device.yaml` under `wifi:` as the shared source of truth, mirrored in the firmware
  config block.

## Deploying firmware (IMPORTANT — copy + reset, both required)
The board only loads `main.py` at **boot**, so a copy without a reset keeps the OLD code running.
**Prefer the Makefile target** — it regenerates `states_gen.py` from the contract, copies both files,
and resets in one go:
```bash
make deploy                # regen states_gen.py → cp voice_server.py :main.py + states_gen.py → reset
make rollback              # restore the backup as :main.py + reset (undo a bad deploy)
```
Manual form (equivalent), if you're not using `make`:
```bash
PORT=/dev/cu.usbmodem1101   # check: ls /dev/cu.usbmodem*
./.venv/bin/python -m py_compile firmware/voice_server.py firmware/states_gen.py   # syntax check first
./.venv/bin/mpremote connect $PORT fs cp firmware/voice_server.py :main.py
./.venv/bin/mpremote connect $PORT fs cp firmware/states_gen.py :states_gen.py     # generated ring contract
./.venv/bin/mpremote connect $PORT reset                                           # <-- REQUIRED
```
- Needs a **USB data cable** to the Mac (USB *power* alone won't expose the serial port — check
  `ls /dev/cu.usbmodem*`). There is **no firmware-over-WiFi** path.
- `firmware/wifi_config.py` (SSID/PASSWORD) is deployed the same way: `... fs cp firmware/wifi_config.py :wifi_config.py` + reset.
- Verify after reset: `curl -s localhost:8000/api/board/status` (or start the server and watch the
  dashboard tiles fill in).
