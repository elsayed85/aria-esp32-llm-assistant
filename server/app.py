#!/usr/bin/env python3
"""Dashboard backend for the ESP32 voice assistant.

FastAPI + WebSocket event bus. The Mac is the single hub: it talks to the board
(serialized via server.device), runs the AI pipeline (OpenAI STT/TTS + Claude), and
broadcasts a structured event for every step so the browser shows it all live.

Run:  ./.venv/bin/python dashboard.py      (serves http://127.0.0.1:8000)
"""
import asyncio
import glob
import json
import time
import anthropic
import openai
from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from server.device import BoardClient, BoardRecorder, DevicePresence
from server.config import cfg   # loads .env + config/*.yaml; the single source of truth
from server.paths import ROOT   # repo root — anchors web/, alerts.json
from server import states       # the UI state contract (single source of truth)
from server.bus import EventBus
from server.states import StateMachine
from server.buttons import ButtonWatcher
from server.telemetry import StatusPoller
from server.tools import (EndCallTool, SpeakTextTool, ToolRegistry, WebSearchTool,
                          alert_tools, clamp_int, device_tools, info_tools, music_tools)
from server.audio.convert import to_board_wav
from server.audio.scratch import discard, safe_ext, scratch
from server.audio.stt import Transcriber
from server.audio.tts import Speech
from server.music.library import MusicLibrary
from server.music.player import MusicPlayer
from server.alerts import AlertScheduler
from server.brain import Brain
from server.brain.call import CallSession
from server.brain.turn import TurnRunner
from server import session as sess
from server.session import DeviceFloor, ListenGate

try:
    from server import gemini_tts     # Gemini multilingual TTS for the speak_text tool
except Exception as _gt:
    gemini_tts = None
    print("gemini_tts unavailable:", _gt)

try:
    from server import gemini_ears     # Gemini Live speech-VAD + transcription (call mode "ears")
except Exception as _ge:
    gemini_ears = None
    print("gemini_ears unavailable, using energy VAD:", _ge)

app = FastAPI()
# Static dashboard assets (CSS + JS modules). The HTML itself is served by index()
# so it can inject the state contract per request.
app.mount("/assets", StaticFiles(directory=str(ROOT / "web" / "assets")), name="assets")
# Explicit timeouts + a single retry so a bad/absent uplink fails in seconds with a
# spoken message, instead of the SDK's default multi-retry backoff hanging ~60s silently.
oai = openai.OpenAI(timeout=30.0, max_retries=1)
claude = anthropic.Anthropic(timeout=20.0, max_retries=1)

# Verbose per-turn timing/trace, off unless ARIA_DEBUG is set (was always-on prints).
DEBUG = cfg.server.debug


def _dbg(msg):
    if DEBUG:
        print(msg)


VOICE = cfg.server.models.tts_voice
MODEL = cfg.server.models.llm
MAX_TOKENS = cfg.server.models.llm_max_tokens
TOOL_ROUNDS = cfg.server.models.tool_rounds
STT_MODEL = cfg.server.models.stt
STT_LANGUAGE = cfg.server.models.stt_language
TTS_MODEL = cfg.server.models.tts
SYSTEM = cfg.system_prompt          # prompts/system.txt (home identity templated in)
DEFAULT_DELIVERY = cfg.server.voice.default_delivery
HOME_TZ = cfg.server.home.tz        # the one home identity (config/server.yaml)
CONNECT_LINE = cfg.server.voice.connect_line
DISCONNECT_LINE = cfg.server.voice.disconnect_line

# ---------------------------------------------------------------------------
# Services, built in dependency order. Each owns its own state; nothing here
# reaches into another's internals. (Step 10 moves this block into an Aria
# container so it can be constructed more than once, e.g. per test.)
# ---------------------------------------------------------------------------
bus = EventBus()              # fan-out to the connected dashboards
# Logical UI state + its whole contract (names, colours, captions, board-forward,
# auto-revert, watchdog limits) live in server/states.py — the single source of truth
# shared with the browser (window.__STATES__) and the firmware.
state = StateMachine()
set_state = state.set                        # await this from the event loop
set_state_threadsafe = state.set_threadsafe  # call this from a worker thread
# Device ownership + the two stop signals (server/session.py). `floor` serialises every
# activity that drives the half-duplex board and makes a stop SCOPED (silencing a timer
# no longer kills unrelated music); `listen_gate` ends the current listening turn.
floor = DeviceFloor()
listen_gate = ListenGate()

