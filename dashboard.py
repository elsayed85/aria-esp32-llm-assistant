#!/usr/bin/env python3
"""Dashboard backend for the ESP32 voice assistant.

FastAPI + WebSocket event bus. The Mac is the single hub: it talks to the board
(serialized via boardctl), runs the AI pipeline (OpenAI STT/TTS + Claude), and
broadcasts a structured event for every step so the browser shows it all live.

Run:  ./.venv/bin/python dashboard.py      (serves http://127.0.0.1:8000)
"""
import asyncio
import audioop
import datetime
import glob
import json
import os
import random
import re
import socket
import subprocess
import time
import wave
from pathlib import Path

DIR = Path(__file__).parent
_env = DIR / ".env"
if _env.exists():
    for _l in _env.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

import anthropic
import openai
import uvicorn
from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response

import agent_tools
import boardctl

try:
    import gemini_tts     # Gemini multilingual TTS for the speak_text tool
except Exception as _gt:
    gemini_tts = None
    print("gemini_tts unavailable:", _gt)

try:
    import gemini_ears     # Gemini Live speech-VAD + transcription (call mode "ears")
except Exception as _ge:
    gemini_ears = None
    print("gemini_ears unavailable, using energy VAD:", _ge)

try:
    import music_meta       # ID3/MP4 tag + cover-art reader (title/artist/artwork)
except Exception as _mm:
    music_meta = None
    print("music_meta unavailable, using filenames:", _mm)

try:
    import yt_dlp           # optional: download songs into the library (add_to_library tool)
except Exception as _yd:
    yt_dlp = None
    print("yt-dlp unavailable, add_to_library disabled:", _yd)

app = FastAPI()
# Explicit timeouts + a single retry so a bad/absent uplink fails in seconds with a
# spoken message, instead of the SDK's default multi-retry backoff hanging ~60s silently.
oai = openai.OpenAI(timeout=30.0, max_retries=1)
claude = anthropic.Anthropic(timeout=20.0, max_retries=1)

# Verbose per-turn timing/trace, off unless ARIA_DEBUG is set (was always-on prints).
DEBUG = os.environ.get("ARIA_DEBUG", "").lower() in ("1", "true", "yes", "on")


def _dbg(msg):
    if DEBUG:
        print(msg)


