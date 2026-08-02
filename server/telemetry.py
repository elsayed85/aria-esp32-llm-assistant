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
import time

from server.device.clock import MIN_LEAD

FIRST_DELAY = 1.0           # let the app finish starting before the first board round-trip
POLL_WAIT = 0.4             # how long a poll waits for its turn on the wire before skipping
POLL_TIMEOUT = 2.0          # and how long it waits for the answer: there's another poll in a
POLL_TRIES = 1              # few seconds, so a miss must not hold the wire for a full retry
#: how close a timer has to be before the board shows its countdown arc. Matches the firmware's
#: TIMER_WINDOW_MS: one LED per remaining minute over seven LEDs.
COUNTDOWN_WINDOW = 7 * 60


class StatusPoller:
    """Owns the telemetry cadence and the last snapshot each new browser is replayed."""

    def __init__(self, board, bus, states, presence, floor, call, period, rtc_every,
                 clock=None, scheduler=None):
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
        # The board's RTC/alarm, and the alerts worth mirroring into it. Both optional so a
        # test can build a poller without them.
        self.clock = clock
        self.scheduler = scheduler
        self._clock_synced = False
        self._countdown = None        # the timer deadline the board has been told about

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
        """One cycle: watchdog, clock upkeep, heartbeat, then telemetry if it's worth asking for."""
        await self.recover_if_stuck()
        # Deliberately ABOVE the `watching` check. Everything below this line exists to feed a
        # browser, so it rightly stops when no browser is connected — but the board's clock and
        # its alarm are device state, and an alert that has to survive this process going away is
        # least likely to have a dashboard open at the time. Gating it on someone watching would
        # have meant the offline alarm only worked while it was least needed.
        await self.keep_clock()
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

    async def keep_clock(self):
        """Set the board's clock once, and keep its alarm pointed at the next alert.

        This lives in the poller rather than at startup or in the scheduler for one practical
        reason each: at startup the board may not be reachable yet, and the scheduler arms
        alerts from worker threads and from the event loop — a blocking board command in either
        place would stall something that matters. Here it is already on a timer, already off the
        loop, and already only runs when the device is free.

        Unlike the telemetry below it, this does NOT wait for the board to look reachable: a
        board that has never answered a STATUS poll (because nobody was watching) would
        otherwise never get its clock set. The clock's own commands are short and single-attempt
        so an absent device costs a fraction of a second here, not a retry storm.
        """
        if self.clock is None or self.floor.streaming:
            return
        if not self._clock_synced:
            if await asyncio.to_thread(self.clock.sync) is None:
                return                     # unreachable this cycle; try again next time
            self._clock_synced = True
            if await asyncio.to_thread(self.clock.collect):
                # It rang while nobody was listening. Say so rather than silently swallowing
                # the one piece of evidence that the offline path worked.
                await self.bus.emit("board", op="ALARM",
                                    data="the device alarm rang while the server was down")
        if self.scheduler is not None:
            pending = self.scheduler.sorted_pending()
            # Two different "next"s, and conflating them cost the backstop: the alarm takes the
            # soonest alert the RTC can actually hold, while the countdown ring takes the soonest
            # alert full stop — a 90-second timer is too short to mirror and is exactly the one
            # the ring should be counting down.
            await asyncio.to_thread(self.clock.mirror, self.clock.pick(pending))
            await self.show_countdown(pending[0]["fire_at"] if pending else None)

    async def show_countdown(self, fire_at):
        """Tell the board how long the soonest timer has left, so it can show the arc itself.

        The board counts down from an absolute deadline, so this tracks *which* deadline it has
        been told about rather than how many seconds are left — otherwise the remaining seconds
        would differ on every poll and this would write to the wire every few seconds for the
        whole life of a timer. Instead there is one write when the soonest timer changes, one when
        it comes within the window, and one to clear it. An idle system never writes at all.
        """
        remaining = None if fire_at is None else fire_at - time.time()
        target = fire_at if (remaining is not None
                             and 0 < remaining <= COUNTDOWN_WINDOW) else None
        if target == self._countdown:
            return
        self._countdown = target
        secs = 0 if target is None else max(1, int(target - time.time()))
        try:
            await asyncio.to_thread(self.board.command, "TIMER %d" % secs,
                                    timeout=POLL_TIMEOUT, tries=POLL_TRIES, wait=POLL_WAIT)
        except Exception:
            self._countdown = None        # unknown board state: re-send next cycle

    def alarm_note(self):
        """Why the board's alarm reads the way it does — the missing half of "none".

        The tile shows what the RTC has armed, and an empty one is a perfectly normal answer:
        the clock matches to the *minute*, so anything sooner than MIN_LEAD is left to the
        server, which is awake and about to ring it anyway. On screen, with no reason given,
        that is indistinguishable from a broken feature — which is how it read the first time
        a short timer worked perfectly and the tile never moved off "none".

        Returns the label of the alert being backed up, a reason there is none, or None when
        there is nothing to explain.
        """
        if self.clock is None or self.scheduler is None:
            return None
        pending = self.scheduler.sorted_pending()
        armed = self.clock.mirrored
        if armed is not None:
            match = [a for a in pending if a["fire_at"] == armed]
            return ("backing up: %s" % match[0]["label"]) if match else None
        if not pending:
            return None                    # nothing to back up; the default footer is honest
        if self.clock.mirrorable(pending[0]["fire_at"]):
            return None                    # mirrorable and about to be armed — say nothing yet
        soon = pending[0]["fire_at"] - time.time() < MIN_LEAD
        return ("under %d min away — too soon to arm, the server has it" % (MIN_LEAD // 60)
                if soon else "too far out for the on-board alarm")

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
        data["alarm_why"] = self.alarm_note()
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