board = BoardClient(cfg.device.board_ip, cfg.device.board_port, cfg.device.fs)
recorder = BoardRecorder(board)
# Whether a session has adopted a board and whether it last answered — the question every
# tool asks before it promises the user anything (server/device/presence.py).
presence = DevicePresence(board)
# Optional deps degrade inside these: `library.can_download` reflects yt-dlp,
# `library.tags.available` reflects mutagen.
stt = Transcriber(oai, STT_MODEL, STT_LANGUAGE)
speech = Speech(oai, TTS_MODEL, VOICE, DEFAULT_DELIVERY)
library = MusicLibrary()
# `in_call` is injected because call state belongs to the call loop, not the player: it
# must not resume into a live call between that call's turns.
player = MusicPlayer(board, library, bus, state, floor, in_call=lambda: call.active)
# The tools Claude may call. The keyless info tools and web_search need nothing from here;
# the device/music/scheduler/speech tools are added at the bottom of this file, where the
# board and event-loop state their handlers use lives.
tools = ToolRegistry(*info_tools(),
                     WebSearchTool(city=cfg.server.home.city,
                                   region=cfg.server.home.region_name,
                                   country=cfg.server.home.country,
                                   tz=cfg.server.home.tz,
                                   max_uses=cfg.server.timing.web_search_max_uses),
                     debug=_dbg)
brain = Brain(claude, tools, state, MODEL, MAX_TOKENS, TOOL_ROUNDS,
              SYSTEM, DEFAULT_DELIVERY, tz=HOME_TZ, city=cfg.server.home.city,
              max_turns=cfg.server.models.history_turns, debug=_dbg)
turns = TurnRunner(brain, speech, stt, recorder, board, bus, state, floor, listen_gate,
                   player, ears=gemini_ears, in_call=lambda: call.active, debug=_dbg)
call = CallSession(turns, board, bus, state, floor, listen_gate,
                   max_empties=cfg.server.timing.call_max_empties,
                   btn_swallow=cfg.server.timing.btn_swallow)
# Timers/alarms/reminders. `speak` is injected so the scheduler doesn't own TTS; alerts
# persist to alerts.json so a restart doesn't silently drop a pending timer.
scheduler = AlertScheduler(bus, state, board, floor, speak=turns.speak,
                           path=ROOT / "alerts.json",
                           pings=cfg.server.timing.alert_pings,
                           gap=cfg.server.timing.alert_gap,
                           tz=cfg.server.home.tz)


emit = bus.emit               # await emit(type, **data) -> every connected dashboard
# The two background loops: telemetry out to the browsers, button presses in from the board.
# Both own their own cadence and state; the app only starts them.
poller = StatusPoller(board, bus, state, presence, floor, call,
                      period=cfg.server.timing.status_poll,
                      rtc_every=cfg.server.timing.rtc_every)
buttons = ButtonWatcher(board, bus, state, floor, call, scheduler, turns, brain)


# ---------- the tools Claude can call ----------
# One class per tool in server/tools/, each constructed with exactly the collaborators it
# needs. This block used to be ~250 lines of handlers plus a table of schemas that lived in
# a different file again.
tools.add(*music_tools(library, player, presence),
          *device_tools(presence, bus),
          *alert_tools(scheduler, tz=HOME_TZ),
          # `tts` is None when the Gemini SDK/key is missing, which the tool reports as
          # unavailable rather than being offered and then apologising.
          SpeakTextTool(gemini_tts, presence, floor, player, turns),
          EndCallTool(call))


# ---------- routes ----------
@app.on_event("startup")
async def _startup():
    """Bind everything that needs the running loop, then start the two background loops.

    Worker threads (tool handlers, the LLM thread) publish events and arm alerts by
    marshalling onto this loop, so it has to be captured once it exists — not at import.
    """
    loop = asyncio.get_running_loop()
    bus.bind(loop)                                 # let worker threads publish events
    state.configure(bus, loop, presence.command)   # wire transitions to the bus + board
    scheduler.bind(loop)                 # worker threads can arm alerts from tools
    scheduler.load()                     # re-arm alerts that outlived a restart
    asyncio.create_task(poller.run())
    asyncio.create_task(buttons.run())


@app.get("/")
async def index():
    # The one dashboard — the "living orb" UI (web/index.html + web/assets/*),
    # served fresh per request so HTML/CSS/JS edits need only a browser refresh.
    # We inject window.__STATES__ (the state contract) so the UI's captions, colours,
    # and animation come from the single source of truth (server/states.py).
    html = (ROOT / "web" / "index.html").read_text()
    inject = "<script>window.__STATES__=%s;</script>" % json.dumps(states.contract())
    return HTMLResponse(html.replace("</head>", inject + "</head>", 1))


