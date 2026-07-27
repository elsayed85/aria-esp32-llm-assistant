"""The two background loops: telemetry out to the browsers, buttons in from the board.

Both were inline in the app module and untested — the button watcher especially, which is
the whole no-laptop interface and holds the phantom-press fix. Here each is driven one tick
at a time against stubs, so the cadence, the skip conditions and the self-healing paths are
checked without a board, a browser or a wall-clock wait.
"""
import asyncio
import json
import unittest

from server.buttons import ButtonWatcher
from server.device.presence import DevicePresence
from server.telemetry import StatusPoller

STATUS = {"rssi": -55, "vol": 70, "uptime_ms": 1234}
RTC = {"iso": "2026-07-27T21:30:00"}


class _Board:
    """Answers the board protocol from a script, or fails on demand."""

    def __init__(self, **replies):
        self.host, self.port = "10.0.0.5", 8888
        self.replies = {"STATUS": json.dumps(STATUS), "RTC": json.dumps(RTC),
                        "BTNGET": json.dumps({"btn": None})}
        self.replies.update(replies)
        self.fails = set()
        self.sent = []

    def command(self, line, **kw):        # the real client takes timeout/tries/wait
        self.sent.append(line)
        op = line.split()[0]
        if op in self.fails:
            raise ConnectionError("stubbed: no board")
        return self.replies.get(op, "OK")

    def set_target(self, host, port=8888):
        self.host, self.port = host, int(port)


class _Bus:
    def __init__(self, watching=True):
        self.events = []
        self.watching = watching

    async def emit(self, kind, **data):
        self.events.append((kind, data))

    def emit_threadsafe(self, kind, **data):
        self.events.append((kind, data))

    def types(self):
        return [k for k, _ in self.events]

    def of(self, kind):
        return [d for k, d in self.events if k == kind]


class _States:
    """A state machine with the two watchdog inputs under test control."""

    def __init__(self, current="idle", age=0.0, limit=None):
        self._current = current
        self._age = age
        self._limit = limit
        self.transitions = []

    def current(self):
        return self._current

    async def set(self, name):
        self._current = name
        self.transitions.append(name)

    def age(self):
        return self._age

    def stuck_limit(self):
        return self._limit


class _Floor:
    streaming = False


class _Call:
    def __init__(self, active=False, swallowing=False):
        self.active = active
        self.started = 0
        self.ended = 0
        self._swallowing = swallowing
        self.swallows_consumed = 0

    async def start(self):
        self.started += 1

    async def end(self):
        self.ended += 1
        self.active = False

    def swallowing(self):
        return self._swallowing

    def consume_swallow(self):
        self.swallows_consumed += 1
        self._swallowing = False


class _Scheduler:
    def __init__(self, ringing=False):
        self.any_ringing = ringing
        self.dismissed = 0

    def dismiss(self):
        self.dismissed += 1


class _Turns:
    def __init__(self, heard="", boom=False):
        self.heard = heard
        self.boom = boom
        self.responded = []

    async def listen_ptt(self):
        if self.boom:
            raise RuntimeError("mic exploded")
        return self.heard

    async def respond(self, text):
        self.responded.append(text)
        return "ok"


class _Brain:
    def __init__(self):
        self.forgotten = 0

    def forget(self):
        self.forgotten += 1


