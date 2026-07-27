#!/usr/bin/env python3
"""Dashboard backend for the ESP32 voice assistant.

FastAPI + WebSocket event bus. The Mac is the single hub: it talks to the board
(serialized via boardctl), runs the AI pipeline (OpenAI STT/TTS + Claude), and
broadcasts a structured event for every step so the browser shows it all live.

Run:  ./.venv/bin/python dashboard.py      (serves http://127.0.0.1:8000)
"""
import asyncio
import atexit
import audioop
import datetime
import glob
import itertools
import json
import random
import re
import shutil
import socket
import subprocess
import tempfile
import time
import wave
from pathlib import Path
import anthropic
import openai
from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from server import boardctl
from server.config import cfg   # loads .env + config/*.yaml; the single source of truth
from server.paths import ROOT   # repo root — anchors web/, music/, alerts.json
from server import state        # the UI state contract (single source of truth)
from server.state import set_state, set_state_threadsafe
from server import tools as tool_registry   # one tool registry + dispatcher
from server.tools import Tool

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

try:
    from server import music_meta       # ID3/MP4 tag + cover-art reader (title/artist/artwork)
except Exception as _mm:
    music_meta = None
    print("music_meta unavailable, using filenames:", _mm)

try:
    import yt_dlp           # optional: download songs into the library (add_to_library tool)
except Exception as _yd:
    yt_dlp = None
    print("yt-dlp unavailable, add_to_library disabled:", _yd)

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


# ---------- temp audio scratch space ----------
# Every stage writes a UNIQUE filename inside one private directory, then deletes it
# when done. Previously a handful of fixed paths were shared: /api/play_audio converted
# into /tmp/dash_music.wav — the very path the music player loads each track through —
# and both listening paths wrote /tmp/dash_rec.wav, so a dashboard turn overlapping a
# hardware button turn could read audio the other stage was mid-write on.
SCRATCH_DIR = Path(tempfile.mkdtemp(prefix="aria-"))
_scratch_seq = itertools.count()
atexit.register(lambda: shutil.rmtree(SCRATCH_DIR, ignore_errors=True))


def _scratch(name, ext="wav"):
    """A fresh unique path in the private scratch dir, e.g. <tmp>/aria-x/rec-7.wav."""
    return str(SCRATCH_DIR / ("%s-%d.%s" % (name, next(_scratch_seq), ext)))


def _discard(*paths):
    """Delete scratch files once their audio has been played or decoded into memory,
    so a long session can't fill the disk (a 5-minute track is ~10 MB as 16k mono WAV)."""
    for p in paths:
        if p:
            try:
                Path(p).unlink()
            except OSError:
                pass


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
CONNECT_LINE = cfg.server.voice.connect_line
DISCONNECT_LINE = cfg.server.voice.disconnect_line


# The tool list handed to Claude is now tool_registry.schemas() (availability-gated);
# device/music/scheduler/speech tools are registered near the bottom of this file,
# info + web tools register themselves in server/tools/.
history = []          # Claude conversation memory
clients = set()       # connected websockets
# "connected" = session intent: a device has been selected/adopted (the browser handshake,
# /api/select, or _ensure_connected). "online" = last OBSERVED reachability, updated
# whenever we actually talk to the board. They are separate because a user-driven
# disconnect must not be undone by a successful poll, and a board that silently vanishes
# must not keep being reported as available (it used to: "connected" was set True and
# never cleared, so the music/speech tools happily promised playback to a dead board).
# None = not yet known; treated optimistically so the first command is never refused.
active = {"ip": boardctl.HOST, "port": boardctl.PORT, "connected": False, "online": None}


def _device_available():
    """True unless we have positive evidence the board is unreachable."""
    return bool(active.get("connected")) and active.get("online") is not False
# Logical UI state + its whole contract (names, colours, captions, board-forward,
# auto-revert, watchdog limits) live in server/state.py — the single source of truth
# shared with the browser (window.__STATES__) and firmware. Drive it with set_state /
# set_state_threadsafe; read it with state.current()/age()/stuck_limit().
last_status = {}      # most recent board telemetry, replayed to newly-connected clients
last_rtc = {}         # most recent board clock snapshot, likewise replayed
_alerts = {}          # id -> {"id","fire_at","label"}: pending timers/alarms/reminders
_alert_seq = 0
_ALERTS_FILE = ROOT / "alerts.json"  # persist pending alerts so a restart doesn't lose them
_ringing = {}         # aid -> {"stop": asyncio.Event, "label": str}: alerts sounding right now
_alert_ringing = False  # any alert sounding -> a device button press dismisses it (see _button_loop)
MAIN_LOOP = None       # captured on startup so worker threads can schedule alerts
_stop_listen = False   # end the current listening turn early
_interrupt = False     # stop the current playback (hang-up / end call)
_call_active = False   # continuous call loop running
_hangup_requested = False  # end_call tool asked to hang up (after the current reply plays)
_call_task = None
CALL_MAX_EMPTIES = cfg.server.timing.call_max_empties   # silent listens before a call auto-hangs-up
#                        so an abandoned call stops the orb sitting on "Listening" forever
_pending_speech = None # wav queued by the speak_text tool (Gemini multilingual voice)
_dispatching = False   # music/speech currently streaming to the device
# When the SERVER stops a recording (hang up / interrupt) it closes the board's mic
# socket; the firmware can't tell that from a real K2 press, so it latches a phantom
# "k2"/"call". Swallow the first button read for a short grace after such a stop, so the
# button loop doesn't spontaneously start a talk turn / restart the call ("it shows
# speaking even though the device isn't"). Best-effort — the real fix is in firmware.
_swallow_press_until = 0.0
BTN_SWALLOW = cfg.server.timing.btn_swallow   # seconds to swallow one phantom press after a stop
# --- music player (background queue) ---
_music_queue = []      # upcoming tracks: [(path, display_name), ...]
_music_current = None  # (path, name) now playing, or None
_music_history = []    # played tracks, for 'previous'
_music_session = []    # everything queued this session (for repeat/loop when the queue runs dry)
_music_task = None     # the background player asyncio.Task (None/done when stopped)
_music_cmd = None      # one-shot control the player consumes: next/prev/stop/pause/resume
_music_paused = False
_music_shuffle = False
_music_repeat = True   # keep music going when the queue empties (loop playlist / radio); Stop still stops
_music_offset = 0      # resume byte offset into the current track's PCM
_music_total = 1       # total PCM bytes of the current track (progress denominator)
_lock = None           # created lazily on the running loop (py3.9-safe)


def _get_lock():
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def _probe(ip, port, t=3.0, tries=2):
    # weak-signal boards on a WiFi extender can miss the first TCP connect
    # (ARP warmup), so retry once before declaring the device offline.
    for _ in range(tries):
        try:
            s = socket.create_connection((ip, int(port)), timeout=t)
            s.sendall(b"STATUS\n"); s.recv(64); s.close()
            return True
        except Exception:
            time.sleep(0.2)
    return False


async def emit(t, **data):
    msg = json.dumps({"t": t, "ts": round(time.time(), 3), **data})
    for ws in list(clients):
        try:
            await ws.send_text(msg)
        except Exception:
            clients.discard(ws)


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
        raw = await asyncio.to_thread(boardctl.cmd, "STATUS")
        data = json.loads(raw)
        data["connected"] = True
    except Exception:
        data = {"connected": False}
    active["online"] = data["connected"]      # the freshest reachability signal we get
    # Carry the call flag so the dashboard can self-heal a stuck "In call" UI if it
    # ever missed the call=False event (e.g. a device-side hang-up during a WS hiccup).
    # This loop only runs when NOT in a call, so this is always False here — used purely
    # to clear a lingering call UI, never to toggle one mid-call.
    data["call"] = _call_active
    last_status.clear()
    last_status.update(data)
    await emit("status", **data)


async def _emit_rtc():
    try:
        rtc = json.loads(await asyncio.to_thread(boardctl.cmd, "RTC"))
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
            if _call_active:
                await _end_call()
            else:
                await set_state("idle")
        if clients:
            # Heartbeat the true UI state (WS-only, no board round-trip). If a 'state'
            # transition was dropped or delayed by a WiFi hiccup, this re-asserts the
            # real state within a cycle so the caption can't get stuck showing
            # 'listening'/'speaking' when the device isn't. The browser ignores a
            # re-assert of the state it already shows, so there's no flicker.
            await emit("state", state=state.current())
            idle = state.current() == "idle" and not _call_active and not _dispatching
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
_HALLUCINATIONS = {"", "thank you", "thanks", "thank you so much", "thanks for watching",
                   "thank you for watching", "please subscribe", "bye", "you", "so",
                   "subtitles by the amaraorg community", "i m sorry"}