VOICE = os.environ.get("BOARD_VOICE", "nova")
MODEL = "claude-haiku-4-5-20251001"
SYSTEM = (
    "You are Aria, Alex's warm, friendly voice assistant living inside a small ESP32 speaker. "
    "Reply in at most two or three short sentences of plain spoken English. "
    "No markdown, lists, emoji, headings, or symbols — only natural words to be read aloud. "
    "Begin EVERY reply with a short delivery cue in double parentheses describing how it should be "
    "spoken, then the words — e.g. ((warm and calm)) Sure, happy to help. "
    "Adapt the cue to the mood of the moment (upbeat, gentle, excited, reassuring, playful…). "
    "For music (all from the device's local library): search_music_library finds or lists songs, "
    "play_music plays one song by name, play_playlist queues many (all songs, by artist, or shuffled), "
    "music_control skips / goes back / pauses / resumes / stops what's playing, and add_to_library "
    "downloads a song from the internet when it isn't in the library yet. "
    "For anything about weather, temperature, rain, wind, or the forecast, use the get_weather tool; "
    "for the current time or date anywhere, use the get_time tool. "
    "Alex's home is Springfield, Germany, and his home train station is Springfield — for weather, time, "
    "or trains there just answer, never ask which city or station. "
    "You also have tools for German train departures (get_trains), public holidays (get_holidays), "
    "and live web search — use web search whenever the answer needs current or recent information "
    "you don't already know (news, prices, events, latest facts). "
    "You can control the device itself: set_light for its mood light, set_brightness and set_volume, "
    "chime to play a sound, and set_timer, set_alarm, set_reminder, list_alerts, and cancel_alert. "
    "The current local date and time is given at the end of this prompt, so use it as 'now': treat "
    "anything counted from now — 'in ten seconds', 'in five minutes', 'a minute from now', 'in an "
    "hour' — as a set_timer (it takes minutes and seconds, and short countdowns like ten seconds "
    "work fine); use set_alarm only for a specific clock time such as 7:30. "
    "To say something aloud in another language (Arabic, German, French, Japanese…) or in a "
    "different voice, use the speak_text tool with the phrase written in that language. "
    "Just act using the right tool; only ask a question when you're genuinely missing something, "
    "like how long a timer should run."
)
DEFAULT_DELIVERY = "warm, friendly and natural"
SEARCH_MUSIC_TOOL = {
    "name": "search_music_library",
    "description": ("Search the speaker's local music library and list what's available. Give a "
                    "`query` — a song title, artist, or any keyword; partial and misspelled is fine "
                    "— to find matching songs, or omit it to list the whole library. Returns the "
                    "exact song names, which you then pass to play_music. Use this whenever the user "
                    "asks what music or songs are available, or before playing when you're not sure "
                    "the requested song is on the device."),
    "input_schema": {"type": "object",
                     "properties": {"query": {"type": "string",
                        "description": "Title, artist, or keyword to search. Optional — omit to list all songs."}},
                     "required": []},
}
PLAY_MUSIC_TOOL = {
    "name": "play_music",
    "description": ("Play one specific song from the speaker's local music library. Pass the song "
                    "name in `track` (matched loosely against titles/filenames); omit `track` to just "
                    "play something. If you're not sure the song is on the device, call "
                    "search_music_library first to get exact names. The device plays one thing at a "
                    "time; if it's busy or offline you'll be told. On a miss you get the list of "
                    "available tracks, so you can offer those instead."),
    "input_schema": {"type": "object",
                     "properties": {"track": {"type": "string",
                                              "description": "Song name to play (optional)."}},
                     "required": []},
}
PLAY_PLAYLIST_TOOL = {
    "name": "play_playlist",
    "description": ("Queue several songs from the local library and play them back to back. Use for "
                    "'play all my music', 'shuffle everything', or 'play everything by <artist>'. "
                    "`filter` is an artist or keyword to pick songs (omit for the whole library); set "
                    "`shuffle` true for random order. Adds to the current queue if music is playing."),
    "input_schema": {"type": "object",
                     "properties": {
                         "filter": {"type": "string",
                                    "description": "Artist or keyword to select songs. Optional — omit for all."},
                         "shuffle": {"type": "boolean", "description": "Play in random order."}},
                     "required": []},
}
MUSIC_CONTROL_TOOL = {
    "name": "music_control",
    "description": ("Control music already playing on the speaker: skip to the next track, go to the "
                    "previous one, pause, resume, stop it entirely, toggle shuffle, or toggle 'repeat' "
                    "(continuous play — keep music going vs. stop after the queue). Use for 'next', "
                    "'skip', 'pause the music', 'resume', 'stop', 'shuffle', or 'keep playing'/'stop after this'."),
    "input_schema": {"type": "object",
                     "properties": {"action": {"type": "string",
                        "enum": ["next", "previous", "pause", "resume", "stop", "shuffle", "repeat"]}},
                     "required": ["action"]},
}
ADD_MUSIC_TOOL = {
    "name": "add_to_library",
    "description": ("Download a song from the internet into the device's local music library so it "
                    "can be played. Give the title and artist in `query`. Use this when the user asks "
                    "to add or download a song that search_music_library couldn't find. It takes a few "
                    "seconds; once done, play it with play_music."),
    "input_schema": {"type": "object",
                     "properties": {"query": {"type": "string",
                        "description": "Song and artist to fetch, e.g. 'Amr Diab Tamally Maak'."}},
                     "required": ["query"]},
}
CONNECT_LINE = "Aria online."
DISCONNECT_LINE = "Going offline. Talk soon."

# Anthropic native server tool — runs on Anthropic's side, results come back in the
# same response (may end with stop_reason "pause_turn", handled in _claude).
WEB_SEARCH_TOOL = {
    "type": "web_search_20260209",
    "name": "web_search",
    "max_uses": 5,
    "allowed_callers": ["direct"],   # let fast models (Haiku) use it; no programmatic calling
    "user_location": {"type": "approximate", "city": "Springfield",
                      "region": "Bavaria", "country": "DE", "timezone": "Europe/Berlin"},
}

# Named colours for the mood-light tool. Needs firmware v3 (MOOD/MOODOFF/BRIGHT) on
# the board — the current firmware's idle animation overwrites a plain LED within 40ms.
COLORS = {
    "off": (0, 0, 0), "white": (255, 255, 255), "warm": (255, 140, 40),
    "candle": (255, 110, 20), "red": (255, 0, 0), "orange": (255, 90, 0),
    "amber": (255, 160, 0), "yellow": (255, 210, 0), "lime": (160, 220, 0),
    "green": (0, 220, 60), "mint": (120, 240, 170), "cyan": (0, 200, 200),
    "teal": (0, 160, 150), "blue": (0, 90, 255), "sky": (60, 170, 255),
    "purple": (150, 40, 255), "violet": (140, 90, 250), "magenta": (240, 0, 200),
    "pink": (255, 90, 170),
}

