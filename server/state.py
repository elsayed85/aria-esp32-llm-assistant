"""The UI state contract — the single source of truth for what the assistant is
doing right now, shared across all three surfaces so they can't drift apart:

  * the **server** drives state via ``set_state`` / ``set_state_threadsafe`` and
    reads it via ``current()`` / ``age()`` / ``stuck_limit()``;
  * the **browser** derives its caption/colour/animation maps from this contract
    (injected as ``window.__STATES__`` and also served at ``/api/states``);
  * the **firmware** imports a generated fragment (``firmware/states_gen.py``,
    produced from this file) for its ring colours + auto-revert timers.

Change a state in one place (here) and it propagates everywhere. This replaces the
old arrangement where state names, colours, and transitions were hand-maintained in
three files (dashboard.py, dashboard_v2.html, voice_server.py) — the root cause of
the recurring "device and dashboard out of sync" bugs.

Transitions are wired to the app at startup via ``configure()``:
  * the browser broadcast (the WebSocket ``emit``), and
  * the device-ring forward, **coalesced (latest-wins)** through one task so a burst
    of transitions can't pile up behind the board's blocking TCP round-trip.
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


# ---- runtime value (the single authoritative "what are we doing now") ----
_lock = threading.Lock()
_current = DEFAULT
_since = time.time()

# wired by configure() at app startup:
_emit = None              # async fn(event_type, **data) -> broadcast to browsers
_loop = None              # the asyncio main loop
_board_cmd = None         # blocking fn(line) -> send one text command to the board
_board_pending = None     # latest board state awaiting forward (coalesced)
_board_event = None       # asyncio.Event that wakes the forward worker


def current():
    return _current


def age():
    """Seconds since the current state was entered (for the stuck-state watchdog)."""
    return time.time() - _since


def stuck_limit():
    s = STATES.get(_current)
    return s.stuck_secs if s else None


def _apply(name):
    """Lock-guarded read-modify-write; returns whether the state actually changed."""
    global _current, _since
    with _lock:
        changed = name != _current
        if changed:
            _since = time.time()
        _current = name
    return changed


def configure(emit, loop, board_cmd):
    """Wire the contract to the app's event bus + board client and start the
    coalescing board-forward worker. Call once from the startup hook."""
    global _emit, _loop, _board_cmd, _board_event
    _emit = emit
    _loop = loop
    _board_cmd = board_cmd
    _board_event = asyncio.Event()
    loop.create_task(_board_forward_worker())


def _queue_board(name):
    """Mark ``name`` as the latest board state to forward and wake the worker.
    Coalescing: only the newest pending state is ever sent to the device."""
    global _board_pending
    _board_pending = name
    if _loop is not None and _board_event is not None:
        _loop.call_soon_threadsafe(_board_event.set)


async def _board_forward_worker():
    """Forward board-visible states to the device ring one at a time, always the
    newest pending one — so a fast burst (e.g. speaking->idle every turn) can't
    queue up behind the board's blocking, 20s-timeout TCP round-trip."""
    global _board_pending
    while True:
        await _board_event.wait()
        _board_event.clear()
        name, _board_pending = _board_pending, None
        if name is None or _board_cmd is None:
            continue
        try:
            await asyncio.to_thread(_board_cmd, "STATE %s" % name)
        except Exception:
            pass


async def set_state(name):
    """Set the logical state from async (event-loop) code: update the value,
    broadcast it to browsers, and forward to the device ring if it's a board state."""
    _apply(name)
    if _emit is not None:
        await _emit("state", state=name)
    if name in BOARD_STATES:
        _queue_board(name)


def set_state_threadsafe(name):
    """Same as ``set_state`` but callable from a worker thread (e.g. the _claude
    tool loop): schedules the browser broadcast onto the loop and queues the board
    forward. Replaces the old, duplicated ``_ring_working`` transition path."""
    _apply(name)
    if _emit is not None and _loop is not None:
        asyncio.run_coroutine_threadsafe(_emit("state", state=name), _loop)
    if name in BOARD_STATES:
        _queue_board(name)


__all__ = ["STATES", "BOARD_STATES", "STUCK_SECS", "DEFAULT", "State",
           "contract", "current", "age", "stuck_limit",
           "configure", "set_state", "set_state_threadsafe"]
