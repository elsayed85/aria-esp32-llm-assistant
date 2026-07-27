"""Timers / alarms / reminders — scheduling, the ring lifecycle, and persistence.

The board, the TTS call and the WebSocket are all stubbed, so this exercises the real
scheduler logic offline. `_ALERTS_FILE` is redirected at a temp dir so a test run can
never clobber the live `alerts.json`.
"""
import asyncio
import json
import tempfile
import time
import unittest
from pathlib import Path

from server import app as dashboard
from server import session as sess


class AlertsBase(unittest.IsolatedAsyncioTestCase):
    """Isolate every alert global + the persistence file + the lazy asyncio lock."""

    _GLOBALS = ("_alerts", "_alert_seq", "_ringing", "_alert_ringing", "_ALERTS_FILE",
                "MAIN_LOOP", "ALERT_PINGS", "ALERT_GAP")

    async def asyncSetUp(self):
        self._saved = {n: getattr(dashboard, n) for n in self._GLOBALS}
        self._tmp = tempfile.TemporaryDirectory()
        dashboard._alerts = {}
        dashboard._alert_seq = 0
        dashboard._ringing = {}
        dashboard._alert_ringing = False
        dashboard._ALERTS_FILE = Path(self._tmp.name) / "alerts.json"
        dashboard.MAIN_LOOP = asyncio.get_running_loop()
        # the floor's lock is lazy and binds to the running loop, so give each test a
        # fresh one rather than reusing a lock attached to a closed loop
        dashboard.floor = sess.DeviceFloor()

    async def asyncTearDown(self):
        for t in asyncio.all_tasks() - {asyncio.current_task()}:
            t.cancel()                    # drop any armed _run_alert coroutines
        await asyncio.sleep(0)
        for n, v in self._saved.items():
            setattr(dashboard, n, v)
        self._tmp.cleanup()

    def _labels(self):
        return sorted(a["label"] for a in dashboard._alerts.values())


class ClockParsing(unittest.TestCase):
    """`_clock_delay` turns a spoken clock time into seconds from now. No loop needed."""

    def test_rejects_junk(self):
        self.assertIsNone(dashboard._clock_delay(""))
        self.assertIsNone(dashboard._clock_delay(None))
        self.assertIsNone(dashboard._clock_delay("junk"))
        self.assertIsNone(dashboard._clock_delay("half past nine"))

    def test_rejects_impossible_times(self):
        self.assertIsNone(dashboard._clock_delay("25:00"))
        self.assertIsNone(dashboard._clock_delay("12:75"))

    def test_always_returns_the_next_occurrence(self):
        d = dashboard._clock_delay("14:30")
        self.assertIsInstance(d, (int, float))
        self.assertTrue(0 < d <= 24 * 3600)

    def test_accepts_the_formats_people_say(self):
        for spoken in ("7:30", "07:30", "9am", "9 am", "6:45 pm", "18.00", "7h30"):
            self.assertIsNotNone(dashboard._clock_delay(spoken), spoken)

    def test_am_pm_are_distinguished(self):
        self.assertNotEqual(dashboard._clock_delay("9am"), dashboard._clock_delay("9pm"))

    def test_midnight_and_noon_edge_cases(self):
        self.assertIsNotNone(dashboard._clock_delay("12am"))     # -> 00:00
        self.assertIsNotNone(dashboard._clock_delay("12pm"))     # -> 12:00


