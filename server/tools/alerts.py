"""Timers, alarms, reminders: set them, list them, cancel them.

Three tools rather than one because that's how people ask: a duration ("ten minutes"), a
clock time ("half seven") and a thing to be told ("remind me to call Mum"). They all end up
as one entry in the :class:`~server.alerts.AlertScheduler`, which owns the pending set, the
sounding set and the file they survive a restart in.

Everything spoken back goes through :func:`~server.alerts.spoken_duration`, so an answer
reads as "in one hour and five minutes", not "in 3900 seconds" — the same phrasing the alert
itself uses when it fires.
"""
import time

from server.alerts import clock_delay, spoken_duration
from server.device.clock import MIN_LEAD

from .base import Tool, clamp_int, tool_schema

#: schedule() only refuses if the event loop isn't bound yet (i.e. the server is still
#: starting), so this is a last-resort answer rather than a routine one.
CANT_SCHEDULE = "I couldn't set that up just now — try again in a moment."

DAY_SECS = 86400
DAY_MINS = 1440
WEEK_MINS = 10080


class SchedulerTool(Tool):
    """Base for the tools that own an alert. ``tz`` is the home timezone, which is what
    turns "7:30" into a delay from now."""

    family = "alerts"

    #: Said only when the board's own alarm is genuinely covering this one, so it stays a fact
    #: rather than a flourish. See :meth:`covered_by_device`.
    ON_DEVICE = " It'll ring on the device even if this computer sleeps."

    def __init__(self, scheduler, tz):
        self.scheduler = scheduler
        self.tz = tz

    def arm(self, delay, label):
        """Register one alert; None when the scheduler couldn't take it."""
        return self.scheduler.schedule(delay, label)

    def covered_by_device(self, delay):
        """Will the board's RTC alarm back this alert up?

        Worth telling the user, because it changes what they can do with the machine — but only
        when it's true. The scheduler mirrors the *soonest* pending alert into a clock that
        matches to the minute, so a later alert or a short timer isn't covered, and neither is
        anything when there's no board configured.
        """
        if getattr(self.scheduler, "clock", None) is None or delay < MIN_LEAD:
            return False
        soonest = self.scheduler.sorted_pending()
        return bool(soonest and abs(soonest[0]["fire_at"] - (time.time() + delay)) < 1)


class SetTimerTool(SchedulerTool):
    name = "set_timer"
    schema = tool_schema(
        "set_timer",
        "Start a countdown timer; the device beeps and announces it when done.",
        {"minutes": {"type": "integer"},
         "seconds": {"type": "integer"},
         "label": {"type": "string", "description": "Optional name, e.g. 'pasta'."}})

    def preview(self, inp):
        secs = (clamp_int(inp.get("seconds"), 0, DAY_SECS, 0)
                + clamp_int(inp.get("minutes"), 0, DAY_MINS, 0) * 60)
        label = (inp.get("label") or "").strip()
        if not secs:
            return "Setting a timer"
        # "a 10 minutes timer" is what the naive form produces — spoken_duration already
        # returns a phrase ("one hour and five minutes"), so it has to trail, not modify.
        return "Setting the %s timer for %s" % (label, spoken_duration(secs)) if label \
            else "Setting a timer for %s" % spoken_duration(secs)

    def run(self, inp):
        secs = (clamp_int(inp.get("seconds"), 0, DAY_SECS, 0)
                + clamp_int(inp.get("minutes"), 0, DAY_MINS, 0) * 60)
        if secs <= 0:
            return "How long should the timer run?"
        label = (inp.get("label") or "").strip()
        msg = "%s timer is done." % label if label else "Your timer is done."
        if not self.arm(secs, msg):
            return CANT_SCHEDULE
        return "Timer set for %s." % spoken_duration(secs)


class SetAlarmTool(SchedulerTool):
    name = "set_alarm"
    schema = tool_schema(
        "set_alarm",
        "Set an alarm for a clock time today or tomorrow; the device alerts then.",
        {"at": {"type": "string", "description": "Time like '07:30' or '6:45 pm'."},
         "label": {"type": "string"}},
        required=["at"])

    def preview(self, inp):
        at = (inp.get("at") or "").strip()
        label = (inp.get("label") or "").strip()
        return " — ".join(p for p in ("Setting an alarm for %s" % at if at
                                      else "Setting an alarm", label) if p)

    def run(self, inp):
        at = inp.get("at")
        delay = clock_delay(at, self.tz)
        if not delay:
            return "What time should the alarm go off? Give a time like 7:30."
        label = (inp.get("label") or "").strip()
        msg = "%s." % label if label else "Your alarm is going off."
        if not self.arm(delay, msg):
            return CANT_SCHEDULE
        return ("Alarm set for %s, %s from now.%s"
                % (at, spoken_duration(delay),
                   self.ON_DEVICE if self.covered_by_device(delay) else ""))