DEVICE_TOOLS = [
    {"name": "set_light",
     "description": "Set the physical device's mood light to a colour (e.g. warm, blue, red, "
                    "pink, green), 'off', or 'rainbow' for the default rotating animation. "
                    "Optionally also set brightness 0-100.",
     "input_schema": {"type": "object", "properties": {
         "color": {"type": "string", "description": "Colour name, 'off', or 'rainbow'."},
         "brightness": {"type": "integer", "description": "Optional ring brightness 0-100."}},
         "required": ["color"]}},
    {"name": "set_brightness",
     "description": "Set the device's LED ring brightness, 0 (off) to 100 (full).",
     "input_schema": {"type": "object",
                      "properties": {"level": {"type": "integer"}}, "required": ["level"]}},
    {"name": "set_volume",
     "description": "Set the device's speaker volume, 0 to 100.",
     "input_schema": {"type": "object",
                      "properties": {"level": {"type": "integer"}}, "required": ["level"]}},
    {"name": "chime",
     "description": "Play a short chime/beep on the device.",
     "input_schema": {"type": "object", "properties": {
         "style": {"type": "string", "enum": ["ding", "success", "alert", "alarm"]}},
         "required": []}},
    {"name": "speak_text",
     "description": "Speak a phrase out loud on the device in ANY language using a natural Gemini "
                    "voice — Arabic, German, French, Japanese, and more. Provide 'text' already "
                    "written in the target language (you do the translating; the voice just reads "
                    "it). Use this whenever the user asks you to say, speak, or pronounce something "
                    "in another language, or wants it in a different voice. It plays right after "
                    "your spoken reply.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "Exact words to speak, in the target language."},
         "voice": {"type": "string", "description": "Optional Gemini voice: Kore, Puck, Charon, "
                   "Zephyr, Aoede, Fenrir, Leda, Orus, Callirrhoe."},
         "style": {"type": "string", "description": "Optional delivery note, e.g. 'cheerful', "
                   "'slow and clear'."}},
         "required": ["text"]}},
    {"name": "set_timer",
     "description": "Start a countdown timer; the device beeps and announces it when done.",
     "input_schema": {"type": "object", "properties": {
         "minutes": {"type": "integer"}, "seconds": {"type": "integer"},
         "label": {"type": "string", "description": "Optional name, e.g. 'pasta'."}},
         "required": []}},
    {"name": "set_alarm",
     "description": "Set an alarm for a clock time today or tomorrow; the device alerts then.",
     "input_schema": {"type": "object", "properties": {
         "at": {"type": "string", "description": "Time like '07:30' or '6:45 pm'."},
         "label": {"type": "string"}}, "required": ["at"]}},
    {"name": "set_reminder",
     "description": "Set a spoken reminder, either in N minutes or at a clock time.",
     "input_schema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "What to remind about."},
         "in_minutes": {"type": "integer"},
         "at": {"type": "string", "description": "Time like '18:00'."}},
         "required": ["text"]}},
    {"name": "list_alerts",
     "description": "List the pending timers, alarms, and reminders.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
    {"name": "cancel_alert",
     "description": "Cancel a timer/alarm/reminder by its number or label, or 'all'.",
     "input_schema": {"type": "object",
                      "properties": {"which": {"type": "string"}}, "required": ["which"]}},
    {"name": "end_call",
     "description": "End the current hands-free call and hang up. Use this when the user asks "
                    "to hang up, end the call, stop, or says goodbye — AND proactively, on your "
                    "own, when the conversation has clearly wrapped up and there is nothing more "
                    "to discuss (e.g. after a closing 'thanks, that's all' or once the task is "
                    "done). Keep your spoken reply a short, natural sign-off; the device plays it "
                    "and then hangs up. Only works during an active call; harmless otherwise.",
     "input_schema": {"type": "object", "properties": {}, "required": []}},
]

ALL_TOOLS = ([SEARCH_MUSIC_TOOL, PLAY_MUSIC_TOOL, PLAY_PLAYLIST_TOOL, MUSIC_CONTROL_TOOL]
             + ([ADD_MUSIC_TOOL] if yt_dlp is not None else [])
             + agent_tools.TOOLS + DEVICE_TOOLS + [WEB_SEARCH_TOOL])