class Timers(AlertsBase):

    async def test_minutes_and_seconds_combine(self):
        self.assertEqual(dashboard._tool_set_timer({"seconds": 90}),
                         "Timer set for 1 minute 30 seconds.")
        self.assertEqual(dashboard._tool_set_timer({"minutes": 2}), "Timer set for 2 minutes.")
        self.assertEqual(dashboard._tool_set_timer({"minutes": 1, "seconds": 30}),
                         "Timer set for 1 minute 30 seconds.")
        self.assertEqual(len(dashboard._alerts), 3)

    async def test_zero_length_timer_asks_for_a_duration(self):
        self.assertEqual(dashboard._tool_set_timer({}), "How long should the timer run?")
        self.assertEqual(dashboard._tool_set_timer({"seconds": 0}), "How long should the timer run?")
        self.assertEqual(dashboard._alerts, {})

    async def test_label_is_used_in_the_spoken_announcement(self):
        dashboard._tool_set_timer({"minutes": 5, "label": "pasta"})
        self.assertEqual(self._labels(), ["pasta timer is done."])

    async def test_unlabelled_timer_gets_a_generic_announcement(self):
        dashboard._tool_set_timer({"minutes": 5})
        self.assertEqual(self._labels(), ["Your timer is done."])

    async def test_ids_increment(self):
        dashboard._tool_set_timer({"minutes": 1})
        dashboard._tool_set_timer({"minutes": 2})
        self.assertEqual(sorted(dashboard._alerts), [1, 2])


class Alarms(AlertsBase):

    async def test_clock_time_is_accepted(self):
        out = dashboard._tool_set_alarm({"at": "7:30"})
        self.assertIn("Alarm set for 7:30", out)
        self.assertEqual(len(dashboard._alerts), 1)

    async def test_missing_or_junk_time_asks_again(self):
        self.assertIn("What time", dashboard._tool_set_alarm({}))
        self.assertIn("What time", dashboard._tool_set_alarm({"at": "half past nine"}))
        self.assertEqual(dashboard._alerts, {})

    async def test_alarm_is_always_within_24h(self):
        dashboard._tool_set_alarm({"at": "7:30"})
        remaining = list(dashboard._alerts.values())[0]["fire_at"] - time.time()
        self.assertTrue(0 < remaining <= 24 * 3600 + 1)


class Reminders(AlertsBase):

    async def test_in_minutes(self):
        out = dashboard._tool_set_reminder({"text": "call mum", "in_minutes": 10})
        self.assertIn("in 10 minutes", out)
        self.assertEqual(self._labels(), ["Reminder: call mum"])

    async def test_at_a_clock_time(self):
        out = dashboard._tool_set_reminder({"text": "standup", "at": "09:15"})
        self.assertIn("at 09:15", out)

    async def test_missing_text_asks_what_about(self):
        self.assertEqual(dashboard._tool_set_reminder({"text": "  "}),
                         "What should I remind you about?")
        self.assertEqual(dashboard._alerts, {})

    async def test_missing_when_asks_when(self):
        self.assertIn("When should I remind you",
                      dashboard._tool_set_reminder({"text": "something"}))
        self.assertEqual(dashboard._alerts, {})


class Listing(AlertsBase):

    async def test_empty(self):
        self.assertEqual(dashboard._tool_list_alerts({}),
                         "You have no timers, alarms, or reminders set.")

    async def test_lists_id_label_and_remaining(self):
        dashboard._tool_set_timer({"minutes": 5, "label": "pasta"})
        out = dashboard._tool_list_alerts({})
        self.assertIn("number 1", out)
        self.assertIn("pasta timer is done.", out)

    async def test_sorted_by_fire_time_not_insertion(self):
        dashboard._tool_set_timer({"minutes": 30, "label": "later"})
        dashboard._tool_set_timer({"minutes": 1, "label": "sooner"})
        out = dashboard._tool_list_alerts({})
        self.assertLess(out.index("sooner"), out.index("later"))


