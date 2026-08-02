# Server — `server/` (the brain)

The **`server/`** Python package: a FastAPI app on **`127.0.0.1:8000`** (launched via
`server/__main__.py`). It's the brain: speech-to-text → LLM (+ tools) → text-to-speech, plus
the button loop and telemetry. The browser dashboard is **optional** (handy for monitoring);
the device works from the buttons alone.

**Two files to start from.** `server/aria.py` builds and wires every service — read it top to
bottom and you have the whole object graph. `server/app.py` is then three lines: one `Aria`,
and `create_app()` from `server/api/`. Nothing else constructs anything, which is why a test
can build its own assistant. (For the file layout, see the tree in the
[top-level README](../README.md#project-structure) — it's the one copy.)

| Object (in `aria.py` order) | Owns |
|---|---|
| `bus` · `states` · `activity` | the WebSocket fan-out · what she FEELS (state contract) · what she's DOING (tool families + pipeline steps) |
| `floor` · `listen_gate` | who owns the half-duplex device · "stop listening" |
| `board` · `recorder` · `presence` | one TCP connection · the mic · adopted?/reachable? |
| `stt` · `speech` · `library` | Whisper · OpenAI TTS · the music on disk |
| `player` | the queue, and the device while a track plays |
| `tools` | the registry: one class per tool, each given only what it needs |
| `brain` | the LLM tool loop and the (bounded) conversation |
| `turns` | one interaction: listen → think → speak |
| `call` | hands-free mode: turns in a loop, with four ways to end |
| `scheduler` | timers/alarms/reminders, persisted to `aria.db` |
| `poller` · `buttons` | the telemetry loop · the K1/K2/K3/BOOT loop |

Run it: `./.venv/bin/python -u -m server` (or `make dash`; see [RUNBOOK.md](RUNBOOK.md) for
background/restart).

**Config, not code.** Non-secret tunables are file-driven: `config/server.yaml` (models, the
single `home` identity, timing knobs, voice lines) and `config/device.yaml` (board ip/port +
audio `fs`/`hold_ms` + firmware wifi/backoff/watchdog); the system prompt is
`prompts/system.txt`; the state contract (colours/reverts/watchdog) is `server/states.py`.
Secrets stay in `.env` (API keys); your real `config/server.yaml` is gitignored (copy `config/server.example.yaml`). Edit and **restart** the server to apply.

## A turn, end to end
```
K2 press → (board latches) → BTNGET poll (buttons.ButtonWatcher.tick)
  → buttons.talk
     → turns.listen_ptt:   board 'go' beep → REC from t0 → capture until silence/stop
                           → downmix mono → NORMALIZE (mic is quiet) → Whisper (language=en)
     → turns.respond
          → brain.reply:            Claude + tool loop (ring amber 'thinking', orange 'tool')
          → turns.speak_streaming:  OpenAI TTS → stream to board (ring violet reactive)
          → turns.play_pending:     any speak_text clip the turn queued
  → ring back to idle
```
The whole turn runs under one device lease (`floor.claim(SPEECH)`), so nothing — a timer, the
call loop, a typed message — can interleave with it on the single I2S bus.

## Models / providers (all via `.env` keys)
- **LLM = Claude `claude-haiku-4-5-20251001`** — the *fastest* model we measured (Haiku 1.0 s <
  gpt-4.1-mini 1.1 s < gpt-4o-mini 1.2 s < Opus 2.8 s). Both Anthropic and OpenAI keys work; Haiku is
  the current pick purely on speed. (Set via the `models.llm` key in `config/server.yaml`.)
- **STT = OpenAI `whisper-1`**, `language="en"`, on **normalized** audio. (Tested: whisper-1 beat
  gpt-4o-transcribe on this far-field mic. The mic being *quiet* was the real problem — hence
  normalization, in `server/audio/stt.py`.)
- **TTS = OpenAI `gpt-4o-mini-tts`** (voice "nova"), with an adaptive delivery cue per reply.
  **Sentence-streamed** (`turns.speak_streaming`): the first sentence is spoken as soon as its audio is
  ready while the rest is still generating, so time-to-first-word ≈ one short TTS call, not the whole
  reply. Two clips (head + remainder) so there's at most one short gap (the board pre-buffers ~0.4 s
  per playback). Barge-in / hang-up stop between the clips.
- **Bounded conversation:** the transcript keeps the last `models.history_turns` turns (default 20).
  It used to grow for the life of the process, so a long session paid steadily rising cost and
  latency and would eventually be rejected outright. Trimming happens in whole turns, so the
  transcript always starts with a user message and roles stay strictly alternating.
- **Fast-fail on a bad uplink:** the Anthropic/OpenAI clients use explicit `timeout` + `max_retries=1`,
  and `brain.reply` catches `anthropic.APIError` to speak "I can't reach the network right now" instead of
  hanging ~60 s on SDK retries (that dead turn is not saved to memory).
- **Also available:** Gemini Live "ears" (`server/gemini_ears.py`, used for the orb/call mode; accurate
  but slower session setup — we use Whisper for buttons) and Gemini multilingual TTS (`speak_text`).
  ⚠️ **`speak_text` (Gemini TTS) is slow (~20-26 s)** — reserve it for genuinely non-English phrases.

## Tools (LLM function-calling)
| Tool | What |
|---|---|
| `get_weather` / `get_time` | Open-Meteo (keyless); home = whatever `config/server.yaml` says |
| `get_holidays` / `get_trains` | Nager.Date holidays · German rail departures (free instances, occasionally down) |
| `set_light` / `set_brightness` | Mood ring colour / brightness (board `MOOD`/`BRIGHT`) |
| `set_volume` / `chime` | Speaker volume / beep |
| `set_timer` / `set_alarm` / `set_reminder` / `list_alerts` / `cancel_alert` | Scheduler (persisted to `aria.db`; re-armed on restart) |
| `speak_text` | Multilingual voice via Gemini TTS (slow — non-English only) |
| `play_music` / `search_music_library` / `play_playlist` / `music_control` / `add_to_library` | Local music library (`server/music/`): search it, play a song or a shuffled playlist, next/pause/resume/stop, and download new songs (yt-dlp; the last is availability-gated when yt-dlp is missing) |
| `end_call` | Hang up the current hands-free call |
| `web_search` | Anthropic native web search (has `allowed_callers:["direct"]` so Haiku can use it) |

Add a tool as a **class** in `server/tools/` (`info`, `web`, `music`, `device`, `speech`,
`alerts`, `call`): subclass `Tool`, set `name` + `schema` (use `tool_schema(...)`), implement
`run(inp) -> str`, take any collaborator you need as a constructor argument, and add it to the
group's factory. `Aria._tools()` builds one `ToolRegistry` from those factories: Claude gets the
availability-gated list from `tools.schemas()` and `tools.dispatch(name, inp)` routes each call —
returning an honest sentence for an unknown name, an unavailable tool (missing optional dep) or a
handler that raises. Override `available()` for an optional dependency. The keyless data sources
behind the info tools are in `server/tools/sources/`. **Restart the server** after any change.

## What she's doing (`server/pipeline.py`)
The second UI contract, and the answer to "the dashboard shows the mood but not the reason".
`states.py` has twelve states and deliberately says nothing about *why*; every one of the
twenty-five tools used to collapse into the same orange `tool`. `pipeline.py` declares the tool
**families** (shape + colour + fallback verb) and the pipeline **steps**, and `Activity` narrates
a turn onto the bus as it happens — `turn`, `step` and `tool` events, all transient (unlike
`state` there is nothing to replay: a turn either is or isn't in flight when a browser arrives).

- **One tool = one class** extends to how it shows: a tool declares its own `family` and its own
  `preview(inp)`, a whole phrase ("Checking the weather in Cairo") the dashboard prints verbatim.
- **Instrumented at the choke points, not per tool.** `ToolRegistry.dispatch` is the single
  function all twenty-five pass through, so all of them are visible without touching a handler —
  and a tool added later is visible the day it ships. `Brain._ask_streaming` adds the earlier
  "Claude is *writing* a call to X" beat off `content_block_start`, which is also the only local
  signal for `web_search` (it runs on Anthropic's side and never reaches the dispatcher).
- **Three beats per call** — `decided` → `running` → `done` — so several tools asked for in one
  round appear together and then light up one at a time, which is what actually happens.
- **Bounds and holes on purpose.** Phrases are cut to `PREVIEW_CHARS` in `Activity`, not in each
  tool. The memory tools set `shows_detail = False`: the call is drawn, its *result* is withheld,
  because a `recall` answer is facts from past conversations rather than what was just said.
- **Lint:** `tests/test_activity.py` fails if a tool declares a family the dashboard can't draw,
  if a family nothing claims, or if any preview can put an unbounded string on the wire.

## Ring/feedback the server drives
The state machine is one contract (`server/states.py`) shared by server, browser, and firmware
(see below); the server drives it and forwards board-visible states to the device ring.
- Forwards logical state to the board (`set_state` / `set_state_threadsafe` → `STATE …`) for
  `idle/thinking/tool/connecting/ready/success/error/disconnecting` (listening/speaking/music are
  board-driven reactive gradients, so the server never forwards them).
- **Orange-on-tool-call**: `brain.reply` sets `STATE tool` (orange) while a tool runs, back to
  `thinking` (amber) after.
- **Watchdog:** a state that outlives its per-state limit is forced back to idle by the
  telemetry loop, so a turn that died on the WiFi can't leave the caption stuck.
- **Sound + colour feedback:** "go" beep on listen, reactive waves, and a low tone + red blink when
  it didn't catch you.

## Button loop (`server/buttons.py`)
`ButtonWatcher` polls `BTNGET` **only while idle** (half-duplex) — every 0.25 s just after activity,
easing to 0.8 s when nothing is happening, since presses are latched on the board and can't be
missed. Each press is reflected on the dashboard as a labelled `info` toast:
- `k1` / `k3` → "🔉/🔊 volume → N%" (already applied on-board; `BTNGET` returns the current `vol`).
- `k2` (tap) → "🎤 Talk" + `buttons.talk()` (one turn).
- `call` (K2 held ~0.7 s) → `call.start()` → the call loop runs listen→reply→repeat.
- `boot` → `buttons.new_conversation()` (clear memory + confirm tone + green ring).
- **anything, while an alert is sounding** → dismiss it, and *only* that.

Two rules worth knowing, both of which were bugs first:
- **The poll gate must be released.** The loop only reads presses while the state is `idle`, so the
  short `error`/`success` confirmation rings are cleared once they've played (`_settle`) — otherwise
  the loop wedged and no further press, talk included, was ever read.
- **A phantom press is swallowed.** Closing the mic socket at the end of a call or recording looks
  exactly like a K2 press to the firmware, so `call.swallowing()` marks that window and the watcher
  consumes one press inside it. Without it the orb starts speaking on its own after every call.

**Call mode from the device.** `call.start()`/`call.end()` are shared by the orb (`/api/call/*`) and
the device, so both get the same teardown. A **K2 hold during a call hangs up instantly**: mid-listen,
the mic reader runs `call.device_hangup_check` (one BTNGET → `"call"`) and ends the call right away
rather than waiting for the VAD to commit; between turns or during a reply, the loop catches the
latch via `call.hangup_pending()`. The `end_call` **tool** is the fourth way — it asks for a hang-up so
the spoken sign-off is heard first. Every start/stop emits a `call` WS event, so the orb mirrors the
state (badge, pulsing halo, locked composer).

## HTTP + WebSocket surface
One router per area (`server/api/<file>.py`), which is also how to find a route:

| Router | Method · path | Use |
|---|---|---|
| `pages` | `GET /` · `GET /api/states` · `GET /api/activity` | the dashboard UI (both contracts injected, as `window.__STATES__` and `window.__ACTIVITY__`) · each contract as JSON |
| `ws` | `WS /ws` | live events (state, level, you, reply, info, error, mood, status, rtc, alerts, nowplaying, plus the transient turn/step/tool trio); a new connection is replayed the current truth |
| `voice` | `POST /api/ask` `{text}` | one text turn (LLM + speak) — handy for testing without the mic |
| | `POST /api/say` `{text}` | speak a line verbatim, no LLM |
| | `POST /api/converse` · `/api/stop_listening` | one voice turn · end the current listen early |
| | `POST /api/play_audio?ext=` | play an uploaded clip (raw bytes) through the board |
| | `POST /api/reset_memory` | clear the conversation |
| `calls` | `POST /api/call/start` · `/api/call/end` | hands-free call mode |
| `board` | `GET /api/board/{status\|scan\|rtc}` | board telemetry |
| | `POST /api/led` `/api/tone` `/api/vol` `/api/gain` | direct board controls |
| `music` | `GET /api/music` · `/api/music/library` · `/api/music/artwork` | now-playing · the catalogue · embedded cover art |
| | `POST /api/music/play` `/play_all` `/download` | play a track · play/shuffle everything · fetch a new song |
| | `POST /api/music/{action}` | start · next · previous · pause · resume · stop · shuffle · repeat |
| `devices` | `GET /api/devices` · `POST /api/select` | the picker (WiFi board + any USB ESP32) · point control at one |
| | `POST /api/connect` · `/api/disconnect` | adopt + greet · sign off and stand down |
| `alerts` | `GET /api/alerts` · `POST /api/alerts/dismiss` `/snooze` `/{id}/cancel` | the timer panel |

Anything that produces audio claims the device floor first, so it can't talk over a call or a
track — and a stop stays scoped to that one activity.

## Key internals (where to look)
- **What exists and how it's wired** — `server/aria.py` (start here)
- **A route** — `server/api/<area>.py`; each is a `router(aria)` closed over the services it uses
- **The LLM loop + conversation memory** — `server/brain/llm.py` (`[CLAUDE]`/`[TIMING]` traces are
  gated behind `ARIA_DEBUG=1` / `config/server.yaml` `debug`, off by default)
- **A turn** (listen → think → speak, and the two listening modes) — `server/brain/turn.py`
- **Press-to-talk capture** — `server/device/recorder.py` + `server/device/vad.py`; transcription,
  normalization and the silence filter — `server/audio/stt.py`
- **The UI state contract** (server + browser + generated firmware fragment) — `server/states.py`
- **The provenance contract** (tool families, pipeline steps, turn narration) — `server/pipeline.py`;
  the browser side is `web/assets/activity.js` (model) and `web/assets/satellites.js` (the orbiting
  shapes). `/?preview&tools=music,info,device!` replays a turn's worth of it with no device
- **Serialized TCP to the board** — `server/device/client.py` (one lock; `command`, `probe`,
  `play_wav`, `stream_pcm`, `session`); the target comes from `config/device.yaml`
- **Config / secrets** — `config/*.yaml`, `prompts/system.txt`, `firmware/wifi_config.py` (board
  WiFi, deployed to the device), `.env` (`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GOOGLE_API_KEY`)

## Tests
`make test` runs the whole suite (stdlib `unittest`, no hardware, no network): the tool classes and
registry, the LLM loop against a scripted client, both listening modes, the call's four hang-up
paths, the two background loops, the HTTP/WS surface over a per-test `Aria`, and a contract gate that
fails if `server/states.py` and the generated firmware fragment disagree.
