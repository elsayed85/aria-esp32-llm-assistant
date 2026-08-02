# ESP32-S3-AUDIO-Board — AI Voice Assistant

> 📖 **Full documentation lives in [`docs/`](docs/README.md)** — hardware, firmware protocol,
> server/brain, and a runbook with every gotcha. Roadmap in [`MASTERPLAN.md`](MASTERPLAN.md).
> Press **K2** → beep → talk. Buttons: K1 vol− · K2 talk (again = stop) · K3 vol+ · BOOT new chat.

A Waveshare **ESP32-S3-AUDIO-Board** turned into a hands-free voice assistant:
you speak to it → it transcribes your speech → asks **Claude** → speaks the answer
back in a natural voice. The board runs **MicroPython**; a Mac does the heavy
lifting (speech-to-text, Claude, text-to-speech) and streams audio to/from the
board over WiFi.

```
   YOU speak ──► [board mics: ES7210] ──WiFi──► Mac
                                                 │  OpenAI Whisper  (speech → text)
                                                 │  Claude          (text → reply)  [model in config/server.yaml]
                                                 │  OpenAI TTS      (reply → audio)
   YOU hear  ◄── [board speaker: ES8311] ◄─WiFi─┘
```

The Mac is the brain; the board is ears + mouth + WiFi. (Claude itself has no
audio — speech-to-text and text-to-speech are separate services.)

---

## Quick start

The board runs its server **autonomously** (`main.py` boots into it on power-up —
just needs USB power). The Mac-side server (`server/`) reads API keys from `.env`.

### Dashboard (recommended) — control everything from your browser
```bash
./.venv/bin/python -m server        # serves http://127.0.0.1:8000 (localhost only)
# or just: make dash                # (runs the server and opens the browser)
```
Open **http://127.0.0.1:8000**. You get: a **Talk** button (record → Claude →
speak), type-to-ask / type-to-speak, device telemetry (WiFi/RAM/uptime, I2C scan,
RTC), LED colour + tone + volume + mic-gain controls, a live **conversation**
panel, and a real-time **event log** of every step. The RGB ring shows state from the
one contract (`server/states.py`): rainbow=idle, green=listening, amber=thinking,
orange=tools, violet=speaking.

### Command line (legacy)
The old one-shot CLI scripts (`converse.sh`, `ask.sh`, `say.sh`, `record_test.sh`, …)
are archived under **`legacy/`** — the dashboard replaced them. Run them from there if
you still want the shell workflow:
```bash
bash legacy/converse.sh          # one hands-free turn: run it, then talk (remembers context)
bash legacy/converse.sh --reset  # forget the conversation
bash legacy/ask.sh "tell me a fun fact"   # type a question → board speaks Claude's answer
bash legacy/say.sh "hello there"          # make the board speak any text
bash legacy/record_test.sh               # record 4s from the mics and play it back
```

**If the board was power-cycled** it rejoins WiFi and serves automatically. If its
DHCP IP changed, update `config/device.yaml` (`board_ip`) — set a static lease on the
router to avoid this. To update the firmware, prefer the Makefile target (it
regenerates the state fragment, copies `main.py` + `states_gen.py`, and resets):
```bash
make deploy            # deploy firmware/voice_server.py (+ states_gen.py) and reset
make rollback          # undo a bad deploy
```

---

## Project structure

The **Mac runs `server/`** (the brain); the **board runs `firmware/`**; the browser
loads the single dashboard UI from `web/`. Non-secret tunables live in `config/*.yaml`,
the system prompt in `prompts/system.txt`, and secrets stay in `.env` (API keys) +
`firmware/wifi_config.py` (WiFi).

This tree is the one file-layout reference in the repo; the other docs describe behaviour
and link here rather than repeating it.

```
iot/
├── server/                 # the brain (Python package) — run: python -m server
│   ├── __main__.py         #   entrypoint (uvicorn, 127.0.0.1:8000)
│   ├── aria.py             #   THE composition root: builds + wires every service below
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
│   ├── states.py           #   THE UI state contract: what she FEELS (server+browser+firmware)
│   ├── pipeline.py         #   THE provenance contract: what she's DOING (tool families,
│   │                       #     pipeline steps, and the per-turn narration on the bus)
│   ├── session.py          #   who owns the half-duplex device (floor + leases)
│   ├── bus.py              #   the WebSocket event bus
│   ├── alerts.py           #   timers/alarms/reminders (persisted to alerts.json)
│   ├── telemetry.py        #   the board-polling loop + the stuck-state watchdog
│   ├── buttons.py          #   the K1/K2/K3/BOOT loop (the no-laptop interface)
│   ├── config.py           #   loads config/*.yaml + .env
│   ├── paths.py            #   repo-root anchor (ROOT)
│   ├── gemini_tts.py       #   Gemini multilingual TTS (speak_text)
│   └── gemini_ears.py      #   Gemini Live STT (call-mode "ears")
├── firmware/               # MicroPython for the ESP32 board
│   ├── voice_server.py     #   deployed as :main.py (TCP :8888; audio + control/telemetry)
│   ├── states_gen.py       #   GENERATED from server/states.py (make check-states)
│   └── wifi_config.py      #   board WiFi creds (gitignored) + wifi_config.example.py
├── web/                    # the ONE dashboard UI (ES modules, no build step)
│   ├── index.html
│   └── assets/             #   main.js boots · orb{,2d,3d}.js + motion.js = the living orb
│                           #   activity.js + satellites.js = what she's DOING (tool shapes,
│                           #     the reason caption, the turn timeline)
│                           #   ws · state · chat · telemetry · devices · music · chrome
│                           #   contract.js mirrors states.py + pipeline.py · styles.css
├── config/                 # server.yaml (models, home, timing) + device.yaml (board ip/port, fs, hold_ms, wifi)
├── prompts/system.txt      # the LLM system prompt
├── scripts/gen_states.py   # regenerates firmware/states_gen.py from the contract
├── tests/                  # `make test` safety net (stdlib unittest, no hardware)
├── legacy/                 # archived old CLI (converse/ask/say/tts/… + board.conf)
├── docs/  music/  refs/  Makefile  README.md  MASTERPLAN.md  .env(.example)
```

