"""Continuous hands-free call mode: listen → reply → listen … until hung up.

A call can end four different ways, which is why this is its own object:

1. the dashboard's End-call button (:meth:`end`);
2. the ``end_call`` tool, when the model decides the conversation has wrapped up — it
   finishes speaking its sign-off first (:meth:`request_hangup`);
3. a K2 **hold** on the device *between* turns, caught by polling the latched button;
4. a K2 hold *during* a listening turn, caught on the mic reader thread the instant the
   board closes the stream (:meth:`device_hangup_check`) — without that fast path the turn
   would first wait for the cloud VAD to commit.

It also owns the phantom-press grace window. When the SERVER stops a recording it closes
the board's mic socket, and the firmware can't tell that from a real K2 press, so it
latches one. Without swallowing it, hanging up immediately started a new turn — the "the
orb shows speaking on its own" report.
"""
import asyncio
import json
import time

HANGUP_TONE = "TONE 520 120"
EMPTY_TURN_PAUSE = 0.25
# A turn that fails instantly (rather than timing out) would otherwise spin the loop as
# fast as the event loop allows, flooding the dashboard with error events. Back off, and
# give up after a few consecutive failures — something is wrong that talking won't fix.
ERROR_BACKOFF = 1.0
MAX_CONSECUTIVE_FAILURES = 3


class CallSession:
    """Owns call state: whether one is running, and every way it can end."""

    def __init__(self, turns, board, bus, states, floor, listen_gate,
                 max_empties=3, btn_swallow=6.0):
        self.turns = turns
        self.board = board
        self.bus = bus
        self.states = states
        self.floor = floor
        self.listen_gate = listen_gate
        self.max_empties = max_empties      # silent listens before auto-hanging-up
        self.btn_swallow = btn_swallow      # seconds to swallow one phantom press
        self._active = False
        self._hangup_requested = False
        self._task = None
        self.swallow_until = 0.0

    @property
    def active(self):
        return self._active

    def swallowing(self, now=None):
        """True while a phantom latch left by our own mic-socket close should be eaten."""
        return (now or time.time()) < self.swallow_until

    def consume_swallow(self):
        """Eat the grace window after using it once."""
        self.swallow_until = 0.0

    def arm_swallow(self):
        self.swallow_until = time.time() + self.btn_swallow

    # ---------- lifecycle ----------
    async def start(self):
        """Begin a call. Idempotent — used by the dashboard orb AND the device."""
        if self._active:
            return False
        self._hangup_requested = False      # clear any stale flag from a prior call
        self._active = True
        await self.bus.emit("call", active=True)     # sync the browser orb into call UI
        await self.states.set("connecting")          # until the first listen starts
        self._task = asyncio.create_task(self._loop())
        return True

    async def end(self):
        """Hang up, cutting any in-flight speech so it feels instant."""
        self._active = False
        self.listen_gate.stop()
        self.floor.cancel()                 # stop whatever is playing right now
        self.arm_swallow()                  # eat the latch our mic-socket close leaves
        await self.bus.emit("call", active=False)
        # Clear the orb/caption (and the device ring) right away instead of waiting for the
        # loop to wind down through a listen plus the blocking hang-up tone — that lag is
        # what left the dashboard stuck on "Listening"/"Speaking" after a call.
        await self.states.set("idle")

    def request_hangup(self):
        """The end_call tool: hang up AFTER the current reply is spoken.

        Returns False when there is no call, so the tool can say so honestly.
        """
        if not self._active:
            return False
        self._hangup_requested = True
        return True

    # ---------- the loop ----------
    async def _loop(self):
        await self.bus.emit(
            "info", msg="📞 call started — just talk; hold the talk button to hang up")
        empties = 0
        failures = 0
        while self._active and not self._hangup_requested:
            try:
                text = await self.turns.listen(hangup_check=self.device_hangup_check)
                failures = 0                    # the mic works; reset the backoff
                if not self._active:            # a device hold already tore it down
                    break
                if await self.hangup_pending():  # K2-hold latched between turns
                    await self.end()
                    break
                if not text:
                    empties += 1
                    await self.states.set("idle")
                    if empties >= self.max_empties:
                        # Nobody is talking. End the call so the orb doesn't sit on
                        # "Listening" forever — an abandoned call was the original
                        # "it's always Listening" report.
                        await self.bus.emit("info", msg="📞 no answer — ending the call")
                        await self.end()
                        break
                    if empties == 1:
                        await self.bus.emit(
                            "info",
                            msg="still listening — say something, or hold talk to hang up")
                    await asyncio.sleep(EMPTY_TURN_PAUSE)
                    continue
                empties = 0
                await self.bus.emit("you", text=text)
                await self.turns.respond(text)   # the model may call end_call in here
                if not self._active or self._hangup_requested:
                    break
                if await self.hangup_pending():
                    await self.end()
                    break
            except Exception as e:
                failures += 1
                await self.bus.emit("error", msg="call: %s" % e)
                if failures >= MAX_CONSECUTIVE_FAILURES:
                    await self.bus.emit(
                        "info", msg="📞 ending the call — the device isn't responding")
                    await self.end()
                    break
                await asyncio.sleep(ERROR_BACKOFF)
                continue
            if self._active:
                await self.states.set("idle")
        await self._teardown()

    async def _teardown(self):
        self._active = False
        self._hangup_requested = False
        self.arm_swallow()
        # Return the UI to rest FIRST: the confirmation tone below can block for seconds
        # on a slow or unreachable board, and the pill shouldn't be stuck until then.
        await self.states.set("idle")
        await self.bus.emit("call", active=False)
        try:
            await asyncio.to_thread(self.board.command, HANGUP_TONE)
        except Exception:
            pass                                # an unheard confirmation is not an error
        await self.bus.emit("info", msg="📞 call ended")

    # ---------- device-side hang-up detection ----------
    async def hangup_pending(self):
        """True if a K2-hold on the device asked to end the call.

        Runs between turns, when the board is free to answer. Also drains a stale 'k2'
        barge-in latch so it can't fire a spurious turn once the call ends.
        """
        try:
            raw = await asyncio.to_thread(self.board.command, "BTNGET")
            return json.loads(raw).get("btn") == "call"
        except Exception:
            return False

    def device_hangup_check(self):
        """Called on the mic reader thread the instant the board closes the mic stream.

        If a K2-hold latched a hang-up, tear the call down immediately rather than waiting
        for the cloud VAD to commit. The flags are set **synchronously** here so the call
        loop is guaranteed to see ``active == False`` on its very next check; only the
        browser events need the loop. Returns True on hang-up.
        """
        try:
            if json.loads(self.board.command("BTNGET")).get("btn") != "call":
                return False
        except Exception:
            return False
        self._active = False
        self.listen_gate.stop()
        self.floor.cancel()
        # A device-side hang-up must clear the caption and ring too, not just the badge,
        # or the UI lingers on "Listening".
        self.bus.emit_threadsafe("call", active=False)
        self.states.set_threadsafe("idle")
        return True


__all__ = ["CallSession"]
