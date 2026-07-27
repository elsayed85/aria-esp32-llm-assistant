#!/usr/bin/env python3
"""Dashboard backend for the ESP32 voice assistant.

FastAPI + WebSocket event bus. The Mac is the single hub: it talks to the board
(serialized via server.device), runs the AI pipeline (OpenAI STT/TTS + Claude), and
broadcasts a structured event for every step so the browser shows it all live.

Run:  ./.venv/bin/python dashboard.py      (serves http://127.0.0.1:8000)
"""
import asyncio
import datetime
import glob
import json
import re
import subprocess
import time
import anthropic
import openai
from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from server.device import BoardClient, BoardRecorder
from server.config import cfg   # loads .env + config/*.yaml; the single source of truth
from server.paths import ROOT   # repo root — anchors web/, alerts.json
from server import states       # the UI state contract (single source of truth)
from server.bus import EventBus
from server.states import StateMachine
from server import tools as tool_registry   # one tool registry + dispatcher
from server.tools import Tool
from server.audio.dsp import wav_levels
from server.audio.scratch import discard, safe_ext, scratch
from server.audio.stt import Transcriber
from server.audio.tts import Speech
from server.music.library import MusicLibrary
from server.music.player import MusicPlayer
from server.alerts import AlertScheduler, clock_delay, spoken_duration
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
# Tool schemas + mood-light colours live in server/tools/defs.py (named defs, not
# schemas, so it doesn't shadow the registry's schemas() function on server.tools).
from server.tools.defs import (SEARCH_MUSIC_TOOL, PLAY_MUSIC_TOOL, PLAY_PLAYLIST_TOOL,  # noqa: E402
                               MUSIC_CONTROL_TOOL, ADD_MUSIC_TOOL, COLORS, DEVICE_TOOLS)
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
# Optional deps degrade inside these: `library.can_download` reflects yt-dlp,
# `library.tags.available` reflects mutagen.
stt = Transcriber(oai, STT_MODEL, STT_LANGUAGE)
speech = Speech(oai, TTS_MODEL, VOICE, DEFAULT_DELIVERY)
library = MusicLibrary()
# `in_call` is injected because call state belongs to the call loop, not the player: it
# must not resume into a live call between that call's turns.
player = MusicPlayer(board, library, bus, state, floor, in_call=lambda: call.active)
# Timers/alarms/reminders. `speak` is injected so the scheduler doesn't own TTS; alerts
# persist to alerts.json so a restart doesn't silently drop a pending timer.
brain = Brain(claude, tool_registry, state, MODEL, MAX_TOKENS, TOOL_ROUNDS,
              SYSTEM, DEFAULT_DELIVERY, tz=HOME_TZ, city=cfg.server.home.city,
              max_turns=cfg.server.models.history_turns, debug=_dbg)
turns = TurnRunner(brain, speech, stt, recorder, board, bus, state, floor, listen_gate,
                   player, ears=gemini_ears, in_call=lambda: call.active, debug=_dbg)
call = CallSession(turns, board, bus, state, floor, listen_gate,
                   max_empties=cfg.server.timing.call_max_empties,
                   btn_swallow=cfg.server.timing.btn_swallow)
scheduler = AlertScheduler(bus, state, board, floor, speak=turns.speak,
                           path=ROOT / "alerts.json",
                           pings=cfg.server.timing.alert_pings,
                           gap=cfg.server.timing.alert_gap,
                           tz=cfg.server.home.tz)


# ---------------------------------------------------------------------------
# Runtime state still owned by this module (each moves out in a later step).
# ---------------------------------------------------------------------------
# The tool list handed to Claude is tool_registry.schemas() (availability-gated);
# device/music/scheduler/speech tools are registered near the bottom of this file,
# info + web tools register themselves in server/tools/.
# "connected" = session intent: a device has been selected/adopted (the browser handshake,
# /api/select, or _ensure_connected). "online" = last OBSERVED reachability, updated
# whenever we actually talk to the board. They are separate because a user-driven
# disconnect must not be undone by a successful poll, and a board that silently vanishes
# must not keep being reported as available (it used to: "connected" was set True and
# never cleared, so the music/speech tools happily promised playback to a dead board).
# None = not yet known; treated optimistically so the first command is never refused.
active = {"ip": board.host, "port": board.port, "connected": False, "online": None}


