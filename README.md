# Aria — an ESP32-S3 voice assistant

A **Waveshare ESP32-S3-AUDIO-Board** turned into a hands-free, always-on voice
assistant. Press a button, ask a question, hear an answer — with a living orb
dashboard that shows you exactly what it's thinking, which tools it reached for,
and where every millisecond of the turn went.

The board is ears, mouth and a light ring. A server elsewhere on your LAN is the
brain: speech-to-text, Claude, text-to-speech, and 25 tools. The board needs no
laptop interaction to run — just power and WiFi.

![The Aria dashboard: a living orb, per-turn timeline, and live device telemetry](media/dashboard.png)

---

## Contents

- [What it can do](#what-it-can-do) · [Use cases](#use-cases)
- [Architecture](#architecture) · [Design principles](#design-principles)
- [How a turn works](#how-a-turn-works-end-to-end)
- [How the pieces talk](#how-the-pieces-talk)
- [Hardware](#hardware)
- [The dashboard](#the-dashboard)
- [Setup](#setup) · [Running it](#running-it) · [Project layout](#project-layout)
- [Testing](#testing) · [Gotchas](#gotchas-things-that-cost-real-time)
- [Roadmap](#roadmap) · [Docs](#deeper-docs) · [License](#license)

---

## What it can do

**Talking to it**

| | |
|---|---|
| **Press to talk** | Tap **K2** → beep → speak. It stops when you pause (voice-activity endpointing), not on a fixed timer. |
| **Hands-free call mode** | *Hold* **K2** and it keeps listening and replying until you hang up — hold again, tap End, or just say goodbye and it hangs up itself. |
| **Barge-in** | Press **K2** while it's speaking and it stops mid-sentence and listens. |
| **From the browser** | Tap the orb for one turn, hold for a call, or type to ask / type to speak. |
| **No laptop needed** | The board boots into its own server on power-up. The buttons are the primary interface; the dashboard is optional. |

**The 25 tools**, in nine families — each family has its own colour and shape in the UI:

| Family | Tools |
|---|---|
| **Information** | `get_weather` · `get_time` · `get_holidays` · `get_trains` (German rail, realtime) |
| **Web search** | `web_search` — live results when the answer needs to be current |
| **Music** | `search_music_library` · `play_music` · `play_playlist` · `music_control` · `add_to_library` |
| **Timers** | `set_timer` · `set_alarm` · `set_reminder` · `list_alerts` · `cancel_alert` |
| **Memory** | `remember` · `recall` · `forget` — facts that outlive the conversation |
| **Device** | `set_light` · `set_pixels` · `set_brightness` · `set_volume` · `chime` |
| **Voice** | `speak_text` — reply in Arabic, German, French, Japanese… in a different voice |
| **Call** | `end_call` |

**Things that make it feel alive**

- **Colour as status.** The 7-LED ring is a shared state contract: rainbow idle, green
  listening, amber thinking, orange tools, violet speaking — and the *same* contract drives
  the browser orb, so the device and dashboard can never disagree.
- **Reactive gradients.** While you talk, the ring swells green with your actual mic
  loudness; while it speaks, violet-to-pink with playback loudness. Driven per audio chunk
  on-device.
- **Timers you can see.** A pending timer counts down on the idle ring, one LED per
  remaining minute, amber then red in the last minute. The board counts from its own
  deadline, so it stays correct — and keeps ticking — even if the server goes away.
- **Alarms that outlive the server.** `set_alarm` also arms the on-board PCF85063 RTC, so
  the alarm still fires with the brain switched off.
- **Provenance, not just mood.** The dashboard shows *which* tool ran, with a one-line
  caption ("Checking the weather in Cairo"), plus a per-turn timeline of where the time went.

### Use cases

- **Kitchen / desk assistant** — timers while your hands are wet, weather before you leave,
  "how long do I boil eggs", unit conversions, quick facts.
- **Morning check** — one press: weather, your train's next departure, today's holidays.
- **Hands-free thinking** — hold K2 and have an actual back-and-forth conversation without
  touching anything again.
- **A speaker that answers back** — a local music library with search, playlists and
  transport control, and it can fetch a song it doesn't have yet.
- **Language practice / a multilingual household** — ask in English, have it answer aloud in
  another language with a native voice.
- **A remembering assistant** — tell it something once ("I prefer tea over coffee") and it
  recalls it in later sessions.
- **A hackable IoT reference** — a documented TCP protocol, a real firmware deploy story
  (including over-the-air), and 751 tests that need no hardware.

---

## Architecture

Three tiers, one contract between them.

```
┌─────────────────────────────┐   ┌──────────────────────────────┐   ┌────────────────┐
│  ESP32-S3 board (device)    │   │  Server — "the brain"        │   │  Cloud APIs    │
│  MicroPython                │   │  Python · FastAPI            │   │                │
│                             │   │                              │   │                │
│  ES7210 mics ───────────────┼──►│  audio/  stt   ──────────────┼──►│  OpenAI STT    │
│  ES8311 speaker ◄───────────┼───┤  audio/  tts  ◄──────────────┼───│  OpenAI TTS    │
│  WS2812 ring (7 LED)  ◄─────┼───┤  states.py (the contract)    │   │  Gemini TTS    │
│  K1/K2/K3/BOOT ─────────────┼──►│  brain/  llm + tool loop ────┼──►│  Claude        │
│  PCF85063 RTC (alarm)       │   │  tools/  25 tools            │   │  Gemini Live   │
│  TCA9555 expander (amp)     │   │  store.py  SQLite state      │   │  keyless APIs  │
│                             │   │                              │   │  (weather/rail)│
│      TCP :8888  ◄───────────┼───┤  device/ client.py           │   └────────────────┘
│      nudge  :8889 ──────────┼──►│  buttons.py                  │
└─────────────────────────────┘   │         ▲                    │
         same WiFi LAN            │         │ WebSocket + REST   │
                                  │  ┌──────┴───────────────┐    │
                                  │  │ Browser dashboard    │    │
                                  │  │ web/ — ES modules,   │    │
                                  │  │ no build step        │    │
                                  │  └──────────────────────┘    │
                                  └──────────────────────────────┘
```

**Why split it this way.** The board can't do the AI work — no headroom for a real model,
and its radio is the wrong place to hold API keys. But it *can* own everything latency- and
liveness-critical: the ring animation, the button latch, the timer countdown, the alarm. So
the split is not "thin client / fat server" but **"the device owns what must survive the
server going away."** Pull the plug on the brain and the board still shows it's alive, still
counts down your timer, still rings your alarm.

**Only the server touches the internet.** The board never holds an API key and never calls
a cloud service. It needs the LAN; the server needs the LAN *and* internet.

---

## Design principles

These are the rules the code actually follows — worth knowing before changing it.

### 1. Contracts, declared once, derived everywhere

The recurring bug in the early versions was "the device and the dashboard disagree about
what's happening." State names, ring colours and revert timers were hand-maintained in three
places. Now there are two declared contracts, and every surface derives from them:

**`server/states.py` — what it *feels* like.** Twelve states, one at a time:

```python
STATES = {
    "idle":      State("Ready",       "...", (127, 214, 255), True,  False, None, None),
    "listening": State("Listening",   "...", (34, 197, 94),   False, True,  6000, 25.0),
    "thinking":  State("Thinking",    "...", (245, 165, 36),  True,  True,  None, 45.0),
    ...           # caption, subtitle, rgb, board?, animated?, revert_ms, stuck_secs
}
```

One table drives three consumers:

- the **server** transitions through a `StateMachine`;
- the **browser** gets the contract as `window.__STATES__` (also at `/api/states`) and
  derives every caption, colour and animation from it;
- the **firmware** imports `firmware/states_gen.py`, *generated* from this file by
  `make check-states` — never hand-edited.

Add a state in one place and it propagates. `stuck_secs` doubles as a watchdog: if the
server sits in `thinking` for 45 s, it recovers itself.

**`server/pipeline.py` — what it's *doing*.** States say how it feels but deliberately
nothing about why, so all 25 tools collapsed into one orange "Using tools…" pill. This is the
missing half: nine `FAMILIES` (label, verb, three.js shape, colour) and six `STEPS`
(`listen → transcribe → think → tools → voice → speak`). Declare a family and the browser
derives its satellite shape and wording. An `Activity` narrates each turn onto the event bus
as three transient events — `turn`, `step`, `tool` — which is what draws the timeline in the
screenshot above.

### 2. Config, not code

Nothing behavioural is hardcoded. `config/server.yaml` holds the models, your home identity,
timing knobs and voice lines; `config/device.yaml` holds the board address *and* the
server↔firmware contract (sample rate, tap-vs-hold threshold, WiFi backoff). The system
prompt is a text file. Secrets are only ever in `.env`. Everything is validated into typed
pydantic models in `server/config.py` and exposed as one `cfg` — so a bad config fails at
startup with a real message, not at 2 a.m. in a tool call.

### 3. One object per responsibility, wired in one place

`server/aria.py` is the composition root: it builds and wires every service, and it is the
only place that knows how the graph fits together. Everything else receives exactly what it
needs. `server/app.py` is 18 lines. This is why 751 tests can run with no hardware and no
network — every collaborator is injectable.

### 4. One floor for a half-duplex device

The board has a single I²S bus: it cannot record and play at once. Rather than a tangle of
interrupt flags, `server/session.py` models it as a **floor with scoped leases**. A whole
turn runs under one `floor.claim(SPEECH)`, so a firing timer, the call loop and a typed
message cannot interleave on the bus. Music holds a lower-priority lease that speech
preempts.

### 5. Degrade, never crash

A missed ring update must never break the pipeline. No network → memory falls back from
embeddings to word matching. No `yt-dlp` → the download tool reports itself unavailable
instead of vanishing. No `mutagen` → tags fall back to filenames. The board unreachable →
presence is tracked honestly and the dashboard says so.

### 6. The device speaks first when it matters

Everything is the server asking and the board answering — *except* button presses. A press
would otherwise wait for the next poll, so the board opens a short-lived connection to the
server's port 8889 and the turn starts immediately. It learns the server's address from
whoever last talked to it, so only the port is shared config. The nudge **carries no
payload** — it means "there is a press waiting", not "here is the press"; the on-device latch
and `BTNGET` remain the single source of truth, so a lost nudge costs latency, never a press.
If nothing is listening, the board backs off for 10 s rather than retrying in its 40 ms loop.

---

## How a turn works, end to end

```
K2 press
  → board latches it, ring flips green instantly (no round-trip)
  → nudge :8889 (TCP) ─or─ next BTNGET poll        buttons.ButtonWatcher
  → floor.claim(SPEECH) ─────────────────────────── one lease for the whole turn
      │
      ├─ listen      REC from t0 · capture until silence      device/vad.py
      │              downmix mono → normalize (mic is quiet)  audio/dsp.py
      ├─ transcribe  starts BEFORE you stop talking           audio/stt.py
      ├─ think       Claude + the tool loop (ring amber)      brain/llm.py
      ├─ tools       0–8 rounds (ring orange)                 tools/
      ├─ voice       TTS on the first sentence, early         audio/tts.py
      └─ speak       stream to the board (ring violet)        brain/turn.py
  → ring back to idle
```

Two things hide most of the latency: **transcription starts before you stop speaking**, and
**TTS starts on the first complete sentence** rather than the whole reply. A real turn from
the screenshot above — 16.3 s total, of which 6.7 s was the user still talking:

| Step | Time |
|---|---|
| Listening | 6.7 s *(you, talking)* |
| Tools | 1.4 s |
| Thinking | 3.7 s |
| Voicing | 1.3 s |
| Speaking | 3.2 s |

Model choice is measured, not guessed. On the same 5 s clip: `whisper-1` 2098 ms,
`gpt-4o-mini-transcribe` 1458 ms, `gpt-4o-transcribe` **1249 ms** — and transcription is on
the critical path of every single spoken turn, so that's the default.

**Models used** (all configurable in `config/server.yaml`):

| Job | Model |
|---|---|
| Reply + tool loop | `claude-haiku-4-5` (fastest measured) |
| Speech-to-text | `gpt-4o-transcribe` |
| Text-to-speech | `gpt-4o-mini-tts` (voice `nova`) |
| Call-mode "ears" | `gemini-3.1-flash-live-preview` |
| Multilingual speech | `gemini-2.5-flash-preview-tts` |

---

## How the pieces talk

### Server ↔ board — a line protocol over TCP `:8888`

One line per command, `\n`-terminated, one connection per command. Text commands reply with
one line; three commands own the socket and stream (`PLAY`, `REC`, `PUSH`). A single
`handle_line()` dispatches everything else — which is what lets a **BLE fallback channel**
offer the identical control surface when WiFi is gone.

| | |
|---|---|
| **Audio** | `PLAY` + raw PCM · `REC <secs> [beep]` → PCM stream |
| **Ring** | `STATE <name>` · `MOOD r g b` · `MOODOFF` · `LED` · `BRIGHT 0-100` · `PIX <hex>` · `PIXOFF` |
| **Sound** | `TONE <hz> <ms>` · `VOL 0-100` · `GAIN 0-14` |
| **Sensing** | `STATUS` · `SCAN` · `BTN` · `BTNGET` · `EXIO` · `RTC` |
| **Time** | `RTCSET` · `ALARM <HH:MM> [day]` · `ALARMOFF` · `ALARMGET` · `TIMER <secs>` |
| **Deploy** | `PUSH <name> <len> [sha256]` + bytes · `REBOOT` |

Everything is 16 kHz, 16-bit, mono PCM, everywhere. `STATUS` returns more than telemetry
theatre: `reset` (a watchdog reboot and a yanked cable used to look identical), `rejoins`
(a flapping link looks fine in any single poll), and `ap: {bssid, ch, dbm}` (the board picks
the strongest BSSID at join and never roams, which explains slow links on a mesh).

### Board → server — the nudge, TCP `:8889`

The one reversal, so a press doesn't wait for the poll. See [principle 6](#6-the-device-speaks-first-when-it-matters).

### Server ↔ browser — a WebSocket bus plus REST

`server/bus.py` is a WebSocket event bus; the browser is a **pure reflection of the
contract** and holds no independent state of its own. `state` is replayable (a reconnecting
dashboard gets the current state); `turn`, `step` and `tool` are transient, because a turn
either is or isn't in flight. REST endpoints cover the rest — `/api/ask`, `/api/say`,
`/api/converse`, `/api/states`, `/api/activity`, device control, music, alerts, devices.

One deliberate privacy detail: tool arguments are echoed to the browser as a short caption,
and `remember` carries a fact about you by definition — so previews are truncated to 64
characters **at the source**, and the long form never leaves the process.

### Persistence — one SQLite file

`server/store.py` owns `aria.db`: pending timers/alarms (re-armed on restart) and long-term
memories, with embeddings for semantic recall and a graceful word-match fallback. It replaced
a pair of JSON files that were rewritten in full on every change — an alert write went from
0.092 ms to 0.027 ms. It's gitignored: it holds what you asked the assistant to remember.

---

## Hardware

**Waveshare ESP32-S3-AUDIO-Board** — ESP32-S3R8, 8 MB octal PSRAM, 16 MB flash, native
USB-Serial/JTAG (no button needed to flash).

| Part | What it does |
|---|---|
| **ES8311** codec | Speaker out. `0x18` on I²C |
| **ES7210** ADC | Dual array mics. `0x40` |
| **TCA9555** expander | Speaker amp enable on **pin 8** — not a GPIO. `0x20` |
| **PCF85063** RTC | On-board clock + an alarm that fires without the server. `0x51` |
| **WS2812** ring | 7 addressable LEDs — the status surface |
| microSD | Optional local storage |

### Pin map

| Function | GPIO / addr |
|----------|-------------|
| I2C SDA / SCL | 11 / 10 |
| I2S MCLK / BCLK / LRCLK | 12 / 13 / 14 |
| I2S DOUT (→ ES8311 speaker) | 16 |
| I2S DIN (← ES7210 mics) | 15 |
| WS2812 RGB ring (7 LEDs) | 38 |
| Speaker amp enable | **TCA9555 expander pin 8** (I²C, active-high — not a GPIO) |
| SD card CLK / CMD / D0 | 40 / 42 / 41 |
| I²C devices | ES8311 `0x18` · ES7210 `0x40` · TCA9555 `0x20` · PCF85063 `0x51` |

⚠️ Expander **pin 7 is the USB/UART mux** and the only firmware deploy path — the `EXIO*`
commands refuse it on purpose. Pins 8–11 are allowed but have jobs; see
[`docs/HARDWARE.md`](docs/HARDWARE.md).

**Buttons:** K1 volume− · K2 talk (press again = stop / barge-in; *hold* = call mode) ·
K3 volume+ · BOOT new conversation.

---

## The dashboard

Served at `http://127.0.0.1:8000` — localhost only, ES modules, no build step.

On first load it finds your device. The board is reachable over WiFi *or* USB serial, and
both show up:

<p align="center">
  <img src="media/pick_device.png" alt="Choose your device: the ESP32-S3 board over WiFi, or over USB serial" width="620">
</p>

Then the main view ([screenshot at the top](#aria--an-esp32-s3-voice-assistant)):

- **The orb** — tap for one turn, hold for a call, or press Space. A 3D scene that glows a
  cool rainbow when idle and flows with the sound while anyone talks.
- **Turns panel** (bottom left) — the per-step timeline of the current turn, plus every tool
  call with its caption and duration.
- **Device panel** (right) — WiFi signal, free RAM with a sparkline, uptime and *why* it last
  reset, chip temperature, the on-board alarm, a live I²C scan, timers and alarms, and
  controls for volume, mic gain, playing a file, beeping and rescanning.
- **Music transport** (top) — what's playing, with prev/pause/next/stop/shuffle/repeat.
- **Chat** — type to ask or type to speak, with the live conversation.

---

## Setup

### 1. Requirements

- **Python 3.9–3.12.** Not 3.13+: the audio path uses the stdlib `audioop` module, which
  PEP 594 removed in 3.13. On 3.13 install the `audioop-lts` backport.
- A **Waveshare ESP32-S3-AUDIO-Board** running MicroPython.
- The board and the server on the **same WiFi LAN**; the server also needs internet.
- API keys for **Anthropic**, **OpenAI** and **Google** (Gemini).

### 2. Install

```bash
git clone https://github.com/elsayed85/aria-esp32-llm-assistant.git
cd aria-esp32-llm-assistant
python3 -m venv .venv
./.venv/bin/pip install -r requirements.txt
```

### 3. Configure

```bash
cp .env.example .env                            # then add your three API keys
cp config/server.example.yaml config/server.yaml # then set owner + home
```

- **`.env`** — `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`. Gitignored.
- **`config/server.yaml`** — what Aria calls you, and your `home` (city, coordinates,
  timezone, region, train station). This is why the file is gitignored: it's your actual
  home. Everything else — weather, time, trains, holidays, web-search locality — defaults
  from it, so "what's the weather?" needs no city.
- **`config/device.yaml`** — set `board_ip` to your board's address. Give it a static DHCP
  lease so it doesn't move.

### 4. Flash the board

```bash
cp firmware/wifi_config.example.py firmware/wifi_config.py   # add your 2.4 GHz SSID + password
make deploy                                                  # firmware + supervisor over USB, then reset
```

The board's WiFi is **2.4 GHz only**. `wifi_config.py` is gitignored.

`make deploy` copies `voice_server.py` → `:voice_server.py`, the boot supervisor
`main.py` → `:main.py`, and the generated `states_gen.py`. The supervisor restores the
previous firmware if a freshly-pushed one dies young; `make rollback` is the USB escape
hatch. Once the board is on WiFi, **`make push` deploys over the air** — no cable.

---

## Running it

```bash
make dash        # start the brain and open the dashboard
# or
./.venv/bin/python -m server
```

Then press **K2** on the board, wait for the beep, and talk. The board runs its own server
autonomously on power-up, so it needs nothing but USB power to be ready.

### Make targets

| | |
|---|---|
| `make dash` | Run the server and open the dashboard |
| `make deploy` / `make push` | Firmware over USB / over WiFi |
| `make rollback` / `make rollback-ota` | Undo a bad deploy (USB / the board's own backup) |
| `make check-states` | Regenerate `firmware/states_gen.py` from the state contract |
| `make test` / `make test-tools` | The 751-test safety net / live check of the keyless APIs |
| `make bench` | Measure the state database |
| `make repl` · `ls` · `cp` · `run` · `reset` | Board access over USB |

---

## Project layout

The **server** is the brain, the **firmware** is the device, the **browser** is a reflection.
This tree is the one file-layout reference in the repo; the other docs describe behaviour
and link here rather than repeating it.

```
iot/
├── server/                 # the brain (Python package) — run: python -m server
│   ├── __main__.py         #   entrypoint (uvicorn, 127.0.0.1:8000)
│   ├── aria.py             #   THE composition root: builds + wires every service
│   ├── app.py              #   the running server: one Aria + the app in front of it
│   ├── api/                #   HTTP/WS routes, one router per area
│   │                       #     pages · ws · board · voice · calls · music · devices · alerts
│   ├── brain/              #   llm.py (tool loop + memory) · turn.py (listen→think→speak)
│   │                       #     call.py (hands-free mode, four ways to end)
│   ├── tools/              #   one class per LLM tool + the registry (base.py)
│   │                       #     sources/ = keyless weather/time/holiday/train APIs
│   ├── device/             #   client.py (serialized TCP to the board) · recorder.py (mic)
│   │                       #     vad.py (endpointing) · presence.py (adopted? reachable?)
│   ├── audio/              #   convert · dsp · scratch (temp files) · stt · tts
│   ├── music/              #   library.py (scan/search/download) · player.py · tags.py
│   ├── states.py           #   THE UI state contract: what she FEELS
│   ├── pipeline.py         #   THE provenance contract: what she's DOING
│   ├── store.py            #   the one SQLite file (aria.db): alerts + memories
│   ├── memory.py           #   long-term memory: embeddings + word-match fallback
│   ├── session.py          #   who owns the half-duplex device (floor + leases)
│   ├── bus.py              #   the WebSocket event bus
│   ├── alerts.py           #   timers/alarms/reminders (persisted to aria.db)
│   ├── telemetry.py        #   the board-polling loop + the stuck-state watchdog
│   ├── buttons.py          #   the K1/K2/K3/BOOT loop (the no-laptop interface)
│   ├── config.py           #   loads config/*.yaml + .env into one typed `cfg`
│   ├── textutil.py         #   shared text helpers (name prettifying, STT hallucination filter)
│   ├── paths.py            #   repo-root anchor (ROOT)
│   ├── gemini_tts.py       #   Gemini multilingual TTS (speak_text)
│   └── gemini_ears.py      #   Gemini Live STT (call-mode "ears")
├── firmware/               # MicroPython for the ESP32 board
│   ├── voice_server.py     #   deployed as :voice_server.py (TCP :8888)
│   ├── main.py             #   boot supervisor: restores the last good firmware
│   ├── states_gen.py       #   GENERATED from server/states.py (make check-states)
│   └── wifi_config.example.py  #   copy to wifi_config.py (gitignored)
├── web/                    # the ONE dashboard UI (ES modules, no build step)
│   ├── index.html
│   └── assets/             #   main.js boots · orb{,2d,3d}.js + motion.js = the living orb
│                           #   activity.js + satellites.js = what she's DOING
│                           #   ws · state · chat · telemetry · devices · music · chrome
│                           #   contract.js mirrors states.py + pipeline.py · styles.css
├── config/                 # server.example.yaml (copy it) + device.yaml (board ip/port, fs, contract)
├── prompts/system.txt      # the LLM system prompt ({owner}, {home_label}, {home_station})
├── media/                  # screenshots used by this README
├── scripts/                # gen_states.py (contract → firmware) · push_firmware.py · bench_store.py
├── tests/                  # `make test` — 751 tests, no hardware needed
├── legacy/                 # the archived one-shot CLI the dashboard replaced
├── refs/                   # reference material: vendor drivers, examples, backups
└── docs/  Makefile  README.md  MASTERPLAN.md  requirements.txt  LICENSE  .env.example
```

---

## Testing

```bash
make test          # 751 tests, stdlib unittest, no hardware and no network
make test-tools    # live check of the keyless sources (weather/time/holidays/trains)
```

The suite runs with no board and no API keys because every collaborator is injectable — see
[principle 3](#3-one-object-per-responsibility-wired-in-one-place). It covers the state and
pipeline contracts, the tool registry, the floor/lease logic, the alert scheduler, streaming
and speculative transcription, the store, and the API surface.

---

## Gotchas (things that cost real time)

- **Speaker amp is on the TCA9555 expander (pin 8, active-high), not a GPIO.** Miss this and
  there is no sound even with perfect audio code.
- **Real-time audio means WiFi, not USB.** Raw 16-bit PCM contains bytes `0x03`/`0x04`,
  which over the USB-serial REPL trigger Ctrl-C and a soft reboot. A TCP socket carries
  binary cleanly, is untethered, and carries mic audio back too.
- **ES7210 mics need standard I²S (Philips), 16-bit, non-TDM.** The ESP-IDF example uses
  TDM, which `machine.I2S` can't parse. The default 24 dB gain is near-silent; **34.5 dB**
  works well. Both array mics are live (mic1 = left, mic2 = right).
- **MCLK is generated in software:** `PWM(Pin(12), freq=16000*256)`. Both codecs need it.
- **Playback tails get clipped** unless you write trailing silence and drain the I²S DMA
  before `deinit()`.
- **Flashing:** native USB-Serial/JTAG means `esptool` auto-resets — no BOOT button. But a
  16 MB `read_flash` backup is flaky on macOS and drops mid-transfer; the factory demo is
  re-downloadable from Waveshare's wiki.
- **The ring's R and G channels are swapped.** Every LED write goes through
  `_px(r,g,b)->(g,r,b)`.

---

## Roadmap

**Shipped:** VAD endpointing · sentence-streamed replies · speculative transcription ·
barge-in · buttons as the primary trigger · the shared ring contract · hands-free call mode ·
25 tools · long-term memory · the SQLite store · over-the-air firmware push · an alarm that
outlives the server · the provenance timeline.

**Still open:**

- **Wake word** ("Hey Aria") so no press is needed at all.
- **True streamed TTS** — feed PCM to one persistent board `PLAY` to remove the ~0.4 s gap
  between spoken clips.
- **Camera → vision.** The board has a camera header.
- **Off-laptop** — move the brain to a Pi or a small cloud box, see
  [`docs/DEPLOY.md`](docs/DEPLOY.md).
- **Fully standalone** — the board calling the APIs itself would mean ESP-IDF rather than
  MicroPython, and buys AEC and full duplex. See
  [`docs/ESP-IDF-ASSESSMENT.md`](docs/ESP-IDF-ASSESSMENT.md).

Full plan in [`MASTERPLAN.md`](MASTERPLAN.md).

---

## Deeper docs

| Doc | What's in it |
|---|---|
| [`docs/HARDWARE.md`](docs/HARDWARE.md) | Full pinout, buttons, the expander, battery, LCD/camera headers |
| [`docs/FIRMWARE.md`](docs/FIRMWARE.md) | Every TCP command, the ring state machine, audio, deploy steps |
| [`docs/SERVER.md`](docs/SERVER.md) | The object graph, the pipeline, tools, endpoints |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | Day-to-day operation and troubleshooting |
| [`docs/DEPLOY.md`](docs/DEPLOY.md) | Getting it off the laptop — Pi, tunnels, board-dials-home |
| [`docs/ESP-IDF-ASSESSMENT.md`](docs/ESP-IDF-ASSESSMENT.md) | Whether to leave MicroPython for AEC / wake word |

---

## License

[MIT](LICENSE).
