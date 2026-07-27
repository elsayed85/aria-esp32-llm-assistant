# Server — `server/` (the brain)

The **`server/`** Python package: a FastAPI app on **`127.0.0.1:8000`** (`server/app.py`,
launched via `server/__main__.py`). It's the brain: speech-to-text → LLM (+ tools) →
text-to-speech, plus the button loop and telemetry. The browser dashboard is **optional**
(handy for monitoring); the device works from the buttons alone.

Run it: `./.venv/bin/python -u -m server` (or `make dash`; see [RUNBOOK.md](RUNBOOK.md) for
background/restart).

**Config, not code.** Non-secret tunables are file-driven: `config/server.yaml` (models, the
single `home` identity, timing knobs, voice lines) and `config/device.yaml` (board ip/port +
audio `fs`/`hold_ms` + firmware wifi/backoff/watchdog); the system prompt is
`prompts/system.txt`; the state contract (colours/reverts/watchdog) is `server/state.py`.
Secrets stay in `.env` (API keys). Edit and **restart** the server to apply.

## A turn, end to end
```
K2 press → (board latches) → server BTNGET poll → _button_converse
  → _listen_fast:  board 'go' beep → REC from t0 → capture until silence/stop
                   → downmix mono → NORMALIZE (mic is quiet) → Whisper (language=en)
  → _respond → _claude:  Claude Haiku + tools loop (ring = amber 'thinking', orange 'tool')
  → _speak:  OpenAI gpt-4o-mini-tts → stream to board (ring = violet reactive)
  → ring back to idle
```

## Models / providers (all via `.env` keys)
- **LLM = Claude `claude-haiku-4-5-20251001`** — the *fastest* model we measured (Haiku 1.0 s <
  gpt-4.1-mini 1.1 s < gpt-4o-mini 1.2 s < Opus 2.8 s). Both Anthropic and OpenAI keys work; Haiku is
  the current pick purely on speed. (Set via the `models.llm` key in `config/server.yaml`.)
- **STT = OpenAI `whisper-1`**, `language="en"`, on **normalized** audio. (Tested: whisper-1 beat
  gpt-4o-transcribe on this far-field mic. The mic being *quiet* was the real problem — hence
  normalization, done in `_transcribe`.)
- **TTS = OpenAI `gpt-4o-mini-tts`** (voice "nova"), with an adaptive delivery cue per reply.
  **Sentence-streamed** (`_speak_streaming`): the first sentence is spoken as soon as its audio is
  ready while the rest is still generating, so time-to-first-word ≈ one short TTS call, not the whole
  reply. Two clips (head + remainder) so there's at most one short gap (the board pre-buffers ~0.4 s
  per playback). Barge-in / hang-up stop between the clips.
- **Fast-fail on a bad uplink:** the Anthropic/OpenAI clients use explicit `timeout` + `max_retries=1`,
  and `_claude` catches `anthropic.APIError` to speak "I can't reach the network right now" instead of
  hanging ~60 s on SDK retries (that dead turn is not saved to memory).
- **Also available:** Gemini Live "ears" (`server/gemini_ears.py`, used for the orb/call mode; accurate
  but slower session setup — we use Whisper for buttons) and Gemini multilingual TTS (`speak_text`).
  ⚠️ **`speak_text` (Gemini TTS) is slow (~20-26 s)** — reserve it for genuinely non-English phrases.

## Tools (LLM function-calling)
| Tool | What |
|---|---|
| `get_weather` / `get_time` | Open-Meteo (keyless); home = Springfield |
| `get_holidays` / `get_trains` | Nager.Date holidays · German rail departures (free instances, occasionally down) |
| `set_light` / `set_brightness` | Mood ring colour / brightness (board `MOOD`/`BRIGHT`) |
| `set_volume` / `chime` | Speaker volume / beep |
| `set_timer` / `set_alarm` / `set_reminder` / `list_alerts` / `cancel_alert` | Scheduler (persisted to `alerts.json`; re-armed on restart) |
| `speak_text` | Multilingual voice via Gemini TTS (slow — non-English only) |
| `play_music` / `search_music_library` / `play_playlist` / `music_control` / `add_to_library` | Local music library (`server/musiclib.py`): search it, play a song or a shuffled playlist, next/pause/resume/stop, and download new songs (yt-dlp; the last is availability-gated when yt-dlp is missing) |
| `end_call` | Hang up the current hands-free call |
| `web_search` | Anthropic native web search (has `allowed_callers:["direct"]` so Haiku can use it) |