def _transcribe(wav):
    mono = _scratch("in_mono")
    try:
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", wav, mono], check=True)
        # the board mic runs quiet — normalize the level up so Whisper hears it clearly
        _wf = wave.open(mono, "rb"); pcm = _wf.readframes(_wf.getnframes()); _wf.close()
        peak = audioop.max(pcm, 2) or 1
        rms = audioop.rms(pcm, 2)                 # pre-normalization loudness (real speech ~200+)
        if 0 < peak < 22000:
            pcm = audioop.mul(pcm, 2, min(15.0, 22000.0 / peak))
            _wf = wave.open(mono, "wb"); _wf.setnchannels(1); _wf.setsampwidth(2)
            _wf.setframerate(16000); _wf.writeframes(pcm); _wf.close()
        with open(mono, "rb") as f:
            text = oai.audio.transcriptions.create(model=STT_MODEL, file=f, language=STT_LANGUAGE).text.strip()
    finally:
        _discard(mono)
    if (peak < 700 or rms < 90) and _norm(text) in _HALLUCINATIONS:
        return ""                            # near-silent clip + canned phrase = hallucination
    return text


# ---------- local music library (server/musiclib.py) ----------
from server.musiclib import (_display_name, _download_song, _match_track,   # noqa: E402
                             _music_catalog, _norm, _search_music, _search_tracks,
                             _track_index)


# ---- music tool handlers (registered into the tool registry near the bottom) ----
# Each returns a plain string; music is queued and played after the reply, and reports
# device availability so Claude can tell the user honestly.
def _tool_search_music(inp):
    if not _music_catalog():
        return "There's no music on the device yet — drop audio files into the music folder."
    hits = _search_music(inp.get("query", ""))
    if not hits:
        return "No songs match that. Available on the device: " + ", ".join(_search_music("")) + "."
    return "Found %d song(s): %s." % (len(hits), ", ".join(hits))


def _tool_play_music(inp):
    if not _device_available():
        return "The device isn't connected right now, so I can't play it."
    path, names = _match_track(inp.get("track", ""))
    if not names:
        return "There's no music on the device yet — drop audio files into the music folder."
    if path is None:
        return "I couldn't find that song. Available tracks: " + ", ".join(names) + "."
    display = _display_name(path)
    _music_enqueue([(str(path), display)])
    if _music_task is not None and not _music_task.done():
        return f"Added {display} to the queue."
    return f"Playing {display} now."


def _tool_play_playlist(inp):
    global _music_shuffle
    if not _device_available():
        return "The device isn't connected right now, so I can't play it."
    tracks = _search_tracks(inp.get("filter", ""), limit=500)
    if not tracks:
        return "I couldn't find any songs for that. The library has: " + ", ".join(_search_music("")) + "."
    shuffle = bool(inp.get("shuffle"))
    _music_shuffle = shuffle
    _music_enqueue([(str(p), n) for p, n in tracks])
    return "Queued %d songs%s; starting now." % (len(tracks), " on shuffle" if shuffle else "")


def _tool_music_control(inp):
    action = {"previous": "prev", "skip": "next"}.get(inp.get("action", ""), inp.get("action", ""))
    return _music_signal(action)


def _tool_add_to_library(inp):
    q = (inp.get("query", "") or "").strip()
    if not q:
        return "Which song should I add? Give me the title and artist."
    try:
        path = _download_song(q)               # blocking (~10-30s); we're on a worker thread
    except Exception as e:
        return "I couldn't download that one: %s" % str(e)[:160]
    nm = _display_name(path)
    return "Added %s to the library — say 'play %s' to hear it." % (nm, nm)


HOME_TZ = cfg.server.home.tz          # Alex's home timezone


def _system_prompt():
    """SYSTEM plus a live clock line, rebuilt each turn so Claude always knows the current
    local time — needed to reason about 'in a minute', 'an hour from now', alarms, etc."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo(HOME_TZ))
        stamp = now.strftime("%A, %B %d %Y, %I:%M %p").replace(" 0", " ")
        return SYSTEM + (" Right now it is %s in %s (%s); use this as the current "
                         "local time whenever you need to know 'now'." % (stamp, cfg.server.home.city, HOME_TZ))
    except Exception:
        return SYSTEM


def _claude(text):
    """Run Claude with tool-use (client + server tools), returning (reply, delivery_cue).

    Tool rounds run on a local message list; only the clean user text + final reply
    are kept in `history`, so server-tool blocks and tool plumbing don't accumulate."""
    delivery = DEFAULT_DELIVERY
    msgs = history + [{"role": "user", "content": text}]
    reply = "Sorry, I got a little tangled up there."
    tool_ring = False                        # ring goes red while a tool/web-search runs
    try:
        for _round in range(TOOL_ROUNDS):    # bounded tool-use loop
            _ct = time.time()
            resp = claude.messages.create(model=MODEL, max_tokens=MAX_TOKENS, system=_system_prompt(),
                                          messages=msgs, tools=tool_registry.schemas())
            _dbg("[CLAUDE] round %d api=%.1fs stop=%s" % (_round, time.time() - _ct, resp.stop_reason))
            if resp.stop_reason in ("pause_turn", "tool_use") and not tool_ring:
                tool_ring = True             # first tool this turn -> hold the ring red
                set_state_threadsafe("tool")
            if resp.stop_reason == "pause_turn":          # server tool (web search) paused
                msgs.append({"role": "assistant", "content": resp.content})
                continue
            if resp.stop_reason == "tool_use":            # client tools we execute
                _names = [b.name for b in resp.content if b.type == "tool_use"]
                _tt = time.time()
                msgs.append({"role": "assistant", "content": resp.content})
                msgs.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": b.id,
                     "content": tool_registry.dispatch(b.name, b.input or {})}
                    for b in resp.content if b.type == "tool_use"]})
                _dbg("[CLAUDE]   tools=%s exec=%.1fs" % (_names, time.time() - _tt))
                continue
            reply = "".join(b.text for b in resp.content if b.type == "text").strip() or reply
            # The cue marks the start of the spoken reply. After a server tool (web search)
            # the model may emit filler before it, so search anywhere and drop the prefix.
            m = re.search(r"\(\((.{1,60}?)\)\)\s*", reply)
            if m:
                delivery = m.group(1).strip()
                reply = reply[m.end():].strip()
            break
    except anthropic.APIError as e:
        # No/poor uplink (timeout, connection, 5xx). Fail fast with something we can
        # actually speak, and don't persist this dead turn to memory.
        _dbg("[CLAUDE] api error: %r" % e)
        if tool_ring:
            set_state_threadsafe("thinking")
        return ("I can't reach the network right now — please try again in a moment.",
                "apologetic and brief")
    finally:
        if tool_ring:
            set_state_threadsafe("thinking")   # restore 'thinking' after tools finish
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    return reply, delivery


# ---------- device + scheduler tool helpers (handlers registered via the tool registry) ----------
_OFFLINE = "The device isn't reachable right now."


def _board_cmd(line):
    """Send one board command from a tool handler; None if the board didn't answer.

    Records what we just learned about reachability in `active["online"]`, so the tools
    have a truthful answer to "is the device there?" without a separate probe."""
    try:
        resp = boardctl.cmd(line)
    except Exception:
        active["online"] = False
        return None
    active["online"] = True
    return resp


def _emit_soon(t, **data):
    """Fire a WS event from a worker thread (schedules emit() on the main loop)."""
    if MAIN_LOOP is not None:
        try:
            asyncio.run_coroutine_threadsafe(emit(t, **data), MAIN_LOOP)
        except Exception:
            pass


def _clampi(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except Exception:
        return default


def _fmt_dur(secs):
    m, s = divmod(int(round(secs)), 60)
    h, m = divmod(m, 60)
    parts = []
    if h:
        parts.append("%d hour%s" % (h, "" if h == 1 else "s"))
    if m:
        parts.append("%d minute%s" % (m, "" if m == 1 else "s"))
    if s and not h:
        parts.append("%d second%s" % (s, "" if s == 1 else "s"))
    return " ".join(parts) or "0 seconds"


def _clock_delay(hhmm):
    """Seconds until the next occurrence of a clock time (home tz), or None."""
    if not hhmm:
        return None
    m = re.match(r"^\s*(\d{1,2})[:.h ]?(\d{2})?\s*(am|pm)?\s*$", str(hhmm).strip(), re.I)
    if not m:
        return None
    hh, mm, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "pm" and hh < 12:
        hh += 12
    if ap == "am" and hh == 12:
        hh = 0
    if hh > 23 or mm > 59:
        return None
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo(HOME_TZ))
    except Exception:
        return None
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return (target - now).total_seconds()


