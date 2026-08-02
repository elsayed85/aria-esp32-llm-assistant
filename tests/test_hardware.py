"""The hardware surface added on top of audio + light: expander, per-pixel ring, RTC, alarm.

The board itself is never present here. The route tests assert the **wire format** — that a
dashboard control turns into exactly the command the firmware parses — because that is the only
part of this the server can be wrong about on its own. The clock tests drive a scripted fake so
the decisions (is it drifted? is this alert worth mirroring?) are exercised without a device.
"""
import asyncio
import json
import time
import unittest

from server.device.clock import MAX_LEAD, MIN_LEAD, BoardClock
from server.telemetry import StatusPoller

from tests.test_api import ApiBase


class FakeBoard:
    """Records commands and answers from a scripted table, keyed by the command word."""

    def __init__(self, replies=None):
        self.calls = []
        self.replies = replies or {}
        self.dead = False

    def command(self, line, **kw):
        self.calls.append(line)
        if self.dead:
            raise ConnectionError("stubbed: no board")
        return self.replies.get(line.split()[0], "OK")

    def sent(self, word):
        """Every command that starts with `word`."""
        return [c for c in self.calls if c.split()[0] == word]


def rtc_reply(when):
    """What the board answers to RTC for a given epoch, in its local-time format."""
    t = time.localtime(when)
    return json.dumps({"time": time.strftime("%H:%M:%S", t),
                       "date": time.strftime("%Y-%m-%d", t)})


class NewBoardRoutes(ApiBase):
    """Every new control, in the exact form the firmware expects."""

    def test_pixels_are_sent_as_one_hex_frame(self):
        self.client.post("/api/pix", json={"pixels": [[255, 0, 0], [0, 16, 255]]})
        self.assertIn("PIX ff00000010ff", self.board_calls)      # rrggbb per LED, no separators

    def test_an_empty_pixel_list_releases_the_ring(self):
        self.client.post("/api/pix", json={"pixels": []})
        self.assertIn("PIXOFF", self.board_calls)

    def test_pixel_channels_are_clamped_not_rejected(self):
        """A UI slider that overshoots should still paint, not 400."""
        self.client.post("/api/pix", json={"pixels": [[999, -5, 0]]})
        self.assertIn("PIX ff0000", self.board_calls)

    def test_more_pixels_than_leds_is_a_400(self):
        r = self.client.post("/api/pix", json={"pixels": [[1, 1, 1]] * 8})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.board_calls, [])

    def test_malformed_pixels_are_a_400(self):
        r = self.client.post("/api/pix", json={"pixels": [["red", 0, 0]]})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.board_calls, [])

    def test_expander_writes_normalise_the_level(self):
        self.client.post("/api/exio", json={"pin": 12, "level": 7})
        self.assertIn("EXIOSET 12 1", self.board_calls)

    def test_alarm_is_armed_zero_padded(self):
        self.client.post("/api/alarm", json={"at": "7:05"})
        self.assertIn("ALARM 07:05", self.board_calls)

    def test_empty_alarm_clears_it(self):
        self.client.post("/api/alarm", json={"at": ""})
        self.assertIn("ALARMOFF", self.board_calls)

    def test_an_impossible_time_is_a_400(self):
        for bad in ("25:00", "12:99", "noon", "12"):
            r = self.client.post("/api/alarm", json={"at": bad})
            self.assertEqual(r.status_code, 400, bad)
        self.assertEqual(self.board_calls, [])

    def test_reboot_is_forwarded(self):
        self.client.post("/api/reboot", json={})
        self.assertIn("REBOOT", self.board_calls)

    def test_the_expander_and_buttons_are_readable(self):
        """Both are unreachable here; what matters is that the route exists and degrades."""
        for what, wire in (("exio", "EXIO"), ("btn", "BTN")):
            r = self.client.get("/api/board/%s" % what)
            self.assertEqual(r.status_code, 502, what)
            self.assertIn(wire, self.board_calls)

    def test_new_controls_refuse_a_busy_board_like_the_old_ones(self):
        with self.streaming():
            for path, body in (("/api/pix", {"pixels": [[1, 2, 3]]}),
                               ("/api/exio", {"pin": 12, "level": 1}),
                               ("/api/alarm", {"at": "07:00"}),
                               ("/api/reboot", {})):
                r = self.client.post(path, json=body)
                self.assertEqual(r.status_code, 503, path)
                self.assertTrue(r.json()["busy"], path)
        self.assertEqual(self.board_calls, [])