class SetReminderTool(SchedulerTool):
    name = "set_reminder"
    schema = tool_schema(
        "set_reminder",
        "Set a spoken reminder, either in N minutes or at a clock time.",
        {"text": {"type": "string", "description": "What to remind about."},
         "in_minutes": {"type": "integer"},
         "at": {"type": "string", "description": "Time like '18:00'."}},
        required=["text"])

    def preview(self, inp):
        text = (inp.get("text") or "").strip()
        return "Setting a reminder: %s" % text if text else "Setting a reminder"

    def run(self, inp):
        text = (inp.get("text") or "").strip()
        if not text:
            return "What should I remind you about?"
        delay, when = self._when(inp)
        if not delay:
            return "When should I remind you — in how many minutes, or at what time?"
        if not self.arm(delay, "Reminder: %s" % text):
            return CANT_SCHEDULE
        return ("Okay, I'll remind you %s: %s%s"
                % (when, text, self.ON_DEVICE if self.covered_by_device(delay) else ""))

    def _when(self, inp):
        """A clock time wins over a duration, and each is echoed back the way it was
        given ("at 18:00" / "in ten minutes") so a misheard time is obvious."""
        if inp.get("at"):
            return clock_delay(inp.get("at"), self.tz), "at %s" % inp.get("at")
        if inp.get("in_minutes") is not None:
            delay = clamp_int(inp.get("in_minutes"), 0, WEEK_MINS, 0) * 60
            return delay, ("in %s" % spoken_duration(delay) if delay else None)
        return None, None


class ListAlertsTool(SchedulerTool):
    name = "list_alerts"
    schema = tool_schema("list_alerts",
                         "List the pending timers, alarms, and reminders.")

    def preview(self, inp):
        return "Checking what's pending"

    def run(self, inp):
        if not self.scheduler.pending:
            return "You have no timers, alarms, or reminders set."
        now = time.time()
        # The id is read out ("number 2") because cancel_alert takes it, and it's the only
        # unambiguous handle when two timers share a label.
        return "Pending: " + "; ".join(
            "number %d, %s, in %s" % (a["id"], a["label"],
                                      spoken_duration(max(0, a["fire_at"] - now)))
            for a in self.scheduler.sorted_pending()) + "."


class CancelAlertTool(SchedulerTool):
    name = "cancel_alert"
    schema = tool_schema(
        "cancel_alert",
        "Cancel a timer/alarm/reminder by its number or label, or 'all'.",
        {"which": {"type": "string"}}, required=["which"])

    EVERYTHING = ("all", "everything", "")

    def preview(self, inp):
        which = str(inp.get("which") or "").strip().lower()
        return "Cancelling everything" if which in self.EVERYTHING \
            else "Cancelling “%s”" % which

    def run(self, inp):
        which = str(inp.get("which") or "").strip().lower()
        if which in self.EVERYTHING:
            n = self.scheduler.cancel_all()
            self.scheduler.publish_soon()
            return "Cancelled all %d." % n if n else "There's nothing to cancel."
        if not self._cancel_one(which):
            return "I couldn't find that timer or alarm."
        self.scheduler.publish_soon()
        return "Cancelled that one."

    def _cancel_one(self, which):
        """By id first ("cancel number 2"), then by label ("cancel the pasta timer").

        A numeric request that matches no id still falls through to the label search, so a
        label that happens to start with a digit ("5 minute break") stays reachable.
        """
        try:
            aid = int(which.lstrip("#"))
        except ValueError:
            aid = None
        if aid is not None and self.scheduler.cancel(aid):
            return True
        aid = self.scheduler.find_by_label(which)
        return aid is not None and self.scheduler.cancel(aid)


def alert_tools(scheduler, tz):
    """Every timer/alarm/reminder tool, ready to register."""
    return [SetTimerTool(scheduler, tz), SetAlarmTool(scheduler, tz),
            SetReminderTool(scheduler, tz), ListAlertsTool(scheduler, tz),
            CancelAlertTool(scheduler, tz)]


__all__ = ["SchedulerTool", "SetTimerTool", "SetAlarmTool", "SetReminderTool",
           "ListAlertsTool", "CancelAlertTool", "alert_tools", "CANT_SCHEDULE"]