class Cancelling(AlertsBase):

    async def test_cancel_all(self):
        dashboard._tool_set_timer({"minutes": 1})
        dashboard._tool_set_timer({"minutes": 2})
        self.assertEqual(dashboard._tool_cancel_alert({"which": "all"}), "Cancelled all 2.")
        self.assertEqual(dashboard._alerts, {})

    async def test_cancel_all_when_empty(self):
        self.assertEqual(dashboard._tool_cancel_alert({"which": "all"}),
                         "There's nothing to cancel.")

    async def test_cancel_by_number(self):
        dashboard._tool_set_timer({"minutes": 1})
        dashboard._tool_set_timer({"minutes": 2})
        self.assertEqual(dashboard._tool_cancel_alert({"which": "1"}), "Cancelled that one.")
        self.assertEqual(list(dashboard._alerts), [2])

    async def test_cancel_by_hash_prefixed_number(self):
        dashboard._tool_set_timer({"minutes": 1})
        self.assertEqual(dashboard._tool_cancel_alert({"which": "#1"}), "Cancelled that one.")
        self.assertEqual(dashboard._alerts, {})

    async def test_cancel_by_label_substring(self):
        dashboard._tool_set_timer({"minutes": 5, "label": "pasta"})
        self.assertEqual(dashboard._tool_cancel_alert({"which": "PASTA"}), "Cancelled that one.")
        self.assertEqual(dashboard._alerts, {})

    async def test_unknown_target_is_reported(self):
        dashboard._tool_set_timer({"minutes": 5, "label": "pasta"})
        self.assertEqual(dashboard._tool_cancel_alert({"which": "999"}),
                         "I couldn't find that timer or alarm.")
        self.assertEqual(dashboard._tool_cancel_alert({"which": "risotto"}),
                         "I couldn't find that timer or alarm.")
        self.assertEqual(len(dashboard._alerts), 1)      # nothing collateral


class Payload(AlertsBase):
    """`_alerts_payload` feeds the dashboard timer panel and must stay JSON-safe."""

    async def test_pending_shape(self):
        dashboard._tool_set_timer({"minutes": 5, "label": "pasta"})
        items = dashboard._alerts_payload()
        self.assertEqual(len(items), 1)
        self.assertEqual(set(items[0]), {"id", "label", "fire_at", "remaining", "ringing"})
        self.assertFalse(items[0]["ringing"])
        self.assertGreater(items[0]["remaining"], 0)
        json.dumps(items)

    async def test_sorted_soonest_first(self):
        dashboard._tool_set_timer({"minutes": 30, "label": "later"})
        dashboard._tool_set_timer({"minutes": 1, "label": "sooner"})
        self.assertEqual([i["label"] for i in dashboard._alerts_payload()],
                         ["sooner timer is done.", "later timer is done."])

    async def test_ringing_alerts_are_included_with_zero_remaining(self):
        dashboard._ringing = {7: {"stop": asyncio.Event(), "label": "eggs"}}
        items = dashboard._alerts_payload()
        self.assertEqual(len(items), 1)
        self.assertTrue(items[0]["ringing"])
        self.assertEqual(items[0]["remaining"], 0)


class Dismissing(AlertsBase):

    async def test_dismiss_all_sets_every_stop_event(self):
        a, b = asyncio.Event(), asyncio.Event()
        dashboard._ringing = {1: {"stop": a, "label": "x"}, 2: {"stop": b, "label": "y"}}
        self.assertEqual(dashboard._dismiss_ringing(), 2)
        self.assertTrue(a.is_set() and b.is_set())

    async def test_dismiss_one_leaves_the_other_ringing(self):
        a, b = asyncio.Event(), asyncio.Event()
        dashboard._ringing = {1: {"stop": a, "label": "x"}, 2: {"stop": b, "label": "y"}}
        self.assertEqual(dashboard._dismiss_ringing(1), 1)
        self.assertTrue(a.is_set())
        self.assertFalse(b.is_set())

    async def test_already_dismissed_is_not_counted_twice(self):
        a = asyncio.Event()
        a.set()
        dashboard._ringing = {1: {"stop": a, "label": "x"}}
        self.assertEqual(dashboard._dismiss_ringing(), 0)

    async def test_nothing_ringing(self):
        self.assertEqual(dashboard._dismiss_ringing(), 0)