class ClockSync(unittest.TestCase):
    """Setting the board's RTC — once, and only when it's actually wrong."""

    def test_a_clock_within_tolerance_is_left_alone(self):
        now = time.time()
        board = FakeBoard({"RTC": rtc_reply(now)})
        self.assertEqual(BoardClock(board).sync(now), "ok")
        self.assertEqual(board.sent("RTCSET"), [])

    def test_a_drifted_clock_is_written_in_the_wire_format(self):
        now = time.time()
        board = FakeBoard({"RTC": rtc_reply(now - 3600)})     # an hour slow
        self.assertEqual(BoardClock(board).sync(now), "set")
        self.assertEqual(board.sent("RTCSET"),
                         [time.strftime("RTCSET %Y-%m-%d %H:%M:%S", time.localtime(now))])

    def test_force_writes_even_a_correct_clock(self):
        now = time.time()
        board = FakeBoard({"RTC": rtc_reply(now)})
        BoardClock(board).sync(now, force=True)
        self.assertEqual(len(board.sent("RTCSET")), 1)

    def test_an_unreachable_board_reports_nothing_rather_than_raising(self):
        board = FakeBoard()
        board.dead = True
        self.assertIsNone(BoardClock(board).sync())

    def test_garbled_rtc_reply_is_not_fatal(self):
        board = FakeBoard({"RTC": "ERR wat"})
        self.assertIsNone(BoardClock(board).read())
        self.assertIsNone(BoardClock(board).sync())

    def test_drift_is_signed(self):
        now = time.time()
        fast = BoardClock(FakeBoard({"RTC": rtc_reply(now + 600)})).drift(now)
        slow = BoardClock(FakeBoard({"RTC": rtc_reply(now - 600)})).drift(now)
        self.assertGreater(fast, 0)
        self.assertLess(slow, 0)


class AlarmMirror(unittest.TestCase):
    """Pointing the board's alarm at the next pending alert."""

    def setUp(self):
        self.board = FakeBoard()
        self.clock = BoardClock(self.board)
        self.now = time.time()

    def test_an_alert_is_armed_with_its_day_of_month(self):
        fire = self.now + 3600
        self.assertTrue(self.clock.mirror(fire, self.now))
        when = time.localtime(fire)
        self.assertEqual(self.board.sent("ALARM"),
                         ["ALARM %02d:%02d %d" % (when.tm_hour, when.tm_min, when.tm_mday)])

    def test_the_day_is_included_so_it_cannot_ring_again_tomorrow(self):
        """A daily alarm nobody clears re-rings 24h later — worse than not ringing."""
        self.clock.mirror(self.now + 3600, self.now)
        self.assertEqual(len(self.board.sent("ALARM")[0].split()), 3)

    def test_something_imminent_is_not_worth_mirroring(self):
        self.assertFalse(self.clock.mirror(self.now + MIN_LEAD - 1, self.now))
        self.assertEqual(self.board.sent("ALARM"), [])

    def test_something_too_far_out_is_declined(self):
        self.assertFalse(self.clock.mirror(self.now + MAX_LEAD + 1, self.now))
        self.assertEqual(self.board.sent("ALARM"), [])

    def test_no_alert_clears_a_previous_mirror(self):
        self.clock.mirror(self.now + 3600, self.now)
        self.assertFalse(self.clock.mirror(None, self.now))
        self.assertEqual(self.board.sent("ALARMOFF"), ["ALARMOFF"])

    def test_nothing_is_cleared_when_nothing_was_armed(self):
        """Every poll cycle calls this; it must not chatter at an idle board."""
        self.assertFalse(self.clock.mirror(None, self.now))
        self.assertEqual(self.board.calls, [])

    def test_re_mirroring_the_same_alert_is_silent(self):
        fire = self.now + 3600
        self.clock.mirror(fire, self.now)
        self.clock.mirror(fire, self.now)
        self.assertEqual(len(self.board.sent("ALARM")), 1)

    def test_a_changed_alert_re_arms(self):
        self.clock.mirror(self.now + 3600, self.now)
        self.clock.mirror(self.now + 7200, self.now)
        self.assertEqual(len(self.board.sent("ALARM")), 2)

    def test_a_failed_arm_is_not_remembered(self):
        """Otherwise one unreachable moment would suppress every later attempt."""
        self.board.dead = True
        self.assertFalse(self.clock.mirror(self.now + 3600, self.now))
        self.board.dead = False
        self.assertTrue(self.clock.mirror(self.now + 3600, self.now))

    def test_collect_reports_and_clears_a_fire_that_happened_offline(self):
        self.board.replies["ALARMGET"] = json.dumps({"armed": None, "fired": 1})
        self.clock.mirrored = self.now + 3600
        self.assertTrue(self.clock.collect())
        self.assertIsNone(self.clock.mirrored)

    def test_collect_is_false_when_nothing_rang(self):
        self.board.replies["ALARMGET"] = json.dumps({"armed": "07:00", "fired": 0})
        self.assertFalse(self.clock.collect())

    # ---- picking which pending alert to mirror ----
    def test_pick_takes_the_soonest_alert_it_can_actually_hold(self):
        pending = [{"fire_at": self.now + 30}, {"fire_at": self.now + 3600}]
        self.assertEqual(self.clock.pick(pending, self.now), self.now + 3600)

    def test_a_short_timer_no_longer_displaces_the_backup_for_a_later_alert(self):
        """Handing over the soonest alert blindly was a real gap: a 30-second timer is
        declined, the decline clears the alarm, and the reminder three hours out — the one
        that actually needed a backstop — silently lost it until the timer fired."""
        pending = [{"fire_at": self.now + 30}, {"fire_at": self.now + 3600}]
        self.assertTrue(self.clock.mirror(self.clock.pick(pending, self.now), self.now))
        when = time.localtime(self.now + 3600)
        self.assertEqual(self.board.sent("ALARM"),
                         ["ALARM %02d:%02d %d" % (when.tm_hour, when.tm_min, when.tm_mday)])

    def test_pick_is_none_when_nothing_is_worth_mirroring(self):
        self.assertIsNone(self.clock.pick([{"fire_at": self.now + 30}], self.now))
        self.assertIsNone(self.clock.pick([], self.now))