def _save_alerts():
    """Persist pending alerts (fire_at is absolute epoch time, so it survives a restart)."""
    try:
        _ALERTS_FILE.write_text(json.dumps({"seq": _alert_seq, "alerts": list(_alerts.values())}))
    except Exception:
        pass


def _load_alerts():
    """On startup, reload pending timers/alarms/reminders and re-arm the ones still in the
    future; anything already past fires ~immediately. Called once MAIN_LOOP is running."""
    global _alert_seq
    try:
        data = json.loads(_ALERTS_FILE.read_text())
    except Exception:
        return
    _alert_seq = max(_alert_seq, int(data.get("seq", 0)))
    now = time.time()
    for a in data.get("alerts", []):
        try:
            aid, fire_at, label = int(a["id"]), float(a["fire_at"]), a["label"]
        except Exception:
            continue
        _alerts[aid] = {"id": aid, "fire_at": fire_at, "label": label}
        asyncio.create_task(_run_alert(aid, max(1.0, fire_at - now)))
    _save_alerts()


ALERT_PINGS = cfg.server.timing.alert_pings   # gentle attention pings when a timer fires
ALERT_GAP = cfg.server.timing.alert_gap       # seconds between pings; self-stops after the last


def _alerts_payload():
    """A JSON-safe snapshot of everything pending or sounding, for the dashboard panel.
    Countdowns tick client-side from fire_at, so we only push this list when it changes."""
    now = time.time()
    items = [{"id": a["id"], "label": a["label"], "fire_at": round(a["fire_at"], 1),
              "remaining": max(0, round(a["fire_at"] - now)), "ringing": False}
             for a in sorted(_alerts.values(), key=lambda a: a["fire_at"])]
    for aid, r in _ringing.items():
        items.append({"id": aid, "label": r["label"], "fire_at": round(now, 1),
                      "remaining": 0, "ringing": True})
    return items


async def _emit_alerts():
    await emit("alerts", items=_alerts_payload())


def _emit_alerts_soon():
    """Push the alerts list from a worker thread (tool handlers run off the loop)."""
    _emit_soon("alerts", items=_alerts_payload())


def _dismiss_ringing(which=None):
    """Silence a sounding alert (or all of them). Sets each alert's stop Event so its
    _run_alert loop wakes and stops, and trips _interrupt so an announcement that's
    mid-playback cuts off at once (Stop feels instant). Must be called on the main loop."""
    global _interrupt
    n = 0
    for aid, r in list(_ringing.items()):
        if (which is None or aid == which) and not r["stop"].is_set():
            r["stop"].set()
            n += 1
    if n:
        _interrupt = True
    return n


def _schedule(delay, label):
    """Register a pending alert and arm its firing coroutine on the main loop."""
    global _alert_seq
    if MAIN_LOOP is None or not delay:
        return None
    delay = max(1, int(delay))
    _alert_seq += 1
    aid = _alert_seq
    _alerts[aid] = {"id": aid, "fire_at": time.time() + delay, "label": label}
    _save_alerts()
    asyncio.run_coroutine_threadsafe(_run_alert(aid, delay), MAIN_LOOP)
    _emit_alerts_soon()                          # refresh the dashboard timer panel live
    return aid


async def _run_alert(aid, delay):
    """Wait for the timer, then sound a GENTLE, self-limiting alert: a soft two-note chime
    plus a single spoken announcement, followed by a couple of quiet reminder chimes spaced
    ~18s apart — then it stops on its own (never escalates, never rings forever). Dismiss it
    at any time (any button on the device, or Stop on the dashboard) and it goes quiet at
    once. Each ping is serialized on _lock so it can't interleave with a reply or a call."""
    global _interrupt, _alert_ringing
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    a = _alerts.pop(aid, None)
    if a is None:
        return                                   # cancelled while waiting
    _save_alerts()                               # it fired — drop it from the persisted set
    label = a["label"]
    stop = asyncio.Event()
    _ringing[aid] = {"stop": stop, "label": label}
    _alert_ringing = True
    await _emit_alerts()                          # dashboard shows it as "ringing" with a Stop button
    try:
        for i in range(ALERT_PINGS):
            if stop.is_set():
                break
            async with _get_lock():
                if stop.is_set():
                    break
                _interrupt = False
                await emit("info", msg="⏰ %s" % label)
                await set_state("speaking")
                try:
                    for hz, ms in [(880, 170), (1175, 230)]:      # soft, friendly two-note chime
                        await asyncio.to_thread(boardctl.cmd, "TONE %d %d" % (hz, ms))
                    if i == 0:                                    # announce once, calmly
                        await _speak(label, "warm and gentle, not urgent")
                except Exception as e:
                    await emit("error", msg="alert: %s" % e)
                await set_state("idle")
            if i < ALERT_PINGS - 1:                               # wait, but wake early on dismiss
                try:
                    await asyncio.wait_for(stop.wait(), timeout=ALERT_GAP)
                except asyncio.TimeoutError:
                    pass
    finally:
        _ringing.pop(aid, None)
        _alert_ringing = bool(_ringing)
        await _emit_alerts()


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
    global _hangup_requested
    if not _call_active:
        return "There's no active call right now, so there's nothing to hang up."
    _hangup_requested = True    # the call loop ends after this reply is spoken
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
    if _dispatching or _music_queue or _pending_speech:
        return "The device is busy playing something — try again in a moment."
    try:
        raw = gemini_tts.synthesize(text, voice=inp.get("voice"), style=inp.get("style"))
        final = _scratch("speak")
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", raw, final],
                       check=True)
        _queue_speech(final)        # _play_pending_speech plays it, then discards it
        return "Ready — I'll say that on the speaker right after this."
    except Exception as e:
        return "Sorry, I couldn't generate that voice clip (%s)." % e


def _tool_set_timer(inp):
    secs = _clampi(inp.get("seconds"), 0, 86400, 0) + _clampi(inp.get("minutes"), 0, 1440, 0) * 60
    if secs <= 0:
        return "How long should the timer run?"
    label = (inp.get("label") or "").strip()
    msg = "%s timer is done." % label if label else "Your timer is done."
    return "Timer set for %s." % _fmt_dur(secs) if _schedule(secs, msg) else _OFFLINE


def _tool_set_alarm(inp):
    delay = _clock_delay(inp.get("at"))
    if not delay:
        return "What time should the alarm go off? Give a time like 7:30."
    label = (inp.get("label") or "").strip()
    msg = "%s." % label if label else "Your alarm is going off."
    return ("Alarm set for %s, %s from now." % (inp.get("at"), _fmt_dur(delay))
            if _schedule(delay, msg) else _OFFLINE)


def _tool_set_reminder(inp):
    text = (inp.get("text") or "").strip()
    if not text:
        return "What should I remind you about?"
    if inp.get("at"):
        delay, when = _clock_delay(inp.get("at")), "at %s" % inp.get("at")
    elif inp.get("in_minutes") is not None:
        delay = _clampi(inp.get("in_minutes"), 0, 10080, 0) * 60
        when = "in %s" % _fmt_dur(delay) if delay else None
    else:
        delay, when = None, None
    if not delay:
        return "When should I remind you — in how many minutes, or at what time?"
    return ("Okay, I'll remind you %s: %s" % (when, text)
            if _schedule(delay, "Reminder: %s" % text) else _OFFLINE)


def _tool_list_alerts(inp):
    if not _alerts:
        return "You have no timers, alarms, or reminders set."
    now = time.time()
    items = sorted(_alerts.values(), key=lambda a: a["fire_at"])
    return "Pending: " + "; ".join(
        "number %d, %s, in %s" % (a["id"], a["label"], _fmt_dur(max(0, a["fire_at"] - now)))
        for a in items) + "."


def _tool_cancel_alert(inp):
    which = str(inp.get("which") or "").strip().lower()
    if which in ("all", "everything", ""):
        n = len(_alerts) + len(_ringing)
        _alerts.clear()
        if _ringing and MAIN_LOOP is not None:
            MAIN_LOOP.call_soon_threadsafe(_dismiss_ringing)   # silence anything sounding
        _save_alerts()
        _emit_alerts_soon()
        return "Cancelled all %d." % n if n else "There's nothing to cancel."
    try:
        if _alerts.pop(int(which.lstrip("#")), None):
            _save_alerts()
            _emit_alerts_soon()
            return "Cancelled that one."
    except ValueError:
        pass
    for aid, a in list(_alerts.items()):
        if which in a["label"].lower():
            _alerts.pop(aid)
            _save_alerts()
            _emit_alerts_soon()
            return "Cancelled that one."
    return "I couldn't find that timer or alarm."


