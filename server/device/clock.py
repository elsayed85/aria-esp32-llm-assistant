"""The board's own clock and alarm, kept in step with the Mac.

The board has a PCF85063 real-time clock with a battery-backed alarm, and until the firmware
grew ``RTCSET``/``ALARM`` we could only read it. That made two things impossible:

* **the clock was never set.** It ran from whatever it happened to hold, so the dashboard's
  on-board time tile was decorative rather than true, and any future offline behaviour that
  needed a date had nothing to stand on.
* **every alert lived only in this process.** ``AlertScheduler`` arms an ``asyncio`` task and
  persists them so a *restart* doesn't lose them — but if the Mac is asleep, off, or
  simply not running the server when a reminder comes due, nothing rings. The board was awake
  the whole time with a perfectly good alarm sitting idle.

This mirrors the soonest pending alert into that alarm, so the device rings on its own. It is a
backstop, not the primary path: when the server *is* up it fires the alert itself, speaks the
label, and pings repeatedly — all of which the board cannot do. The board's version is a single
chime with no idea what it is for. Which is still infinitely better than silence.

Two properties of the hardware shape the design:

* the alarm matches on **minute**, not second, so anything sooner than ``MIN_LEAD`` is not worth
  mirroring — the server will still be there in ninety seconds' time, and a mirrored alarm would
  only chime a few seconds off;
* it is pinned to the **day of the month** rather than left daily. A daily alarm nobody clears
  rings again 24 hours later, which is a worse failure than not ringing at all.
"""
import json
import time

#: don't bother mirroring anything sooner than this (seconds) — see the note above
MIN_LEAD = 120
#: nor anything further out than the RTC can express unambiguously (a day-of-month match)
MAX_LEAD = 27 * 24 * 3600
#: resync the board clock when it disagrees with the Mac by more than this (seconds)
DRIFT_TOLERANCE = 30
#: How every command here is sent. Short and single-attempt on purpose: this runs on the
#: telemetry cadence whether or not anyone is watching, so an absent board must cost a fraction
#: of a second per cycle rather than the client's full retry budget. Nothing here is urgent —
#: there is always another cycle.
COMMAND_KW = {"timeout": 2.0, "tries": 1, "wait": 0.4}


class BoardClock:
    """Sets the board's clock, and mirrors one pending alert into its alarm.

    Every method is best-effort and returns rather than raises: this is a convenience on top of
    a device that may be unreachable, and a failed mirror must never break the alert that the
    server is perfectly capable of firing itself.
    """

    def __init__(self, board, drift_tolerance=DRIFT_TOLERANCE, command_kw=None):
        self.board = board
        self.drift_tolerance = drift_tolerance
        self.command_kw = COMMAND_KW if command_kw is None else command_kw
        self.mirrored = None          # the fire_at we last pushed, so we don't re-push it

    def _send(self, line):
        return self.board.command(line, **self.command_kw)

    # ---------- the clock ----------
    def read(self):
        """The board's own date+time as a ``struct_time``, or None if it can't be read."""
        try:
            data = json.loads(self._send("RTC"))
            return time.strptime("%s %s" % (data["date"], data["time"]), "%Y-%m-%d %H:%M:%S")
        except Exception:
            return None

    def drift(self, now=None):
        """Seconds the board's clock is off by, or None if it couldn't be read.

        Both sides are read as local wall-clock time, because that is what the RTC holds and
        what the dashboard displays — there is no timezone in a PCF85063.
        """
        board = self.read()
        if board is None:
            return None
        local = time.localtime(now if now is not None else time.time())
        return time.mktime(board) - time.mktime(local)

    def sync(self, now=None, force=False):
        """Write the Mac's local time to the board if it has drifted. Returns what it did.

        Called once at startup rather than on a timer: the RTC is a real crystal, not a guess,
        so it does not need babysitting — it needs to have been set correctly once.
        """
        off = self.drift(now)
        if off is None:
            return None
        if not force and abs(off) <= self.drift_tolerance:
            return "ok"
        stamp = time.localtime(now if now is not None else time.time())
        try:
            self._send(time.strftime("RTCSET %Y-%m-%d %H:%M:%S", stamp))
        except Exception:
            return None
        return "set"

    # ---------- the alarm ----------
    def mirrorable(self, fire_at, now=None):
        """Is this alert far enough out — and near enough in — for the RTC to hold it?"""
        now = now if now is not None else time.time()
        return fire_at is not None and MIN_LEAD <= fire_at - now <= MAX_LEAD

    def pick(self, pending, now=None):
        """The soonest alert worth mirroring out of ``pending`` (sorted), or None.

        Deliberately not "the soonest alert". Handing that over blindly meant a 30-second timer
        *displaced* the mirror of a reminder three hours out: the timer is declined below, the
        decline clears the alarm, and the one alert that genuinely needed a backstop lost it
        until the timer fired. The imminent one is the one that least needs the board — the
        server is right here and about to ring it.
        """
        now = now if now is not None else time.time()
        for a in pending:
            if self.mirrorable(a["fire_at"], now):
                return a["fire_at"]
        return None

    def mirror(self, fire_at, now=None):
        """Arm the board's alarm for the epoch ``fire_at``. Returns True if it was armed.

        Anything too soon or too far out is declined (and clears a stale mirror), so the caller
        can hand over "the next alert, whatever it is" without filtering first.
        """
        now = now if now is not None else time.time()
        if not self.mirrorable(fire_at, now):
            self.clear()
            return False
        if self.mirrored == fire_at:
            return True                    # already armed for exactly this one
        when = time.localtime(fire_at)
        try:
            self._send("ALARM %02d:%02d %d"
                       % (when.tm_hour, when.tm_min, when.tm_mday))
        except Exception:
            return False
        self.mirrored = fire_at
        return True

    def clear(self):
        """Disarm the board alarm, if we armed one."""
        if self.mirrored is None:
            return False
        try:
            self._send("ALARMOFF")
        except Exception:
            return False
        self.mirrored = None
        return True

    def collect(self):
        """Did the board's alarm go off while the server wasn't running? Clears the latch.

        Answering this is the reason the firmware latches at all: the chime already happened
        without us, and this is how the assistant finds out it happened so it can say so.
        """
        try:
            data = json.loads(self._send("ALARMGET"))
        except Exception:
            return False
        if data.get("fired"):
            self.mirrored = None           # a fired alarm is no longer armed
            return True
        return False


__all__ = ["BoardClock", "MIN_LEAD", "MAX_LEAD", "DRIFT_TOLERANCE"]
