"""The board's four buttons, polled and acted on.

This is what makes the device usable with no laptop open at all: press K2 and talk. The
firmware **latches** a press locally and the server collects it with BTNGET, so a press is
never missed between polls — it just waits for the next one. That's why the cadence can back
off to ~1.2s when nothing is happening, which matters on a weak-WiFi board where every idle
TCP round-trip competes with real audio.

That back-off used to be the floor on how fast a press could be *noticed*. It isn't any more: the
board now opens a connection the moment a button latches (server/device/events.py) and this loop
wakes straight up. The latch and BTNGET are unchanged and remain the source of truth — the nudge
only shortens the wait, so losing one costs a second rather than a press.

The mapping, all of it:

* **K1 / K3** — volume, already applied on the board; the server only reports it.
* **K2 tap** — one press-to-talk turn (listen → reply).
* **K2 held ~0.7s** — start a hands-free call (the firmware reports this as ``call``).
* **BOOT** — start a new conversation, i.e. clear the LLM's memory.
* **any press while an alert is sounding** — dismiss it, and nothing else.

One subtlety worth knowing about: closing the mic socket at the end of a call or a recording
looks to the firmware exactly like a K2 press, so a phantom latch is left behind. The call
owns that window (:meth:`~server.brain.call.CallSession.swallowing`) and this loop consumes
one press inside it — without that, the orb would start speaking on its own after every call.
"""
import asyncio
import json
import time


POLL_WAIT = 0.1             # a latch poll yields the wire instead of queueing for it
POLL_TIMEOUT = 1.5          # and gives up quickly: the press stays latched for the next one
POLL_TRIES = 1