# ---------------------------------------------------------------------------
class Telemetry(unittest.IsolatedAsyncioTestCase):

    def build(self, watching=True, connected=True, streaming=False, in_call=False,
              current="idle", age=0.0, limit=None, rtc_every=3, **board):
        self.board = _Board(**board)
        self.bus = _Bus(watching=watching)
        self.states = _States(current=current, age=age, limit=limit)
        self.presence = DevicePresence(self.board)
        self.presence.connected = connected
        self.floor = _Floor()
        self.floor.streaming = streaming
        self.call = _Call(active=in_call)
        return StatusPoller(self.board, self.bus, self.states, self.presence, self.floor,
                            self.call, period=0.01, rtc_every=rtc_every)

    # ---- when it asks ----
    async def test_nothing_happens_while_nobody_is_watching(self):
        """An unwatched dashboard must leave a weak-WiFi board alone."""
        await self.build(watching=False).tick()
        self.assertEqual(self.board.sent, [])
        self.assertEqual(self.bus.events, [])

    async def test_a_watching_dashboard_gets_the_state_heartbeat(self):
        await self.build().tick()
        self.assertEqual(self.bus.of("state"), [{"state": "idle"}])

    async def test_a_busy_board_is_not_queried(self):
        """STATUS would queue behind the audio on the half-duplex link and time out."""
        for kwargs in ({"streaming": True}, {"in_call": True}, {"current": "listening"},
                       {"connected": False}):
            poller = self.build(**kwargs)
            await poller.tick()
            self.assertEqual(self.board.sent, [], kwargs)
            self.assertEqual(self.bus.types(), ["state"], kwargs)

    # ---- what it publishes ----
    async def test_status_is_parsed_broadcast_and_remembered(self):
        poller = self.build()
        await poller.tick()
        self.assertIn("STATUS", self.board.sent)
        pushed = self.bus.of("status")[0]
        self.assertEqual(pushed["rssi"], STATUS["rssi"])
        self.assertTrue(pushed["connected"])
        self.assertEqual(poller.last_status, pushed)       # replayed to a new dashboard
        self.assertIs(self.presence.online, True)

    async def test_status_carries_the_call_flag_so_a_stuck_call_ui_can_self_heal(self):
        poller = self.build()
        await poller.tick()
        self.assertIs(poller.last_status["call"], False)

    async def test_an_unreachable_board_is_published_as_disconnected(self):
        poller = self.build()
        self.board.fails.add("STATUS")
        await poller.tick()
        self.assertEqual(self.bus.of("status")[0]["connected"], False)
        self.assertIs(self.presence.online, False)         # tools stop promising playback

    async def test_the_clock_is_refreshed_every_nth_poll_only(self):
        poller = self.build(rtc_every=3)
        for _ in range(4):
            await poller.tick()
        self.assertEqual(len(self.bus.of("rtc")), 2)        # polls 0 and 3
        self.assertEqual(len(self.bus.of("status")), 4)

    async def test_a_failed_clock_read_is_silent(self):
        """The dashboard keeps ticking the last one locally — better than a toast a cycle."""
        poller = self.build()
        self.board.fails.add("RTC")
        await poller.tick()
        self.assertEqual(self.bus.of("rtc"), [])
        self.assertEqual(poller.last_rtc, {})
        self.assertEqual(len(self.bus.of("status")), 1)     # and the rest still ran

    # ---- the watchdog ----
    async def test_a_stuck_state_is_recovered_to_idle(self):
        poller = self.build(current="listening", age=99.0, limit=30)
        await poller.tick()
        self.assertIn("recovered a stuck 'listening'", self.bus.of("error")[0]["msg"])
        self.assertEqual(self.states.transitions, ["idle"])

    async def test_a_stuck_state_during_a_call_ends_the_call_instead(self):
        poller = self.build(current="listening", age=99.0, limit=30, in_call=True)
        await poller.tick()
        self.assertEqual(self.call.ended, 1)
        self.assertEqual(self.states.transitions, [])       # the teardown owns the state

    async def test_a_state_with_no_limit_is_left_alone(self):
        """idle and music are allowed to last forever."""
        poller = self.build(current="music", age=9999.0, limit=None)
        await poller.tick()
        self.assertEqual(self.bus.of("error"), [])

    async def test_a_young_state_is_left_alone(self):
        poller = self.build(current="thinking", age=1.0, limit=30)
        await poller.tick()
        self.assertEqual(self.bus.of("error"), [])

    # ---- the loop itself ----
    async def test_the_loop_survives_a_failing_tick(self):
        """A dead poller means a dashboard that silently stops updating, with no watchdog."""
        poller = self.build()
        calls = []

        async def boom():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("one bad cycle")

        poller.tick = boom
        task = asyncio.create_task(poller.run())
        for _ in range(60):                       # let it get past the first-delay sleep
            await asyncio.sleep(0.02)
            if len(calls) >= 2:
                break
        task.cancel()
        self.assertGreaterEqual(len(calls), 2)     # it kept going
        self.assertIn("telemetry: one bad cycle", [d["msg"] for d in self.bus.of("error")])