def _device_available():
    """True unless we have positive evidence the board is unreachable."""
    return bool(active.get("connected")) and active.get("online") is not False


last_status = {}      # most recent board telemetry, replayed to newly-connected clients
last_rtc = {}         # most recent board clock snapshot, likewise replayed
MAIN_LOOP = None       # captured on startup so worker threads can schedule alerts
emit = bus.emit               # await emit(type, **data) -> every connected dashboard


# ---------- live telemetry poller ----------
# The board is pull-only (it answers STATUS/RTC over TCP, it never pushes), so a
# single server-side loop queries it and fans the result out over the WebSocket.
# Browsers no longer HTTP-poll: the dashboard tiles update straight from these
# pushes, and the clock/uptime tick locally in between for a live feel.
STATUS_POLL = cfg.server.timing.status_poll   # seconds between board telemetry queries
RTC_EVERY = cfg.server.timing.rtc_every       # refresh the on-board clock every Nth poll


async def _emit_status():
    """Query the board once and broadcast a parsed telemetry snapshot."""
    try:
        raw = await asyncio.to_thread(board.command, "STATUS")
        data = json.loads(raw)
        data["connected"] = True
    except Exception:
        data = {"connected": False}
    active["online"] = data["connected"]      # the freshest reachability signal we get
    # Carry the call flag so the dashboard can self-heal a stuck "In call" UI if it
    # ever missed the call=False event (e.g. a device-side hang-up during a WS hiccup).
    # This loop only runs when NOT in a call, so this is always False here — used purely
    # to clear a lingering call UI, never to toggle one mid-call.
    data["call"] = call.active
    last_status.clear()
    last_status.update(data)
    await emit("status", **data)


async def _emit_rtc():
    try:
        rtc = json.loads(await asyncio.to_thread(board.command, "RTC"))
    except Exception:
        return
    last_rtc.clear()
    last_rtc.update(rtc)
    await emit("rtc", **rtc)


async def _status_loop():
    """Push telemetry while someone's watching and the board is free. Skipping when
    no client is connected keeps us off a weak-WiFi board that nobody's looking at;
    skipping unless idle keeps STATUS from queuing behind a live call/playback."""
    n = 0
    await asyncio.sleep(1.0)
    while True:
        # Watchdog: a short-lived state that never advances = a turn hung on the flaky
        # board/WiFi. Force back to idle (and end a dead call) so the caption recovers
        # on its own instead of sitting on "Listening"/"Thinking" forever.
        _stuck_limit = state.stuck_limit()
        if _stuck_limit and state.age() > _stuck_limit:
            await emit("error", msg="recovered a stuck '%s' — check the device/WiFi" % state.current())
            if call.active:
                await call.end()
            else:
                await set_state("idle")
        if bus.watching:
            # Heartbeat the true UI state (WS-only, no board round-trip). If a 'state'
            # transition was dropped or delayed by a WiFi hiccup, this re-asserts the
            # real state within a cycle so the caption can't get stuck showing
            # 'listening'/'speaking' when the device isn't. The browser ignores a
            # re-assert of the state it already shows, so there's no flicker.
            await emit("state", state=state.current())
            idle = state.current() == "idle" and not call.active and not floor.streaming
            if active.get("connected") and idle:
                await _emit_status()
                if n % RTC_EVERY == 0:
                    await _emit_rtc()
                n += 1
        await asyncio.sleep(STATUS_POLL)


# ---------- blocking pipeline steps (run in threadpool) ----------
# Whisper reliably hallucinates one of these canned phrases when fed a near-silent
# clip (you tapped talk but said nothing). We drop them ONLY when the raw audio was
# essentially silent, so a genuine short "thanks"/"bye" still gets through.
NO_MUSIC = "There's no music on the device yet — drop audio files into the music folder."
NO_DEVICE = "The device isn't connected right now, so I can't play it."


