"""What Aria is *doing*, as opposed to what mood she is in — the second UI contract.

``server/states.py`` answers "how does she feel right now": twelve states, one at a time,
driving the orb's colour and the device's ring. It deliberately says nothing about *why*.
That was fine until the assistant grew twenty-five tools, at which point every one of them —
checking the weather, downloading a song, writing to long-term memory — collapsed into the
same orange "Using tools…" pill. The dashboard could show the mood and nothing else.

This module is the missing half: **provenance**. It declares the tool families and pipeline
steps, and :class:`Activity` narrates a turn onto the event bus as it happens. Same shape as
the states contract, for the same reason — declare a family here and the browser derives its
shape, colour and wording from it, so nothing is hand-maintained twice.

Three things are published, all of them transient (unlike ``state``, there is nothing to
replay to a reconnecting dashboard — a turn either is or isn't in flight):

``turn``
    ``{id, phase: "start"|"end", trigger}`` — brackets one interaction, so the browser can
    group everything between them and start a fresh timeline.
``step``
    ``{turn, name, at: "start"|"end", ms}`` — one pipeline stage. This is where the work that
    was previously invisible surfaces: the speculative transcript, the early-head TTS, which
    listening path actually ran.
``tool``
    ``{turn, id, name, family, phase, label, ok, ms, detail}`` — one tool call, in three
    beats. See :class:`Activity.tool_decided` for why there are three.
"""
import itertools
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Family:
    """One group of tools, and how the dashboard should draw it."""

    label: str        # short human name for the group ("Music")
    verb: str         # narration fallback when a tool has no preview ("Cueing up")
    shape: str        # three.js primitive the satellite is built from
    rgb: tuple        # accent colour (r, g, b), natural order


#: The tool families. A tool declares its own ``family`` (see :attr:`server.tools.base.Tool
#: .family`); this table says what that family *looks* like. Shapes are all cheap primitives —
#: the orb scene already carries a 2000-point nebula, and a handful of low-poly satellites on
#: top of it costs nothing measurable.
#: ``verb`` is a whole sentence, not a prefix: a tool's :meth:`~server.tools.base.Tool.preview`
#: returns a complete phrase ("Checking the weather in Cairo") and this is what the caption
#: falls back to when it returns nothing. Gluing a family verb onto a tool's noun read badly
#: in every direction that matters — "Remembering prefers tea over coffee" — so neither half
#: tries to complete the other.
FAMILIES = {
    "info":   Family("Information", "Looking something up",   "octahedron",   (96, 165, 250)),
    "web":    Family("Web search",  "Searching the web",      "torusknot",    (56, 189, 248)),
    "music":  Family("Music",       "Sorting out the music",  "torus",        (167, 139, 250)),
    "device": Family("Device",      "Adjusting the device",   "box",          (34, 211, 238)),
    "memory": Family("Memory",      "Checking what I know",   "dodecahedron", (250, 204, 21)),
    "alerts": Family("Timers",      "Setting that up",        "cylinder",     (249, 115, 22)),
    "speech": Family("Voice",       "Preparing a voice clip", "icosahedron",  (244, 114, 182)),
    "call":   Family("Call",        "Wrapping up the call",   "tetrahedron",  (148, 163, 184)),
    "other":  Family("Tool",        "Working on it",          "octahedron",   (148, 163, 184)),
}

DEFAULT_FAMILY = "other"


@dataclass(frozen=True)
class Step:
    """One stage of a turn, as it appears on the timeline strip."""

    label: str
    rgb: tuple


#: The pipeline stages, in the order they happen. Declaration order is display order, exactly
#: like ``STATES`` — the browser lays the timeline out by iterating this.
STEPS = {
    "listen":     Step("Listening",    (34, 197, 94)),
    "transcribe": Step("Transcribing", (56, 189, 248)),
    "think":      Step("Thinking",     (245, 165, 36)),
    "tools":      Step("Tools",        (249, 115, 22)),
    "voice":      Step("Voicing",      (167, 139, 250)),
    "speak":      Step("Speaking",     (167, 139, 250)),
}

#: How a turn was started. Shown on the timeline so a button turn and a typed one are
#: distinguishable after the fact.
TRIGGERS = ("orb", "button", "call", "typed", "alert")

#: A tool's three beats, in order. See :meth:`Activity.tool_decided`.
PHASES = ("decided", "running", "done")

#: Tool arguments are echoed back to the browser as a short phrase, and they are not always
#: innocuous — ``remember`` carries a fact about the user by definition. Previews are cut to
#: this at the source rather than in the browser, so the long form never leaves the process.
#: Sized for one line under the orb at the caption's font size.
PREVIEW_CHARS = 64


def contract():
    """JSON-able dict of the whole contract, for ``window.__ACTIVITY__`` + /api/activity."""
    return {
        "families": {n: {"label": f.label, "verb": f.verb, "shape": f.shape,
                         "rgb": list(f.rgb)} for n, f in FAMILIES.items()},
        "steps": {n: {"label": s.label, "rgb": list(s.rgb)} for n, s in STEPS.items()},
        "triggers": list(TRIGGERS),
        "phases": list(PHASES),
    }