class RecordingBus:
    def __init__(self):
        self.events = []

    async def emit(self, kind, **kw):
        self.events.append((kind, kw))


class FakeScheduler:
    def __init__(self, pending=()):
        self._pending = list(pending)

    def sorted_pending(self):
        return self._pending


class FakeFloor:
    """The device floor: `streaming` is true while music or speech owns the audio path."""

    def __init__(self, streaming=False):
        self.streaming = streaming


class PollerKeepsTheClock(unittest.TestCase):
    """The poller is where clock work happens: on a timer, off the loop, board free."""

    def make(self, clock=None, scheduler=None, floor=None):
        return StatusPoller(FakeBoard(), RecordingBus(), None, None,
                            floor or FakeFloor(), None,
                            period=5, rtc_every=4, clock=clock, scheduler=scheduler)

    def test_a_streaming_board_is_left_alone(self):
        """Music or speech owns the wire; clock upkeep can always wait a cycle."""
        board = FakeBoard({"RTC": rtc_reply(time.time() - 3600)})
        poller = self.make(clock=BoardClock(board), floor=FakeFloor(streaming=True))
        asyncio.run(poller.keep_clock())
        self.assertEqual(board.calls, [])

    def test_no_clock_configured_is_a_no_op(self):
        asyncio.run(self.make().keep_clock())          # must not raise

    def test_the_clock_is_synced_once_not_every_cycle(self):
        board = FakeBoard({"RTC": rtc_reply(time.time() - 3600)})
        poller = self.make(clock=BoardClock(board))
        asyncio.run(poller.keep_clock())
        asyncio.run(poller.keep_clock())
        self.assertEqual(len(board.sent("RTCSET")), 1)

    def test_an_unreachable_board_is_retried_next_cycle(self):
        board = FakeBoard()
        board.dead = True
        poller = self.make(clock=BoardClock(board))
        asyncio.run(poller.keep_clock())
        self.assertFalse(poller._clock_synced)
        board.dead = False
        board.replies["RTC"] = rtc_reply(time.time() - 3600)
        asyncio.run(poller.keep_clock())
        self.assertTrue(poller._clock_synced)
        self.assertEqual(len(board.sent("RTCSET")), 1)

    def test_an_alarm_that_rang_offline_is_announced(self):
        now = time.time()
        board = FakeBoard({"RTC": rtc_reply(now),
                           "ALARMGET": json.dumps({"armed": None, "fired": 1})})
        poller = self.make(clock=BoardClock(board))
        asyncio.run(poller.keep_clock())
        kinds = [k for k, _ in poller.bus.events]
        self.assertIn("board", kinds)
        self.assertIn("rang", poller.bus.events[0][1]["data"])

    def test_the_next_pending_alert_is_mirrored(self):
        now = time.time()
        board = FakeBoard({"RTC": rtc_reply(now)})
        soon, later = now + 3600, now + 7200
        poller = self.make(clock=BoardClock(board),
                           scheduler=FakeScheduler([{"fire_at": soon}, {"fire_at": later}]))
        asyncio.run(poller.keep_clock())
        when = time.localtime(soon)                    # the soonest one, not the last
        self.assertEqual(board.sent("ALARM"),
                         ["ALARM %02d:%02d %d" % (when.tm_hour, when.tm_min, when.tm_mday)])

    def test_the_countdown_ring_still_follows_the_soonest_timer(self):
        """The two "next"s are different questions: a 90-second timer is too short to mirror
        into a clock that matches to the minute, and is exactly the one the ring should be
        counting down. Conflating them cost one or the other."""
        now = time.time()
        board = FakeBoard({"RTC": rtc_reply(now)})
        poller = self.make(clock=BoardClock(board),
                           scheduler=FakeScheduler([{"fire_at": now + 90},
                                                    {"fire_at": now + 3600}]))
        asyncio.run(poller.keep_clock())
        when = time.localtime(now + 3600)              # armed: the one the RTC can hold
        self.assertEqual(board.sent("ALARM"),
                         ["ALARM %02d:%02d %d" % (when.tm_hour, when.tm_min, when.tm_mday)])
        timer = poller.board.sent("TIMER")              # counted down: the soonest one
        self.assertEqual(len(timer), 1)
        self.assertIn(int(timer[0].split()[1]), range(88, 91))

    def test_an_empty_schedule_leaves_the_board_alone(self):
        board = FakeBoard({"RTC": rtc_reply(time.time())})
        poller = self.make(clock=BoardClock(board), scheduler=FakeScheduler([]))
        asyncio.run(poller.keep_clock())
        self.assertEqual(board.sent("ALARM"), [])
        self.assertEqual(board.sent("ALARMOFF"), [])
        self.assertEqual(board.sent("TIMER"), [])      # nor for the countdown ring