history = []          # Claude conversation memory
clients = set()       # connected websockets
active = {"ip": boardctl.HOST, "port": boardctl.PORT, "connected": False}
_ui_state = "idle"    # last logical state broadcast (poller only queries when idle)
_ui_state_since = 0.0 # when _ui_state last changed — watchdog recovers a state stuck too long
# A short-lived state that never advances means a turn hung on the flaky board/WiFi;
# force back to idle after this long so the caption can't stick. Per-state limits:
# listening/connecting are always quick (a single listen maxes ~15s, and in a call each
# listen cycles through idle so it never legitimately stays >25s); thinking/tool can be
# slower (Claude + web search + TTS gen). speaking/music are EXCLUDED (a long reply or a
# track is legitimately long; a hung playback self-recovers via boardctl's 20s timeouts).
STUCK_SECS = {"listening": 25.0, "connecting": 25.0, "thinking": 45.0, "tool": 45.0}
last_status = {}      # most recent board telemetry, replayed to newly-connected clients
last_rtc = {}         # most recent board clock snapshot, likewise replayed
_alerts = {}          # id -> {"id","fire_at","label"}: pending timers/alarms/reminders
_alert_seq = 0
_ALERTS_FILE = DIR / "alerts.json"   # persist pending alerts so a restart doesn't lose them
_ringing = {}         # aid -> {"stop": asyncio.Event, "label": str}: alerts sounding right now
_alert_ringing = False  # any alert sounding -> a device button press dismisses it (see _button_loop)
MAIN_LOOP = None       # captured on startup so worker threads can schedule alerts
_stop_listen = False   # end the current listening turn early
_interrupt = False     # stop the current playback (hang-up / end call)
_call_active = False   # continuous call loop running
_hangup_requested = False  # end_call tool asked to hang up (after the current reply plays)
_call_task = None
CALL_MAX_EMPTIES = 3   # consecutive silent listens (~15s each) before a call auto-hangs-up
#                        so an abandoned call stops the orb sitting on "Listening" forever
_pending_speech = None # wav queued by the speak_text tool (Gemini multilingual voice)
_dispatching = False   # music/speech currently streaming to the device
# When the SERVER stops a recording (hang up / interrupt) it closes the board's mic
# socket; the firmware can't tell that from a real K2 press, so it latches a phantom
# "k2"/"call". Swallow the first button read for a short grace after such a stop, so the
# button loop doesn't spontaneously start a talk turn / restart the call ("it shows
# speaking even though the device isn't"). Best-effort — the real fix is in firmware.
_swallow_press_until = 0.0
BTN_SWALLOW = 6.0      # seconds to swallow one phantom press after a server-side stop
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


_BOARD_STATES = {"idle", "thinking", "connecting", "ready", "success",
                 "error", "disconnecting"}


async def set_state(name):
    # Forward the logical state to the board so its ring shows liveness (thinking
    # comet, connecting spinner, …) and mirror it to the browser. listening/speaking
    # are driven live on-board by do_record/do_play, so we don't override those.
    global _ui_state, _ui_state_since
    if name != _ui_state:
        _ui_state_since = time.time()      # timestamp real transitions (for the stuck-state watchdog)
    _ui_state = name
    await emit("state", state=name)
    if name in _BOARD_STATES:
        await asyncio.to_thread(_board_cmd, "STATE %s" % name)


# ---------- live telemetry poller ----------
# The board is pull-only (it answers STATUS/RTC over TCP, it never pushes), so a
# single server-side loop queries it and fans the result out over the WebSocket.
# Browsers no longer HTTP-poll: the dashboard tiles update straight from these
# pushes, and the clock/uptime tick locally in between for a live feel.
STATUS_POLL = 3.0        # seconds between board telemetry queries
RTC_EVERY = 5            # refresh the on-board clock every Nth poll (drift correction)


async def _emit_status():
    """Query the board once and broadcast a parsed telemetry snapshot."""
    try:
        raw = await asyncio.to_thread(boardctl.cmd, "STATUS")
        data = json.loads(raw)
        data["connected"] = True
    except Exception:
        data = {"connected": False}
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
        _stuck_limit = STUCK_SECS.get(_ui_state)
        if _stuck_limit and (time.time() - _ui_state_since) > _stuck_limit:
            await emit("error", msg="recovered a stuck '%s' — check the device/WiFi" % _ui_state)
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
            await emit("state", state=_ui_state)
            idle = _ui_state == "idle" and not _call_active and not _dispatching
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
    mono = "/tmp/dash_in_mono.wav"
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
        text = oai.audio.transcriptions.create(model="whisper-1", file=f, language="en").text.strip()
    if (peak < 700 or rms < 90) and _norm(text) in _HALLUCINATIONS:
        return ""                            # near-silent clip + canned phrase = hallucination
    return text


# ---------- local music library (drop audio files in music/ or assets/) ----------
MUSIC_DIRS = [DIR / "music", DIR / "assets"]
MUSIC_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".aiff", ".aif", ".caf", ".mp4"}


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _pretty(stem):
    return re.sub(r"\s+", " ", re.sub(r"[_\-]+", " ", stem)).strip()


def _display_name(p):
    """Human name for a track: 'Artist - Title' from tags, else the tidied filename."""
    if music_meta is not None:
        try:
            return music_meta.name_for(p)
        except Exception:
            pass
    return _pretty(p.stem)


def _track_index():
    """[(Path, display_name, search_blob)] over music/ then assets/, deduped by stem.
    search_blob folds in filename + tag artist/title/album so search matches either."""
    seen, out = set(), []
    for d in MUSIC_DIRS:
        if d.exists():
            for p in sorted(d.iterdir()):
                if p.suffix.lower() in MUSIC_EXTS:
                    key = _norm(p.stem)
                    if key in seen:
                        continue
                    seen.add(key)
                    name, blob = _pretty(p.stem), p.stem
                    if music_meta is not None:
                        try:
                            m = music_meta.read(p)
                            name = m["name"]
                            blob = " ".join(x for x in (p.stem, m["artist"], m["title"], m["album"]) if x)
                        except Exception:
                            pass
                    out.append((p, name, _norm(blob)))
    return out


