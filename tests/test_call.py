"""Continuous call mode: the loop, all four hang-up paths, and the phantom-press window.

CallSession is driven with a stub TurnRunner, so no mic, no LLM and no board.
"""
import asyncio
import json
import unittest

from server import session as sess
from server.brain.call import CallSession


class _StubBus:
    def __init__(self):
        self.events = []

    async def emit(self, t, **data):
        self.events.append((t, data))

    def emit_threadsafe(self, t, **data):
        self.events.append((t, data))

    def types(self):
        return [t for t, _ in self.events]

    def of(self, kind):
        return [d for t, d in self.events if t == kind]


class _StubStates:
    def __init__(self):
        self.transitions = []

    async def set(self, name):
        self.transitions.append(name)

    def set_threadsafe(self, name):
        self.transitions.append(name)


class _StubBoard:
    """Answers BTNGET from a scripted queue; the last answer repeats."""

    def __init__(self, buttons=(None,)):
        self.buttons = list(buttons)
        self.commands = []

    def command(self, line):
        self.commands.append(line)
        if line == "BTNGET":
            btn = self.buttons.pop(0) if len(self.buttons) > 1 else self.buttons[0]
            return json.dumps({"btn": btn, "vol": 70})
        return "OK"


class _StubTurns:
    """Returns scripted transcripts; records what it was asked to respond to."""

    def __init__(self, *transcripts):
        self._queue = list(transcripts) or [""]
        self.heard = []
        self.responded = []
        self.on_respond = None

    async def listen(self, hangup_check=None):
        self.hangup_check = hangup_check
        text = self._queue.pop(0) if len(self._queue) > 1 else self._queue[0]
        self.heard.append(text)
        return text

    async def respond(self, text):
        self.responded.append(text)
        if self.on_respond:
            await self.on_respond()
        return "reply to " + text


def make_call(turns=None, board=None, max_empties=3, btn_swallow=6.0):
    bus, states = _StubBus(), _StubStates()
    gate = sess.ListenGate()
    call = CallSession(turns or _StubTurns("hello"), board or _StubBoard(),
                       bus, states, sess.DeviceFloor(), gate,
                       max_empties=max_empties, btn_swallow=btn_swallow)
    return call


class Lifecycle(unittest.IsolatedAsyncioTestCase):

    async def test_starts_inactive(self):
        self.assertFalse(make_call().active)

    async def test_start_flips_active_and_announces(self):
        call = make_call(_StubTurns(""))
        self.assertTrue(await call.start())
        self.assertTrue(call.active)
        self.assertIn("call", call.bus.types())
        self.assertTrue(call.bus.of("call")[0]["active"])
        await call.end()

    async def test_start_shows_connecting_until_the_first_listen(self):
        call = make_call(_StubTurns(""))
        await call.start()
        self.assertIn("connecting", call.states.transitions)
        await call.end()

    async def test_start_is_idempotent(self):
        call = make_call(_StubTurns(""))
        self.assertTrue(await call.start())
        self.assertFalse(await call.start())
        await call.end()

    async def test_end_clears_the_ui_immediately(self):
        call = make_call(_StubTurns(""))
        await call.start()
        await call.end()
        self.assertFalse(call.active)
        self.assertFalse(call.bus.of("call")[-1]["active"])
        self.assertIn("idle", call.states.transitions)

    async def test_end_stops_listening_and_cancels_playback(self):
        call = make_call(_StubTurns(""))
        async with call.floor.claim(sess.SPEECH) as lease:
            await call.end()
            self.assertTrue(lease.stopped)
        self.assertTrue(call.listen_gate.stopped)


class ToolHangup(unittest.IsolatedAsyncioTestCase):
    """`end_call`: the model decides the conversation has wrapped up."""

    async def test_refused_when_there_is_no_call(self):
        call = make_call()
        self.assertFalse(call.request_hangup())

    async def test_accepted_during_a_call(self):
        call = make_call(_StubTurns(""))
        call._active = True
        self.assertTrue(call.request_hangup())
        self.assertTrue(call._hangup_requested)

    async def test_the_reply_is_spoken_before_hanging_up(self):
        """The sign-off must be heard, so the loop ends AFTER respond() returns."""
        turns = _StubTurns("goodbye then")
        call = make_call(turns)

        async def hang_up_from_the_tool():
            call.request_hangup()

        turns.on_respond = hang_up_from_the_tool
        await call.start()
        await asyncio.wait_for(call._task, timeout=2)
        self.assertEqual(turns.responded, ["goodbye then"])   # it did speak
        self.assertFalse(call.active)