# ---- register every tool as a {definition, description, handler} unit ----
# (info + web tools register themselves in server/tools/; these need the board +
# event-loop state that lives here, so they register from the app.)
_DEV = {t["name"]: t for t in DEVICE_TOOLS}
tool_registry.register(Tool("search_music_library", SEARCH_MUSIC_TOOL, _tool_search_music))
tool_registry.register(Tool("play_music", PLAY_MUSIC_TOOL, _tool_play_music))
tool_registry.register(Tool("play_playlist", PLAY_PLAYLIST_TOOL, _tool_play_playlist))
tool_registry.register(Tool("music_control", MUSIC_CONTROL_TOOL, _tool_music_control))
tool_registry.register(Tool("add_to_library", ADD_MUSIC_TOOL, _tool_add_to_library,
                            available=lambda: yt_dlp is not None,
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


def _tts_wav(text, instructions=None, slot=""):
    """Generate speech and return a 16 kHz mono WAV path (no playback). `slot` gives the
    temp files a unique suffix so a prefetched next sentence never clobbers the one
    currently playing (used by _speak_streaming)."""
    raw, final = _scratch("tts%s" % slot), _scratch("speech%s" % slot)
    instr = "Speak in a %s tone — natural, human and conversational." % (instructions or DEFAULT_DELIVERY)
    try:
        with oai.audio.speech.with_streaming_response.create(
            model=TTS_MODEL, voice=VOICE, input=text,
            instructions=instr, response_format="wav") as r:
            r.stream_to_file(raw)
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", raw, final], check=True)
    finally:
        _discard(raw)          # the caller plays `final`, then discards it
    return final


_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+")


def _split_sentences(text):
    """Split a spoken reply into sentence-ish chunks for streaming TTS. Tiny fragments
    are merged into the previous chunk so we never generate a choppy one-word clip."""
    text = (text or "").strip()
    parts = [p.strip() for p in _SENT_SPLIT.split(text) if p.strip()]
    chunks = []
    for p in parts:
        if chunks and len(chunks[-1]) < 40:      # glue short fragments onto the previous
            chunks[-1] = (chunks[-1] + " " + p).strip()
        else:
            chunks.append(p)
    return chunks or ([text] if text else [])


async def _speak_streaming(text, delivery=None):
    """Speak the first sentence the moment its audio is ready, while the rest of the reply
    is still being generated — so time-to-first-word is ~one short TTS call instead of the
    whole reply. Uses just two clips (head + remainder): the board pre-buffers ~0.4s per
    playback, so more splits would put an audible gap before every sentence. Honours
    _interrupt (barge-in / hang-up) between the two clips. Single _speak if nothing to split."""
    chunks = _split_sentences(text)
    if len(chunks) <= 1:
        await _speak(text, delivery)
        return
    head, tail = chunks[0], " ".join(chunks[1:])
    _t = time.time()
    tail_task = asyncio.create_task(asyncio.to_thread(_tts_wav, tail, delivery, "_1"))
    head_wav = await asyncio.to_thread(_tts_wav, head, delivery, "_0")   # generated alongside tail
    _dbg("[TIMING] tts first-sentence=%.1fs" % (time.time() - _t))
    await set_state("speaking")             # first clip is ready — the device speaks NOW
    try:
        await _play_with_viz(head_wav)       # first words out fast; the rest keeps generating
    finally:
        _discard(head_wav)
    if _interrupt:
        # asyncio.to_thread can't truly abort the in-flight TTS call, so let it finish in
        # the background and discard its clip. Cancelling only detaches the future — the
        # thread still writes the file, which would then leak.
        tail_task.add_done_callback(
            lambda t: _discard(None if t.cancelled() or t.exception() else t.result()))
        return
    tail_wav = await tail_task
    try:
        await _play_with_viz(tail_wav)
    finally:
        _discard(tail_wav)


def _wav_levels(path, fps=30, punch=False):
    """Real loudness envelope of a WAV as a list of 0..1 values, `fps` per second.

    Used to drive the on-screen visualiser in step with playback. The physical
    ring reacts on-board from the same samples; this is the browser mirror.

    punch=True → a transient/beat-emphasis envelope for MUSIC: music RMS is nearly
    constant (heavily compressed), so a plain envelope leaves the orb sitting still.
    We track a slow loudness floor and spike on the energy *above* it, so the orb
    pumps on kicks/snares and eases off between them — it dances with the track.
    """
    w = wave.open(path, "rb")
    sw, ch, fr = w.getsampwidth(), w.getnchannels(), w.getframerate()
    data = w.readframes(w.getnframes())
    w.close()
    if ch == 2:
        data = audioop.tomono(data, sw, 0.5, 0.5)
    if sw != 2:
        data = audioop.lin2lin(data, sw, 2)
    step = max(1, fr // fps) * 2                 # bytes per frame (16-bit mono)
    levels = [audioop.rms(data[i:i + step], 2) for i in range(0, len(data), step)]
    if not levels:
        return [0.0]
    mx = max(levels) or 1
    norm = [v / mx for v in levels]
    if punch:
        out, base = [], 0.0
        for v in norm:
            base += (v - base) * 0.12            # slow-moving loudness floor
            beat = v - base                      # energy above the floor = a hit
            out.append(min(1.0, 0.22 * v + 2.4 * max(0.0, beat)))
        return out
    return [min(1.0, v ** 0.7) for v in norm]    # speech: punchy low end (unchanged)


async def _play_with_viz(wav, fps=30, punch=False):
    """Play a WAV on the board while streaming its live loudness to the browser.
    Interruptible: when `_interrupt` goes true we stop the viz and stop feeding
    the board (which then drains its buffer and falls silent) — for hang-up.
    punch=True uses a beat-emphasis envelope (music); default is speech."""
    levels = await asyncio.to_thread(_wav_levels, wav, fps, punch)
    play_task = asyncio.create_task(asyncio.to_thread(boardctl.play_wav, wav, lambda: _interrupt))
    dt = 1.0 / fps
    for lv in levels:
        if _interrupt:
            break
        await emit("level", v=round(lv, 3))
        await asyncio.sleep(dt)
    await emit("level", v=0)
    try:
        await play_task
    except Exception as e:
        await emit("error", msg="play: %s" % e)


async def _speak(text, delivery=None):
    _t = time.time()
    wav = await asyncio.to_thread(_tts_wav, text, delivery)
    _dbg("[TIMING] tts+afconvert=%.1fs" % (time.time() - _t)); _t = time.time()
    await set_state("speaking")             # audio is ready — the device speaks NOW
    try:
        await _play_with_viz(wav)
    finally:
        _discard(wav)
    _dbg("[TIMING] play=%.1fs" % (time.time() - _t))


def _queue_speech(path):
    global _pending_speech
    _pending_speech = path


async def _play_pending_speech():
    """If the speak_text tool queued a Gemini voice clip, play it after the reply."""
    global _pending_speech, _dispatching, _interrupt
    if not _pending_speech:
        return
    path, _pending_speech = _pending_speech, None
    _dispatching = True
    _interrupt = False
    try:
        await emit("info", msg="🗣 multilingual voice")
        await set_state("speaking")
        await _play_with_viz(path)
    except Exception as e:
        await emit("error", msg="speak_text: %s" % e)
    finally:
        _discard(path)
        _dispatching = False
        await set_state("idle")


# ---------- music player: a background queue with live controls ----------
# The board is half-duplex (one I2S bus), so music runs as a foreground activity: while
# _dispatching is set, _status_loop and _button_loop stand down and the player owns the
# device. Controls (next/prev/pause/resume/stop/shuffle) arrive as one-shot _music_cmd
# values — from the dashboard buttons/API or the music_control tool — and are consumed by
# the player between chunks. On-device K2 during music closes the socket (barge-in) → we
# stop the music so the button loop can pick up the press as a talk turn.
def _music_state():
    artist = title = None
    art = False
    if _music_current and music_meta is not None:
        try:
            m = music_meta.read(_music_current[0])
            artist, title, art = m["artist"], m["title"], m["has_art"]
        except Exception:
            pass
    return {"track": _music_current[1] if _music_current else None,
            "artist": artist, "title": title, "art": bool(art),
            "queue": [n for _, n in _music_queue],
            "paused": _music_paused, "shuffle": _music_shuffle, "repeat": _music_repeat,
            "pos": _music_offset, "total": _music_total}


def _normalize_pcm(pcm):
    """Even out track-to-track loudness: scale toward a target RMS, but never clip.

    This normalises in BOTH directions — a hot master is turned DOWN toward the target,
    not passed through — with the gain clamped to 0.7x..4.0x so nothing is crushed or
    boosted into noise. Cheap peak/RMS pass in C (audioop)."""
    try:
        rms = audioop.rms(pcm, 2) or 1
        peak = audioop.max(pcm, 2) or 1
        gain = min(6500.0 / rms, 32000.0 / peak)      # hit target loudness, but cap below clipping
        gain = max(0.7, min(4.0, gain))               # don't wildly boost noise or crush hot tracks
        if abs(gain - 1.0) > 0.05:
            return audioop.mul(pcm, 2, gain)
    except Exception:
        pass
    return pcm


async def _emit_nowplaying():
    await emit("nowplaying", **_music_state())


def _music_enqueue(items):
    """Append [(path, name), …] to the queue (mutates in place). Returns count added.
    Also recorded in the session so repeat/loop can refill the queue when it runs dry."""
    _music_queue.extend(items)
    _music_session.extend(items)
    return len(items)


def _music_start():
    """Ensure the background player task is running (call from the event loop)."""
    global _music_task, _dispatching
    if _music_task is None or _music_task.done():
        _dispatching = True         # claim the board now so the button/status loops stand down
        _music_task = asyncio.create_task(_music_player())


def _music_pop():
    """Take the next track (random if shuffle), recording the last one in history."""
    global _music_current
    if _music_current is not None:
        _music_history.append(_music_current)
        del _music_history[:-50]
    if not _music_queue:
        return None
    i = random.randrange(len(_music_queue)) if _music_shuffle else 0
    return _music_queue.pop(i)


def _random_other_track(exclude=None):
    """A random library track other than `exclude` (a path)."""
    pool = [(str(p), n) for p, n, _ in _track_index() if str(p) != str(exclude)]
    return random.choice(pool) if pool else None


def _replenish(exclude=None):
    """Keep music going when the queue runs dry (repeat on): loop the session/playlist if it
    had more than one track, otherwise pull another library track (radio). No-op if repeat is
    off, so playback then ends naturally. Returns True if it queued something."""
    if not _music_repeat:
        return False
    before = len(_music_queue)
    if len(_music_session) > 1:
        _music_queue.extend(_music_session)        # loop the playlist (shuffle handled at pop)
    else:
        extra = _random_other_track(exclude=exclude)
        if extra:
            _music_queue.append(extra)
    return len(_music_queue) > before


def _music_signal(action):
    """Queue a one-shot control for the player; return a short spoken-friendly string."""
    global _music_cmd, _music_shuffle, _music_repeat
    if action == "shuffle":
        _music_shuffle = not _music_shuffle
        return "Shuffle turned %s." % ("on" if _music_shuffle else "off")
    if action == "repeat":
        _music_repeat = not _music_repeat
        return "Continuous play turned %s." % ("on" if _music_repeat else "off")
    if _music_task is None or _music_task.done():
        return "There's no music playing right now."
    if action == "pause" and _music_paused:
        return "It's already paused."
    if action == "resume" and not _music_paused:
        return "It's already playing."
    if action not in ("next", "prev", "stop", "pause", "resume"):
        return "I can skip, go back, pause, resume, stop, shuffle, or toggle continuous play."
    _music_cmd = action
    return {"next": "Skipping ahead.", "prev": "Going back a track.", "stop": "Stopped the music.",
            "pause": "Paused.", "resume": "Resumed."}[action]


async def _play_track(pcm, levels):
    """Stream one track with viz, honouring pause/resume/next/prev/stop. Returns the
    outcome: 'end' (finished), 'next', 'prev', or 'stop'."""
    global _music_cmd, _music_paused, _music_offset, _dispatching
    fps = 30; dt = 1.0 / fps
    n = max(1, len(pcm))
    _music_offset = 0
    while _music_offset < len(pcm):
        box = {"off": _music_offset, "stop": False}
        play_task = asyncio.create_task(asyncio.to_thread(
            boardctl.stream_pcm, pcm, _music_offset,
            lambda: box["stop"], lambda i: box.__setitem__("off", i)))
        last_prog = 0.0
        while not play_task.done():
            if _music_cmd in ("next", "prev", "stop", "pause") or _interrupt:
                box["stop"] = True
                break
            _music_offset = box["off"]                     # keep the live position visible to
            #                                                _music_state() so a refreshed tab / API
            #                                                reader gets the true pos, not a stale 0
            li = min(len(levels) - 1, int(box["off"] / n * len(levels)))
            await emit("level", v=round(levels[li], 3))
            now = time.time()
            if now - last_prog > 0.25:                     # throttle the progress bar
                await emit("nowprogress", pos=box["off"], total=len(pcm))
                last_prog = now
            await asyncio.sleep(dt)
        await play_task
        _music_offset = box["off"]
        await emit("level", v=0)
        cmd, _music_cmd = _music_cmd, None
        if _interrupt:
            return "stop"
        if cmd is None:
            # streamer returned on its own: finished, or the board closed early
            # (on-device K2 barge-in) — stop in the latter case so the user can talk.
            return "end" if box["off"] >= len(pcm) else "stop"
        if cmd == "pause":
            _music_paused = True
            # Paused = the board is FREE (we're not streaming). Release the dispatch
            # claim so the button + status loops resume and you can talk to the device
            # while paused — previously pause kept _dispatching=True and the device was
            # unusable until you fully Stopped the music.
            _dispatching = False
            await set_state("idle")
            await _emit_nowplaying()
            while _music_paused and _music_cmd is None and not _interrupt:
                await asyncio.sleep(0.1)
            resume_cmd, _music_cmd = _music_cmd, None
            if _interrupt:
                _music_paused = False
                return "stop"
            if resume_cmd in ("next", "prev", "stop"):
                _music_paused = False
                return resume_cmd
            # Resuming: a talk turn or call may have grabbed the board while we were
            # paused. Wait for it to finish before re-claiming, so music doesn't stream
            # on top of speech (half-duplex — one I2S bus).
            while (state.current() != "idle" or _call_active) and not _interrupt:
                await asyncio.sleep(0.1)
            _music_paused = False
            if _interrupt:
                return "stop"
            _dispatching = True                            # re-claim the board for streaming
            await set_state("music")                       # resume from _music_offset
            await _emit_nowplaying()
            continue
        return cmd                                         # next / prev / stop
    return "end"


async def _music_player():
    """Play through the queue, auto-advancing, until it's empty or stopped."""
    global _music_current, _music_task, _music_paused, _music_offset, _music_total
    global _dispatching, _interrupt
    _dispatching = True
    _interrupt = False
    try:
        while True:
            nxt = _music_pop()
            if nxt is None:
                break
            _music_current = nxt
            path, name = nxt
            # Decode into memory, then drop the scratch WAV immediately: playback streams
            # from `pcm`, so the file only needs to exist for this load. (It used to be one
            # shared path that /api/play_audio also wrote, which could swap a track's audio
            # between the decode and the levels pass.)
            wav = _scratch("music")
            try:
                await asyncio.to_thread(subprocess.run,
                    ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", path, wav],
                    check=True)
                pcm = await asyncio.to_thread(boardctl._wav_pcm, wav)
                pcm = await asyncio.to_thread(_normalize_pcm, pcm)   # even out volume between tracks
                levels = await asyncio.to_thread(_wav_levels, wav, 30, True)
            except Exception as e:
                await emit("error", msg="music: %s" % e)
                continue
            finally:
                _discard(wav)
            _music_total = max(1, len(pcm))
            await emit("info", msg="♪ playing %s" % name)
            await _emit_nowplaying()
            await set_state("music")          # its own state — not "speaking" (that's Aria talking)
            outcome = await _play_track(pcm, levels)
            if outcome == "stop":
                _music_queue.clear()
                break
            if outcome == "prev":                          # replay the track before this one
                prev = _music_history.pop() if _music_history else None
                _music_queue[:0] = ([prev] if prev else []) + [(path, name)]
            elif not _music_queue:
                # queue ran dry (natural end or an explicit skip). Keep the music going when
                # repeat is on — loop the playlist, or roll into another library track for a
                # single song. If repeat is off (or nothing else exists) the loop pops None
                # next and playback ends. This is what makes it feel like a real speaker.
                _replenish(exclude=path)
    finally:
        _music_current = None
        _music_task = None
        _music_paused = False
        _music_offset = 0
        _music_total = 1
        _music_session.clear()          # fresh session next time playback starts
        _dispatching = False
        await _emit_nowplaying()
        await set_state("idle")


async def _respond(text):
    """One assistant turn: Claude(+tools) → adaptive speech → any queued music.
    Guarded by a single lock so a typed message can't interleave with the call
    loop and corrupt the conversation history."""
    global _interrupt
    async with _get_lock():
        _interrupt = False
        _t = time.time()
        reply, delivery = await asyncio.to_thread(_claude, text)
        _dbg("[TIMING] claude(+tools)=%.1fs reply_len=%d" % (time.time() - _t, len(reply)))
        await emit("reply", text=reply)
        # Stay in "thinking" while the reply's TTS is still generating — the device is
        # silent then. _speak_streaming / _speak flip to "speaking" the moment audio
        # actually starts on the board, so the caption matches what the device is doing.
        try:
            await _speak_streaming(reply, delivery)
        except Exception as e:
            await emit("error", msg="speak: %s" % e)
        await _play_pending_speech()
        if _music_queue and (_music_task is None or _music_task.done()):
            _music_start()          # play tracks the music tools queued, after the spoken reply
    return reply


# ---------- routes ----------
@app.on_event("startup")
async def _capture_loop():
    global MAIN_LOOP
    MAIN_LOOP = asyncio.get_running_loop()
    state.configure(emit, MAIN_LOOP, _board_cmd)   # wire the state contract to the WS + board
    _load_alerts()                       # re-arm timers/alarms/reminders that outlived a restart
    asyncio.create_task(_status_loop())
    asyncio.create_task(_button_loop())


@app.get("/")
async def index():
    # The one dashboard — the "living orb" UI (web/index.html + web/assets/*),
    # served fresh per request so HTML/CSS/JS edits need only a browser refresh.
    # We inject window.__STATES__ (the state contract) so the UI's captions, colours,
    # and animation come from the single source of truth (server/state.py).
    html = (ROOT / "web" / "index.html").read_text()
    inject = "<script>window.__STATES__=%s;</script>" % json.dumps(state.contract())
    return HTMLResponse(html.replace("</head>", inject + "</head>", 1))


@app.get("/api/states")
async def api_states():
    """The UI state contract (single source of truth) — for tooling / the states lint."""
    return state.contract()


@app.get("/api/alerts")
async def api_alerts():
    """Pending + sounding timers/alarms/reminders for the dashboard panel."""
    return {"items": _alerts_payload()}


@app.post("/api/alerts/dismiss")
async def api_alerts_dismiss():
    """Silence every currently-sounding alert."""
    return {"dismissed": _dismiss_ringing()}


@app.post("/api/alerts/snooze")
async def api_alerts_snooze(minutes: int = Body(5, embed=True)):
    """Silence what's sounding and re-arm each one N minutes later (default 5)."""
    mins = _clampi(minutes, 1, 180, 5)
    labels = [r["label"] for r in _ringing.values()]
    _dismiss_ringing()
    for lbl in labels:
        _schedule(mins * 60, lbl)
    return {"snoozed": len(labels), "minutes": mins}


@app.post("/api/alerts/{aid}/cancel")
async def api_alert_cancel(aid: int):
    """Cancel one pending timer, or silence it if it's already sounding."""
    if aid in _ringing:
        _dismiss_ringing(aid)
        return {"ok": True}
    if _alerts.pop(aid, None) is not None:
        _save_alerts()
        await _emit_alerts()
        return {"ok": True}
    return {"ok": False}


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    clients.add(ws)
    await ws.send_text(json.dumps({"t": "info", "ts": time.time(), "msg": "connected to dashboard"}))
    # Replay the current UI state + call flag so a reconnect (or a tab reopened after a
    # WiFi drop) shows the real state immediately instead of defaulting to idle.
    await ws.send_text(json.dumps({"t": "state", "ts": time.time(), "state": state.current()}))
    if _call_active:
        await ws.send_text(json.dumps({"t": "call", "ts": time.time(), "active": True}))
    # Replay the latest telemetry so a freshly opened tab fills its tiles at once
    # instead of waiting for the next poll cycle.
    if last_status:
        await ws.send_text(json.dumps({"t": "status", "ts": time.time(), **last_status}))
    if last_rtc:
        await ws.send_text(json.dumps({"t": "rtc", "ts": time.time(), **last_rtc}))
    if _alerts or _ringing:                      # fill the timer panel right away
        await ws.send_text(json.dumps({"t": "alerts", "ts": time.time(), "items": _alerts_payload()}))
    _ms = _music_state()                         # replay now-playing so a tab refreshed mid-track
    if _ms.get("track"):                         # re-shows the media card instead of hiding it
        await ws.send_text(json.dumps({"t": "nowplaying", "ts": time.time(), **_ms}))
        await ws.send_text(json.dumps({"t": "nowprogress", "ts": time.time(),
                                       "pos": _ms["pos"], "total": _ms["total"]}))
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        clients.discard(ws)


@app.get("/api/board/{what}")
async def board_read(what):
    op = {"status": "STATUS", "scan": "SCAN", "rtc": "RTC"}.get(what)
    if not op:
        return JSONResponse({"error": "unknown"}, status_code=404)
    if _dispatching:
        # Half-duplex: music/speech owns the board right now. Don't block on the lock for
        # ~20s and time out — say so, so the UI shows "busy" instead of a fake failure.
        return JSONResponse({"busy": True, "error": "device is playing — telemetry paused"}, status_code=503)
    try:
        raw = await asyncio.to_thread(boardctl.cmd, op)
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
    if _dispatching:
        return JSONResponse({"ok": False, "busy": True,
                             "error": "device is playing — controls paused "
                                      "(K1/K3 adjust volume on the device)"},
                            status_code=503)
    try:
        await asyncio.to_thread(boardctl.cmd, line)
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
    global _interrupt
    _interrupt = False
    await set_state("speaking")
    await emit("info", msg="speaking: %s" % text)
    try:
        await _speak(text)
    except Exception as e:
        await emit("error", msg="speak: %s" % e)
    await set_state("idle")
    return {"ok": True}


@app.post("/api/ask")
async def api_ask(text: str = Body(..., embed=True)):
    await emit("you", text=text)
    await set_state("thinking")
    reply = await _respond(text)
    await set_state("idle")
    return {"reply": reply}


SILENCE_MS = 1300     # trailing silence before we decide you've finished (tunable)


async def _listen_once():
    """One VAD listening turn; streams live mic loudness. Returns transcript or ''."""
    global _stop_listen
    _stop_listen = False
    in_call = _call_active
    await set_state("listening")
    loop = asyncio.get_running_loop()

    def on_level(v):
        try:
            asyncio.run_coroutine_threadsafe(emit("level", v=round(v, 3)), loop)
        except Exception:
            pass

    # stop early if the user taps stop, or (in a call) if the call was hung up
    def should_stop():
        return _stop_listen or (in_call and not _call_active)

    # Primary: Gemini Live "ears" — speech-aware VAD + transcription in one, so
    # noise doesn't trigger it and it returns the text directly (no Whisper).
    # In a call, pass the device hang-up fast-path and suppress the per-turn 'go' beep.
    if gemini_ears is not None:
        try:
            text = await gemini_ears.listen(loop, on_level=on_level, should_stop=should_stop,
                                            max_secs=15, silence_ms=700,
                                            hangup_check=(_device_hangup_check if in_call else None),
                                            beep=not in_call)
            await emit("level", v=0)
            if not text:
                return ""
            await set_state("thinking")
            return text
        except Exception as e:
            await emit("error", msg="gemini ears failed (%s) — using fallback VAD" % e)

    # Fallback: on-board energy VAD + OpenAI Whisper.
    wav = _scratch("rec_vad")
    try:
        res = await asyncio.to_thread(boardctl.rec_wav_vad, wav, 15, SILENCE_MS, 6000,
                                      on_level, should_stop, not in_call)
        await emit("level", v=0)
        if not res.get("heard"):
            return ""
        await set_state("thinking")
        text = await asyncio.to_thread(_transcribe, wav)
    finally:
        _discard(wav)
    return text or ""


@app.post("/api/stop_listening")
async def api_stop_listening():
    global _stop_listen
    _stop_listen = True
    return {"ok": True}


@app.post("/api/converse")
async def api_converse():
    """Single voice turn (kept for one-shot use; the orb uses call mode)."""
    text = await _listen_once()
    if not text:
        await emit("you", text="(didn’t catch anything — tap and try again)")
        await set_state("idle")
        return {"text": "", "reply": ""}
    await emit("you", text=text)
    reply = await _respond(text)
    await set_state("idle")
    return {"text": text, "reply": reply}


async def _call_loop():
    """Continuous hands-free call: listen → reply → listen … until hung up."""
    global _call_active, _hangup_requested, _swallow_press_until
    await emit("info", msg="📞 call started — just talk; hold the talk button to hang up")
    empties = 0
    while _call_active and not _hangup_requested:
        try:
            text = await _listen_once()
            if not _call_active:                       # device hold already tore it down (fast-path)
                break
            if await _call_hangup_pending():           # K2-hold latched a hang-up between turns
                await _end_call(); break
            if not text:
                empties += 1
                await set_state("idle")
                if empties >= CALL_MAX_EMPTIES:
                    # Nobody's talking — end the call so the orb doesn't sit on "Listening"
                    # forever (an abandoned call was the "it's always Listening" report).
                    await emit("info", msg="📞 no answer — ending the call")
                    await _end_call(); break
                if empties == 1:
                    await emit("info", msg="still listening — say something, or hold talk to hang up")
                await asyncio.sleep(0.25)
                continue
            empties = 0
            await emit("you", text=text)
            await _respond(text)     # Claude may call end_call here -> _hangup_requested
            if not _call_active or _hangup_requested:
                break
            if await _call_hangup_pending():
                await _end_call(); break
        except Exception as e:
            await emit("error", msg="call: %s" % e)
        if _call_active:
            await set_state("idle")
    _call_active = False
    _hangup_requested = False
    # Swallow the phantom K2/call latch the firmware leaves when we close the mic
    # socket, so the button loop doesn't auto-restart a turn/call after we hang up.
    _swallow_press_until = time.time() + BTN_SWALLOW
    # Reset the orb/caption + device ring and drop the call badge FIRST, so the UI
    # returns to rest instantly — the confirmation tone below can block for seconds
    # if the board is slow/unreachable, and we don't want the pill stuck until then.
    await set_state("idle")
    await emit("call", active=False)
    try:
        await asyncio.to_thread(boardctl.cmd, "TONE 520 120")   # audible hang-up confirmation
    except Exception:
        pass
    await emit("info", msg="📞 call ended")


# ---------- hardware buttons (press-to-talk) ----------
# The board latches presses locally; we poll BTNGET while idle. K2/BOOT start a voice
# turn (listen -> reply); K1/K3 nudge volume (applied on-board). This is what makes it
# usable with no laptop interaction: press and talk.


async def _listen_fast():
    """Press-to-talk listen: board energy-VAD + Whisper. Starts capturing almost
    instantly with green reactive waves — no cloud-session setup lag (that lag made
    button turns miss the first words). The press is the start signal, so we don't
    need Gemini's noise-robust VAD here."""
    global _stop_listen
    _stop_listen = False
    await set_state("listening")
    loop = asyncio.get_running_loop()

    def on_level(v):
        try:
            asyncio.run_coroutine_threadsafe(emit("level", v=round(v, 3)), loop)
        except Exception:
            pass

    wav = _scratch("rec_ptt")
    try:
        res = await asyncio.to_thread(boardctl.rec_ptt, wav, 15, 1200, on_level, lambda: _stop_listen)
        await emit("level", v=0)
        if res.get("dur", 0) < 0.4:                # essentially nothing captured
            return ""
        await set_state("thinking")
        return (await asyncio.to_thread(_transcribe, wav)) or ""   # Whisper decides
    finally:
        _discard(wav)


async def _button_converse():
    """One press-to-talk turn: listen -> respond. Feedback is sound + colour together:
    a 'go' beep on listen (firmware), reactive green/violet waves while you talk / it
    speaks, and an audible low tone + red blink if nothing was caught."""
    try:
        text = await _listen_fast()   # beep cue -> capture from t0 -> normalize -> Whisper (fast)
        if not text:
            await asyncio.to_thread(boardctl.cmd, "TONE 300 150")   # audible 'didn't catch'
            await set_state("error")                                # red blink (auto-reverts to idle)
            await emit("you", text="(didn't catch that — press again)")
            await asyncio.sleep(1.7)         # let the board's error blink play (auto-reverts ~1.6s)
            if state.current() == "error":   # then release the button-loop gate so the next press is heard
                await set_state("idle")
            return
        await emit("you", text=text)
        await _respond(text)
        await set_state("idle")
    except Exception as e:
        await emit("error", msg="button talk: %s" % e)
        await set_state("idle")


async def _button_reset():
    """BOOT button = start a new conversation (clear the LLM memory), with a
    confirming tone + green success ring."""
    history.clear()
    try:
        await asyncio.to_thread(boardctl.cmd, "TONE 660 100")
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
    global _swallow_press_until
    await asyncio.sleep(2.0)
    try:                                              # drain any button latched on the board
        await asyncio.to_thread(boardctl.cmd, "BTNGET")   # BEFORE we start acting on presses,
    except Exception:                                 # so a latch left over from before a server
        pass                                          # restart doesn't fire a spurious turn on boot
    fast_until = 0.0
    while True:
        await asyncio.sleep(0.25 if time.time() < fast_until else 0.8)
        if state.current() != "idle" or _call_active or _dispatching:
            fast_until = time.time() + 10      # activity now -> poll snappily once it frees up
            continue                           # half-duplex: don't poll mid-turn
        try:
            data = json.loads(await asyncio.to_thread(boardctl.cmd, "BTNGET"))
        except Exception:
            continue
        btn = data.get("btn")
        if btn and time.time() < _swallow_press_until:
            # phantom latch left by a just-ended call/record (the firmware can't tell our
            # mic-socket close from a real K2 press). Consume it once so it doesn't
            # spontaneously start a turn/call — the #1 "orb shows speaking on its own" bug.
            _swallow_press_until = 0.0
            fast_until = time.time() + 3
            continue
        if btn:
            fast_until = time.time() + 10      # a press -> stay responsive for quick follow-ups
        if _alert_ringing:                     # a timer is sounding -> ANY press just dismisses it
            if btn:
                _dismiss_ringing()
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
            await _start_call()                # the call loop announces "📞 call started"
        elif btn == "boot":                    # new conversation
            asyncio.create_task(_button_reset())   # announces "🆕 new conversation — memory cleared"


async def _start_call():
    """Begin a hands-free call loop (listen → reply → repeat). Idempotent. Used by
    the dashboard orb AND the device (hold the talk button)."""
    global _call_active, _call_task, _interrupt, _hangup_requested
    if _call_active:
        return False
    _interrupt = False
    _hangup_requested = False        # clear any stale hang-up flag from a prior call
    active["connected"] = True
    _call_active = True
    await emit("call", active=True)          # sync the browser orb into call UI
    await set_state("connecting")            # show 'connecting' until the first listen starts
    _call_task = asyncio.create_task(_call_loop())
    return True


async def _end_call():
    """Hang up the active call, cutting any in-flight speech so it's instant."""
    global _call_active, _stop_listen, _interrupt, _swallow_press_until
    _call_active = False
    _stop_listen = True
    _interrupt = True          # cut any in-flight speech/music so hang-up is instant
    _swallow_press_until = time.time() + BTN_SWALLOW   # eat the phantom latch the mic-socket close leaves
    await emit("call", active=False)
    # Clear the orb/caption (and the device ring) right away instead of waiting for
    # the call loop to wind down through _listen_once + the blocking hang-up tone —
    # that lag is what left the dashboard stuck on "Listening"/"Speaking" after a call.
    await set_state("idle")


async def _call_hangup_pending():
    """True if a K2-hold on the device (latched 'call') asked to end the call. Runs
    between call turns, when the board is free to answer BTNGET. Also drains a stale
    'k2' barge-in latch so it can't fire a spurious turn after the call ends."""
    try:
        btn = json.loads(await asyncio.to_thread(boardctl.cmd, "BTNGET")).get("btn")
    except Exception:
        return False
    return btn == "call"


def _device_hangup_check():
    """Run on the gemini-ears reader thread the instant the board closes the mic stream
    (a K2 press/hold ends do_record). If a K2-hold latched a hang-up ('call'), tear the
    call down immediately — the same flags as the dashboard End-call button — so the
    listen turn doesn't first wait for Gemini's VAD to commit. Returns True on hang-up.

    The teardown flags are set *synchronously* here (not via a scheduled coroutine) so
    the call loop is guaranteed to see `_call_active=False` on its very next check; the
    browser 'call' event is the only piece that needs the loop."""
    global _call_active, _stop_listen, _interrupt
    try:
        if json.loads(boardctl.cmd("BTNGET")).get("btn") == "call":
            _call_active = False
            _stop_listen = True
            _interrupt = True
            if MAIN_LOOP is not None:
                asyncio.run_coroutine_threadsafe(emit("call", active=False), MAIN_LOOP)
                # a device-side hang-up must clear the dashboard caption + ring too,
                # not just the call badge — otherwise it lingers on "Listening".
                asyncio.run_coroutine_threadsafe(set_state("idle"), MAIN_LOOP)
            return True
    except Exception:
        pass
    return False


@app.post("/api/call/start")
async def api_call_start():
    await _start_call()
    return {"ok": True, "active": True}


@app.post("/api/call/end")
async def api_call_end():
    await _end_call()
    return {"ok": True, "active": False}


@app.get("/api/music")
async def api_music_state():
    return _music_state()


@app.get("/api/music/library")
async def api_music_library():
    return {"tracks": _search_music("", 500)}


@app.get("/api/music/artwork")
async def api_music_artwork():
    """Embedded cover art of the currently-playing track (or 404 for the UI placeholder)."""
    if _music_current and music_meta is not None:
        data, mime = await asyncio.to_thread(music_meta.artwork, _music_current[0])
        if data:
            return Response(content=data, media_type=mime, headers={"Cache-Control": "no-store"})
    return Response(status_code=404)


@app.post("/api/music/download")            # must precede the {action} catch-all below
async def api_music_download(query: str = Body(..., embed=True)):
    if yt_dlp is None:
        return JSONResponse({"ok": False, "error": "yt-dlp not installed"}, status_code=400)
    try:
        path = await asyncio.to_thread(_download_song, query)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=500)
    return {"ok": True, "name": _display_name(path)}


def _ensure_connected():
    """The direct player streams to the known WiFi board; the browser 'connect'
    handshake (the one-time greeting) is NOT required to play music. If no session
    has connected yet — the board's boot probe failed so the picker was shown, the
    server was restarted, or the API was called directly — adopt the default board
    target and mark it connected so playback still works. If the board turns out to
    be unreachable, the player degrades gracefully (emits an error, drains the queue)
    instead of the endpoint hard-failing with a confusing 'device not connected'."""
    if not active.get("connected"):
        active["ip"] = active.get("ip") or boardctl.HOST
        active["port"] = active.get("port") or boardctl.PORT
        boardctl.set_target(active["ip"], active["port"])
        active["connected"] = True


def _play_now(items, shuffle=None):
    """Play `items` [(path,name),…] straight away — no AI. Replaces the queue and skips
    the current track if one's playing, else starts the player. Used by the UI browser."""
    global _music_cmd, _music_shuffle
    if not items:
        return False
    if shuffle is not None:
        _music_shuffle = shuffle
    _music_queue[:] = list(items)
    _music_session[:] = list(items)
    if _music_task is not None and not _music_task.done():
        _music_cmd = "next"          # stop the current track and roll into the new queue
    else:
        _music_start()
    return True


@app.post("/api/music/play")                # play one track by name, directly (no Claude)
async def api_music_play(track: str = Body(..., embed=True)):
    _ensure_connected()
    path, names = _match_track(track)
    if path is None:
        return JSONResponse({"ok": False, "error": "not found", "tracks": names}, status_code=404)
    _play_now([(str(path), _display_name(path))])
    await _emit_nowplaying()
    return {"ok": True, "name": _display_name(path)}


@app.post("/api/music/play_all")            # play/shuffle the whole library, directly (no Claude)
async def api_music_play_all(shuffle: bool = Body(False, embed=True)):
    _ensure_connected()
    tracks = _search_tracks("", 500)
    if not tracks:
        return JSONResponse({"ok": False, "error": "library empty"}, status_code=404)
    _play_now([(str(p), n) for p, n in tracks], shuffle=shuffle)
    await _emit_nowplaying()
    return {"ok": True, "count": len(tracks), "shuffle": shuffle}


@app.post("/api/music/{action}")
async def api_music(action: str):
    """Dashboard music controls — no spoken confirmation (buttons, not voice):
    start | next | previous | pause | resume | stop | shuffle."""
    if action == "start":
        if _music_queue and (_music_task is None or _music_task.done()):
            _music_start()
        return {"ok": True, **_music_state()}
    action = {"previous": "prev", "skip": "next"}.get(action, action)
    msg = _music_signal(action)
    await _emit_nowplaying()
    await emit("info", msg="♪ " + msg)
    return {"ok": True, "msg": msg, **_music_state()}


@app.get("/api/devices")
async def api_devices():
    """List selectable devices: the known WiFi board (default) + any ESP32
    attached over USB. The WiFi board is what the dashboard actually controls."""
    devs = []
    ip, port = boardctl.HOST, boardctl.PORT
    # If we're already streaming to the board (music/speech) or in a call, it's
    # definitely online — and its single TCP connection is busy, so a STATUS probe
    # would just time out (~6s) and could disrupt playback. Skip it and report
    # online, so a page refresh mid-music still auto-connects in v2 instead of
    # falling back to the picker (probe only when the board is actually idle).
    if _dispatching or _call_active:
        online = True
    else:
        online = await asyncio.to_thread(_probe, ip, port)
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
    boardctl.set_target(ip, int(port))
    active["ip"], active["port"] = ip, int(port)
    # Selecting a (verified-online) device marks it functionally connected, so tools
    # like play_music work even when the one-time spoken greeting is skipped (e.g. a
    # page refresh after a server restart). The greeting stays gated on the client.
    active["connected"] = True
    active["online"] = None      # fresh target: reachability unknown again, not stale-False
    return {"ok": True, "ip": ip, "port": int(port)}


@app.post("/api/connect")
async def api_connect():
    global _interrupt
    _interrupt = False
    active["connected"] = True
    active["online"] = None      # re-probe on next use rather than trusting a stale False
    await emit("info", msg="🔌 connected")
    await set_state("speaking")
    try:
        await asyncio.to_thread(boardctl.cmd, "TONE 880 130")    # quick chime
        await _speak(CONNECT_LINE, "bright and welcoming")
    except Exception as e:
        await emit("error", msg="connect: %s" % e)
    await set_state("idle")
    return {"ok": True, "connected": True}


@app.post("/api/disconnect")
async def api_disconnect():
    global _interrupt, _call_active
    _call_active = False
    _interrupt = False
    active["connected"] = False
    await emit("info", msg="🔌 disconnecting")
    await set_state("speaking")
    try:
        await _speak(DISCONNECT_LINE, "soft and calm")
        await asyncio.to_thread(boardctl.cmd, "TONE 523 150")    # falling chime
    except Exception as e:
        await emit("error", msg="disconnect: %s" % e)
    await set_state("idle")
    return {"ok": True, "connected": False}


def _safe_ext(ext, default="bin"):
    """Sanitise the caller-supplied source extension before it lands in a filename.
    It used to be concatenated straight into a path, so `?ext=../../evil` wrote outside
    the scratch directory. Only a short alphanumeric suffix is meaningful to afconvert."""
    ext = (ext or "").strip().lstrip(".").lower()
    return ext if (ext.isalnum() and 0 < len(ext) <= 5) else default


@app.post("/api/play_audio")
async def api_play_audio(request: Request):
    """Play an uploaded audio file (mp3/m4a/wav/…) through the board with live
    visualisation. Body is the raw file bytes; ?ext= sets the source extension."""
    global _interrupt, _dispatching
    ext = _safe_ext(request.query_params.get("ext"))
    name = request.query_params.get("name", "audio")
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "empty body"}, status_code=400)
    if _dispatching:
        # Half-duplex: music/speech already owns the board. Say so instead of streaming
        # a second source on top of it (both used to convert into the same scratch WAV).
        return JSONResponse({"ok": False, "busy": True,
                             "error": "device is already playing — stop it first"},
                            status_code=503)
    src, final = _scratch("upload", ext), _scratch("upload_pcm")
    with open(src, "wb") as f:
        f.write(raw)
    _interrupt = False
    _dispatching = True          # claim the board so the poll loops stand down
    await emit("info", msg="♪ playing %s (%d KB)" % (name, len(raw) // 1024))
    await set_state("speaking")
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", src, final],
            check=True,
        )
        await _play_with_viz(final)
    except Exception as e:
        await emit("error", msg="audio: %s" % e)
    finally:
        _discard(src, final)
        _dispatching = False
    await set_state("idle")
    return {"ok": True}


@app.post("/api/reset_memory")
async def api_reset_memory():
    history.clear()
    await emit("info", msg="conversation memory cleared")
    return {"ok": True}


# The entrypoint lives in server/__main__.py (`python -m server`). This module used to
# carry its own uvicorn.run() block as well — two copies of the same launch config that
# could drift apart.