class AlarmTileExplainsItself(unittest.TestCase):
    """Why the ⏰ tile reads the way it does.

    An empty alarm is a perfectly normal answer — the RTC matches to the minute, so short
    timers are left to the server — but on screen, with no reason next to it, "none" is
    indistinguishable from a feature that doesn't work. That is exactly how it read: a timer
    set by voice fired perfectly while the tile never moved.
    """

    def make(self, pending=(), mirrored=None):
        poller = StatusPoller(FakeBoard(), RecordingBus(), None, None, FakeFloor(), None,
                              period=5, rtc_every=4, clock=BoardClock(FakeBoard()),
                              scheduler=FakeScheduler(list(pending)))
        poller.clock.mirrored = mirrored
        return poller

    def test_an_armed_alarm_names_what_it_is_backing_up(self):
        now = time.time()
        poller = self.make([{"fire_at": now + 3600, "label": "Bread out of the oven"}],
                           mirrored=now + 3600)
        self.assertEqual(poller.alarm_note(), "backing up: Bread out of the oven")

    def test_a_short_timer_says_why_there_is_no_alarm(self):
        poller = self.make([{"fire_at": time.time() + 45, "label": "pasta"}])
        self.assertIn("too soon", poller.alarm_note())

    def test_a_distant_alert_says_that_instead(self):
        poller = self.make([{"fire_at": time.time() + MAX_LEAD + 60, "label": "renew"}])
        self.assertIn("too far", poller.alarm_note())

    def test_nothing_pending_needs_no_excuse(self):
        self.assertIsNone(self.make([]).alarm_note())

    def test_a_mirrorable_alert_is_not_explained_away_before_it_is_armed(self):
        """It gets armed in this same cycle; a reason would be wrong a second later."""
        self.assertIsNone(self.make([{"fire_at": time.time() + 3600, "label": "x"}])
                          .alarm_note())

    def test_no_clock_or_no_scheduler_says_nothing(self):
        poller = StatusPoller(FakeBoard(), RecordingBus(), None, None, FakeFloor(), None,
                              period=5, rtc_every=4)
        self.assertIsNone(poller.alarm_note())


