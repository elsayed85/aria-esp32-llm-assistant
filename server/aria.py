"""Aria, assembled: every service the assistant is made of, built once and wired together.

This is the composition root. Nothing here has any logic of its own — it exists so that
"what Aria consists of" is one readable page, and so that building a second one is possible:
a test gets its own board, its own scheduler and its own conversation instead of reaching
into module globals and putting them back afterwards.

Read it top to bottom and you have the dependency order:

  bus, states, activity       what the browser is told: the mood contract, and the doing one
  floor, listen_gate          who owns the half-duplex device, and the two stop signals
  board, recorder, presence   the device: one TCP connection, the mic, and its reachability
  clock                       the board's RTC + alarm, so a reminder outlives this process
  stt, speech, library        audio in, audio out, and what's on disk
  player                      music, which owns the device while it plays
  db, memory                  the one SQLite state file, and durable facts about the user
  tools                       one class per tool, each given only what it needs
  brain                       the LLM loop and the conversation
  turns                       one interaction: listen -> think -> speak
  call                        hands-free mode, i.e. turns in a loop with four ways to end
  scheduler                   timers/alarms/reminders, persisted across restarts
  poller, buttons             the two background loops

The clients (OpenAI, Anthropic) and the two optional Gemini modules are constructor
arguments, so a test can pass a scripted client and no Gemini at all.
"""
import asyncio

import anthropic
import openai

from server.alerts import AlertScheduler
from server.audio.stt import Transcriber
from server.audio.tts import Speech
from server.brain import Brain
from server.brain.call import CallSession
from server.brain.turn import TurnRunner
from server.bus import EventBus
from server.buttons import ButtonWatcher
from server.device import (BoardClient, BoardClock, BoardRecorder, DevicePresence,
                           NudgeListener)
from server.memory import MemoryStore, openai_embedder
from server.music.library import MusicLibrary
from server.music.player import MusicPlayer
from server.paths import ROOT
from server.pipeline import Activity
from server.session import DeviceFloor, ListenGate
from server.states import StateMachine
from server.store import Database
from server.telemetry import StatusPoller
from server.tools import (EndCallTool, SpeakTextTool, ToolRegistry, WebSearchTool,
                          alert_tools, device_tools, info_tools, memory_tools, music_tools)

# Optional: multilingual speech and Gemini's speech-aware VAD. Missing SDK or key degrades
# to "the speak_text tool isn't offered" and "call mode uses the board's energy VAD".
try:
    from server import gemini_tts
except Exception as _tts_err:                                  # pragma: no cover - env
    gemini_tts = None
    print("gemini_tts unavailable:", _tts_err)

try:
    from server import gemini_ears
except Exception as _ears_err:                                 # pragma: no cover - env
    gemini_ears = None
    print("gemini_ears unavailable, using energy VAD:", _ears_err)

# Explicit timeouts + a single retry, so a bad or absent uplink fails in seconds with
# something we can speak instead of the SDK's default backoff hanging ~60s in silence.
OPENAI_TIMEOUT = 30.0
ANTHROPIC_TIMEOUT = 20.0
#: The one state file. Pending alerts and long-term memories both live here — there is no other
#: persisted state and no fallback format.
STATE_DB = ROOT / "aria.db"


