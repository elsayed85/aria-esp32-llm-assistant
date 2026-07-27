"""Timers / alarms / reminders: spoken-time parsing, scheduling, the ring lifecycle,
persistence — and the five tools that drive them.

AlertScheduler is exercised directly with stub collaborators, so there is no board, no TTS
and no WebSocket. The persistence file always points at a temp dir, so a test run can
never clobber the live alerts.json.
"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from server import session as sess
from server.alerts import AlertScheduler, clock_delay, spoken_duration
from server.tools import ToolRegistry, alert_tools

TZ = "Europe/Berlin"


class _StubBus:
    def __init__(self):
        self.events = []

    async def emit(self, t, **data):
        self.events.append((t, data))

    def emit_threadsafe(self, t, **data):
        self.events.append((t, data))

    def types(self):
        return [t for t, _ in self.events]


class _StubStates:
    def __init__(self):
        self.transitions = []

    async def set(self, name):
        self.transitions.append(name)


class _StubBoard:
    def __init__(self, fail=False):
        self.commands = []
        self.fail = fail

    def command(self, line):
        if self.fail:
            raise ConnectionError("board gone")
        self.commands.append(line)
        return "OK"


class SpokenDuration(unittest.TestCase):
    """Read aloud, so plurals and dropped units matter."""

    def test_seconds(self):
        self.assertEqual(spoken_duration(1), "1 second")
        self.assertEqual(spoken_duration(30), "30 seconds")

    def test_minutes_and_seconds(self):
        self.assertEqual(spoken_duration(60), "1 minute")
        self.assertEqual(spoken_duration(90), "1 minute 30 seconds")
        self.assertEqual(spoken_duration(120), "2 minutes")

    def test_hours_drop_the_seconds(self):
        self.assertEqual(spoken_duration(3600), "1 hour")
        self.assertEqual(spoken_duration(3661), "1 hour 1 minute")
        self.assertEqual(spoken_duration(7200), "2 hours")

    def test_zero(self):
        self.assertEqual(spoken_duration(0), "0 seconds")

    def test_rounds_fractions(self):
        self.assertEqual(spoken_duration(89.6), "1 minute 30 seconds")


class ClockParsing(unittest.TestCase):

    def test_rejects_junk(self):
        for bad in ("", None, "junk", "half past nine"):
            self.assertIsNone(clock_delay(bad, TZ), repr(bad))

    def test_rejects_impossible_times(self):
        self.assertIsNone(clock_delay("25:00", TZ))
        self.assertIsNone(clock_delay("12:75", TZ))

    def test_always_returns_the_next_occurrence(self):
        d = clock_delay("14:30", TZ)
        self.assertIsInstance(d, float)
        self.assertTrue(0 < d <= 24 * 3600)

    def test_accepts_the_formats_people_say(self):
        for spoken in ("7:30", "07:30", "9am", "9 am", "6:45 pm", "18.00", "7h30"):
            self.assertIsNotNone(clock_delay(spoken, TZ), spoken)

    def test_am_pm_are_distinguished(self):
        self.assertNotEqual(clock_delay("9am", TZ), clock_delay("9pm", TZ))

    def test_midnight_and_noon(self):
        self.assertIsNotNone(clock_delay("12am", TZ))     # -> 00:00
        self.assertIsNotNone(clock_delay("12pm", TZ))     # -> 12:00

    def test_unknown_timezone_is_not_fatal(self):
        self.assertIsNone(clock_delay("7:30", "Not/AZone"))


class SchedulerBase(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "alerts.json"
        self.bus = _StubBus()
        self.states = _StubStates()
        self.board = _StubBoard()
        self.spoken = []

        async def speak(lease, text, delivery=None):
            self.spoken.append(text)

        self.sched = AlertScheduler(self.bus, self.states, self.board,
                                    sess.DeviceFloor(), speak=speak, path=self.path,
                                    pings=1, gap=0, tz=TZ)
        self.sched.bind(asyncio.get_running_loop())

    async def asyncTearDown(self):
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()                      # drop any armed alerts
        await asyncio.sleep(0)
        self._tmp.cleanup()

    def labels(self):
        return sorted(a["label"] for a in self.sched.pending.values())


class Scheduling(SchedulerBase):

    async def test_schedule_returns_an_id_and_records_the_alert(self):
        aid = self.sched.schedule(300, "pasta timer is done.")
        self.assertEqual(aid, 1)
        self.assertEqual(self.labels(), ["pasta timer is done."])

    async def test_ids_increment_and_are_never_reused(self):
        self.sched.schedule(60, "a")
        self.sched.schedule(60, "b")
        self.assertEqual(sorted(self.sched.pending), [1, 2])
        self.sched.cancel(1)
        self.assertEqual(self.sched.schedule(60, "c"), 3)

    async def test_zero_delay_is_refused(self):
        self.assertIsNone(self.sched.schedule(0, "nope"))
        self.assertEqual(self.sched.pending, {})

    async def test_unbound_scheduler_cannot_arm(self):
        """No loop yet (server still starting) — refuse rather than crash."""
        detached = AlertScheduler(self.bus, self.states, self.board, sess.DeviceFloor(),
                                  speak=None, path=self.path, tz=TZ)
        self.assertIsNone(detached.schedule(60, "x"))

    async def test_delay_is_at_least_one_second(self):
        self.sched.schedule(0.2, "soon")
        remaining = list(self.sched.pending.values())[0]["fire_at"] - time.time()
        self.assertGreater(remaining, 0.5)

    async def test_scheduling_pushes_the_panel(self):
        self.sched.schedule(60, "x")
        self.assertIn("alerts", self.bus.types())


class Cancelling(SchedulerBase):

    async def test_cancel_by_id(self):
        aid = self.sched.schedule(60, "x")
        self.assertTrue(self.sched.cancel(aid))
        self.assertEqual(self.sched.pending, {})

    async def test_cancel_unknown_id(self):
        self.assertFalse(self.sched.cancel(999))

    async def test_cancel_twice(self):
        aid = self.sched.schedule(60, "x")
        self.assertTrue(self.sched.cancel(aid))
        self.assertFalse(self.sched.cancel(aid))

    async def test_cancel_all(self):
        self.sched.schedule(60, "a")
        self.sched.schedule(60, "b")
        self.assertEqual(self.sched.cancel_all(), 2)
        self.assertEqual(self.sched.pending, {})

    async def test_cancel_all_when_empty(self):
        self.assertEqual(self.sched.cancel_all(), 0)

    async def test_find_by_label_is_case_insensitive(self):
        self.sched.schedule(60, "pasta timer is done.")
        self.assertEqual(self.sched.find_by_label("PASTA"), 1)

    async def test_find_by_label_misses(self):
        self.sched.schedule(60, "pasta")
        self.assertIsNone(self.sched.find_by_label("risotto"))

    async def test_find_by_label_returns_the_lowest_matching_id(self):
        self.sched.schedule(60, "tea timer")
        self.sched.schedule(60, "tea timer")
        self.assertEqual(self.sched.find_by_label("tea"), 1)

    async def test_a_cancelled_alert_never_rings(self):
        aid = self.sched.schedule(60, "x")
        self.sched.cancel(aid)
        await self.sched._run(aid, 0)          # the armed coroutine wakes to nothing
        self.assertEqual(self.spoken, [])
        self.assertEqual(self.sched.ringing, {})


class Ordering(SchedulerBase):

    async def test_sorted_by_fire_time_not_insertion(self):
        self.sched.schedule(1800, "later")
        self.sched.schedule(60, "sooner")
        self.assertEqual([a["label"] for a in self.sched.sorted_pending()],
                         ["sooner", "later"])


class Payload(SchedulerBase):
    """Feeds the dashboard timer panel, so it must stay JSON-safe."""

    KEYS = {"id", "label", "fire_at", "remaining", "ringing"}

    async def test_pending_shape(self):
        self.sched.schedule(300, "pasta")
        items = self.sched.payload()
        self.assertEqual(len(items), 1)
        self.assertEqual(set(items[0]), self.KEYS)
        self.assertFalse(items[0]["ringing"])
        self.assertGreater(items[0]["remaining"], 0)
        json.dumps(items)

    async def test_empty(self):
        self.assertEqual(self.sched.payload(), [])

    async def test_sorted_soonest_first(self):
        self.sched.schedule(1800, "later")
        self.sched.schedule(60, "sooner")
        self.assertEqual([i["label"] for i in self.sched.payload()], ["sooner", "later"])

    async def test_ringing_included_with_zero_remaining(self):
        self.sched.ringing = {7: {"stop": asyncio.Event(), "label": "eggs"}}
        items = self.sched.payload()
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["ringing"])
        self.assertEqual(items[0]["remaining"], 0)


class Dismissing(SchedulerBase):

    def _ring(self, *ids):
        self.sched.ringing = {i: {"stop": asyncio.Event(), "label": "x%d" % i} for i in ids}

    async def test_nothing_ringing(self):
        self.assertEqual(self.sched.dismiss(), 0)
        self.assertFalse(self.sched.any_ringing)

    async def test_dismiss_all_sets_every_stop_event(self):
        self._ring(1, 2)
        self.assertEqual(self.sched.dismiss(), 2)
        self.assertTrue(all(r["stop"].is_set() for r in self.sched.ringing.values()))

    async def test_dismiss_one_leaves_the_other_ringing(self):
        self._ring(1, 2)
        self.assertEqual(self.sched.dismiss(1), 1)
        self.assertTrue(self.sched.ringing[1]["stop"].is_set())
        self.assertFalse(self.sched.ringing[2]["stop"].is_set())

    async def test_already_dismissed_is_not_counted_twice(self):
        self._ring(1)
        self.sched.ringing[1]["stop"].set()
        self.assertEqual(self.sched.dismiss(), 0)

    async def test_dismiss_only_cancels_an_alert_that_holds_the_floor(self):
        """Scoped: silencing a timer must not stop unrelated music."""
        self._ring(1)
        async with self.sched.floor.claim(sess.MUSIC) as music:
            self.sched.dismiss()
            self.assertFalse(music.stopped)

    async def test_dismiss_cancels_a_sounding_announcement(self):
        self._ring(1)
        async with self.sched.floor.claim(sess.ALERT) as alert:
            self.sched.dismiss()
            self.assertTrue(alert.stopped)


class RingLifecycle(SchedulerBase):
    """A timer actually firing: pending -> ringing -> announced -> cleared."""

    async def test_fires_announces_once_and_clears(self):
        self.sched.pending[1] = {"id": 1, "fire_at": time.time(), "label": "Pasta is done."}
        await self.sched._run(1, 0)
        self.assertEqual(self.sched.pending, {})
        self.assertEqual(self.sched.ringing, {})
        self.assertFalse(self.sched.any_ringing)
        self.assertEqual(self.spoken, ["Pasta is done."])
        self.assertTrue(any(c.startswith("TONE") for c in self.board.commands))

    async def test_returns_to_idle_afterwards(self):
        self.sched.pending[1] = {"id": 1, "fire_at": time.time(), "label": "x"}
        await self.sched._run(1, 0)
        self.assertEqual(self.states.transitions[-1], "idle")

    async def test_announces_only_on_the_first_ping(self):
        self.sched.pings = 3
        self.sched.pending[1] = {"id": 1, "fire_at": time.time(), "label": "Eggs done."}
        await self.sched._run(1, 0)
        self.assertEqual(self.spoken, ["Eggs done."])       # never escalates
        self.assertGreaterEqual(len(self.board.commands), 6)   # but chimes each time

    async def test_dismissed_mid_ring_stops_early(self):
        self.sched.pings = 5
        self.sched.gap = 0.5
        self.sched.pending[1] = {"id": 1, "fire_at": time.time(), "label": "Eggs done."}

        async def dismiss_soon():
            while not self.sched.ringing:
                await asyncio.sleep(0.005)
            self.sched.dismiss()

        asyncio.create_task(dismiss_soon())
        await self.sched._run(1, 0)
        self.assertEqual(self.sched.ringing, {})
        self.assertLessEqual(len(self.spoken), 1)

    async def test_board_failure_does_not_leave_it_stuck_ringing(self):
        self.board.fail = True
        self.sched.pending[1] = {"id": 1, "fire_at": time.time(), "label": "x"}
        await self.sched._run(1, 0)
        self.assertEqual(self.sched.ringing, {})
        self.assertFalse(self.sched.any_ringing)
        self.assertIn("error", self.bus.types())

    async def test_ring_claims_the_floor(self):
        """So an announcement can't talk over a reply or a call."""
        self.sched.pending[1] = {"id": 1, "fire_at": time.time(), "label": "x"}
        held = asyncio.Event()

        async def hold():
            async with self.sched.floor.claim(sess.SPEECH):
                held.set()
                await asyncio.sleep(0.15)

        asyncio.create_task(hold())
        await held.wait()
        await self.sched._run(1, 0)            # waits for the floor, then rings
        self.assertEqual(self.spoken, ["x"])