Handy `make` targets: `make dash` (run the server + open the browser), `make deploy` /
`make rollback` (firmware), `make check-states` (regenerate the firmware state fragment),
`make test` (smoke-test safety net). `.venv/` holds the Python env (`esptool`, `mpremote`,
`anthropic`, `openai`, `fastapi`, …); `refs/` is reference material — see `refs/docs/NOTES.md`.

---

## Hardware pin map (ESP32-S3-AUDIO-Board)

| Function | GPIO / addr |
|----------|-------------|
| I2C SDA / SCL | 11 / 10 |
| I2S MCLK / BCLK / LRCLK | 12 / 13 / 14 |
| I2S DOUT (→ ES8311 speaker) | 16 |
| I2S DIN (← ES7210 mics) | 15 |
| WS2812 RGB ring (7 LEDs) | 38 |
| Speaker amp enable | **TCA9555 expander pin 8** (I2C, active-high — not a GPIO) |
| SD card CLK / CMD / D0 | 40 / 42 / 41 |
| I2C devices | ES8311 `0x18`, ES7210 `0x40`, TCA9555 `0x20`, PCF85063 RTC `0x51` |

Chip: ESP32-S3R8, 8MB octal PSRAM, 16MB flash. Native USB-Serial/JTAG (no button needed to flash).

---

## Key findings / gotchas (things that cost time)

- **Flashing:** native USB-Serial/JTAG → `esptool` auto-resets, no BOOT button. But a 16MB `read_flash` backup is flaky on macOS (drops mid-transfer); the factory demo is re-downloadable from Waveshare's wiki.
- **Speaker amp** is enabled through the **TCA9555 I/O-expander (pin 8, active-high)**, *not* a GPIO. Miss this and there's no sound even with perfect audio code.
- **MCLK** is generated in software: `PWM(Pin(12), freq=16000*256)`. Both codecs need it running.
- **Playback tail** gets clipped unless you write trailing silence + drain the I2S DMA before `deinit()`.
- **Real-time audio = WiFi, not USB.** Raw 16-bit PCM contains bytes `0x03`/`0x04` which, over the USB-serial REPL, trigger Ctrl-C / soft-reboot. A TCP socket carries binary cleanly, is untethered, and carries mic audio back too. Playback streams and plays as it arrives (with a 0.4s front-buffer) — no slow flash copy.
- **ES7210 mic:** use **standard I2S (Philips), 16-bit, non-TDM** (the ESP-IDF example uses TDM, which `machine.I2S` can't parse). Default 24 dB gain was too low (near-silent); **34.5 dB** works well. Both array mics are live (mic1=left, mic2=right).
- **Audio format everywhere:** 16 kHz, 16-bit, mono PCM. macOS `afconvert` resamples/downmixes.
- **Latency:** one turn ≈ record + ~1s transcribe + ~2s Claude + ~1s speak = a few seconds. Not instant — see next steps to tighten it.

---

## Next steps & capabilities to add

**Already shipped** (this list used to be the roadmap): VAD endpointing, sentence-streamed
replies, barge-in, the board buttons as the primary trigger, the RGB ring as a shared state
contract, hands-free call mode, and the tool set (weather · time · holidays · trains ·
timers/alarms/reminders · mood light · volume · chime · multilingual speech · music ·
web search). The board already boots into `main.py` on power-up, so it needs no Mac to start.

**Still open**
- **Wake word** ("Hey Aria") so no press is needed at all.
- **Long-term memory:** remember facts about you across sessions (the transcript is currently
  bounded to the last N turns and cleared by BOOT).
- **True streamed TTS:** feed PCM to one persistent board `PLAY` to remove the ~0.4 s gap
  between the two spoken clips.
- **Camera → vision:** the board has a camera header; add one and the assistant can *see*.
- **Off-laptop:** move the brain to a Pi or a small cloud box — see [`docs/DEPLOY.md`](docs/DEPLOY.md).
- **Fully standalone (no server):** the board calling the APIs itself would mean ESP-IDF
  rather than MicroPython (Waveshare's own audio demos use it).

See `refs/docs/NOTES.md` for the deep technical reference (register sequences,
source links, exact models, and how each piece was built).
