# Firmware — `firmware/voice_server.py` (MicroPython on the device)

Runs on the board as **`voice_server.py`**, started by a small supervisor deployed as
**`main.py`** (see *Boot layout* below). It joins WiFi (from `firmware/wifi_config.py`) and runs a
**single-connection TCP server on port 8888**. It's turn-based: the Mac server opens one connection
per command. The board owns its ring animation and its buttons; the Mac owns the AI brain. Its ring
colours + auto-revert timers come from **`firmware/states_gen.py`**, generated from the shared state
contract (`server/states.py`) — never hand-edit it; run `make check-states` to regenerate.

Every command except the three that own the socket (`PLAY`, `REC`, `PUSH`) is dispatched by one
function, `handle_line()`, which takes a parsed line and returns the reply as a string. That's what
lets the **BLE fallback channel** serve the identical control surface when WiFi is gone.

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
| `STATUS\n` | see **STATUS fields** below | JSON |
| `SCAN\n` | I²C scan (addresses present) | JSON |
| `RTC\n` | `{time, date}` from PCF85063 | JSON |
| `BTN\n` | `{k1,k2,k3,boot}` instant states (1 = pressed) | JSON |
| `BTNGET\n` | `{btn:"k1"\|"k2"\|"k3"\|"call"\|"boot"\|null, vol}` newest **latched** press + current volume, then clears it | JSON |
| `PIX <hex>\n` | Paint the ring **per-LED**: 6 hex chars (`rrggbb`) per LED, 1–7 of them. Unmentioned LEDs go dark. Held until `PIXOFF`. | `OK` |
| `PIXOFF\n` | Release the ring back to mood/state animations. | `OK` |
| `TIMER <secs>\n` | Count a pending timer down on the **idle** ring — one LED per remaining minute, up to 7, amber then red in the final minute. `0` clears it. Sent once per timer: the board counts down from its own deadline, so it stays right between polls and keeps ticking if the Mac goes away. | `OK` |
| `EXIO\n` | Read all 16 expander pins: `{p0, p1, bits[16]}`. | JSON |
| `EXIO <pin>\n` | Read one pin: `{pin, value}`. | JSON |
| `EXIOSET <pin> <0\|1>\n` | Drive a pin (switches it to output first). | `OK` |
| `EXIOMODE <pin> <in\|out>\n` | Set a pin's direction. | `OK` |
| `RTCSET <YYYY-MM-DD> <HH:MM:SS>\n` | Write the PCF85063 clock. | `OK` |
| `ALARM <HH:MM> [day]\n` | Arm the on-board alarm — daily, or only on `day` of the month. | `OK` |
| `ALARMOFF\n` | Disarm it. | `OK` |
| `ALARMGET\n` | `{armed, fired}`, and clears `fired`. | JSON |
| `PUSH <name> <len> [sha256]\n` + bytes | Write a file — **firmware over WiFi**. | JSON |
| `REBOOT\n` | Replies, then resets ~300 ms later. | `OK` |

⚠️ `EXIO*` refuse **pin 7**: it's the USB/UART mux and the only firmware deploy path (see
`docs/HARDWARE.md`). Pins 8–11 are allowed but have jobs — details in the same place.

### `STATUS` fields
`ip`, `rssi`, `freemem`, `uptime_ms` are the original contract. Added alongside the rest:

| Field | Why it's there |
|---|---|
| `reset` | Why the board last restarted (`power-on`/`hard`/`watchdog`/`deepsleep`/`soft`). A watchdog reboot and a yanked cable used to look identical. |
| `temp_c` | Chip temperature (`esp32.mcu_temperature()`), or `null` on a build without it. |
| `ap` | `{bssid, ch, dbm}` of the radio we actually associated with. The board picks the strongest BSSID at join and never roams, so on a mesh this explains a slow link that `rssi` alone doesn't. |
| `rejoins` | WiFi reconnects since boot — a flapping link looks fine in any single poll. |
| `id` | `machine.unique_id()` hex. |
| `alloc` | `gc.mem_alloc()`, the other half of `freemem`. |
| `alarm` / `alarm_fired` | The armed on-board alarm, and whether it has rung unattended. |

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

## Button nudges (the board calls us)
Everything else here is the server asking and the board answering. Buttons are the exception: the
instant a press latches, the board opens a connection to **the server on :8889** and writes one
line, and the server's poll loop wakes immediately instead of finishing its back-off.

That back-off (`ButtonWatcher.IDLE_POLL`, ~1.2 s) used to be the floor on how fast a press could be
*noticed* — the single largest avoidable delay in a press-to-talk turn.

- The board learns where to knock from **whoever last talked to it** (`_peer`), so there's nothing
  to configure on the device; only the port is shared (`nudge_port` in `config/device.yaml` ↔
  `NUDGE_PORT` in the firmware).