def _music_catalog():
    """Truthy iff there's any music (kept for the 'is the library empty?' checks)."""
    return {blob: p for p, _, blob in _track_index()}


def _score(q, qsq, qt, blob):
    s = 0
    if q == blob:                    s = 100      # exact
    elif blob.startswith(q):         s = 90       # prefix
    elif q in blob:                  s = 75       # substring
    elif qsq and (qsq in blob.replace(" ", "") or blob.replace(" ", "") in qsq):  s = 60
    return s + 12 * len(qt & set(blob.split()))   # + shared words


def _match_track(query):
    """Resolve a spoken song name to a file. Returns (Path|None, [display names])."""
    idx = _track_index()
    names = [n for _, n, _ in idx]
    if not idx:
        return None, names
    q = _norm(query)
    if not q:                                     # no name -> just play the first track
        return idx[0][0], names
    best, score = None, 0
    for p, _, blob in idx:
        s = _score(q, q.replace(" ", ""), set(q.split()), blob)
        if s > score:
            best, score = p, s
    return (best if score else None), names


def _search_tracks(query, limit=15):
    """Ranked search over the local library; returns [(Path, display_name)], best first.
    An empty query lists the whole library alphabetically."""
    idx = _track_index()
    if not idx:
        return []
    q = _norm(query)
    if not q:
        return [(p, n) for p, n, _ in sorted(idx, key=lambda t: t[1].lower())][:limit]
    qsq, qt = q.replace(" ", ""), set(q.split())
    scored = [(_score(q, qsq, qt, blob), p, n) for p, n, blob in idx]
    scored = [t for t in scored if t[0] > 0]
    scored.sort(key=lambda t: (-t[0], t[2].lower()))
    return [(p, n) for _, p, n in scored[:limit]]


def _search_music(query, limit=15):
    """Display names only (for the search tool + 'available tracks' messages)."""
    return [name for _, name in _search_tracks(query, limit)]


def _download_song(query):
    """Fetch the best audio match for `query` into music/ via yt-dlp and return its Path.
    Prefers m4a/mp4 so afconvert can decode it without ffmpeg. Blocking — call off-loop.

    NOTE: YouTube's anti-bot may reject anonymous requests ("page needs to be reloaded" /
    "requested format is not available"). Drop a Netscape cookies export at music/cookies.txt
    (from a logged-in browser) to get past it — we pick it up automatically."""
    outdir = DIR / "music"
    outdir.mkdir(exist_ok=True)
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
        "outtmpl": str(outdir / "%(title)s.%(ext)s"),
        "noplaylist": True,
        "default_search": "ytsearch1",
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [],            # no ffmpeg on this box — take the container as-is
        "extractor_args": {"youtube": {"player_client": ["ios", "android", "web"]}},
    }
    cookies = outdir / "cookies.txt"
    if cookies.exists():
        opts["cookiefile"] = str(cookies)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=True)
        if info.get("entries"):
            info = info["entries"][0]
        return Path(ydl.prepare_filename(info))


def _run_tool(name, inp):
    """Execute a Claude tool call. Music is queued (played after the reply) and
    reports device availability so Claude can tell the user honestly."""
    global _music_shuffle
    if name == "search_music_library":
        if not _music_catalog():
            return "There's no music on the device yet — drop audio files into the music folder."
        hits = _search_music((inp or {}).get("query", ""))
        if not hits:
            return "No songs match that. Available on the device: " + ", ".join(_search_music("")) + "."
        return "Found %d song(s): %s." % (len(hits), ", ".join(hits))
    if name == "play_music":
        if not active.get("connected"):
            return "The device isn't connected right now, so I can't play it."
        path, names = _match_track((inp or {}).get("track", ""))
        if not names:
            return "There's no music on the device yet — drop audio files into the music folder."
        if path is None:
            return "I couldn't find that song. Available tracks: " + ", ".join(names) + "."
        display = _display_name(path)
        _music_enqueue([(str(path), display)])
        if _music_task is not None and not _music_task.done():
            return f"Added {display} to the queue."
        return f"Playing {display} now."
    if name == "play_playlist":
        if not active.get("connected"):
            return "The device isn't connected right now, so I can't play it."
        tracks = _search_tracks((inp or {}).get("filter", ""), limit=500)
        if not tracks:
            return "I couldn't find any songs for that. The library has: " + ", ".join(_search_music("")) + "."
        shuffle = bool((inp or {}).get("shuffle"))
        _music_shuffle = shuffle
        _music_enqueue([(str(p), n) for p, n in tracks])
        return "Queued %d songs%s; starting now." % (len(tracks), " on shuffle" if shuffle else "")
    if name == "music_control":
        action = {"previous": "prev", "skip": "next"}.get((inp or {}).get("action", ""),
                                                           (inp or {}).get("action", ""))
        return _music_signal(action)
    if name == "add_to_library":
        if yt_dlp is None:
            return "Downloading isn't set up on this device — I can only play songs already in the library."
        q = (inp or {}).get("query", "").strip()
        if not q:
            return "Which song should I add? Give me the title and artist."
        try:
            path = _download_song(q)               # blocking (~10-30s); we're on a worker thread
        except Exception as e:
            return "I couldn't download that one: %s" % str(e)[:160]
        nm = _display_name(path)
        return "Added %s to the library — say 'play %s' to hear it." % (nm, nm)
    result = agent_tools.run_tool(name, inp)     # weather, time, holidays, trains
    if result is not None:
        return result
    result = _run_device_tool(name, inp)         # lighting, volume, chime, timers…
    if result is not None:
        return result
    return "Unknown tool."