class ButtonWatcher:
    """Polls the latch while the device is idle, and runs what each press means."""

    START_DELAY = 2.0          # let the app settle before the first board round-trip
    FAST_POLL = 0.25           # right after activity: stay responsive to follow-ups
    IDLE_POLL = 1.2            # nothing happening: back off and leave the board alone
    BUSY_FAST_SECS = 10        # something's running -> poll fast once it frees up
    PRESS_FAST_SECS = 10       # a press -> expect another one soon
    SWALLOW_FAST_SECS = 3      # a phantom latch -> the next real press is probably close
    MISS_TONE = "TONE 300 150"     # audible "didn't catch that"
    RESET_TONE = "TONE 660 100"    # confirms a cleared conversation
    ERROR_BLINK_SECS = 1.7     # let the board's red blink finish (it auto-reverts ~1.6s)
    SUCCESS_SWELL_SECS = 1.3   # ditto the green swell (~1.2s)

    def __init__(self, board, bus, states, floor, call, scheduler, turns, brain,
                 spawn=None):
        self.board = board
        self.bus = bus
        self.states = states
        self.floor = floor
        self.call = call
        self.scheduler = scheduler
        self.turns = turns
        self.brain = brain
        # A turn is spawned rather than awaited, so the loop keeps polling during it (that's
        # how a second press can interrupt). Injected so tests can run it inline.
        self._spawn = spawn or asyncio.create_task
        self._fast_until = 0.0
        # Set by the board's nudge (server/device/events.py) to cut the current sleep short.
        # Created inside run(), not here: on Python 3.9 an asyncio.Event binds to the loop that
        # exists when it's constructed, and Aria is built before the loop is running.
        self._nudged = None

    # ---------- the loop ----------
    async def run(self):
        """Poll forever. Survives its own failures: a dead watcher means the device's
        buttons stop working with nothing on screen to say why."""
        self._nudged = asyncio.Event()
        await asyncio.sleep(self.START_DELAY)
        await self.drain()
        while True:
            await self.wait()
            try:
                await self.tick()
            except Exception as e:
                await self.bus.emit("error", msg="buttons: %s" % e)

    async def wait(self):
        """Sleep until the next poll is due — or until the board says a press is waiting.

        The cadence below is a back-off for a weak-WiFi board, and it was also the floor on how
        fast a press could be noticed (up to IDLE_POLL, ~1.2 s). The nudge removes that without
        removing the back-off: the loop still can't poll faster than the board can cope with, it
        just doesn't sit out a whole sleep when there is definitely something to collect.
        """
        if self._nudged is None:
            await asyncio.sleep(self.delay())
            return
        try:
            await asyncio.wait_for(self._nudged.wait(), timeout=self.delay())
        except asyncio.TimeoutError:
            pass
        self._nudged.clear()

    def nudge(self):
        """The board reported a press. Call from the event loop."""
        if self._nudged is not None:
            self._nudged.set()

    def delay(self):
        return self.FAST_POLL if time.time() < self._fast_until else self.IDLE_POLL

    async def drain(self):
        """Clear anything latched before we started acting on presses, so a latch left over
        from before a server restart doesn't fire a spurious turn on boot."""
        try:
            await asyncio.to_thread(self.board.command, "BTNGET")
        except Exception:
            pass

    def busy(self):
        """Half-duplex: don't poll mid-turn, mid-call or mid-playback."""
        return (self.states.current() != "idle" or self.call.active
                or self.floor.streaming)

    async def tick(self):
        """One poll. Returns the button that was acted on, or None."""
        if self.busy():
            self._quicken(self.BUSY_FAST_SECS)
            return None
        try:
            # Barely any wait: presses are latched on the board, so a poll that can't get the
            # wire loses nothing by skipping — and it leaves the wire for whatever is using it.
            data = json.loads(await asyncio.to_thread(
                self.board.command, "BTNGET", timeout=POLL_TIMEOUT, tries=POLL_TRIES,
                wait=POLL_WAIT))
        except Exception:
            return None            # unreachable board or a partial reply: try again later
        return await self.handle(data)

    async def handle(self, data):
        """Act on one BTNGET answer."""
        btn = data.get("btn")
        if btn and self.call.swallowing():
            # A phantom latch from a just-ended call/record. Consume it once so it can't
            # start a turn on its own.
            self.call.consume_swallow()
            self._quicken(self.SWALLOW_FAST_SECS)
            return None
        if btn:
            self._quicken(self.PRESS_FAST_SECS)
        if self.scheduler.any_ringing:
            # An alert is sounding: ANY press silences it, and is not also a talk/volume
            # press. This is the one time a button means something else entirely.
            if btn:
                self.scheduler.dismiss()
                await self.bus.emit("info", msg="⏰ Dismissed")
                return btn
            return None
        # Every press is reflected on the dashboard with what it meant.
        if btn == "k1":
            await self.bus.emit("info", msg="🔉 Volume down → %d%%" % data.get("vol", 0))
        elif btn == "k3":
            await self.bus.emit("info", msg="🔊 Volume up → %d%%" % data.get("vol", 0))
        elif btn == "k2":
            await self.bus.emit("info", msg="🎤 Talk — listening for one turn")
            self._spawn(self.talk())
        elif btn == "call":
            await self.call.start()               # announces "📞 call started" itself
        elif btn == "boot":
            self._spawn(self.new_conversation())  # announces the cleared memory itself
        else:
            return None
        return btn

    def _quicken(self, secs):
        self._fast_until = time.time() + secs

    # ---------- what the presses do ----------
    async def talk(self):
        """One press-to-talk turn: listen → respond.

        Feedback is sound and colour together: the firmware beeps on listen, the ring waves
        green/violet while you talk and while it speaks, and a low tone plus a red blink says
        nothing was caught.
        """
        try:
            text = await self.turns.listen_ptt()
            if not text:
                await asyncio.to_thread(self.board.command, self.MISS_TONE)
                await self.states.set("error")            # red blink, auto-reverts
                await self.bus.emit("you", text="(didn't catch that — press again)")
                await self._settle("error", self.ERROR_BLINK_SECS)
                return
            await self.bus.emit("you", text=text)
            await self.turns.respond(text)
            await self.states.set("idle")
        except Exception as e:
            await self.bus.emit("error", msg="button talk: %s" % e)
            await self.states.set("idle")

    async def new_conversation(self):
        """BOOT = forget the conversation, with a tone and a green swell to confirm."""
        self.brain.forget()
        try:
            await asyncio.to_thread(self.board.command, self.RESET_TONE)
        except Exception:
            pass
        await self.states.set("success")
        await self.bus.emit("info", msg="🆕 new conversation — memory cleared")
        await self._settle("success", self.SUCCESS_SWELL_SECS)

    async def _settle(self, shown, secs):
        """Let a short confirmation state play out, then release the poll gate.

        The loop won't read a press while the state isn't idle, so leaving 'error' or
        'success' set would swallow the next one. Only reset if that state is still showing:
        anything newer has taken over legitimately.
        """
        await asyncio.sleep(secs)
        if self.states.current() == shown:
            await self.states.set("idle")


__all__ = ["ButtonWatcher"]
