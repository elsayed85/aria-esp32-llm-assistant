"""The live telemetry poller: one loop asking the board how it is, fanned out to browsers.

The board is **pull-only** — it answers STATUS and RTC over TCP and never pushes — so
somebody has to ask. Doing it once server-side rather than per browser tab is what keeps a
weak-WiFi, single-connection device usable: the dashboards get pushed updates and tick the
clock and uptime locally in between, so the tiles feel live without N clients polling.

Two things it deliberately does *not* do:

* poll when nobody is watching — an idle dashboard-less server leaves the board alone;
* poll while the board is busy — STATUS would queue behind a call or a track on the
  half-duplex link and time out, and the answer would be stale anyway.

It also carries the two self-healing behaviours, because this is the only thing that runs on
a timer no matter what else broke: the stuck-state watchdog, and a heartbeat that re-asserts
the true UI state in case a transition event was lost.
"""
import asyncio
import json

FIRST_DELAY = 1.0           # let the app finish starting before the first board round-trip
POLL_WAIT = 0.4             # how long a poll waits for its turn on the wire before skipping
POLL_TIMEOUT = 2.0          # and how long it waits for the answer: there's another poll in a
POLL_TRIES = 1              # few seconds, so a miss must not hold the wire for a full retry


class StatusPoller:
    """Owns the telemetry cadence and the last snapshot each new browser is replayed."""

    def __init__(self, board, bus, states, presence, floor, call, period, rtc_every):
        self.board = board
        self.bus = bus
        self.states = states
        self.presence = presence
        self.floor = floor
        self.call = call
        self.period = period          # seconds between board queries
        self.rtc_every = rtc_every    # refresh the on-board clock every Nth poll
        self.last_status = {}         # replayed to a dashboard that connects mid-session
        self.last_rtc = {}
        self._polls = 0

    # ---------- the loop ----------
    async def run(self):
        """Poll forever. Survives its own failures: a dead poller means a dashboard that
        silently stops updating (and no watchdog) until the server is restarted."""
        await asyncio.sleep(FIRST_DELAY)
        while True:
            try:
                await self.tick()
            except Exception as e:
                await self.bus.emit("error", msg="telemetry: %s" % e)
            await asyncio.sleep(self.period)

    async def tick(self):
        """One cycle: watchdog, heartbeat, then telemetry if it's worth asking for."""
        await self.recover_if_stuck()
        if not self.bus.watching:
            return
        # Heartbeat the true UI state (WS-only, no board round-trip). If a 'state'
        # transition was dropped or delayed by a WiFi hiccup, this re-asserts reality within
        # a cycle, so the caption can't sit on 'listening'/'speaking' when the device isn't.
        # The browser ignores a re-assert of what it already shows, so there's no flicker.
        await self.bus.emit("state", state=self.states.current())
        if not (self.presence.connected and self.idle()):
            return
        await self.poll_status()
        if self._polls % self.rtc_every == 0:
            await self.poll_rtc()
        self._polls += 1

    def idle(self):
        """Is the board free to answer? Anything else owning it means don't ask."""
        return (self.states.current() == "idle" and not self.call.active
                and not self.floor.streaming)

    async def recover_if_stuck(self):
        """A short-lived state that never advanced means a turn hung on the board/WiFi.

        Force back to idle (ending a dead call) so the UI recovers on its own instead of
        sitting on "Listening" or "Thinking" forever. The per-state limits live in the state
        contract, and states with no limit (idle, music) are never touched.
        """
        limit = self.states.stuck_limit()
        if not (limit and self.states.age() > limit):
            return
        await self.bus.emit("error", msg="recovered a stuck '%s' — check the device/WiFi"
                                        % self.states.current())
        if self.call.active:
            await self.call.end()
        else:
            await self.states.set("idle")

    # ---------- one query each ----------
    async def poll_status(self):
        """Query the board once and broadcast a parsed snapshot."""
        try:
            # A short wait, not the default: this runs every few seconds, so if the wire is
            # busy it should stand aside and try again next cycle rather than queue.
            data = json.loads(await asyncio.to_thread(
                self.board.command, "STATUS", timeout=POLL_TIMEOUT, tries=POLL_TRIES,
                wait=POLL_WAIT))
            data["connected"] = True
        except Exception:
            data = {"connected": False}
        self.presence.observe(data["connected"])   # the freshest reachability signal we get
        # Carry the call flag so a dashboard can self-heal a stuck "In call" UI if it missed
        # the call=False event (a device-side hang-up during a WS hiccup). This only runs
        # when NOT in a call, so it's always False here — it clears a lingering call UI,
        # it never toggles one mid-call.
        data["call"] = self.call.active
        self.last_status = data
        await self.bus.emit("status", **data)
        return data

    async def poll_rtc(self):
        """Refresh the board's own clock reading. Failure is silent: the dashboard keeps
        ticking the last one locally, which is better than a scary toast every cycle."""
        try:
            rtc = json.loads(await asyncio.to_thread(
                self.board.command, "RTC", timeout=POLL_TIMEOUT, tries=POLL_TRIES,
                wait=POLL_WAIT))
        except Exception:
            return None
        self.last_rtc = rtc
        await self.bus.emit("rtc", **rtc)
        return rtc


__all__ = ["StatusPoller", "FIRST_DELAY"]