def truncate(text, limit=PREVIEW_CHARS):
    """One line, bounded — what a tool preview is allowed to be."""
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class Activity:
    """Narrates one turn onto the event bus.

    Owns the turn counter and the clock, so a step's duration is measured in one place
    instead of every caller subtracting its own timestamps. Injected into the three objects
    that know when something happens — the :class:`~server.brain.llm.Brain` (rounds and tool
    decisions), the :class:`~server.brain.turn.TurnRunner` (pipeline steps) and the
    :class:`~server.tools.base.ToolRegistry` (execution) — rather than reached for as a
    global, which is also what lets a test build one with no bus and assert on nothing.

    **Inert without a bus.** Every method is safe to call when ``bus`` is None; the counter
    still advances. That is the state a unit test gets by default, so instrumentation can
    never be the reason a tool test fails.

    Thread-safe by necessity: tool handlers and the LLM loop run on a worker thread while the
    steps are emitted from the event loop, and both touch the open-call table.
    """

    def __init__(self, bus=None):
        self._bus = bus
        self._ids = itertools.count(1)
        self._turn = 0
        self._open = False
        self._lock = threading.Lock()
        self._started = {}          # call id -> monotonic start, for the "done" duration

    # ---- reading ----
    @property
    def turn(self):
        """The turn currently being narrated (0 before the first one)."""
        return self._turn

    @property
    def open(self):
        """Is a turn in flight? Lets a stage that can *either* start a turn or continue one
        (speaking, which follows listening in a voice turn but starts a typed one) ask rather
        than guess."""
        return self._open

    # ---- publishing ----
    def _emit(self, t, **data):
        """Publish from anywhere. The bus's threadsafe path works on the loop too (it just
        schedules a coroutine), so callers don't have to know which thread they're on."""
        if self._bus is not None:
            self._bus.emit_threadsafe(t, **data)

    # ---- turns ----
    def begin_turn(self, trigger="orb"):
        """Open a turn and return its id. Everything until :meth:`end_turn` belongs to it."""
        with self._lock:
            self._turn = next(self._ids)
            self._open = True
            self._started.clear()   # a previous turn's unfinished calls are not this one's
            turn = self._turn
        self._emit("turn", id=turn, phase="start",
                   trigger=trigger if trigger in TRIGGERS else "orb")
        return turn

    def ensure_turn(self, trigger="orb"):
        """Open a turn only if one isn't already running.

        A spoken turn is opened by the listening stage and the reply continues it; a typed one
        has no listening stage and is opened by the reply itself. Both call this, so neither
        has to know which case it's in.
        """
        return self._turn if self._open else self.begin_turn(trigger)

    def end_turn(self):
        """Close the current turn. Harmless if none is open."""
        with self._lock:
            turn, self._open = (self._turn if self._open else 0), False
        if turn:
            self._emit("turn", id=turn, phase="end")

    # ---- pipeline steps ----
    def step_start(self, name):
        """Mark a stage as started and return a token to close it with.

        The token is just the start time — the caller holds it across an await rather than
        this object holding per-stage state, so two overlapping stages (transcription running
        *during* the endpoint wait, which is the whole point of the speculative path) can't
        clobber each other.
        """
        self._emit("step", turn=self._turn, name=name, at="start")
        return time.monotonic()

    def step_end(self, name, token=None, **meta):
        """Close a stage, reporting how long it took and anything worth knowing about it."""
        ms = None if token is None else round((time.monotonic() - token) * 1000)
        self._emit("step", turn=self._turn, name=name, at="end", ms=ms, **meta)

    # ---- tools ----
    def tool_decided(self, call_id, name, family):
        """Claude has *started writing* a call to this tool.

        This arrives from the streaming ``content_block_start`` event, which carries the tool
        name before its arguments have finished generating — typically a second or more
        before the handler runs, and the only signal at all for ``web_search``, which
        executes on Anthropic's side and so never reaches the local dispatcher.

        Hence three beats rather than two: the satellite appears the moment the model commits
        to the call, brightens when the work actually starts, and resolves when it finishes.
        """
        self._emit("tool", turn=self._turn, id=call_id, name=name, family=family,
                   phase="decided")

    def tool_running(self, call_id, name, family, label=""):
        """The handler is executing. ``label`` is the tool's own phrase for the call
        ("Checking the weather in Cairo").

        Bounded **here** rather than in each tool. Twenty-five tools compose their own
        phrases out of model-supplied arguments, and a tool that forgot to cut a 400-character
        track name would otherwise put all 400 on the wire — the guarantee has to live at the
        one place everything leaves through, not in every place that writes one.
        """
        with self._lock:
            self._started[call_id] = time.monotonic()
        self._emit("tool", turn=self._turn, id=call_id, name=name, family=family,
                   phase="running", label=truncate(label))

    def tool_done(self, call_id, name, family, ok=True, detail=""):
        """The handler returned (or failed). Duration is measured from :meth:`tool_running`,
        so it is execution time, not time-since-the-model-thought-of-it."""
        with self._lock:
            started = self._started.pop(call_id, None)
        ms = None if started is None else round((time.monotonic() - started) * 1000)
        self._emit("tool", turn=self._turn, id=call_id, name=name, family=family,
                   phase="done", ok=bool(ok), ms=ms, detail=truncate(detail))


__all__ = ["FAMILIES", "STEPS", "TRIGGERS", "PHASES", "DEFAULT_FAMILY", "PREVIEW_CHARS",
           "Family", "Step", "Activity", "contract", "truncate"]