# ---- music tool handlers (registered into the tool registry near the bottom) ----
# Each returns a plain string; music is queued and played after the reply, and reports
# device availability so Claude can tell the user honestly.
def _tool_search_music(inp):
    if library.is_empty():
        return NO_MUSIC
    hits = library.names(inp.get("query", ""))
    if not hits:
        return "No songs match that. Available on the device: " + ", ".join(library.names()) + "."
    return "Found %d song(s): %s." % (len(hits), ", ".join(hits))


def _tool_play_music(inp):
    if not _device_available():
        return NO_DEVICE
    track, names = library.match(inp.get("track", ""))
    if not names:
        return NO_MUSIC
    if track is None:
        return "I couldn't find that song. Available tracks: " + ", ".join(names) + "."
    player.enqueue([track])
    if player.running:
        return "Added %s to the queue." % track.name
    return "Playing %s now." % track.name


def _tool_play_playlist(inp):
    if not _device_available():
        return NO_DEVICE
    tracks = library.search(inp.get("filter", ""), limit=500)
    if not tracks:
        return "I couldn't find any songs for that. The library has: " + ", ".join(library.names()) + "."
    shuffle = bool(inp.get("shuffle"))
    player.shuffle = shuffle
    player.enqueue(tracks)
    return "Queued %d songs%s; starting now." % (len(tracks), " on shuffle" if shuffle else "")


def _tool_music_control(inp):
    action = {"previous": "prev", "skip": "next"}.get(inp.get("action", ""), inp.get("action", ""))
    return player.signal(action)


def _tool_add_to_library(inp):
    q = (inp.get("query", "") or "").strip()
    if not q:
        return "Which song should I add? Give me the title and artist."
    try:
        path = library.download(q)             # blocking (~10-30s); we're on a worker thread
    except Exception as e:
        return "I couldn't download that one: %s" % str(e)[:160]
    nm = library.display_name(path)
    return "Added %s to the library — say 'play %s' to hear it." % (nm, nm)


# ---------- device + scheduler tool helpers (handlers registered via the tool registry) ----------
_OFFLINE = "The device isn't reachable right now."


def _board_cmd(line):
    """Send one board command from a tool handler; None if the board didn't answer.

    Records what we just learned about reachability in `active["online"]`, so the tools
    have a truthful answer to "is the device there?" without a separate probe."""
    try:
        resp = board.command(line)
    except Exception:
        active["online"] = False
        return None
    active["online"] = True
    return resp


_emit_soon = bus.emit_threadsafe   # publish from a worker thread (tool handlers)


