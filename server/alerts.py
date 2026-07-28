"""Timers, alarms and reminders.

Alerts survive a restart: ``fire_at`` is absolute epoch time, so the persisted set can be
re-armed on startup and anything already past fires immediately.

The ring is deliberately **gentle and self-limiting** — a soft two-note chime plus a single
spoken announcement, then a couple of quiet reminder chimes, and it stops on its own. It
never escalates and never rings forever. Dismissing it (any button on the device, or Stop
on the dashboard) silences it at once.
"""
import asyncio
import datetime
import re
import sqlite3
import time

from server import session as sess

CLOCK = re.compile(r"^\s*(\d{1,2})[:.h ]?(\d{2})?\s*(am|pm)?\s*$", re.I)
CHIME = [(880, 170), (1175, 230)]      # soft, friendly two-note rise


def spoken_duration(secs):
    """Format a duration for speech: '1 minute 30 seconds', '2 hours 5 minutes'.

    Seconds are dropped once hours are involved, because "1 hour 3 minutes 7 seconds" is
    not how anyone says it.
    """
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


def clock_delay(spoken, tz):
    """Seconds until the next occurrence of a spoken clock time, or None if unparseable.

    Accepts the shapes people actually say — "7:30", "9am", "6:45 pm", "18.00", "7h30" —
    and always resolves forwards, so "7:30" said at 9am means tomorrow morning.
    """
    if not spoken:
        return None
    m = CLOCK.match(str(spoken).strip())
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
        now = datetime.datetime.now(ZoneInfo(tz))
    except Exception:
        return None
    target = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if target <= now:
        target += datetime.timedelta(days=1)
    return (target - now).total_seconds()