class CountdownRing(unittest.TestCase):
    """The board renders a pending timer as a shrinking arc; the server just sets the deadline."""

    def make(self, pending):
        return StatusPoller(FakeBoard(), RecordingBus(), None, None, FakeFloor(), None,
                            period=5, rtc_every=4,
                            clock=BoardClock(FakeBoard()), scheduler=FakeScheduler(pending))

    def run_countdown(self, poller, fire_at):
        asyncio.run(poller.show_countdown(fire_at))
        return poller.board.sent("TIMER")

    def test_a_timer_inside_the_window_sets_the_deadline(self):
        poller = self.make([])
        sent = self.run_countdown(poller, time.time() + 180)
        self.assertEqual(len(sent), 1)
        self.assertIn(int(sent[0].split()[1]), range(178, 181))    # ~180s, allowing for clock

    def test_a_timer_too_far_out_is_not_shown(self):
        poller = self.make([])
        self.assertEqual(self.run_countdown(poller, time.time() + 3600), [])

    def test_it_starts_showing_once_the_timer_comes_into_range(self):
        poller = self.make([])
        self.run_countdown(poller, time.time() + 3600)             # nothing yet
        sent = self.run_countdown(poller, time.time() + 300)       # now in range
        self.assertEqual(len(sent), 1)

    def test_the_same_deadline_is_not_re_sent_every_poll(self):
        """The whole point of tracking the deadline: a timer must cost one write, not dozens."""
        poller = self.make([])
        fire_at = time.time() + 300
        for _ in range(5):
            sent = self.run_countdown(poller, fire_at)
        self.assertEqual(len(sent), 1)

    def test_a_different_timer_re_sends(self):
        poller = self.make([])
        self.run_countdown(poller, time.time() + 300)
        sent = self.run_countdown(poller, time.time() + 120)
        self.assertEqual(len(sent), 2)

    def test_clearing_the_timer_clears_the_ring(self):
        poller = self.make([])
        self.run_countdown(poller, time.time() + 300)
        sent = self.run_countdown(poller, None)
        self.assertEqual(sent[-1], "TIMER 0")

    def test_nothing_pending_writes_nothing_at_all(self):
        poller = self.make([])
        self.assertEqual(self.run_countdown(poller, None), [])

    def test_an_elapsed_timer_is_treated_as_gone(self):
        poller = self.make([])
        self.assertEqual(self.run_countdown(poller, time.time() - 5), [])

    def test_a_failed_write_is_retried_next_cycle(self):
        poller = self.make([])
        poller.board.dead = True
        fire_at = time.time() + 300
        self.run_countdown(poller, fire_at)
        poller.board.dead = False
        self.assertEqual(len(self.run_countdown(poller, fire_at)), 2)


class RecordingPresence:
    """Stands in for DevicePresence: records commands, answers like a live board."""

    def __init__(self, reply="OK"):
        self.calls = []
        self.reply = reply

    def command(self, line):
        self.calls.append(line)
        return self.reply


class ThreadsafeBus:
    def __init__(self):
        self.events = []

    def emit_threadsafe(self, kind, **kw):
        self.events.append((kind, kw))


class SetPixelsTool(unittest.TestCase):
    """The assistant painting the ring per-LED."""

    def setUp(self):
        from server.tools.device import SetPixelsTool as Tool
        self.presence = RecordingPresence()
        self.bus = ThreadsafeBus()
        self.tool = Tool(self.presence, self.bus)

    def test_named_colours_become_one_hex_frame(self):
        out = self.tool.run({"colors": ["red", "off", "blue"]})
        self.assertEqual(self.presence.calls, ["PIX ff0000000000005aff"])
        self.assertIn("red, off, blue", out)

    def test_no_colours_releases_the_ring(self):
        self.tool.run({"colors": []})
        self.assertEqual(self.presence.calls, ["PIXOFF"])
        self.assertEqual(self.bus.events, [("mood", {"rgb": None})])

    def test_too_many_colours_is_explained_not_truncated(self):
        out = self.tool.run({"colors": ["red"] * 8})
        self.assertIn("7", out)
        self.assertEqual(self.presence.calls, [])

    def test_an_invented_colour_is_refused_with_suggestions(self):
        out = self.tool.run({"colors": ["red", "octarine"]})
        self.assertIn("octarine", out)
        self.assertEqual(self.presence.calls, [])

    def test_the_orb_mirrors_the_first_lit_pixel_not_a_dark_one(self):
        self.tool.run({"colors": ["off", "off", "green"]})
        self.assertEqual(self.bus.events, [("mood", {"rgb": [0, 220, 60]})])

    def test_an_all_dark_frame_reports_no_colour(self):
        self.tool.run({"colors": ["off", "off"]})
        self.assertEqual(self.bus.events, [("mood", {"rgb": None})])

    def test_old_firmware_is_named_as_the_problem(self):
        self.presence.reply = "ERR unknown"
        out = self.tool.run({"colors": ["red"]})
        self.assertIn("firmware", out.lower())

    def test_an_unreachable_board_says_so(self):
        self.presence.reply = None
        self.assertIn("reachable", self.tool.run({"colors": ["red"]}))
        self.assertEqual(self.bus.events, [])          # nothing claimed on the dashboard