class Persistence(AlertsBase):

    async def test_save_writes_seq_and_alerts(self):
        dashboard._tool_set_timer({"minutes": 5, "label": "pasta"})
        data = json.loads(dashboard._ALERTS_FILE.read_text())
        self.assertEqual(data["seq"], 1)
        self.assertEqual(len(data["alerts"]), 1)
        self.assertEqual(data["alerts"][0]["label"], "pasta timer is done.")

    async def test_round_trip_restores_pending_alerts(self):
        dashboard._tool_set_timer({"minutes": 30, "label": "pasta"})
        saved_seq = dashboard._alert_seq
        dashboard._alerts = {}
        dashboard._alert_seq = 0

        dashboard._load_alerts()
        self.assertEqual(len(dashboard._alerts), 1)
        self.assertEqual(self._labels(), ["pasta timer is done."])
        self.assertEqual(dashboard._alert_seq, saved_seq)   # ids never get reused

    async def test_load_with_no_file_is_a_no_op(self):
        dashboard._load_alerts()                            # file absent
        self.assertEqual(dashboard._alerts, {})

    async def test_corrupt_file_is_ignored_not_fatal(self):
        dashboard._ALERTS_FILE.write_text("{not json")
        dashboard._load_alerts()
        self.assertEqual(dashboard._alerts, {})

    async def test_malformed_entries_are_skipped_individually(self):
        dashboard._ALERTS_FILE.write_text(json.dumps({"seq": 5, "alerts": [
            {"id": 1, "fire_at": time.time() + 600, "label": "good"},
            {"id": "nope", "label": "missing fire_at"},
            {"garbage": True},
        ]}))
        dashboard._load_alerts()
        self.assertEqual(self._labels(), ["good"])          # the good one survived


class RingLifecycle(AlertsBase):
    """A timer actually firing: pending -> ringing -> announced -> cleared."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tones, self.spoken, self.events = [], [], []
        self._orig_cmd = dashboard.board.command
        self._orig_speak = dashboard._speak
        self._orig_emit = dashboard.emit
        dashboard.board.command = lambda line, *a, **k: self.tones.append(line) or "OK"

        async def _speak(lease, text, delivery=None):
            self.spoken.append(text)

        async def _emit(t, **data):
            self.events.append((t, data))

        dashboard._speak = _speak
        dashboard.emit = _emit
        dashboard.ALERT_PINGS = 1        # one ping, no 18s gap, so the test is fast
        dashboard.ALERT_GAP = 0

    async def asyncTearDown(self):
        dashboard.board.command = self._orig_cmd
        dashboard._speak = self._orig_speak
        dashboard.emit = self._orig_emit
        await super().asyncTearDown()

    async def test_fires_announces_once_and_clears(self):
        dashboard._alerts[1] = {"id": 1, "fire_at": time.time(), "label": "Pasta is done."}
        await dashboard._run_alert(1, 0)

        self.assertEqual(dashboard._alerts, {})       # removed from pending
        self.assertEqual(dashboard._ringing, {})      # and from ringing when done
        self.assertFalse(dashboard._alert_ringing)
        self.assertEqual(self.spoken, ["Pasta is done."])
        self.assertTrue(any(t.startswith("TONE") for t in self.tones))

    async def test_cancelled_before_firing_does_nothing(self):
        """The armed coroutine must no-op if the alert was cancelled while waiting."""
        await dashboard._run_alert(999, 0)            # never in _alerts
        self.assertEqual(self.spoken, [])
        self.assertEqual(dashboard._ringing, {})

    async def test_dismissed_mid_ring_stops_announcing(self):
        dashboard._alerts[1] = {"id": 1, "fire_at": time.time(), "label": "Eggs are done."}
        dashboard.ALERT_PINGS = 3

        async def dismiss_soon():
            while not dashboard._ringing:
                await asyncio.sleep(0.005)
            dashboard._dismiss_ringing()

        asyncio.create_task(dismiss_soon())
        await dashboard._run_alert(1, 0)
        self.assertEqual(dashboard._ringing, {})
        self.assertLessEqual(len(self.spoken), 1)     # never escalates past one announce

    async def test_board_failure_does_not_leave_it_stuck_ringing(self):
        def boom(*_a, **_k):
            raise ConnectionError("board gone")

        dashboard.board.command = boom
        dashboard._alerts[1] = {"id": 1, "fire_at": time.time(), "label": "x"}
        await dashboard._run_alert(1, 0)
        self.assertEqual(dashboard._ringing, {})
        self.assertFalse(dashboard._alert_ringing)
        self.assertTrue(any(t == "error" for t, _ in self.events))


if __name__ == "__main__":
    unittest.main(verbosity=2)