# ---------------------------------------------------------------------------
class Buttons(unittest.IsolatedAsyncioTestCase):

    def build(self, btn=None, vol=70, streaming=False, in_call=False, current="idle",
              swallowing=False, ringing=False, heard="", boom=False, **board):
        payload = {"btn": btn}
        if vol is not None:
            payload["vol"] = vol
        self.board = _Board(BTNGET=json.dumps(payload), **board)
        self.bus = _Bus()
        self.states = _States(current=current)
        self.floor = _Floor()
        self.floor.streaming = streaming
        self.call = _Call(active=in_call, swallowing=swallowing)
        self.scheduler = _Scheduler(ringing=ringing)
        self.turns = _Turns(heard=heard, boom=boom)
        self.brain = _Brain()
        self.spawned = []
        watcher = ButtonWatcher(self.board, self.bus, self.states, self.floor, self.call,
                                self.scheduler, self.turns, self.brain,
                                spawn=self.spawned.append)
        watcher.ERROR_BLINK_SECS = 0            # no wall-clock waits in tests
        watcher.SUCCESS_SWELL_SECS = 0
        return watcher

    async def asyncTearDown(self):
        for coro in self.spawned:               # nothing left "never awaited"
            coro.close()

    # ---- when it polls ----
    async def test_a_busy_device_is_not_polled(self):
        for kwargs in ({"streaming": True}, {"in_call": True}, {"current": "speaking"}):
            watcher = self.build(**kwargs)
            self.assertIsNone(await watcher.tick(), kwargs)
            self.assertEqual(self.board.sent, [], kwargs)

    async def test_activity_makes_the_next_poll_fast(self):
        watcher = self.build(streaming=True)
        self.assertEqual(watcher.delay(), watcher.IDLE_POLL)
        await watcher.tick()
        self.assertEqual(watcher.delay(), watcher.FAST_POLL)

    async def test_an_unreachable_board_is_shrugged_off(self):
        watcher = self.build()
        self.board.fails.add("BTNGET")
        self.assertIsNone(await watcher.tick())
        self.assertEqual(self.bus.events, [])

    async def test_the_latch_is_drained_before_acting_on_presses(self):
        """A press latched before a restart must not fire a turn on boot."""
        watcher = self.build()
        await watcher.drain()
        self.assertEqual(self.board.sent, ["BTNGET"])

    async def test_draining_tolerates_a_missing_board(self):
        watcher = self.build()
        self.board.fails.add("BTNGET")
        await watcher.drain()                   # must not raise

    async def test_no_press_does_nothing(self):
        watcher = self.build(btn=None)
        self.assertIsNone(await watcher.tick())
        self.assertEqual(self.bus.events, [])
        self.assertEqual(self.spawned, [])

    # ---- what each press means ----
    async def test_volume_presses_are_reported_not_re_applied(self):
        """The board already changed its own volume; we only narrate it."""
        for btn, arrow in (("k1", "🔉 Volume down → 40%"), ("k3", "🔊 Volume up → 90%")):
            watcher = self.build(btn=btn, vol=40 if btn == "k1" else 90)
            self.assertEqual(await watcher.tick(), btn)
            self.assertEqual(self.bus.of("info")[0]["msg"], arrow)
            self.assertEqual(self.board.sent, ["BTNGET"])     # nothing sent back

    async def test_a_tap_starts_one_talk_turn(self):
        watcher = self.build(btn="k2")
        self.assertEqual(await watcher.tick(), "k2")
        self.assertIn("🎤 Talk", self.bus.of("info")[0]["msg"])
        self.assertEqual(len(self.spawned), 1)

    async def test_a_hold_starts_a_call(self):
        watcher = self.build(btn="call")
        self.assertEqual(await watcher.tick(), "call")
        self.assertEqual(self.call.started, 1)

    async def test_boot_starts_a_new_conversation(self):
        watcher = self.build(btn="boot")
        self.assertEqual(await watcher.tick(), "boot")
        self.assertEqual(len(self.spawned), 1)

    async def test_an_unknown_button_is_ignored(self):
        watcher = self.build(btn="k9")
        self.assertIsNone(await watcher.tick())
        self.assertEqual(self.spawned, [])

    async def test_a_press_makes_the_next_poll_fast(self):
        watcher = self.build(btn="k1")
        await watcher.tick()
        self.assertEqual(watcher.delay(), watcher.FAST_POLL)

    # ---- the phantom press ----
    async def test_a_phantom_latch_after_a_call_is_swallowed(self):
        """Closing the mic socket looks like a K2 press to the firmware — the #1 cause of
        the orb starting to speak on its own."""
        watcher = self.build(btn="k2", swallowing=True)
        self.assertIsNone(await watcher.tick())
        self.assertEqual(self.call.swallows_consumed, 1)
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.bus.events, [])

    async def test_only_one_press_is_swallowed(self):
        watcher = self.build(btn="k2", swallowing=True)
        await watcher.tick()
        self.assertEqual(await watcher.tick(), "k2")     # the next one is real
        self.assertEqual(len(self.spawned), 1)

    # ---- a sounding alert takes over every button ----
    async def test_any_press_dismisses_a_sounding_alert_and_nothing_else(self):
        for btn in ("k1", "k2", "k3", "call", "boot"):
            watcher = self.build(btn=btn, ringing=True)
            self.assertEqual(await watcher.tick(), btn)
            self.assertEqual(self.scheduler.dismissed, 1, btn)
            self.assertEqual(self.bus.of("info")[0]["msg"], "⏰ Dismissed")
            self.assertEqual(self.spawned, [], btn)
            self.assertEqual(self.call.started, 0, btn)

    async def test_a_sounding_alert_with_no_press_is_left_ringing(self):
        watcher = self.build(btn=None, ringing=True)
        await watcher.tick()
        self.assertEqual(self.scheduler.dismissed, 0)

    # ---- the turn a press runs ----
    async def test_a_heard_turn_responds_and_returns_to_idle(self):
        watcher = self.build(heard="what's the weather")
        await watcher.talk()
        self.assertEqual(self.turns.responded, ["what's the weather"])
        self.assertEqual(self.bus.of("you")[0]["text"], "what's the weather")
        self.assertEqual(self.states.transitions[-1], "idle")

    async def test_silence_beeps_blinks_and_releases_the_gate(self):
        watcher = self.build(heard="")
        await watcher.talk()
        self.assertIn(watcher.MISS_TONE, self.board.sent)
        self.assertIn("didn't catch that", self.bus.of("you")[0]["text"])
        self.assertEqual(self.states.transitions, ["error", "idle"])
        self.assertEqual(self.turns.responded, [])

    async def test_a_failed_turn_is_reported_and_the_gate_released(self):
        """Otherwise the state stays non-idle and the loop stops reading presses."""
        watcher = self.build(boom=True)
        await watcher.talk()
        self.assertIn("button talk: mic exploded", self.bus.of("error")[0]["msg"])
        self.assertEqual(self.states.current(), "idle")

    async def test_a_confirmation_state_releases_the_poll_gate(self):
        """The loop won't read a press while the state isn't idle, so 'error'/'success'
        have to be cleared or the next press is swallowed."""
        watcher = self.build()
        await self.states.set("error")
        await watcher._settle("error", 0)
        self.assertEqual(self.states.current(), "idle")

    async def test_a_confirmation_state_someone_else_replaced_is_left_alone(self):
        watcher = self.build()
        await self.states.set("speaking")          # something newer took over legitimately
        await watcher._settle("error", 0)
        self.assertEqual(self.states.current(), "speaking")

    async def test_new_conversation_clears_memory_with_a_confirmation(self):
        watcher = self.build()
        await watcher.new_conversation()
        self.assertEqual(self.brain.forgotten, 1)
        self.assertIn(watcher.RESET_TONE, self.board.sent)
        self.assertIn("memory cleared", self.bus.of("info")[0]["msg"])
        self.assertEqual(self.states.transitions, ["success", "idle"])

    async def test_new_conversation_works_with_no_board_to_beep_on(self):
        watcher = self.build()
        self.board.fails.add("TONE")
        await watcher.new_conversation()
        self.assertEqual(self.brain.forgotten, 1)
        self.assertEqual(self.states.transitions, ["success", "idle"])

    # ---- the loop itself ----
    async def test_the_loop_survives_a_failing_tick(self):
        """A dead watcher means the device's buttons stop working, silently."""
        watcher = self.build()
        watcher.START_DELAY = 0
        watcher.IDLE_POLL = 0.01
        calls = []

        async def boom():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("one bad poll")

        watcher.tick = boom
        task = asyncio.create_task(watcher.run())
        for _ in range(60):
            await asyncio.sleep(0.02)
            if len(calls) >= 2:
                break
        task.cancel()
        self.assertGreaterEqual(len(calls), 2)
        self.assertIn("buttons: one bad poll", [d["msg"] for d in self.bus.of("error")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
