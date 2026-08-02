# Aria — ESP32-S3 Voice Assistant · Documentation

A standalone, press-to-talk personal voice assistant built on the **Waveshare
ESP32-S3-AUDIO-Board**. Press a button, ask a question, hear an answer. Runs on a
powerbank/battery + WiFi; the "brain" (speech-to-text, LLM, text-to-speech, tools)
runs on a small server (your Mac now → a Pi/cloud later).

> Start at the [root README](../README.md) — it covers the architecture, the design
> principles, the full feature set and setup in one place. This folder is the deep
> reference for each layer. If something here disagrees with an old note elsewhere,
> trust this.

## The docs
| File | What's in it |
|---|---|
| [HARDWARE.md](HARDWARE.md) | The board: full pinout, buttons, TCA9555 expander, battery, LCD/camera headers, WiFi |
| [FIRMWARE.md](FIRMWARE.md) | `firmware/voice_server.py` on the device: the TCP command protocol, ring state machine, buttons, audio, **deploy steps** |
| [SERVER.md](SERVER.md) | `server/` the brain: the object graph, STT→LLM→TTS pipeline, tools, models, endpoints, **how to run** |
| [RUNBOOK.md](RUNBOOK.md) | Operating it day-to-day + **troubleshooting** every gotcha we hit |
| [DEPLOY.md](DEPLOY.md) | Making it **reliable & usable anywhere** — board-dials-home over WSS, Pi + Cloudflare Tunnel, phased plan |
| [ESP-IDF-ASSESSMENT.md](ESP-IDF-ASSESSMENT.md) | Whether to leave MicroPython for **AEC / full duplex / on-device wake word** — what's blocked, what it'd cost, and when to revisit |
| [../MASTERPLAN.md](../MASTERPLAN.md) | The roadmap: what's built and what's next (phases) |

## What it does today
- **Press K2 → beep → talk → it answers** out loud. No laptop interaction needed while it runs.
- **Hold K2 → hands-free call mode:** it keeps listening and replying until you hang up (hold K2
  again, tap End on the dashboard, or just say goodbye — it hangs up itself when a chat has wrapped).
- **Buttons:** K1 volume down · K2 talk (press again to stop / barge-in) · K3 volume up · BOOT new conversation.
- **Feedback = sound + colour:** a "go" beep, reactive green waves while you talk, amber "thinking"
  comet while it works, violet reactive waves while it speaks, red blink + tone if it didn't catch you.
- **Tools:** weather, time, world holidays, German trains, timers/alarms/reminders, mood light,
  volume, chime, multilingual speech (any language, Gemini voice), the local music library
  (search/play/playlist/transport/download), live web search, and hanging up the call.
- **Runs on Claude Haiku** (fastest model measured) with OpenAI Whisper (STT) + OpenAI TTS.

## 30-second mental model
```
[ ESP32-S3 device ]  --WiFi (TCP :8888)-->  [ Mac server = brain ]  --API-->  [ Claude / OpenAI ]
  mic · speaker · ring                        Whisper STT · LLM · TTS
  K1/K2/K3/BOOT                               all the tools
  battery / powerbank                         python -m server (headless-ok)
```
The device is a "dumb" reliable terminal; the server is the brain. They must be on the
**same WiFi LAN**, and the **server's machine needs internet** (the device does not call
the cloud directly — the server does).

## Quickstart
1. **Board on:** power via USB-C (or battery). It auto-runs `main.py`, joins WiFi, listens on `:8888`.
2. **Start the brain:** `./.venv/bin/python -u -m server` (or `make dash`; see [RUNBOOK.md](RUNBOOK.md)).
3. **Talk:** press **K2**, wait for the **beep**, speak. Optional dashboard UI at `http://127.0.0.1:8000`.

See [RUNBOOK.md](RUNBOOK.md) for deploy/restart/troubleshooting.
