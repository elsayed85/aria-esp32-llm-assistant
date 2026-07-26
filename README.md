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
                                                 │  Claude Opus 4.8 (text → reply)
                                                 │  OpenAI TTS      (reply → audio)
   YOU hear  ◄── [board speaker: ES8311] ◄─WiFi─┘
```

The Mac is the brain; the board is ears + mouth + WiFi. (Claude itself has no
audio — speech-to-text and text-to-speech are separate services.)

---

## Quick start

The board runs its server **autonomously** (`main.py` boots into it on power-up —
just needs USB power). The Mac scripts read API keys from `.env`.

### Dashboard (recommended) — control everything from your browser
```bash
.venv/bin/python dashboard.py       # serves http://127.0.0.1:8000 (localhost only)
```
Open **http://127.0.0.1:8000**. You get: a **Talk** button (record → Claude →
speak), type-to-ask / type-to-speak, device telemetry (WiFi/RAM/uptime, I2C scan,
RTC), LED colour + tone + volume + mic-gain controls, a live **conversation**
panel, and a real-time **event log** of every step. The RGB ring also shows state
(green=listening, amber=thinking, purple=speaking, blue=idle).

### Command line
```bash
bash converse.sh          # one hands-free turn: run it, then talk (remembers context)
bash converse.sh --reset  # forget the conversation
bash ask.sh "tell me a fun fact"   # type a question → board speaks Claude's answer
bash say.sh "hello there"          # make the board speak any text
bash record_test.sh               # record 4s from the mics and play it back
```

**If the board was power-cycled** it rejoins WiFi and serves automatically. If its
DHCP IP changed, update `board.conf` (set a static lease on the router to avoid
this). To restart the server manually or update its code:
```bash
.venv/bin/mpremote connect /dev/cu.usbmodem1101 fs cp voice_server.py :main.py
.venv/bin/mpremote connect /dev/cu.usbmodem1101 reset
```

---

## Files (active project)

| File | Runs on | What it does |
|------|---------|--------------|
| `voice_server.py` | **board** | The board server (also deployed as `main.py` so it auto-runs on boot). TCP on `:8888`: `PLAY`/`REC` (audio) + `LED`/`TONE`/`VOL`/`GAIN`/`STATUS`/`SCAN`/`RTC` (control/telemetry). Inits both codecs; MCLK runs continuously. |
| `wifi_config.py` | **board** | WiFi SSID + password (copied to the board). *(Named this, not `secrets.py`, to avoid shadowing Python's stdlib `secrets`.)* |
| `dashboard.py` / `dashboard.html` | Mac | **Web dashboard** (FastAPI + WebSocket) — the main UI at http://127.0.0.1:8000. Runs the pipeline and streams a live event for every step. |
| `boardctl.py` | Mac | Serialized TCP access to the board (used by the dashboard). |
| `converse.py` / `converse.sh` | Mac | Full loop: record → transcribe → Claude (with memory) → speak. |
| `ask.sh` | Mac | Type a question → Claude → board speaks it. |
| `say.sh` | Mac | Speak arbitrary text on the board (OpenAI TTS → stream). |
| `record_test.sh` | Mac | Record from mics + play back (mic sanity check). |
| `assistant.py` | Mac | Calls Claude (`claude-opus-4-8`), short spoken-style replies. |
| `transcribe.py` | Mac | Speech-to-text via OpenAI (`whisper-1`). |
| `tts.py` | Mac | Text-to-speech via OpenAI (`gpt-4o-mini-tts`, voice "nova"). |
| `stream_audio.py` | Mac | WiFi client: `play <wav>` or `rec <secs> <out>` to the board. |
| `board.conf` | Mac | `BOARD_IP` / `BOARD_PORT` (the board's WiFi address). |
| `.env` | Mac | `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`. |
| `.venv/` | Mac | Python env: `esptool`, `mpremote`, `anthropic`, `openai`. |
| `refs/` | — | Reference material — see `refs/docs/NOTES.md`. |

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

**Make it snappier / more hands-free**
- **VAD** (voice activity detection): auto-stop recording when you stop talking, instead of a fixed 5s window — the biggest UX win.
- **Wake word** ("Hey Claude") so no trigger is needed at all.
- **Streaming replies:** stream Claude's text and TTS it sentence-by-sentence so it starts speaking sooner.
- **Barge-in:** interrupt the assistant while it's talking.
- **Board button trigger:** use the onboard "Assist" button (TCA9555 pin 10) instead of the Mac.

**Make it a "real" assistant (give Claude tools)**
- **RGB LED status:** light the 7-LED ring for idle / listening / thinking / speaking states (great feedback; see `refs/examples/demo.py` for LED control).
- **Actions/tools:** timers & alarms, control the LEDs, read the RTC clock, web search (Claude's `web_search` tool), play music/audio from the SD card, smart-home control.
- **Long-term memory:** remember facts about you across sessions.
- **Camera → vision:** the board has a camera header; add a camera and Claude can *see* ("what am I looking at?").

**Make it untethered / standalone**
- Set `voice_server.py` as the board's `main.py` so it auto-starts on boot (runs on USB power or a battery, no Mac needed to launch it).
- Fully standalone (no Mac): have the board call the APIs over WiFi directly, or move to **ESP-IDF** (Waveshare's own audio demos use it; best-supported path for on-device audio).

See `refs/docs/NOTES.md` for the deep technical reference (register sequences,
source links, exact models, and how each piece was built).