HOME_TZ = "Europe/Berlin"          # Alex's home timezone (Springfield)


def _system_prompt():
    """SYSTEM plus a live clock line, rebuilt each turn so Claude always knows the current
    local time — needed to reason about 'in a minute', 'an hour from now', alarms, etc."""
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo(HOME_TZ))
        stamp = now.strftime("%A, %B %d %Y, %I:%M %p").replace(" 0", " ")
        return SYSTEM + (" Right now it is %s in Springfield (%s); use this as the current "
                         "local time whenever you need to know 'now'." % (stamp, HOME_TZ))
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
        for _round in range(8):              # bounded tool-use loop
            _ct = time.time()
            resp = claude.messages.create(model=MODEL, max_tokens=500, system=_system_prompt(),
                                          messages=msgs, tools=ALL_TOOLS)
            _dbg("[CLAUDE] round %d api=%.1fs stop=%s" % (_round, time.time() - _ct, resp.stop_reason))
            if resp.stop_reason in ("pause_turn", "tool_use") and not tool_ring:
                tool_ring = True             # first tool this turn -> hold the ring red
                _ring_working(True)
            if resp.stop_reason == "pause_turn":          # server tool (web search) paused
                msgs.append({"role": "assistant", "content": resp.content})
                continue
            if resp.stop_reason == "tool_use":            # client tools we execute
                _names = [b.name for b in resp.content if b.type == "tool_use"]
                _tt = time.time()
                msgs.append({"role": "assistant", "content": resp.content})
                msgs.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": b.id,
                     "content": _run_tool(b.name, b.input or {})}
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
            _ring_working(False)
        return ("I can't reach the network right now — please try again in a moment.",
                "apologetic and brief")
    finally:
        if tool_ring:
            _ring_working(False)             # restore the prior mood/rainbow after tools
    history.append({"role": "user", "content": text})
    history.append({"role": "assistant", "content": reply})
    return reply, delivery


# ---------- device + scheduler tools (executed in the threadpool via _run_tool) ----------
_OFFLINE = "The device isn't reachable right now."


def _board_cmd(line):
    try:
        return boardctl.cmd(line)
    except Exception:
        return None


def _emit_soon(t, **data):
    """Fire a WS event from a worker thread (schedules emit() on the main loop)."""
    if MAIN_LOOP is not None:
        try:
            asyncio.run_coroutine_threadsafe(emit(t, **data), MAIN_LOOP)
        except Exception:
            pass


def _ring_working(on):
    """Show the 'tool' state — a red comet on the device ring AND 'Using tools' on the
    dashboard — while a tool/web-search runs, then fall back to 'thinking'. Runs on the
    _claude worker thread, so it drives the board directly and hands the browser its
    'state' event to the main loop (previously only the board saw tool activity, so the
    dashboard caption stayed on 'Thinking' and looked out of sync with the device)."""
    global _ui_state, _ui_state_since
    state = "tool" if on else "thinking"
    if state != _ui_state:
        _ui_state_since = time.time()
    _ui_state = state
    try:
        _board_cmd("STATE tool" if on else "STATE thinking")
    except Exception:
        pass
    if MAIN_LOOP is not None:
        try:
            asyncio.run_coroutine_threadsafe(emit("state", state=state), MAIN_LOOP)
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
        now = datetime.datetime.now(ZoneInfo("Europe/Berlin"))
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


ALERT_PINGS = 3        # gentle attention pings when a timer fires (initial + 2 soft reminders)
ALERT_GAP = 18         # seconds between pings; the whole thing self-stops after the last one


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