def _clampi(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return default


def _light_result(resp, ok):
    if resp is None:
        return _OFFLINE
    if resp.startswith("ERR"):
        return "Mood lighting needs the board firmware update deployed first."
    return "Done — %s." % ok


def _fw_result(resp, ok):
    if resp is None:
        return _OFFLINE
    if resp.startswith("ERR"):
        return "That control needs the board firmware update deployed first."
    return "Done — %s." % ok


# ---- device / scheduler / speech tool handlers (registered below) ----
def _tool_end_call(inp):
    if not call.request_hangup():
        return "There's no active call right now, so there's nothing to hang up."
    return "Okay — say a short goodbye; I'll hang up right after."


def _tool_set_light(inp):
    color = (inp.get("color") or "").strip().lower()
    if inp.get("brightness") is not None:
        _board_cmd("BRIGHT %d" % _clampi(inp.get("brightness"), 0, 100, 60))
    if color in ("rainbow", "auto", "default", "", "animate"):
        resp = _board_cmd("MOODOFF")
        if resp is not None and not resp.startswith("ERR"):
            _emit_soon("mood", rgb=None)          # browser orb/ring back to rainbow
        return _light_result(resp, "the ring is back to the rotating rainbow")
    if color not in COLORS:
        return ("I don't know the colour '%s'. Try warm, white, red, orange, yellow, green, "
                "cyan, blue, purple, pink — or 'rainbow'." % color)
    r, g, b = COLORS[color]
    resp = _board_cmd("MOOD %d %d %d" % (r, g, b))
    if resp is not None and not resp.startswith("ERR"):
        _emit_soon("mood", rgb=[r, g, b])         # mirror on the dashboard orb/ring
    return _light_result(resp, "the ring is now %s" % color)


def _tool_set_brightness(inp):
    lvl = _clampi(inp.get("level"), 0, 100, 60)
    return _fw_result(_board_cmd("BRIGHT %d" % lvl), "ring brightness set to %d%%" % lvl)


def _tool_set_volume(inp):
    lvl = _clampi(inp.get("level"), 0, 100, 70)
    r = _board_cmd("VOL %d" % lvl)
    return "Speaker volume set to %d%%." % lvl if r is not None else _OFFLINE


def _tool_chime(inp):
    seqs = {"ding": [(880, 160)], "success": [(660, 120), (990, 200)],
            "alert": [(1200, 120), (1200, 140)],
            "alarm": [(988, 200), (1319, 200), (988, 260)]}
    style = (inp.get("style") or "ding").lower()
    for hz, ms in seqs.get(style, seqs["ding"]):
        if _board_cmd("TONE %d %d" % (hz, ms)) is None:
            return _OFFLINE
    return "Played the %s chime." % style


def _tool_speak_text(inp):
    if gemini_tts is None:
        return "Multilingual voice isn't available right now."
    text = (inp.get("text") or "").strip()
    if not text:
        return "What should I say, and in which language?"
    if not _device_available():
        return "The device isn't connected right now, so I can't play it."
    if floor.streaming or player.queue or turns.speech_pending:
        return "The device is busy playing something — try again in a moment."
    try:
        raw = gemini_tts.synthesize(text, voice=inp.get("voice"), style=inp.get("style"))
        final = scratch("speak")
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", raw, final],
                       check=True)
        turns.queue_speech(final)        # played right after the reply, then discarded
        return "Ready — I'll say that on the speaker right after this."
    except Exception as e:
        return "Sorry, I couldn't generate that voice clip (%s)." % e


def _tool_set_timer(inp):
    secs = _clampi(inp.get("seconds"), 0, 86400, 0) + _clampi(inp.get("minutes"), 0, 1440, 0) * 60
    if secs <= 0:
        return "How long should the timer run?"
    label = (inp.get("label") or "").strip()
    msg = "%s timer is done." % label if label else "Your timer is done."
    if not scheduler.schedule(secs, msg):
        return _OFFLINE
    return "Timer set for %s." % spoken_duration(secs)


def _tool_set_alarm(inp):
    delay = clock_delay(inp.get("at"), HOME_TZ)
    if not delay:
        return "What time should the alarm go off? Give a time like 7:30."
    label = (inp.get("label") or "").strip()
    msg = "%s." % label if label else "Your alarm is going off."
    if not scheduler.schedule(delay, msg):
        return _OFFLINE
    return "Alarm set for %s, %s from now." % (inp.get("at"), spoken_duration(delay))


def _tool_set_reminder(inp):
    text = (inp.get("text") or "").strip()
    if not text:
        return "What should I remind you about?"
    if inp.get("at"):
        delay, when = clock_delay(inp.get("at"), HOME_TZ), "at %s" % inp.get("at")
    elif inp.get("in_minutes") is not None:
        delay = _clampi(inp.get("in_minutes"), 0, 10080, 0) * 60
        when = "in %s" % spoken_duration(delay) if delay else None
    else:
        delay, when = None, None
    if not delay:
        return "When should I remind you — in how many minutes, or at what time?"
    if not scheduler.schedule(delay, "Reminder: %s" % text):
        return _OFFLINE
    return "Okay, I'll remind you %s: %s" % (when, text)


def _tool_list_alerts(inp):
    if not scheduler.pending:
        return "You have no timers, alarms, or reminders set."
    now = time.time()
    return "Pending: " + "; ".join(
        "number %d, %s, in %s" % (a["id"], a["label"],
                                  spoken_duration(max(0, a["fire_at"] - now)))
        for a in scheduler.sorted_pending()) + "."