class DeviceHangup(unittest.IsolatedAsyncioTestCase):
    """K2 held on the device — between turns, and mid-listen."""

    async def test_latched_call_between_turns_ends_it(self):
        board = _StubBoard(buttons=["call"])
        call = make_call(_StubTurns("something"), board)
        await call.start()
        await asyncio.wait_for(call._task, timeout=2)
        self.assertFalse(call.active)

    async def test_hangup_pending_reads_the_latch(self):
        call = make_call(board=_StubBoard(buttons=["call"]))
        self.assertTrue(await call.hangup_pending())

    async def test_hangup_pending_ignores_other_buttons(self):
        call = make_call(board=_StubBoard(buttons=["k2"]))
        self.assertFalse(await call.hangup_pending())

    async def test_hangup_pending_survives_an_unreachable_board(self):
        class _Dead:
            def command(self, line):
                raise ConnectionError("gone")

        call = make_call(board=_Dead())
        self.assertFalse(await call.hangup_pending())

    async def test_mid_listen_check_tears_down_synchronously(self):
        """Runs on the mic reader thread: the loop must see active==False at once, without
        waiting for the cloud VAD to commit."""
        call = make_call(board=_StubBoard(buttons=["call"]))
        call._active = True
        self.assertTrue(call.device_hangup_check())
        self.assertFalse(call.active)
        self.assertTrue(call.listen_gate.stopped)

    async def test_mid_listen_check_clears_the_caption_not_just_the_badge(self):
        call = make_call(board=_StubBoard(buttons=["call"]))
        call._active = True
        call.device_hangup_check()
        self.assertIn("idle", call.states.transitions)
        self.assertFalse(call.bus.of("call")[-1]["active"])

    async def test_mid_listen_check_is_false_for_a_tap(self):
        call = make_call(board=_StubBoard(buttons=["k2"]))
        call._active = True
        self.assertFalse(call.device_hangup_check())
        self.assertTrue(call.active)

    async def test_mid_listen_check_cancels_playback(self):
        call = make_call(board=_StubBoard(buttons=["call"]))
        call._active = True
        async with call.floor.claim(sess.SPEECH) as lease:
            call.device_hangup_check()
            self.assertTrue(lease.stopped)


class AbandonedCall(unittest.IsolatedAsyncioTestCase):
    """Silence must eventually end the call, or the orb sits on 'Listening' forever."""

    async def test_auto_hangs_up_after_repeated_silence(self):
        call = make_call(_StubTurns(""), max_empties=2)
        await call.start()
        await asyncio.wait_for(call._task, timeout=3)
        self.assertFalse(call.active)
        self.assertTrue(any("no answer" in d.get("msg", "")
                            for d in call.bus.of("info")))

    async def test_prompts_once_before_giving_up(self):
        call = make_call(_StubTurns(""), max_empties=3)
        await call.start()
        await asyncio.wait_for(call._task, timeout=3)
        nudges = [d for d in call.bus.of("info") if "still listening" in d.get("msg", "")]
        self.assertEqual(len(nudges), 1)

    async def test_speech_resets_the_silence_counter(self):
        turns = _StubTurns("", "", "hello", "")
        call = make_call(turns, max_empties=3)
        await call.start()
        await asyncio.wait_for(call._task, timeout=3)
        self.assertEqual(turns.responded, ["hello"])