@app.get("/api/states")
async def api_states():
    """The UI state contract (single source of truth) — for tooling / the states lint."""
    return states.contract()


@app.get("/api/alerts")
async def api_alerts():
    """Pending + sounding timers/alarms/reminders for the dashboard panel."""
    return {"items": scheduler.payload()}


@app.post("/api/alerts/dismiss")
async def api_alerts_dismiss():
    """Silence every currently-sounding alert."""
    return {"dismissed": scheduler.dismiss()}


@app.post("/api/alerts/snooze")
async def api_alerts_snooze(minutes: int = Body(5, embed=True)):
    """Silence what's sounding and re-arm each one N minutes later (default 5)."""
    mins = clamp_int(minutes, 1, 180, 5)
    labels = [r["label"] for r in scheduler.ringing.values()]
    scheduler.dismiss()
    for label in labels:
        scheduler.schedule(mins * 60, label)
    return {"snoozed": len(labels), "minutes": mins}


@app.post("/api/alerts/{aid}/cancel")
async def api_alert_cancel(aid: int):
    """Cancel one pending timer, or silence it if it's already sounding."""
    if aid in scheduler.ringing:
        scheduler.dismiss(aid)
        return {"ok": True}
    if scheduler.cancel(aid):
        await scheduler.publish()
        return {"ok": True}
    return {"ok": False}


async def _replay(ws):
    """Bring a freshly connected dashboard fully up to date.

    Everything the UI shows is event-driven, so a reconnect (or a tab reopened after a
    WiFi drop) has to be told the current truth or it would sit on its defaults — this is
    what stops the caption showing "Ready" while the device is mid-call, and the tiles
    sitting blank until the next poll cycle.
    """
    await bus.send_one(ws, "info", msg="connected to dashboard")
    await bus.send_one(ws, "state", state=state.current())
    if call.active:
        await bus.send_one(ws, "call", active=True)
    if poller.last_status:
        await bus.send_one(ws, "status", **poller.last_status)
    if poller.last_rtc:
        await bus.send_one(ws, "rtc", **poller.last_rtc)
    if scheduler.pending or scheduler.ringing:   # fill the timer panel right away
        await bus.send_one(ws, "alerts", items=scheduler.payload())
    ms = player.snapshot()                       # re-show the media card mid-track
    if ms.get("track"):
        await bus.send_one(ws, "nowplaying", **ms)
        await bus.send_one(ws, "nowprogress", pos=ms["pos"], total=ms["total"])


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    bus.add(ws)
    await _replay(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        bus.discard(ws)


@app.get("/api/board/{what}")
async def board_read(what):
    op = {"status": "STATUS", "scan": "SCAN", "rtc": "RTC"}.get(what)
    if not op:
        return JSONResponse({"error": "unknown"}, status_code=404)
    if floor.streaming:
        # Half-duplex: music/speech owns the board right now. Don't block on the lock for
        # ~20s and time out — say so, so the UI shows "busy" instead of a fake failure.
        return JSONResponse({"busy": True, "error": "device is playing — telemetry paused"}, status_code=503)
    try:
        raw = await asyncio.to_thread(board.command, op)
        await emit("board", op=op, data=raw)
        try:
            return JSONResponse(json.loads(raw))
        except Exception:
            return JSONResponse({"raw": raw})
    except Exception as e:
        await emit("error", msg="%s: %s" % (op, e))
        return JSONResponse({"error": str(e)}, status_code=502)


async def _board_write(op, line, echo):
    """Run one fire-and-forget board command for the dashboard controls.

    Mirrors what /api/board/{what} already did, which these four routes never had:
      * refuse while the half-duplex board is streaming, instead of blocking on the TCP
        lock until the track ends (or timing out after 20s) with the UI stuck waiting;
      * turn an unreachable board into a handled 502 plus an `error` event, instead of
        letting the exception escape as an unhandled 500 with a stack trace — the
        dashboard's post() helper only surfaced that as a bare "HTTP 500" toast.
    """
    if floor.streaming:
        return JSONResponse({"ok": False, "busy": True,
                             "error": "device is playing — controls paused "
                                      "(K1/K3 adjust volume on the device)"},
                            status_code=503)
    try:
        await asyncio.to_thread(board.command, line)
    except Exception as e:
        await emit("error", msg="%s: %s" % (op, e))
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    await emit("board", op=op, data=echo)
    return {"ok": True}


@app.post("/api/led")
async def api_led(r: int = Body(0), g: int = Body(0), b: int = Body(0)):
    return await _board_write("LED", "LED %d %d %d" % (r, g, b), "%d %d %d" % (r, g, b))


@app.post("/api/tone")
async def api_tone(freq: int = Body(880), ms: int = Body(400)):
    return await _board_write("TONE", "TONE %d %d" % (freq, ms), "%dHz %dms" % (freq, ms))


@app.post("/api/vol")
async def api_vol(v: int = Body(70, embed=True)):
    return await _board_write("VOL", "VOL %d" % v, str(v))


@app.post("/api/gain")
async def api_gain(g: int = Body(12, embed=True)):
    return await _board_write("GAIN", "GAIN %d" % g, str(g))


@app.post("/api/say")
async def api_say(text: str = Body(..., embed=True)):
    # Claims the floor like every other speech path. It used to speak without taking the
    # turn lock at all, so typing "say this" during a call fought the call for the board.
    async with floor.claim(sess.SPEECH) as lease:
        await set_state("speaking")
        await emit("info", msg="speaking: %s" % text)
        try:
            await turns.speak(lease, text)
        except Exception as e:
            await emit("error", msg="speak: %s" % e)
        await set_state("idle")
    return {"ok": True}


@app.post("/api/ask")
async def api_ask(text: str = Body(..., embed=True)):
    await emit("you", text=text)
    await set_state("thinking")
    reply = await turns.respond(text)
    await set_state("idle")
    return {"reply": reply}




@app.post("/api/stop_listening")
async def api_stop_listening():
    listen_gate.stop()
    return {"ok": True}


@app.post("/api/converse")
async def api_converse():
    """Single voice turn (kept for one-shot use; the orb uses call mode)."""
    text = await turns.listen(hangup_check=call.device_hangup_check)
    if not text:
        await emit("you", text="(didn’t catch anything — tap and try again)")
        await set_state("idle")
        return {"text": "", "reply": ""}
    await emit("you", text=text)
    reply = await turns.respond(text)
    await set_state("idle")
    return {"text": text, "reply": reply}


@app.post("/api/call/start")
async def api_call_start():
    await call.start()
    return {"ok": True, "active": True}


@app.post("/api/call/end")
async def api_call_end():
    await call.end()
    return {"ok": True, "active": False}


@app.get("/api/music")
async def api_music_state():
    return player.snapshot()


@app.get("/api/music/library")
async def api_music_library():
    return {"tracks": library.names("", 500)}


@app.get("/api/music/artwork")
async def api_music_artwork():
    """Embedded cover art of the currently-playing track (or 404 for the UI placeholder)."""
    art_of = player.artwork_path()
    if art_of and library.tags.available:
        data, mime = await asyncio.to_thread(library.tags.artwork, art_of)
        if data:
            return Response(content=data, media_type=mime, headers={"Cache-Control": "no-store"})
    return Response(status_code=404)


@app.post("/api/music/download")            # must precede the {action} catch-all below
async def api_music_download(query: str = Body(..., embed=True)):
    if not library.can_download:
        return JSONResponse({"ok": False, "error": "yt-dlp not installed"}, status_code=400)
    try:
        path = await asyncio.to_thread(library.download, query)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=500)
    return {"ok": True, "name": library.display_name(path)}