def _tool_cancel_alert(inp):
    which = str(inp.get("which") or "").strip().lower()
    if which in ("all", "everything", ""):
        n = scheduler.cancel_all()
        scheduler.publish_soon()
        return "Cancelled all %d." % n if n else "There's nothing to cancel."
    # By id first ("cancel number 2"), then by label ("cancel the pasta timer"). A numeric
    # request that matches no id still falls through to the label search, so a label that
    # happens to start with a digit ("5 minute break") is still reachable.
    try:
        aid = int(which.lstrip("#"))
    except ValueError:
        aid = None
    if aid is None or not scheduler.cancel(aid):
        aid = scheduler.find_by_label(which)
        if aid is None or not scheduler.cancel(aid):
            return "I couldn't find that timer or alarm."
    scheduler.publish_soon()
    return "Cancelled that one."


# ---- register every tool as a {definition, description, handler} unit ----
# (info + web tools register themselves in server/tools/; these need the board +
# event-loop state that lives here, so they register from the app.)
_DEV = {t["name"]: t for t in DEVICE_TOOLS}
tool_registry.register(Tool("search_music_library", SEARCH_MUSIC_TOOL, _tool_search_music))
tool_registry.register(Tool("play_music", PLAY_MUSIC_TOOL, _tool_play_music))
tool_registry.register(Tool("play_playlist", PLAY_PLAYLIST_TOOL, _tool_play_playlist))
tool_registry.register(Tool("music_control", MUSIC_CONTROL_TOOL, _tool_music_control))
tool_registry.register(Tool("add_to_library", ADD_MUSIC_TOOL, _tool_add_to_library,
                            available=lambda: library.can_download,
                            offline_msg="Downloading isn't set up on this device — "
                                        "I can only play songs already in the library."))
tool_registry.register(Tool("set_light", _DEV["set_light"], _tool_set_light))
tool_registry.register(Tool("set_brightness", _DEV["set_brightness"], _tool_set_brightness))
tool_registry.register(Tool("set_volume", _DEV["set_volume"], _tool_set_volume))
tool_registry.register(Tool("chime", _DEV["chime"], _tool_chime))
tool_registry.register(Tool("speak_text", _DEV["speak_text"], _tool_speak_text))
tool_registry.register(Tool("set_timer", _DEV["set_timer"], _tool_set_timer))
tool_registry.register(Tool("set_alarm", _DEV["set_alarm"], _tool_set_alarm))
tool_registry.register(Tool("set_reminder", _DEV["set_reminder"], _tool_set_reminder))
tool_registry.register(Tool("list_alerts", _DEV["list_alerts"], _tool_list_alerts))
tool_registry.register(Tool("cancel_alert", _DEV["cancel_alert"], _tool_cancel_alert))
tool_registry.register(Tool("end_call", _DEV["end_call"], _tool_end_call))


# ---------- routes ----------
@app.on_event("startup")
async def _capture_loop():
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()
    bus.bind(MAIN_LOOP)                            # let worker threads publish events
    state.configure(bus, MAIN_LOOP, _board_cmd)    # wire transitions to the bus + board
    scheduler.bind(MAIN_LOOP)            # worker threads can arm alerts from tools
    scheduler.load()                     # re-arm alerts that outlived a restart
    asyncio.create_task(_status_loop())
    asyncio.create_task(_button_loop())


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
    mins = _clampi(minutes, 1, 180, 5)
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
    if last_status:
        await bus.send_one(ws, "status", **last_status)
    if last_rtc:
        await bus.send_one(ws, "rtc", **last_rtc)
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
            await _speak(lease, text)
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


# ---------- hardware buttons (press-to-talk) ----------
# The board latches presses locally; we poll BTNGET while idle. K2/BOOT start a voice
# turn (listen -> reply); K1/K3 nudge volume (applied on-board). This is what makes it
# usable with no laptop interaction: press and talk.


