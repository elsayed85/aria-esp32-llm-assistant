"""The composition root: what Aria is made of, and that you can build more than one.

Being able to build a second one is the point — before this, "the assistant" was a set of
module-level globals in server/app.py, so a test had to borrow the live objects and put them
back. These tests pin the wiring (one bus, one state machine, one board shared by everything
that needs them), the optional-dependency degradation, and the lifecycle.
"""
import asyncio
import tempfile
import unittest
from pathlib import Path

from server.aria import Aria
from server.config import cfg


class _Client:
    """Stand-in for the OpenAI / Anthropic clients: never called here."""


def build(**kwargs):
    kwargs.setdefault("oai", _Client())
    kwargs.setdefault("claude", _Client())
    kwargs.setdefault("tts", None)
    kwargs.setdefault("ears", None)
    tmp = Path(tempfile.mkdtemp())
    kwargs.setdefault("db_path", tmp / "aria.db")            # never the live state database
    kwargs.setdefault("nudge_port", 0)       # ephemeral: never fight the real server
    return Aria(cfg, **kwargs)


class Wiring(unittest.TestCase):

    def setUp(self):
        self.aria = build()

    def test_everything_shares_one_bus_and_one_state_machine(self):
        """Two event buses would mean a dashboard that sees half the events."""
        for owner in (self.aria.player, self.aria.turns, self.aria.call,
                      self.aria.scheduler, self.aria.poller, self.aria.buttons):
            self.assertIs(owner.bus, self.aria.bus, owner)
            self.assertIs(owner.states, self.aria.states, owner)

    def test_everything_shares_one_board(self):
        """The board takes one TCP connection at a time; a second client would deadlock."""
        for owner in (self.aria.presence, self.aria.player, self.aria.turns, self.aria.call,
                      self.aria.scheduler, self.aria.poller, self.aria.buttons):
            self.assertIs(owner.board, self.aria.board, owner)
        self.assertIs(self.aria.recorder.client, self.aria.board)

    def test_everything_shares_one_device_floor(self):
        for owner in (self.aria.player, self.aria.turns, self.aria.call, self.aria.scheduler,
                      self.aria.poller, self.aria.buttons):
            self.assertIs(owner.floor, self.aria.floor, owner)

    def test_the_player_and_the_turn_runner_ask_the_call_whether_it_is_live(self):
        """Late-bound on purpose: music must not resume between a call's turns."""
        self.assertFalse(self.aria.player._in_call())
        self.aria.call._active = True
        self.assertTrue(self.aria.player._in_call())
        self.assertTrue(self.aria.turns._in_call())

    def test_the_brain_dispatches_through_the_registry(self):
        self.assertIs(self.aria.brain.tools, self.aria.tools)

    def test_the_scheduler_speaks_through_the_turn_runner(self):
        """So it serialises against replies and calls instead of talking over them."""
        self.assertEqual(self.aria.scheduler.speak, self.aria.turns.speak)


class FromConfig(unittest.TestCase):
    """Every tunable reaches the object that uses it. These used to be an `AppWiring` case
    in each service's own test file, poking the app module's globals."""

    def setUp(self):
        self.aria = build()

    def test_the_brain_gets_the_model_and_the_transcript_bound(self):
        models = cfg.server.models
        self.assertEqual(self.aria.brain.model, models.llm)
        self.assertEqual(self.aria.brain.max_tokens, models.llm_max_tokens)
        self.assertEqual(self.aria.brain.tool_rounds, models.tool_rounds)
        self.assertEqual(self.aria.brain.max_turns, models.history_turns)
        self.assertEqual(self.aria.brain.tz, cfg.server.home.tz)
        self.assertEqual(self.aria.brain.city, cfg.server.home.city)

    def test_the_call_gets_its_limits(self):
        self.assertEqual(self.aria.call.max_empties, cfg.server.timing.call_max_empties)
        self.assertEqual(self.aria.call.btn_swallow, cfg.server.timing.btn_swallow)

    def test_the_poller_gets_its_cadence(self):
        self.assertEqual(self.aria.poller.period, cfg.server.timing.status_poll)
        self.assertEqual(self.aria.poller.rtc_every, cfg.server.timing.rtc_every)

    def test_the_scheduler_gets_its_ring_pattern(self):
        self.assertEqual(self.aria.scheduler.pings, cfg.server.timing.alert_pings)
        self.assertEqual(self.aria.scheduler.gap, cfg.server.timing.alert_gap)
        self.assertEqual(self.aria.scheduler.tz, cfg.server.home.tz)

    def test_the_board_target_comes_from_the_device_config(self):
        self.assertEqual(self.aria.board.host, cfg.device.board_ip)
        self.assertEqual(self.aria.board.port, cfg.device.board_port)
        self.assertEqual(self.aria.board.fs, cfg.device.fs)

    def test_the_voices_come_from_config(self):
        self.assertEqual(self.aria.speech._voice, cfg.server.models.tts_voice)
        self.assertEqual(self.aria.stt._model, cfg.server.models.stt)