Add a tool as a **class** in `server/tools/` (`info`, `web`, `music`, `device`, `speech`,
`alerts`, `call`): subclass `Tool`, set `name` + `schema` (use `tool_schema(...)`), implement
`run(inp) -> str`, take any collaborator you need as a constructor argument, and add it to the
group's factory. `server/app.py` builds one `ToolRegistry` from those factories: Claude gets the
availability-gated list from `tools.schemas()` and `tools.dispatch(name, inp)` routes each call —
returning an honest sentence for an unknown name, an unavailable tool (missing optional dep) or a
handler that raises. Override `available()` for an optional dependency. The keyless data sources
behind the info tools are in `server/tools/sources/`. **Restart the server** after any change.

## Ring/feedback the server drives
The state machine is one contract (`server/state.py`) shared by server, browser, and firmware
(see below); the server drives it and forwards board-visible states to the device ring.
- Forwards logical state to the board (`set_state` / `set_state_threadsafe` → `STATE …`) for
  `idle/thinking/tool/connecting/ready/success/error/disconnecting` (listening/speaking/music are
  board-driven reactive gradients, so the server never forwards them).
- **Orange-on-tool-call**: the `_claude` loop sets `STATE tool` (orange) while a tool runs, back to
  `thinking` (amber) after.
- **Sound + colour feedback:** "go" beep on listen, reactive waves, and a low tone + red blink when
  it didn't catch you.

## Button loop
`_button_loop` polls `BTNGET` every 0.25 s **only while idle** (half-duplex) and reflects each press on
the dashboard with a labelled `info` toast (what the button just did):
- `k1` / `k3` → "🔉/🔊 volume → N%" (already applied on-board; `BTNGET` returns the current `vol`).
- `k2` (tap) → "🎤 Talk" + `_button_converse` (one talk turn).
- `call` (K2 held ~0.7 s) → `_start_call()` → the **call loop** (`_call_loop`) runs listen→reply→repeat.
- `boot` → `_button_reset` (clear memory + confirm tone + green ring).

**Call mode from the device.** `_start_call`/`_end_call` are shared by the orb (`/api/call/*`) and the
device. A **K2 hold during a call hangs up instantly** — the same teardown as the dashboard End-call
button: during a listen turn the board closes the mic stream and `gemini_ears.listen`'s reader runs
`_device_hangup_check` (a single BTNGET → `"call"`) which fires `_end_call()` right away instead of
waiting for Gemini's VAD to commit; between turns / during a reply, `_call_loop` catches the `"call"`
latch (`_call_hangup_pending`) and calls `_end_call()`. Every start/stop emits a `call` WS event so the browser orb mirrors the state
(shows the "In call" badge + pulsing halo, locks the composer). **Gotcha fixed:** `_button_reset` and the
`_button_converse` "didn't catch" branch now return `_ui_state` to `idle` after their success/error ring —
otherwise the idle-gated poll loop wedged and no further presses (incl. talk) were ever read.

## Useful HTTP endpoints
| Method · path | Use |
|---|---|
| `GET /` | dashboard UI (`web/index.html`, with the state contract injected as `window.__STATES__`) |
| `GET /api/states` | the state contract as JSON (same data the browser gets) |
| `WS /ws` | live events (state, level, you, reply, info, error, mood) |
| `POST /api/ask` `{text}` | one text turn (LLM + speak) — handy for testing without the mic |
| `POST /api/converse` | one voice turn (listen + respond) |
| `POST /api/reset_memory` | clear conversation memory |
| `POST /api/led` `/api/tone` `/api/vol` `/api/gain` | direct board controls |
| `GET /api/board/{status\|scan\|rtc}` | board telemetry |
| `POST /api/call/start` · `/api/call/end` | hands-free continuous call mode (Gemini ears) |

## Key internals (where to look)
- Models / `home` identity / timing — `config/server.yaml`; system prompt — `prompts/system.txt`;
  tool schemas — one per class in `server/tools/*.py`
- `_claude` (in `server/app.py`) — LLM + tool loop (`[CLAUDE]`/`[TIMING]` traces are gated behind
  `ARIA_DEBUG=1` / `config/server.yaml` `debug`, off by default)
- `_listen_fast` / `_transcribe` (in `server/app.py`) — press-to-talk capture + normalize + Whisper
- `server/state.py` — the UI state contract (server + browser + generated firmware fragment)
- `server/boardctl.py` — serialized TCP client to the board (`_LOCK`; `rec_ptt`, `play_wav`, `cmd`, …);
  reads the board target from `config/device.yaml`
- `firmware/wifi_config.py` — board WiFi SSID/PASSWORD (deployed to the board)
- `.env` — `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`