class Teardown(unittest.IsolatedAsyncioTestCase):

    async def test_confirmation_tone_is_played(self):
        board = _StubBoard()
        call = make_call(_StubTurns(""), board, max_empties=1)
        await call.start()
        await asyncio.wait_for(call._task, timeout=2)
        self.assertIn("TONE 520 120", board.commands)

    async def test_ui_is_reset_before_the_blocking_tone(self):
        """The tone can block for seconds on a slow board; the pill must not wait."""
        board = _StubBoard()
        call = make_call(_StubTurns(""), board, max_empties=1)
        await call.start()
        await asyncio.wait_for(call._task, timeout=2)
        idle_at = call.states.transitions.index("idle")
        self.assertLess(idle_at, len(call.states.transitions))
        self.assertFalse(call.bus.of("call")[-1]["active"])

    async def test_an_unreachable_board_still_finishes_teardown(self):
        class _Dead:
            def command(self, line):
                raise ConnectionError("gone")

        call = make_call(_StubTurns(""), _Dead(), max_empties=1)
        await call.start()
        await asyncio.wait_for(call._task, timeout=2)
        self.assertFalse(call.active)
        self.assertTrue(any("call ended" in d.get("msg", "")
                            for d in call.bus.of("info")))

    async def test_a_failing_turn_is_reported_and_backed_off(self):
        """Was B18: a turn that failed INSTANTLY (rather than timing out) spun the loop as
        fast as the event loop allowed, flooding the dashboard with error events. It now
        backs off and gives up after a few consecutive failures."""
        import server.brain.call as callmod

        class _Boom(_StubTurns):
            async def listen(self, hangup_check=None):
                raise RuntimeError("mic exploded")

        original = callmod.ERROR_BACKOFF
        callmod.ERROR_BACKOFF = 0.01                # keep the test quick
        try:
            call = make_call(_Boom())
            await call.start()
            await asyncio.wait_for(call._task, timeout=3)
        finally:
            callmod.ERROR_BACKOFF = original

        self.assertFalse(call.active)
        errors = call.bus.of("error")
        self.assertEqual(len(errors), callmod.MAX_CONSECUTIVE_FAILURES)
        self.assertTrue(any("isn't responding" in d.get("msg", "")
                            for d in call.bus.of("info")))

    async def test_an_intermittent_failure_does_not_end_the_call(self):
        """One bad turn is survivable; the counter resets on the next good one."""
        class _Flaky(_StubTurns):
            def __init__(self):
                super().__init__("hello", "")
                self.calls = 0

            async def listen(self, hangup_check=None):
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("transient glitch")
                return await super().listen(hangup_check)

        import server.brain.call as callmod
        original = callmod.ERROR_BACKOFF
        callmod.ERROR_BACKOFF = 0.01
        try:
            turns = _Flaky()
            call = make_call(turns, max_empties=2)
            await call.start()
            await asyncio.wait_for(call._task, timeout=3)
        finally:
            callmod.ERROR_BACKOFF = original

        self.assertEqual(len(call.bus.of("error")), 1)   # recovered, not escalated
        self.assertEqual(turns.responded, ["hello"])


class PhantomPress(unittest.IsolatedAsyncioTestCase):
    """When the SERVER closes the mic socket the firmware latches a press it can't
    distinguish from a real one. Swallowing it is what stopped hang-up immediately
    starting a new turn."""

    async def test_not_swallowing_by_default(self):
        self.assertFalse(make_call().swallowing())

    async def test_ending_a_call_arms_the_window(self):
        call = make_call(_StubTurns(""))
        await call.start()
        await call.end()
        self.assertTrue(call.swallowing())

    async def test_the_window_is_consumed_once(self):
        call = make_call(_StubTurns(""))
        call.arm_swallow()
        self.assertTrue(call.swallowing())
        call.consume_swallow()
        self.assertFalse(call.swallowing())

    async def test_the_window_expires(self):
        call = make_call(_StubTurns(""), btn_swallow=0.0)
        call.arm_swallow()
        self.assertFalse(call.swallowing())

    async def test_teardown_arms_it_too(self):
        """Not just the explicit End button — a self-ended call also closed the socket."""
        call = make_call(_StubTurns(""), max_empties=1)
        await call.start()
        await asyncio.wait_for(call._task, timeout=2)
        self.assertTrue(call.swallowing())


class AppWiring(unittest.IsolatedAsyncioTestCase):

    async def test_the_app_builds_a_call_session_from_config(self):
        from server import app as dashboard

        self.assertIsInstance(dashboard.call, CallSession)
        self.assertEqual(dashboard.call.max_empties,
                         dashboard.cfg.server.timing.call_max_empties)
        self.assertEqual(dashboard.call.btn_swallow,
                         dashboard.cfg.server.timing.btn_swallow)

    async def test_the_player_and_turns_ask_the_call_session(self):
        """Both need to know about a live call; neither may own that state."""
        from server import app as dashboard

        self.assertFalse(dashboard.player._in_call())
        dashboard.call._active = True
        try:
            self.assertTrue(dashboard.player._in_call())
            self.assertTrue(dashboard.turns._in_call())
        finally:
            dashboard.call._active = False


if __name__ == "__main__":
    unittest.main(verbosity=2)