class Persistence(SchedulerBase):

    async def test_save_writes_seq_and_alerts(self):
        self.sched.schedule(300, "pasta timer is done.")
        data = json.loads(self.path.read_text())
        self.assertEqual(data["seq"], 1)
        self.assertEqual(len(data["alerts"]), 1)
        self.assertEqual(data["alerts"][0]["label"], "pasta timer is done.")

    async def test_round_trip_restores_pending_alerts(self):
        self.sched.schedule(1800, "pasta timer is done.")
        saved_seq = self.sched._seq
        self.sched.pending = {}
        self.sched._seq = 0

        self.sched.load()
        self.assertEqual(self.labels(), ["pasta timer is done."])
        self.assertEqual(self.sched._seq, saved_seq)      # ids never get reused

    async def test_load_with_no_file_is_a_no_op(self):
        self.sched.load()
        self.assertEqual(self.sched.pending, {})

    async def test_corrupt_file_is_ignored_not_fatal(self):
        self.path.write_text("{not json")
        self.sched.load()
        self.assertEqual(self.sched.pending, {})

    async def test_malformed_entries_are_skipped_individually(self):
        self.path.write_text(json.dumps({"seq": 5, "alerts": [
            {"id": 1, "fire_at": time.time() + 600, "label": "good"},
            {"id": "nope", "label": "missing fire_at"},
            {"garbage": True},
        ]}))
        self.sched.load()
        self.assertEqual(self.labels(), ["good"])         # the good one survived

    async def test_a_past_due_alert_is_still_re_armed(self):
        """fire_at is absolute, so something that elapsed while the server was down
        must still go off rather than being silently dropped."""
        self.path.write_text(json.dumps({"seq": 1, "alerts": [
            {"id": 1, "fire_at": time.time() - 9999, "label": "overdue"}]}))
        self.sched.load()
        self.assertEqual(self.labels(), ["overdue"])

    async def test_save_survives_an_unwritable_path(self):
        self.sched.path = Path("/definitely/not/writable/alerts.json")
        self.sched.schedule(60, "x")           # must not raise
        self.assertEqual(self.labels(), ["x"])