async def _button_converse():
    """One press-to-talk turn: listen -> respond. Feedback is sound + colour together:
    a 'go' beep on listen (firmware), reactive green/violet waves while you talk / it
    speaks, and an audible low tone + red blink if nothing was caught."""
    try:
        text = await turns.listen_ptt()   # beep cue -> capture from t0 -> normalize -> Whisper (fast)
        if not text:
            await asyncio.to_thread(board.command, "TONE 300 150")   # audible 'didn't catch'
            await set_state("error")                                # red blink (auto-reverts to idle)
            await emit("you", text="(didn't catch that — press again)")
            await asyncio.sleep(1.7)         # let the board's error blink play (auto-reverts ~1.6s)
            if state.current() == "error":   # then release the button-loop gate so the next press is heard
                await set_state("idle")
            return
        await emit("you", text=text)
        await turns.respond(text)
        await set_state("idle")
    except Exception as e:
        await emit("error", msg="button talk: %s" % e)
        await set_state("idle")


async def _button_reset():
    """BOOT button = start a new conversation (clear the LLM memory), with a
    confirming tone + green success ring."""
    brain.forget()
    try:
        await asyncio.to_thread(board.command, "TONE 660 100")
    except Exception:
        pass
    await set_state("success")     # green swell confirmation
    await emit("info", msg="🆕 new conversation — memory cleared")
    await asyncio.sleep(1.3)        # let the success swell play (board auto-reverts ~1.2s)
    if state.current() == "success":   # then release the button-loop gate so the next talk press is heard
        await set_state("idle")


async def _button_loop():
    """Poll the board's latched button events while idle and act on a press. Polls fast
    (0.25s) right after any activity, then eases to 0.8s when nothing's happening — this
    cuts idle TCP churn/contention on the weak-WiFi board. Presses are latched on-board,
    so a slower idle poll never misses one, it just adds a little pickup latency."""
    await asyncio.sleep(2.0)
    try:                                              # drain any button latched on the board
        await asyncio.to_thread(board.command, "BTNGET")   # BEFORE we start acting on presses,
    except Exception:                                 # so a latch left over from before a server
        pass                                          # restart doesn't fire a spurious turn on boot
    fast_until = 0.0
    while True:
        await asyncio.sleep(0.25 if time.time() < fast_until else 0.8)
        if state.current() != "idle" or call.active or floor.streaming:
            fast_until = time.time() + 10      # activity now -> poll snappily once it frees up
            continue                           # half-duplex: don't poll mid-turn
        try:
            data = json.loads(await asyncio.to_thread(board.command, "BTNGET"))
        except Exception:
            continue
        btn = data.get("btn")
        if btn and call.swallowing():
            # phantom latch left by a just-ended call/record (the firmware can't tell our
            # mic-socket close from a real K2 press). Consume it once so it doesn't
            # spontaneously start a turn/call — the #1 "orb shows speaking on its own" bug.
            call.consume_swallow()
            fast_until = time.time() + 3
            continue
        if btn:
            fast_until = time.time() + 10      # a press -> stay responsive for quick follow-ups
        if scheduler.any_ringing:              # a timer is sounding -> ANY press just dismisses it
            if btn:
                scheduler.dismiss()
                await emit("info", msg="⏰ Dismissed")
            continue                           # don't also treat the press as talk/volume/etc.
        # Reflect every press on the dashboard with what it means (info -> on-screen toast).
        if btn == "k1":                        # volume already applied on-board; just report it
            await emit("info", msg="🔉 Volume down → %d%%" % data.get("vol", 0))
        elif btn == "k3":
            await emit("info", msg="🔊 Volume up → %d%%" % data.get("vol", 0))
        elif btn == "k2":                      # tap = one talk turn
            await emit("info", msg="🎤 Talk — listening for one turn")
            asyncio.create_task(_button_converse())
        elif btn == "call":                    # K2 held ~0.7s = start a hands-free call
            await call.start()                # the call loop announces "📞 call started"
        elif btn == "boot":                    # new conversation
            asyncio.create_task(_button_reset())   # announces "🆕 new conversation — memory cleared"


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