class Aria:
    """One assistant: its services, its wiring, and its two background loops."""

    def __init__(self, cfg, oai=None, claude=None, tts=gemini_tts, ears=gemini_ears,
                 db_path=STATE_DB, nudge_port=None):
        self.cfg = cfg
        srv, home, models, timing, voice = (cfg.server, cfg.server.home, cfg.server.models,
                                            cfg.server.timing, cfg.server.voice)
        self.debug = print if srv.debug else (lambda msg: None)

        self.oai = oai or openai.OpenAI(timeout=OPENAI_TIMEOUT, max_retries=1)
        self.claude = claude or anthropic.Anthropic(timeout=ANTHROPIC_TIMEOUT, max_retries=1)

        self.bus = EventBus()                     # fan-out to the connected dashboards
        # Logical UI state and its whole contract (names, colours, captions, which ones the
        # board mirrors, auto-revert, watchdog limits) live in server/states.py — one source
        # of truth shared with the browser (window.__STATES__) and the firmware.
        self.states = StateMachine()
        # The second UI contract (server/pipeline.py): what she's *doing*, as opposed to how
        # she feels. Injected into the three objects that know when a step happens — the
        # brain, the turn runner and the tool registry — so a turn narrates itself.
        self.activity = Activity(self.bus)
        # `floor` serialises every activity that drives the half-duplex board and makes a
        # stop SCOPED (silencing a timer no longer kills unrelated music); `listen_gate`
        # ends the current listening turn.
        self.floor = DeviceFloor()
        self.listen_gate = ListenGate()

        self.board = BoardClient(cfg.device.board_ip, cfg.device.board_port, cfg.device.fs)
        self.recorder = BoardRecorder(self.board)
        self.presence = DevicePresence(self.board)
        # The board's own RTC + alarm. Set at startup, and given the next pending alert so the
        # device can ring on its own if this process isn't around when it comes due.
        self.clock = BoardClock(self.board)

        # Optional deps degrade inside these: `library.can_download` reflects yt-dlp,
        # `library.tags.available` reflects mutagen.
        self.stt = Transcriber(self.oai, models.stt, models.stt_language)
        self.speech = Speech(self.oai, models.tts, models.tts_voice, voice.default_delivery)
        self.library = MusicLibrary()
        # `in_call` is a callable because call state belongs to the call, not the player: it
        # must not resume into a live call between that call's turns. The call doesn't exist
        # yet at this point, which is the other reason it's late-bound.
        self.player = MusicPlayer(self.board, self.library, self.bus, self.states,
                                  self.floor, in_call=lambda: self.call.active)

        # One SQLite file for everything that has to outlive the process. Opened here, before
        # the two stores that share it.
        self.db = Database(db_path)
        # Long-term memory: durable facts about the user, as distinct from the bounded
        # conversation transcript the Brain keeps. Embeddings come from the OpenAI client
        # already built above, so recall is semantic — and degrade to word matching if that
        # call fails rather than taking the assistant down with them.
        self.memory = MemoryStore(self.db, embed=openai_embedder(self.oai))

        self.tools = ToolRegistry(debug=self.debug, activity=self.activity)
        self.brain = Brain(self.claude, self.tools, self.states, models.llm,
                           models.llm_max_tokens, models.tool_rounds, cfg.system_prompt,
                           voice.default_delivery, tz=home.tz, city=home.city,
                           max_turns=models.history_turns, debug=self.debug,
                           memory=self.memory, activity=self.activity)
        self.turns = TurnRunner(self.brain, self.speech, self.stt, self.recorder, self.board,
                                self.bus, self.states, self.floor, self.listen_gate,
                                self.player, ears=ears, in_call=lambda: self.call.active,
                                debug=self.debug, activity=self.activity)
        self.call = CallSession(self.turns, self.board, self.bus, self.states, self.floor,
                               self.listen_gate, max_empties=timing.call_max_empties,
                               btn_swallow=timing.btn_swallow)
        # `speak` is injected so the scheduler doesn't own text-to-speech; alerts persist to
        # the state database so a restart doesn't silently drop a pending timer.
        self.scheduler = AlertScheduler(self.bus, self.states, self.board, self.floor,
                                        speak=self.turns.speak, db=self.db,
                                        pings=timing.alert_pings, gap=timing.alert_gap,
                                        tz=home.tz, clock=self.clock)

        self.tools.add(*self._tools(tts, timing, home))

        # Telemetry out to the browsers, button presses in from the board. Both own their
        # own cadence; start() launches them.
        self.poller = StatusPoller(self.board, self.bus, self.states, self.presence,
                                   self.floor, self.call, period=timing.status_poll,
                                   rtc_every=timing.rtc_every, clock=self.clock,
                                   scheduler=self.scheduler)
        self.buttons = ButtonWatcher(self.board, self.bus, self.states, self.floor,
                                     self.call, self.scheduler, self.turns, self.brain)
        # The board's fast path in: it connects to us the instant a button latches, so the
        # watcher above doesn't sit out its back-off before noticing. Optional by construction —
        # if the port won't bind, presses simply arrive on the poll cadence as before.
        self.nudges = NudgeListener(
            self.buttons.nudge,
            cfg.device.nudge_port if nudge_port is None else nudge_port)
        self.tasks = []

    def _tools(self, tts, timing, home):
        """Every tool, each given exactly the collaborators it uses.

        web_search is Anthropic's own (it runs server-side); the info tools need nothing at
        all; the rest need the device, the player, the scheduler or the call.
        """
        return [*info_tools(),
                WebSearchTool(city=home.city, region=home.region_name, country=home.country,
                              tz=home.tz, max_uses=timing.web_search_max_uses),
                *music_tools(self.library, self.player, self.presence),
                *device_tools(self.presence, self.bus),
                *alert_tools(self.scheduler, tz=home.tz),
                *memory_tools(self.memory),
                # `tts` is None when the Gemini SDK or key is missing, which the tool
                # reports as unavailable rather than being offered and then apologising.
                SpeakTextTool(tts, self.presence, self.floor, self.player, self.turns),
                EndCallTool(self.call)]

    # ---------- lifecycle ----------
    async def start(self):
        """Bind everything that needs the running loop, then start the background loops.

        Worker threads (the LLM thread, tool handlers) publish events and arm alerts by
        marshalling onto this loop, so it has to be captured once it exists — not at import.
        """
        loop = asyncio.get_running_loop()
        self.bus.bind(loop)                     # let worker threads publish events
        self.states.configure(self.bus, loop, self.presence.command)   # transitions -> board
        self.db.setup()                         # create the state file + schema (before load)
        self.scheduler.bind(loop)               # worker threads can arm alerts from tools
        self.scheduler.load()                   # re-arm alerts that outlived a restart
        self.tasks = [asyncio.create_task(self.poller.run()),
                      asyncio.create_task(self.buttons.run())]
        await self.nudges.start()               # best-effort; logs and carries on if it can't

    async def stop(self):
        """Stop the background loops and the state machine's board-forward worker.

        Without this they outlive the app object, which in a test run means pollers from
        earlier cases still talking to a stubbed board. StateMachine.aclose() has always
        said "called on shutdown" and never was — there was no shutdown path to call it from.
        """
        for task in self.tasks:
            task.cancel()
        self.tasks = []
        await self.nudges.stop()                # release the port for the next instance
        await self.states.aclose()


__all__ = ["Aria", "STATE_DB"]