@app.post("/api/music/play")                # play one track by name, directly (no Claude)
async def api_music_play(track: str = Body(..., embed=True)):
    # Direct playback doesn't need the browser's one-time greeting, just a board to
    # stream to (presence.adopt explains why). An unreachable board degrades inside the
    # player — an error event and a drained queue — rather than a confusing 404 here.
    presence.adopt()
    found, names = library.match(track)
    if found is None:
        return JSONResponse({"ok": False, "error": "not found", "tracks": names}, status_code=404)
    player.play_now([found])
    await player.publish()
    return {"ok": True, "name": found.name}


@app.post("/api/music/play_all")            # play/shuffle the whole library, directly (no Claude)
async def api_music_play_all(shuffle: bool = Body(False, embed=True)):
    presence.adopt()
    tracks = library.search("", 500)
    if not tracks:
        return JSONResponse({"ok": False, "error": "library empty"}, status_code=404)
    player.play_now(tracks, shuffle=shuffle)
    await player.publish()
    return {"ok": True, "count": len(tracks), "shuffle": shuffle}


@app.post("/api/music/{action}")
async def api_music(action: str):
    """Dashboard music controls — no spoken confirmation (buttons, not voice):
    start | next | previous | pause | resume | stop | shuffle."""
    if action == "start":
        if player.queue and not player.running:
            player.start()
        return {"ok": True, **player.snapshot()}
    action = {"previous": "prev", "skip": "next"}.get(action, action)
    msg = player.signal(action)
    await player.publish()
    await emit("info", msg="♪ " + msg)
    return {"ok": True, "msg": msg, **player.snapshot()}