class SchedulerTools(unittest.IsolatedAsyncioTestCase):
    """The five scheduler tools (server/tools/alerts.py), against a scheduler of our own.

    They used to be handlers on the app module, so testing them meant importing the whole
    server and swapping its scheduler out. Now the tools take one collaborator, and these
    run through a registry that holds nothing else.
    """

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()

        async def speak(lease, text, delivery=None):
            pass

        self.sched = AlertScheduler(_StubBus(), _StubStates(), _StubBoard(),
                                    sess.DeviceFloor(), speak=speak,
                                    path=Path(self._tmp.name) / "a.json",
                                    pings=1, gap=0, tz=TZ)
        self.sched.bind(asyncio.get_running_loop())
        self.tools = ToolRegistry(*alert_tools(self.sched, tz=TZ))

    async def asyncTearDown(self):
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()
        await asyncio.sleep(0)
        self._tmp.cleanup()

    # each tool as it is actually reached: through the registry's dispatcher
    def timer(self, inp=None):
        return self.tools.dispatch("set_timer", inp)

    def alarm(self, inp=None):
        return self.tools.dispatch("set_alarm", inp)

    def reminder(self, inp=None):
        return self.tools.dispatch("set_reminder", inp)

    def listing(self, inp=None):
        return self.tools.dispatch("list_alerts", inp)

    def cancel(self, inp=None):
        return self.tools.dispatch("cancel_alert", inp)

    def labels(self):
        return sorted(a["label"] for a in self.sched.pending.values())

    # ---- timers ----
    async def test_minutes_and_seconds_combine(self):
        self.assertEqual(self.timer({"seconds": 90}),
                         "Timer set for 1 minute 30 seconds.")
        self.assertEqual(self.timer({"minutes": 2}), "Timer set for 2 minutes.")
        self.assertEqual(self.timer({"minutes": 1, "seconds": 30}),
                         "Timer set for 1 minute 30 seconds.")
        self.assertEqual(len(self.sched.pending), 3)

    async def test_zero_length_timer_asks_for_a_duration(self):
        self.assertEqual(self.timer({}), "How long should the timer run?")
        self.assertEqual(self.timer({"seconds": 0}),
                         "How long should the timer run?")
        self.assertEqual(self.sched.pending, {})

    async def test_label_is_used_in_the_announcement(self):
        self.timer({"minutes": 5, "label": "pasta"})
        self.assertEqual(self.labels(), ["pasta timer is done."])

    async def test_unlabelled_timer_gets_a_generic_announcement(self):
        self.timer({"minutes": 5})
        self.assertEqual(self.labels(), ["Your timer is done."])

    # ---- alarms ----
    async def test_alarm_accepts_a_clock_time(self):
        self.assertIn("Alarm set for 7:30", self.alarm({"at": "7:30"}))
        self.assertEqual(len(self.sched.pending), 1)

    async def test_alarm_rejects_junk(self):
        self.assertIn("What time", self.alarm({}))
        self.assertIn("What time", self.alarm({"at": "half past nine"}))
        self.assertEqual(self.sched.pending, {})

    async def test_alarm_is_always_within_24h(self):
        self.alarm({"at": "7:30"})
        remaining = list(self.sched.pending.values())[0]["fire_at"] - time.time()
        self.assertTrue(0 < remaining <= 24 * 3600 + 1)

    # ---- reminders ----
    async def test_reminder_in_minutes(self):
        out = self.reminder({"text": "call mum", "in_minutes": 10})
        self.assertIn("in 10 minutes", out)
        self.assertEqual(self.labels(), ["Reminder: call mum"])

    async def test_reminder_at_a_clock_time(self):
        self.assertIn("at 09:15",
                      self.reminder({"text": "standup", "at": "09:15"}))

    async def test_reminder_needs_text(self):
        self.assertEqual(self.reminder({"text": "  "}),
                         "What should I remind you about?")
        self.assertEqual(self.sched.pending, {})

    async def test_reminder_needs_a_when(self):
        self.assertIn("When should I remind you",
                      self.reminder({"text": "something"}))
        self.assertEqual(self.sched.pending, {})

    # ---- listing ----
    async def test_listing_empty(self):
        self.assertEqual(self.listing({}),
                         "You have no timers, alarms, or reminders set.")

    async def test_listing_includes_id_label_and_remaining(self):
        self.timer({"minutes": 5, "label": "pasta"})
        out = self.listing({})
        self.assertIn("number 1", out)
        self.assertIn("pasta timer is done.", out)

    async def test_listing_is_sorted_by_fire_time(self):
        self.timer({"minutes": 30, "label": "later"})
        self.timer({"minutes": 1, "label": "sooner"})
        out = self.listing({})
        self.assertLess(out.index("sooner"), out.index("later"))

    # ---- cancelling ----
    async def test_cancel_all(self):
        self.timer({"minutes": 1})
        self.timer({"minutes": 2})
        self.assertEqual(self.cancel({"which": "all"}), "Cancelled all 2.")
        self.assertEqual(self.sched.pending, {})

    async def test_cancel_all_when_empty(self):
        self.assertEqual(self.cancel({"which": "all"}),
                         "There's nothing to cancel.")

    async def test_cancel_by_number(self):
        self.timer({"minutes": 1})
        self.timer({"minutes": 2})
        self.assertEqual(self.cancel({"which": "1"}), "Cancelled that one.")
        self.assertEqual(list(self.sched.pending), [2])

    async def test_cancel_by_hash_prefixed_number(self):
        self.timer({"minutes": 1})
        self.assertEqual(self.cancel({"which": "#1"}), "Cancelled that one.")
        self.assertEqual(self.sched.pending, {})

    async def test_cancel_by_label_substring(self):
        self.timer({"minutes": 5, "label": "pasta"})
        self.assertEqual(self.cancel({"which": "PASTA"}),
                         "Cancelled that one.")
        self.assertEqual(self.sched.pending, {})

    async def test_a_numeric_miss_falls_through_to_the_label_search(self):
        """So a label that starts with a digit stays reachable."""
        self.timer({"minutes": 9, "label": "5 minute break"})
        self.assertEqual(self.cancel({"which": "5"}), "Cancelled that one.")
        self.assertEqual(self.sched.pending, {})

    async def test_unknown_target_is_reported_without_collateral(self):
        self.timer({"minutes": 5, "label": "pasta"})
        self.assertEqual(self.cancel({"which": "999"}),
                         "I couldn't find that timer or alarm.")
        self.assertEqual(self.cancel({"which": "risotto"}),
                         "I couldn't find that timer or alarm.")
        self.assertEqual(len(self.sched.pending), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