- The nudge **carries no payload and no authority**. It means "a press is waiting", not "here is the
  press": the on-board latch stays the source of truth and `BTNGET` stays its only reader, so a
  nudge can't double-fire a press or desync the call's swallow logic. Anything on the LAN can cause
  the server to read the latch slightly sooner — that's the whole blast radius.
- Lose one (server down, port unbound, WiFi blip) and the ordinary poll finds the press a second
  later. After a failed attempt the board stops trying for 10 s so it never stalls its 40 ms loop.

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

## Boot layout
| On the board | Is | Notes |
|---|---|---|
| `main.py` | the **supervisor** (`firmware/main.py`) | ~90 lines, changes rarely |
| `voice_server.py` | the server (`firmware/voice_server.py`) | what you actually edit |
| `voice_server.py.bak` | the copy `PUSH` replaced | the supervisor's fallback |
| `states_gen.py` | generated ring contract | never hand-edit |
| `crash.txt` / `boot_fail` | post-mortem + restore counter | written only after a failure |

The supervisor exists because of `PUSH`. A file pushed over WiFi has nobody watching it, so if the
new `voice_server.py` raises on import the board would never open its socket and the only way back
in would be the USB cable — exactly what `PUSH` is meant to avoid. So:

- crashed **within 20 s** (never got as far as serving) → treat it as a bad deploy, restore
  `voice_server.py.bak`, reboot;
- crashed **later** → a runtime fault, not a bad build: reset and run the same code again;
- after **2** failed restores → stop at the REPL. An endless reboot loop is harder to recover from
  over USB than a board that simply stopped.

`voice_server.py` deletes `boot_fail` once it is **listening**, because that's the only honest
definition of "this build works". Note a restore *consumes* the `.bak`; the next `PUSH` creates a
fresh one.

## Deploying firmware
### Over WiFi (no cable)
```bash
make push                  # regen contract → PUSH voice_server.py + states_gen.py → REBOOT → wait
```
Each file is sha256'd and verified on the device **before** it replaces anything, and the reboot is a
separate final step so a two-file deploy can't restart the board halfway. `make push` then waits for
the board to answer `STATUS` again, so "deployed" means *serving*, not merely copied. Measured
round trip: **~9 s** for both files. A broken push rolls itself back (verified: a deliberate
crash-on-import restored the previous firmware and came back in one reboot).

Use `--no-reboot` to stage files without restarting:
```bash
./.venv/bin/python scripts/push_firmware.py --host <ip> --no-reboot firmware/voice_server.py
```

### Over USB (needed for `main.py`, or to recover)
The board only loads its files at **boot**, so a copy without a reset keeps the OLD code running.
```bash
make deploy                # cp voice_server.py + main.py + states_gen.py → reset
make rollback              # restore $(BACKUP) as :voice_server.py + reset
make rollback-ota          # restore the board's own :voice_server.py.bak + reset
```
- Needs a **USB data cable** (USB *power* alone won't expose the serial port — check
  `ls /dev/cu.usbmodem*`).
- ⚠️ **Any `mpremote fs`/`repl` command interrupts the running server** (it takes the raw REPL), so
  the board stops answering on :8888 until you `make reset`. Don't be fooled into thinking a deploy
  broke it.
- `firmware/wifi_config.py` (SSID/PASSWORD) is deployed the same way: `... fs cp firmware/wifi_config.py :wifi_config.py` + reset.
- Verify after reset: `curl -s localhost:8000/api/board/status` (or start the server and watch the
  dashboard tiles fill in).

## BLE fallback channel
When WiFi has been down for **30 s**, the board brings up a Nordic-UART-style GATT service named
`aria-board` carrying the same line protocol as TCP (control commands only — not the PCM streams),
and drops it the moment WiFi returns. Before this, a WiFi outage left the device completely
unreachable: no dashboard, no commands, just the three buttons — which is precisely when you want to
ask it what happened or tell it to `REBOOT`.

It is **deliberately not always on**. This firmware turns WiFi power-save off to get the round trip
from 110 ms down to a few ms, and BLE shares the single 2.4 GHz radio; running both permanently would
spend that hard-won latency on a channel nobody uses while WiFi is healthy. The IRQ handler only
buffers lines — dispatch happens in the main loop, because running I2C and blocking I2S writes inside
the BLE stack's callback is asking for trouble.

## On-board feedback (no round trip)
- **Volume bar.** K1/K3 have always adjusted volume on-board and instantly, but the only feedback was
  a toast in a browser that might not be open — from the device's point of view, pressing volume did
  nothing visible. The level now shows on the ring as a 7-LED bar for ~1.5 s, green → amber past
  ~55% → red past ~85%, then the ring returns to whatever it was doing.
- **Alarm.** When the RTC alarm fires the ring pulses red in step with the three chime tones. With
  the Mac off there's no toast, no caption and no spoken label, so the chime and the ring *are* the
  whole notification.
- Both use one `flash(frame, ms)` overlay primitive that sits above `PIX`, mood and the state
  machine, on the principle that the most recent physical action wins.