def _ensure_connected():
    """The direct player streams to the known WiFi board; the browser 'connect'
    handshake (the one-time greeting) is NOT required to play music. If no session
    has connected yet — the board's boot probe failed so the picker was shown, the
    server was restarted, or the API was called directly — adopt the default board
    target and mark it connected so playback still works. If the board turns out to
    be unreachable, the player degrades gracefully (emits an error, drains the queue)
    instead of the endpoint hard-failing with a confusing 'device not connected'."""
    if not active.get("connected"):
        active["ip"] = active.get("ip") or board.host
        active["port"] = active.get("port") or board.port
        board.set_target(active["ip"], active["port"])
        active["connected"] = True


@app.post("/api/music/play")                # play one track by name, directly (no Claude)
async def api_music_play(track: str = Body(..., embed=True)):
    _ensure_connected()
    found, names = library.match(track)
    if found is None:
        return JSONResponse({"ok": False, "error": "not found", "tracks": names}, status_code=404)
    player.play_now([found])
    await player.publish()
    return {"ok": True, "name": found.name}


@app.post("/api/music/play_all")            # play/shuffle the whole library, directly (no Claude)
async def api_music_play_all(shuffle: bool = Body(False, embed=True)):
    _ensure_connected()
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
    if ip == active.get("ip"):
        active["online"] = online        # the picker's probe is a reachability answer too
    devs.append({"id": "wifi:%s" % ip, "name": "ESP32-S3 Audio Board", "kind": "wifi",
                 "addr": "%s : %d" % (ip, port), "ip": ip, "port": port,
                 "online": online, "default": True})
    for p in sorted(set(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/cu.usbserial*")
                        + glob.glob("/dev/cu.wchusbserial*"))):
        devs.append({"id": "usb:%s" % p, "name": "ESP32 (USB serial)", "kind": "usb",
                     "addr": p, "ip": None, "port": None, "online": True, "default": False})
    return {"devices": devs, "active": active}


@app.post("/api/select")
async def api_select(ip: str = Body(...), port: int = Body(8888)):
    # No probe here — the picker already checked reachability, and probing again
    # (up to a few seconds) is what made connect feel slow.
    board.set_target(ip, int(port))
    active["ip"], active["port"] = ip, int(port)
    # Selecting a (verified-online) device marks it functionally connected, so tools
    # like play_music work even when the one-time spoken greeting is skipped (e.g. a
    # page refresh after a server restart). The greeting stays gated on the client.
    active["connected"] = True
    active["online"] = None      # fresh target: reachability unknown again, not stale-False
    return {"ok": True, "ip": ip, "port": int(port)}


@app.post("/api/connect")
async def api_connect():
    active["connected"] = True
    active["online"] = None      # re-probe on next use rather than trusting a stale False
    await emit("info", msg="🔌 connected")
    async with floor.claim(sess.SPEECH) as lease:      # greeting is speech like any other
        await set_state("speaking")
        try:
            await asyncio.to_thread(board.command, "TONE 880 130")    # quick chime
            await _speak(lease, CONNECT_LINE, "bright and welcoming")
        except Exception as e:
            await emit("error", msg="connect: %s" % e)
        await set_state("idle")
    return {"ok": True, "connected": True}


@app.post("/api/disconnect")
async def api_disconnect():
    if call.active:
        await call.end()
    active["connected"] = False
    await emit("info", msg="🔌 disconnecting")
    async with floor.claim(sess.SPEECH) as lease:
        await set_state("speaking")
        try:
            await _speak(lease, DISCONNECT_LINE, "soft and calm")
            await asyncio.to_thread(board.command, "TONE 523 150")    # falling chime
        except Exception as e:
            await emit("error", msg="disconnect: %s" % e)
        await set_state("idle")
    return {"ok": True, "connected": False}


def safe_ext(ext, default="bin"):
    """Sanitise the caller-supplied source extension before it lands in a filename.
    It used to be concatenated straight into a path, so `?ext=../../evil` wrote outside
    the scratch directory. Only a short alphanumeric suffix is meaningful to afconvert."""
    ext = (ext or "").strip().lstrip(".").lower()
    return ext if (ext.isalnum() and 0 < len(ext) <= 5) else default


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
            await asyncio.to_thread(
                subprocess.run,
                ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", src, final],
                check=True,
            )
            await _play_with_viz(lease, final)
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