@app.get("/api/devices")
async def api_devices():
    """List selectable devices: the known WiFi board (default) + any ESP32
    attached over USB. The WiFi board is what the dashboard actually controls."""
    devs = []
    ip, port = board.host, board.port
    # If we're already streaming to the board (music/speech) or in a call, it's
    # definitely online — and its single TCP connection is busy, so a STATUS probe
    # would just queue behind the stream. Skip it and report online, so a page refresh
    # mid-music still auto-connects instead of falling back to the picker.
    if floor.streaming or call.active:
        online = True
    else:
        online = await asyncio.to_thread(board.probe)
    if ip == presence.ip:
        presence.observe(online)         # the picker's probe is a reachability answer too
    devs.append({"id": "wifi:%s" % ip, "name": "ESP32-S3 Audio Board", "kind": "wifi",
                 "addr": "%s : %d" % (ip, port), "ip": ip, "port": port,
                 "online": online, "default": True})
    for p in sorted(set(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/cu.usbserial*")
                        + glob.glob("/dev/cu.wchusbserial*"))):
        devs.append({"id": "usb:%s" % p, "name": "ESP32 (USB serial)", "kind": "usb",
                     "addr": p, "ip": None, "port": None, "online": True, "default": False})
    return {"devices": devs, "active": presence.snapshot()}


@app.post("/api/select")
async def api_select(ip: str = Body(...), port: int = Body(8888)):
    # Selecting a (verified-online) device points control at it and marks it functionally
    # connected, so tools like play_music work even when the one-time spoken greeting is
    # skipped (e.g. a page refresh after a server restart). The greeting stays gated on the
    # client, and there's no probe here — the picker already checked.
    presence.select(ip, port)
    return {"ok": True, "ip": ip, "port": int(port)}


@app.post("/api/connect")
async def api_connect():
    presence.connect()
    await emit("info", msg="🔌 connected")
    async with floor.claim(sess.SPEECH) as lease:      # greeting is speech like any other
        await set_state("speaking")
        try:
            await asyncio.to_thread(board.command, "TONE 880 130")    # quick chime
            await turns.speak(lease, CONNECT_LINE, "bright and welcoming")
        except Exception as e:
            await emit("error", msg="connect: %s" % e)
        await set_state("idle")
    return {"ok": True, "connected": True}


@app.post("/api/disconnect")
async def api_disconnect():
    if call.active:
        await call.end()
    presence.disconnect()
    await emit("info", msg="🔌 disconnecting")
    async with floor.claim(sess.SPEECH) as lease:
        await set_state("speaking")
        try:
            await turns.speak(lease, DISCONNECT_LINE, "soft and calm")
            await asyncio.to_thread(board.command, "TONE 523 150")    # falling chime
        except Exception as e:
            await emit("error", msg="disconnect: %s" % e)
        await set_state("idle")
    return {"ok": True, "connected": False}


@app.post("/api/play_audio")
async def api_play_audio(request: Request):
    """Play an uploaded audio file (mp3/m4a/wav/…) through the board with live
    visualisation. Body is the raw file bytes; ?ext= sets the source extension."""
    ext = safe_ext(request.query_params.get("ext"))
    name = request.query_params.get("name", "audio")
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "empty body"}, status_code=400)
    if floor.streaming:
        # Half-duplex: music/speech already owns the board. Say so instead of streaming
        # a second source on top of it (both used to convert into the same scratch WAV).
        return JSONResponse({"ok": False, "busy": True,
                             "error": "device is already playing — stop it first"},
                            status_code=503)
    src, final = scratch("upload", ext), scratch("upload_pcm")
    with open(src, "wb") as f:
        f.write(raw)
    await emit("info", msg="♪ playing %s (%d KB)" % (name, len(raw) // 1024))
    async with floor.claim(sess.UPLOAD) as lease:
        await set_state("speaking")
        try:
            await asyncio.to_thread(to_board_wav, src, final)
            await turns.play(lease, final)
        except Exception as e:
            await emit("error", msg="audio: %s" % e)
        finally:
            discard(src, final)
        await set_state("idle")
    return {"ok": True}


@app.post("/api/reset_memory")
async def api_reset_memory():
    brain.forget()
    await emit("info", msg="conversation memory cleared")
    return {"ok": True}


# The entrypoint lives in server/__main__.py (`python -m server`). This module used to
# carry its own uvicorn.run() block as well — two copies of the same launch config that
# could drift apart.
