"""The UI state contract — the single source of truth for what the assistant is
doing right now, shared across all three surfaces so they can't drift apart:

  * the **server** drives state via a :class:`StateMachine` and reads it back with
    ``current()`` / ``age()`` / ``stuck_limit()``;
  * the **browser** derives its caption/colour/animation maps from this contract
    (injected as ``window.__STATES__`` and also served at ``/api/states``);
  * the **firmware** imports a generated fragment (``firmware/states_gen.py``,
    produced from this file) for its ring colours + auto-revert timers.

Change a state in one place (here) and it propagates everywhere. This replaced the old
arrangement where state names, colours, and transitions were hand-maintained in three
files — the root cause of the recurring "device and dashboard out of sync" bugs.

The contract itself (``STATES`` and the maps derived from it) is module-level *data*:
``scripts/gen_states.py`` renders the firmware fragment from it without constructing
anything. The mutable "what are we doing now" lives in a ``StateMachine`` instance.
"""
import asyncio
import threading
import time
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class State:
    caption: str                 # short pill title shown on the dashboard
    subtitle: str                # secondary line under the pill
    rgb: tuple                   # canonical accent colour (r, g, b), natural order
    board: bool                  # forward to the device ring via STATE <name>?
    animated: bool               # show the animated "…" ellipsis in the pill
    revert_ms: Optional[int]     # device auto-reverts to idle after this (None = sticky)
    stuck_secs: Optional[float]  # server watchdog recovers if stuck longer (None = no limit)


# ---- THE contract (declaration order = display order) ----
# board=False states (listening/speaking/music) are driven live on-device by the
# reactive record/play gradients, so the server never forwards them.
STATES = {
    "idle":          State("Ready",         "Tap the orb or press Space to talk.", (127, 214, 255), True,  False, None, None),
    "listening":     State("Listening",     "Speak now — I stop when you pause.",  (34, 197, 94),   False, True,  6000, 25.0),
    "thinking":      State("Thinking",      "Working out a good answer.",          (245, 165, 36),  True,  True,  None, 45.0),
    "tool":          State("Using tools",   "Looking that up for you…",            (249, 115, 22),  True,  True,  None, 45.0),
    "speaking":      State("Speaking",      "Watch the orb move with the sound.",  (167, 139, 250), False, True,  None, None),
    "music":         State("Playing music", "",                                    (167, 139, 250), False, False, None, None),
    "connecting":    State("Connecting",    "Reaching your device.",               (34, 211, 238),  True,  True,  None, 25.0),
    "ready":         State("Ready",         "Tap the orb to talk.",                (52, 211, 153),  True,  False, 1200, None),
    "success":       State("Done",          "Ready when you are.",                 (52, 211, 153),  True,  False, 1200, None),
    "error":         State("Hmm",           "Something went wrong — try again.",   (239, 75, 75),   True,  False, 1600, None),
    "disconnecting": State("Goodbye",       "Disconnecting from the device.",      (148, 163, 184), True,  False, 1200, None),
    "off":           State("Off",           "",                                    (0, 0, 0),       True,  False, None, None),
}

DEFAULT = "idle"
BOARD_STATES = frozenset(n for n, s in STATES.items() if s.board)
STUCK_SECS = {n: s.stuck_secs for n, s in STATES.items() if s.stuck_secs}


def contract():
    """JSON-able dict of the whole contract, for ``window.__STATES__`` + /api/states."""
    return {n: {"caption": s.caption, "subtitle": s.subtitle, "rgb": list(s.rgb),
                "board": s.board, "animated": s.animated,
                "revert_ms": s.revert_ms, "stuck_secs": s.stuck_secs}
            for n, s in STATES.items()}


class StateMachine:
    """The authoritative "what are we doing now", plus its two side effects.

    A transition does three things: update the value, broadcast it to the browsers, and —
    for board-visible states — forward it to the device ring. The forward is **coalesced
    (latest-wins)** through a single worker so a burst of transitions can't pile up behind
    the board's blocking TCP round-trip.

    Unconfigured (no bus/loop wired yet) it is inert but still tracks the value, which is
    what makes it usable in tests without an event loop.
    """

    def __init__(self, states=None, default=DEFAULT):
        self.states = states if states is not None else STATES
        self.board_states = frozenset(n for n, s in self.states.items() if s.board)
        self._current = default
        self._since = time.time()
        self._lock = threading.Lock()
        self._bus = None
        self._loop = None
        self._board_cmd = None
        self._pending = None          # latest board state awaiting forward (coalesced)
        self._event = None            # wakes the forward worker
        self._worker = None

    # ---- wiring ----
    def configure(self, bus, loop, board_cmd):
        """Wire the machine to the event bus + board client and start the coalescing
        board-forward worker. Called once from the startup hook."""
        self._bus = bus
        self._loop = loop
        self._board_cmd = board_cmd
        self._event = asyncio.Event()
        self._worker = loop.create_task(self._forward_worker())

    async def aclose(self):
        """Stop the forward worker (called on shutdown)."""
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None

    # ---- reading ----
    def current(self):
        return self._current

    def age(self):
        """Seconds since the current state was entered (for the stuck-state watchdog)."""
        return time.time() - self._since

    def stuck_limit(self):
        s = self.states.get(self._current)
        return s.stuck_secs if s else None

    # ---- writing ----
    def apply(self, name):
        """Lock-guarded read-modify-write; returns whether the state actually changed.
        Pure value update, no side effects — the transition methods add those."""
        with self._lock:
            changed = name != self._current
            if changed:
                self._since = time.time()
            self._current = name
        return changed

    async def set(self, name):
        """Set the state from async (event-loop) code."""
        self.apply(name)
        if self._bus is not None:
            await self._bus.emit("state", state=name)
        if name in self.board_states:
            self._queue_board(name)

    def set_threadsafe(self, name):
        """Same as :meth:`set` but callable from a worker thread (e.g. the LLM tool loop):
        schedules the browser broadcast onto the loop and queues the board forward."""
        self.apply(name)
        if self._bus is not None:
            self._bus.emit_threadsafe("state", state=name)
        if name in self.board_states:
            self._queue_board(name)

    # ---- device ring forward ----
    def _queue_board(self, name):
        """Mark ``name`` as the latest board state to forward and wake the worker.
        Coalescing: only the newest pending state is ever sent to the device."""
        self._pending = name
        if self._loop is not None and self._event is not None:
            try:
                self._loop.call_soon_threadsafe(self._event.set)
            except RuntimeError:
                pass              # loop already closed (shutdown) — nothing to forward

    async def _forward_worker(self):
        """Forward board-visible states to the device ring one at a time, always the
        newest pending one — so a fast burst (e.g. speaking->idle every turn) can't queue
        up behind the board's blocking, 20s-timeout TCP round-trip."""
        while True:
            await self._event.wait()
            self._event.clear()
            name, self._pending = self._pending, None
            if name is None or self._board_cmd is None:
                continue
            try:
                await asyncio.to_thread(self._board_cmd, "STATE %s" % name)
            except Exception:
                pass              # a missed ring update must never break the pipeline


__all__ = ["STATES", "BOARD_STATES", "STUCK_SECS", "DEFAULT", "State",
           "contract", "StateMachine"]