def _run_device_tool(name, inp):
    global _hangup_requested
    inp = inp or {}
    if name == "end_call":
        if not _call_active:
            return "There's no active call right now, so there's nothing to hang up."
        _hangup_requested = True    # the call loop ends after this reply is spoken
        return "Okay — say a short goodbye; I'll hang up right after."
    if name == "set_light":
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
    if name == "set_brightness":
        lvl = _clampi(inp.get("level"), 0, 100, 60)
        return _fw_result(_board_cmd("BRIGHT %d" % lvl), "ring brightness set to %d%%" % lvl)
    if name == "set_volume":
        lvl = _clampi(inp.get("level"), 0, 100, 70)
        r = _board_cmd("VOL %d" % lvl)
        return "Speaker volume set to %d%%." % lvl if r is not None else _OFFLINE
    if name == "chime":
        seqs = {"ding": [(880, 160)], "success": [(660, 120), (990, 200)],
                "alert": [(1200, 120), (1200, 140)],
                "alarm": [(988, 200), (1319, 200), (988, 260)]}
        style = (inp.get("style") or "ding").lower()
        for hz, ms in seqs.get(style, seqs["ding"]):
            if _board_cmd("TONE %d %d" % (hz, ms)) is None:
                return _OFFLINE
        return "Played the %s chime." % style
    if name == "speak_text":
        if gemini_tts is None:
            return "Multilingual voice isn't available right now."
        text = (inp.get("text") or "").strip()
        if not text:
            return "What should I say, and in which language?"
        if not active.get("connected"):
            return "The device isn't connected right now, so I can't play it."
        if _dispatching or _music_queue or _pending_speech:
            return "The device is busy playing something — try again in a moment."
        try:
            raw = gemini_tts.synthesize(text, voice=inp.get("voice"), style=inp.get("style"))
            final = "/tmp/dash_speak.wav"
            subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", raw, final],
                           check=True)
            _queue_speech(final)
            return "Ready — I'll say that on the speaker right after this."
        except Exception as e:
            return "Sorry, I couldn't generate that voice clip (%s)." % e
    if name == "set_timer":
        secs = _clampi(inp.get("seconds"), 0, 86400, 0) + _clampi(inp.get("minutes"), 0, 1440, 0) * 60
        if secs <= 0:
            return "How long should the timer run?"
        label = (inp.get("label") or "").strip()
        msg = "%s timer is done." % label if label else "Your timer is done."
        return "Timer set for %s." % _fmt_dur(secs) if _schedule(secs, msg) else _OFFLINE
    if name == "set_alarm":
        delay = _clock_delay(inp.get("at"))
        if not delay:
            return "What time should the alarm go off? Give a time like 7:30."
        label = (inp.get("label") or "").strip()
        msg = "%s." % label if label else "Your alarm is going off."
        return ("Alarm set for %s, %s from now." % (inp.get("at"), _fmt_dur(delay))
                if _schedule(delay, msg) else _OFFLINE)
    if name == "set_reminder":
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
    if name == "list_alerts":
        if not _alerts:
            return "You have no timers, alarms, or reminders set."
        now = time.time()
        items = sorted(_alerts.values(), key=lambda a: a["fire_at"])
        return "Pending: " + "; ".join(
            "number %d, %s, in %s" % (a["id"], a["label"], _fmt_dur(max(0, a["fire_at"] - now)))
            for a in items) + "."
    if name == "cancel_alert":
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
    return None


def _tts_wav(text, instructions=None, slot=""):
    """Generate speech and return a 16 kHz mono WAV path (no playback). `slot` gives the
    temp files a unique suffix so a prefetched next sentence never clobbers the one
    currently playing (used by _speak_streaming)."""
    raw, final = "/tmp/dash_tts%s.wav" % slot, "/tmp/dash_speech%s.wav" % slot
    instr = "Speak in a %s tone — natural, human and conversational." % (instructions or DEFAULT_DELIVERY)
    with oai.audio.speech.with_streaming_response.create(
        model="gpt-4o-mini-tts", voice=VOICE, input=text,
        instructions=instr, response_format="wav") as r:
        r.stream_to_file(raw)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", raw, final], check=True)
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
    await _play_with_viz(head_wav)          # first words out fast; the rest keeps generating
    if _interrupt:
        tail_task.cancel()
        return
    await _play_with_viz(await tail_task)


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
    await _play_with_viz(wav)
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
        _dispatching = False
        await set_state("idle")