class Tools(unittest.TestCase):

    EXPECTED = {
        "get_weather", "get_time", "get_holidays", "get_trains", "web_search",
        "search_music_library", "play_music", "play_playlist", "music_control",
        "add_to_library", "set_light", "set_pixels", "set_brightness", "set_volume", "chime",
        "speak_text", "set_timer", "set_alarm", "set_reminder", "list_alerts",
        "cancel_alert", "end_call", "remember", "recall", "forget",
    }

    def test_every_tool_is_registered_once(self):
        aria = build()
        self.assertEqual(set(aria.tools.names()), self.EXPECTED)
        self.assertEqual(len(aria.tools), len(self.EXPECTED))

    def test_without_gemini_the_multilingual_voice_is_not_offered(self):
        aria = build(tts=None)
        self.assertIn("speak_text", aria.tools)                    # still dispatchable
        offered = {s["name"] for s in aria.tools.schemas()}
        self.assertNotIn("speak_text", offered)

    def test_with_gemini_it_is_offered(self):
        aria = build(tts=object())
        self.assertIn("speak_text", {s["name"] for s in aria.tools.schemas()})

    def test_without_gemini_ears_listening_falls_back_to_the_board_vad(self):
        self.assertIsNone(build(ears=None).turns.ears)

    def test_web_search_locality_comes_from_the_home_config(self):
        schema = build().tools.get("web_search").schema
        self.assertEqual(schema["user_location"]["city"], cfg.server.home.city)


class Isolation(unittest.TestCase):
    """Two instances must not share anything mutable."""

    def test_conversations_are_separate(self):
        a, b = build(), build()
        a.brain.history.append({"role": "user", "content": "hi"})
        self.assertEqual(b.brain.history, [])

    def test_alert_sets_are_separate(self):
        a, b = build(), build()
        a.scheduler.pending[1] = {"id": 1, "fire_at": 0, "label": "x"}
        self.assertEqual(b.scheduler.pending, {})

    def test_device_presence_is_separate(self):
        a, b = build(), build()
        a.presence.select("10.0.0.9", 9999)
        self.assertFalse(b.presence.connected)
        self.assertEqual(b.board.host, cfg.device.board_ip)

    def test_the_state_database_can_be_pointed_somewhere_harmless(self):
        """A test run must never write to the live aria.db."""
        path = Path(tempfile.mkdtemp()) / "elsewhere.db"
        aria = build(db_path=path)
        self.assertEqual(aria.db.path, path)
        # And it really is one database: both stores hold the same handle, which is the whole
        # point of moving off separate files.
        self.assertIs(aria.scheduler.db, aria.db)
        self.assertIs(aria.memory.db, aria.db)

    def test_state_databases_are_separate(self):
        a, b = build(), build()
        self.assertNotEqual(a.db.path, b.db.path)


class Lifecycle(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.aria = build()
        self.aria.buttons.START_DELAY = 999      # keep the loops off the (absent) board
        self.aria.poller.period = 999

    async def asyncTearDown(self):
        await self.aria.stop()

    async def test_start_binds_the_loop_and_launches_both_watchers(self):
        await self.aria.start()
        loop = asyncio.get_running_loop()
        self.assertIs(self.aria.bus._loop, loop)
        self.assertIs(self.aria.scheduler._loop, loop)
        self.assertEqual(len(self.aria.tasks), 2)
        self.assertFalse(any(t.done() for t in self.aria.tasks))

    async def test_start_forwards_state_transitions_through_presence(self):
        """Which is also what keeps `online` fresh without an extra probe."""
        await self.aria.start()
        self.assertEqual(self.aria.states._board_cmd, self.aria.presence.command)

    async def test_stop_also_stops_the_board_forward_worker(self):
        await self.aria.start()
        worker = self.aria.states._worker
        await self.aria.stop()
        self.assertTrue(worker.cancelled() or worker.done())

    async def test_stop_cancels_them(self):
        """Otherwise they outlive the app object and keep polling a stubbed board."""
        await self.aria.start()
        tasks = list(self.aria.tasks)
        await self.aria.stop()
        await asyncio.sleep(0)
        self.assertTrue(all(t.cancelled() or t.done() for t in tasks))
        self.assertEqual(self.aria.tasks, [])

    async def test_stop_is_safe_before_start(self):
        await self.aria.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