class SchedulerMirrorsToTheBoard(unittest.TestCase):
    """Arming an alert should point the board's alarm at it without waiting for a poll."""

    def make(self, clock):
        import tempfile
        from pathlib import Path

        from server.alerts import AlertScheduler
        from server.store import Database
        db = Database(Path(tempfile.mkdtemp()) / "aria.db")
        db.setup()
        return AlertScheduler(None, None, None, None, speak=None, db=db, clock=clock)

    def test_mirroring_is_skipped_when_no_loop_is_bound(self):
        """Tools can call save() before start(); it must not explode."""
        board = FakeBoard()
        sched = self.make(BoardClock(board))
        sched.save()
        self.assertEqual(board.calls, [])

    def test_save_mirrors_the_soonest_pending_alert(self):
        board = FakeBoard()
        clock = BoardClock(board)
        sched = self.make(clock)
        now = time.time()
        sched.pending = {1: {"id": 1, "fire_at": now + 7200, "label": "later"},
                         2: {"id": 2, "fire_at": now + 3600, "label": "sooner"}}

        async def drive():
            sched.bind(asyncio.get_running_loop())
            sched.save()
            await asyncio.sleep(0.1)          # let the fire-and-forget mirror land

        asyncio.run(drive())
        when = time.localtime(now + 3600)
        self.assertEqual(board.sent("ALARM"),
                         ["ALARM %02d:%02d %d" % (when.tm_hour, when.tm_min, when.tm_mday)])

    def test_cancelling_everything_clears_the_board_alarm(self):
        board = FakeBoard()
        clock = BoardClock(board)
        clock.mirrored = time.time() + 3600           # something was armed
        sched = self.make(clock)

        async def drive():
            sched.bind(asyncio.get_running_loop())
            sched.save()                              # nothing pending any more
            await asyncio.sleep(0.1)

        asyncio.run(drive())
        self.assertEqual(board.sent("ALARMOFF"), ["ALARMOFF"])


class AlarmToolMentionsTheDevice(unittest.TestCase):
    """The spoken confirmation should only promise device backup when it's real."""

    def make(self, clock, pending=()):
        from server.tools.alerts import SetAlarmTool

        class Sched:
            def __init__(self):
                self.clock = clock
                self.armed = []

            def schedule(self, delay, label):
                self.armed.append((delay, label))
                return 1

            def sorted_pending(self):
                return list(pending)

        sched = Sched()
        return SetAlarmTool(sched, "UTC"), sched

    def test_no_clock_configured_makes_no_promise(self):
        tool, _ = self.make(None)
        self.assertNotIn("device", tool.run({"at": "07:30"}))

    def test_a_mirrored_alarm_is_advertised(self):
        now = time.time()
        clock = BoardClock(FakeBoard())
        tool, _ = self.make(clock, pending=[{"id": 1, "fire_at": now + 3600}])
        tool.covered_by_device = lambda delay: True     # the delay depends on wall-clock time
        self.assertIn("device", tool.run({"at": "07:30"}))

    def test_a_later_alarm_is_not_advertised(self):
        """Only the soonest alert is mirrored, so a second one must not claim cover."""
        now = time.time()
        clock = BoardClock(FakeBoard())
        tool, _ = self.make(clock, pending=[{"id": 1, "fire_at": now + 60}])
        self.assertFalse(tool.covered_by_device(7200))

    def test_something_imminent_is_not_advertised(self):
        clock = BoardClock(FakeBoard())
        tool, _ = self.make(clock, pending=[{"id": 1, "fire_at": time.time() + 30}])
        self.assertFalse(tool.covered_by_device(30))


if __name__ == "__main__":
    unittest.main()