# ---------- music player: a background queue with live controls ----------
# The board is half-duplex (one I2S bus), so music runs as a foreground activity: while
# _dispatching is set, _status_loop and _button_loop stand down and the player owns the
# device. Controls (next/prev/pause/resume/stop/shuffle) arrive as one-shot _music_cmd
# values — from the dashboard buttons/API or the music_control tool — and are consumed by
# the player between chunks. On-device K2 during music closes the socket (barge-in) → we
# stop the music so the button loop can pick up the press as a talk turn.
MUSIC_WAV = "/tmp/dash_music.wav"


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
    Cheap peak/RMS pass in C (audioop); leaves already-loud masters essentially alone."""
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
            while (_ui_state != "idle" or _call_active) and not _interrupt:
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
            try:
                await asyncio.to_thread(subprocess.run,
                    ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", path, MUSIC_WAV],
                    check=True)
                pcm = await asyncio.to_thread(boardctl._wav_pcm, MUSIC_WAV)
                pcm = await asyncio.to_thread(_normalize_pcm, pcm)   # even out volume between tracks
                levels = await asyncio.to_thread(_wav_levels, MUSIC_WAV, 30, True)
            except Exception as e:
                await emit("error", msg="music: %s" % e)
                continue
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
    _load_alerts()                       # re-arm timers/alarms/reminders that outlived a restart
    asyncio.create_task(_status_loop())
    asyncio.create_task(_button_loop())


@app.get("/")
async def index():
    return HTMLResponse((DIR / "dashboard.html").read_text())


@app.get("/v2")
async def index_v2():
    # New "living orb" UI. Served fresh per request like index() so HTML edits
    # need only a browser refresh. The old dashboard.html stays untouched at /.
    return HTMLResponse((DIR / "dashboard_v2.html").read_text())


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
    await ws.send_text(json.dumps({"t": "state", "ts": time.time(), "state": _ui_state}))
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


@app.post("/api/led")
async def api_led(r: int = Body(0), g: int = Body(0), b: int = Body(0)):
    await asyncio.to_thread(boardctl.cmd, "LED %d %d %d" % (r, g, b))
    await emit("board", op="LED", data="%d %d %d" % (r, g, b))
    return {"ok": True}


@app.post("/api/tone")
async def api_tone(freq: int = Body(880), ms: int = Body(400)):
    await asyncio.to_thread(boardctl.cmd, "TONE %d %d" % (freq, ms))
    await emit("board", op="TONE", data="%dHz %dms" % (freq, ms))
    return {"ok": True}


@app.post("/api/vol")
async def api_vol(v: int = Body(70, embed=True)):
    await asyncio.to_thread(boardctl.cmd, "VOL %d" % v)
    await emit("board", op="VOL", data=str(v))
    return {"ok": True}


@app.post("/api/gain")
async def api_gain(g: int = Body(12, embed=True)):
    await asyncio.to_thread(boardctl.cmd, "GAIN %d" % g)
    await emit("board", op="GAIN", data=str(g))
    return {"ok": True}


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
    wav = "/tmp/dash_rec.wav"
    res = await asyncio.to_thread(boardctl.rec_wav_vad, wav, 15, SILENCE_MS, 6000,
                                  on_level, should_stop, not in_call)
    await emit("level", v=0)
    if not res.get("heard"):
        return ""
    await set_state("thinking")
    text = await asyncio.to_thread(_transcribe, wav)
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

    wav = "/tmp/dash_rec.wav"
    res = await asyncio.to_thread(boardctl.rec_ptt, wav, 15, 1200, on_level, lambda: _stop_listen)
    await emit("level", v=0)
    if res.get("dur", 0) < 0.4:                # essentially nothing captured
        return ""
    await set_state("thinking")
    return (await asyncio.to_thread(_transcribe, wav)) or ""   # Whisper decides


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
            if _ui_state == "error":         # then release the button-loop gate so the next press is heard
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
    if _ui_state == "success":     # then release the button-loop gate so the next talk press is heard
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
        if _ui_state != "idle" or _call_active or _dispatching:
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
    return {"ok": True, "ip": ip, "port": int(port)}


@app.post("/api/connect")
async def api_connect():
    global _interrupt
    _interrupt = False
    active["connected"] = True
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


@app.post("/api/play_audio")
async def api_play_audio(request: Request):
    """Play an uploaded audio file (mp3/m4a/wav/…) through the board with live
    visualisation. Body is the raw file bytes; ?ext= sets the source extension."""
    ext = request.query_params.get("ext", "bin")
    name = request.query_params.get("name", "audio")
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "empty body"}, status_code=400)
    src, final = "/tmp/dash_music_in." + ext, "/tmp/dash_music.wav"
    with open(src, "wb") as f:
        f.write(raw)
    global _interrupt
    _interrupt = False
    await emit("info", msg="♪ playing %s (%d KB)" % (name, len(raw) // 1024))
    await set_state("speaking")
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", src, final],
        )
        await _play_with_viz(final)
    except Exception as e:
        await emit("error", msg="audio: %s" % e)
    await set_state("idle")
    return {"ok": True}


@app.post("/api/reset_memory")
async def api_reset_memory():
    history.clear()
    await emit("info", msg="conversation memory cleared")
    return {"ok": True}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000, log_level="warning")