class AlertScheduler:
    """Owns the pending set, the sounding set, and their rows in the state database.

    ``speak`` is injected (an ``async (lease, text, delivery)`` callable) so the scheduler
    doesn't own text-to-speech; ``floor`` is the device floor, so each ping serialises
    against replies and calls instead of talking over them.
    """

    def __init__(self, bus, states, board, floor, speak, db,
                 pings=3, gap=18, tz="UTC", clock=None):
        self.bus = bus
        self.states = states
        self.board = board
        self.floor = floor
        self.speak = speak
        #: the shared state database (server/store.py) — the only place alerts are persisted
        self.db = db
        # The board's RTC alarm, mirrored so a pending alert can ring with this process gone.
        # Optional: without it everything below behaves exactly as it did before.
        self.clock = clock
        self.pings = pings          # gentle attention pings when an alert fires
        self.gap = gap              # seconds between pings; self-stops after the last
        self.tz = tz
        self.pending = {}           # aid -> {"id", "fire_at", "label"}
        self.ringing = {}           # aid -> {"stop": asyncio.Event, "label": str}
        self._seq = 0
        self._loop = None

    def bind(self, loop):
        """Remember the main loop so worker threads (tool handlers) can arm alerts."""
        self._loop = loop

    # ---------- the board's own alarm ----------
    def mirror_soon(self):
        """Re-point the board's alarm at the soonest pending alert, off the caller's thread.

        The telemetry poller does this on its own cadence too, so this is about promptness
        rather than correctness — and promptness cuts both ways: an alert armed now should be
        survivable immediately, and one just cancelled should stop being able to ring the device
        without waiting for the next poll.

        It never blocks the caller. Tools run on worker threads and would otherwise wait out a
        board round trip before answering, and ``cancel_all`` runs on the event loop, where a
        blocking socket write is much worse than a slow one.
        """
        if self.clock is None or self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._mirror(), self._loop)

    async def _mirror(self):
        pending = self.sorted_pending()
        await asyncio.to_thread(self.clock.mirror,
                                pending[0]["fire_at"] if pending else None)

    @property
    def any_ringing(self):
        """True while anything is sounding — a device button press then dismisses it
        rather than starting a talk turn."""
        return bool(self.ringing)

    # ---------- scheduling ----------
    def schedule(self, delay, label):
        """Register an alert and arm its firing coroutine. Returns its id, or None."""
        if self._loop is None or not delay:
            return None
        delay = max(1, int(delay))
        self._seq += 1
        aid = self._seq
        self.pending[aid] = {"id": aid, "fire_at": time.time() + delay, "label": label}
        self.save()
        asyncio.run_coroutine_threadsafe(self._run(aid, delay), self._loop)
        self.publish_soon()             # refresh the dashboard timer panel live
        return aid

    def cancel(self, aid):
        """Cancel one pending alert by id. The armed coroutine no-ops when it wakes."""
        if self.pending.pop(aid, None) is None:
            return False
        self.save()
        return True

    def cancel_all(self):
        """Cancel everything pending and silence anything sounding. Returns the count."""
        n = len(self.pending) + len(self.ringing)
        self.pending.clear()
        if self.ringing and self._loop is not None:
            self._loop.call_soon_threadsafe(self.dismiss)
        self.save()
        return n

    def find_by_label(self, text):
        """First pending alert whose label contains ``text`` (case-insensitive)."""
        needle = (text or "").lower()
        for aid, a in sorted(self.pending.items()):
            if needle in a["label"].lower():
                return aid
        return None

    def sorted_pending(self):
        return sorted(self.pending.values(), key=lambda a: a["fire_at"])

    # ---------- ringing ----------
    def dismiss(self, which=None):
        """Silence a sounding alert (or all of them). Returns how many were silenced.

        Sets each alert's stop Event so its ring loop wakes, and cancels the device floor
        **only if an alert holds it**, so a mid-playback announcement cuts off at once.
        Scoping that cancel is what stops a timer dismiss also killing unrelated music.
        Must be called on the main loop.
        """
        n = 0
        for aid, r in list(self.ringing.items()):
            if (which is None or aid == which) and not r["stop"].is_set():
                r["stop"].set()
                n += 1
        if n:
            self.floor.cancel(sess.ALERT)
        return n

    async def _run(self, aid, delay):
        """Wait, then sound the alert until dismissed or self-limited."""
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        a = self.pending.pop(aid, None)
        if a is None:
            return                              # cancelled while waiting
        self.save()                             # it fired — drop it from the persisted set
        label = a["label"]
        stop = asyncio.Event()
        self.ringing[aid] = {"stop": stop, "label": label}
        await self.publish()                    # dashboard shows it ringing, with Stop
        try:
            for i in range(self.pings):
                if stop.is_set():
                    break
                await self._ping(label, announce=(i == 0), stop=stop)
                if i < self.pings - 1:          # wait, but wake early on dismiss
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=self.gap)
                    except asyncio.TimeoutError:
                        pass
        finally:
            self.ringing.pop(aid, None)
            await self.publish()

    async def _ping(self, label, announce, stop):
        """One chime, and on the first ping one calm spoken announcement."""
        async with self.floor.claim(sess.ALERT) as lease:
            if stop.is_set():
                return
            await self.bus.emit("info", msg="⏰ %s" % label)
            await self.states.set("speaking")
            try:
                for hz, ms in CHIME:
                    await asyncio.to_thread(self.board.command, "TONE %d %d" % (hz, ms))
                if announce:
                    await self.speak(lease, label, "warm and gentle, not urgent")
            except Exception as e:
                await self.bus.emit("error", msg="alert: %s" % e)
            await self.states.set("idle")

    # ---------- reporting ----------
    def payload(self):
        """JSON-safe snapshot of everything pending or sounding, for the dashboard panel.

        Countdowns tick client-side from ``fire_at``, so this is only pushed on change.
        """
        now = time.time()
        items = [{"id": a["id"], "label": a["label"], "fire_at": round(a["fire_at"], 1),
                  "remaining": max(0, round(a["fire_at"] - now)), "ringing": False}
                 for a in self.sorted_pending()]
        items += [{"id": aid, "label": r["label"], "fire_at": round(now, 1),
                   "remaining": 0, "ringing": True}
                  for aid, r in self.ringing.items()]
        return items

    async def publish(self):
        await self.bus.emit("alerts", items=self.payload())

    def publish_soon(self):
        """Push the list from a worker thread (tool handlers run off the loop)."""
        self.bus.emit_threadsafe("alerts", items=self.payload())

    # ---------- persistence ----------
    def save(self):
        """Best-effort: losing this must never break a turn.

        Also the one place every mutation passes through — scheduling, cancelling, cancelling
        everything, an alert firing, and reloading after a restart all call it — so it is where
        the board's alarm gets re-pointed at whatever is now soonest.

        The whole pending set is rewritten rather than diffed. There are never more than a handful
        of alerts, and one transaction that always leaves the table matching memory is worth more
        than the microseconds a diff would save.
        """
        try:
            with self.db.connect() as conn:
                conn.execute("DELETE FROM alerts")
                conn.executemany(
                    "INSERT INTO alerts (id, fire_at, label) VALUES (?, ?, ?)",
                    [(a["id"], a["fire_at"], a["label"]) for a in self.pending.values()])
        except sqlite3.Error as e:
            print("alert save failed: %s" % e)
        # Kept even when nothing is pending: ids are read out loud ("cancel number 2"), so
        # reusing one after a cancel would be confusing across a restart.
        self.db.set_meta("alert_seq", self._seq)
        self.mirror_soon()

    def load(self):
        """Re-arm persisted alerts. Anything already past fires ~immediately.

        Call once the loop is running.
        """
        self._seq = max(self._seq, self.db.get_meta("alert_seq", 0))
        now = time.time()
        for row in self.db.query("SELECT id, fire_at, label FROM alerts ORDER BY fire_at"):
            aid = int(row["id"])
            self.pending[aid] = {"id": aid, "fire_at": float(row["fire_at"]),
                                 "label": row["label"]}
            self._seq = max(self._seq, aid)
            asyncio.create_task(self._run(aid, max(1.0, float(row["fire_at"]) - now)))
        self.save()


__all__ = ["AlertScheduler", "spoken_duration", "clock_delay"]
