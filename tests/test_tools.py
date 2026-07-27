"""Tool registry + the handlers that don't need hardware.

Locks in the {schema, handler, availability} contract before each tool becomes its own
class, and pins the exact user-facing strings the LLM reads back as tool results.
"""
import unittest

from server import agent_tools
from server import app as dashboard
from server import tools as registry
from server.tools import Tool


class RegistryBase(unittest.TestCase):

    def setUp(self):
        self._snapshot = dict(registry.base._REGISTRY)

    def tearDown(self):
        registry.base._REGISTRY.clear()
        registry.base._REGISTRY.update(self._snapshot)


class Dispatch(RegistryBase):

    def test_unknown_tool(self):
        self.assertEqual(registry.dispatch("no_such_tool", {}), "Unknown tool.")

    def test_server_tools_have_no_local_handler(self):
        """web_search runs on Anthropic's side and returns inline via pause_turn."""
        self.assertEqual(registry.dispatch("web_search", {}), "Unknown tool.")

    def test_handler_receives_a_dict_even_when_input_is_none(self):
        seen = []
        registry.register(Tool("probe_tool", {"name": "probe_tool"},
                               lambda inp: seen.append(inp) or "ok"))
        self.assertEqual(registry.dispatch("probe_tool", None), "ok")
        self.assertEqual(seen, [{}])

    def test_registering_the_same_name_replaces_it(self):
        registry.register(Tool("dup", {"name": "dup"}, lambda inp: "first"))
        registry.register(Tool("dup", {"name": "dup"}, lambda inp: "second"))
        self.assertEqual(registry.dispatch("dup", {}), "second")


class Availability(RegistryBase):
    """Optional deps (e.g. yt-dlp) must degrade to an honest message, not an error."""

    def test_unavailable_tool_returns_its_offline_message(self):
        registry.register(Tool("gated", {"name": "gated"}, lambda inp: "ran",
                               available=lambda: False, offline_msg="Not set up here."))
        self.assertEqual(registry.dispatch("gated", {}), "Not set up here.")

    def test_unavailable_tool_is_not_offered_to_the_model(self):
        registry.register(Tool("gated", {"name": "gated"}, lambda inp: "ran",
                               available=lambda: False))
        self.assertNotIn("gated", {s.get("name") for s in registry.schemas()})

    def test_available_tool_is_offered_and_runs(self):
        registry.register(Tool("open", {"name": "open"}, lambda inp: "ran",
                               available=lambda: True))
        self.assertIn("open", {s.get("name") for s in registry.schemas()})
        self.assertEqual(registry.dispatch("open", {}), "ran")


class RegistryContents(unittest.TestCase):
    """Guards against a tool silently disappearing during the refactor."""

    EXPECTED = {
        "get_weather", "get_time", "get_holidays", "get_trains", "web_search",
        "search_music_library", "play_music", "play_playlist", "music_control",
        "set_light", "set_brightness", "set_volume", "chime", "speak_text",
        "set_timer", "set_alarm", "set_reminder", "list_alerts", "cancel_alert",
        "end_call",
    }

    def test_every_expected_tool_is_registered(self):
        self.assertTrue(self.EXPECTED <= {t.name for t in registry.all_tools()})

    def test_names_are_unique(self):
        names = [t.name for t in registry.all_tools()]
        self.assertEqual(len(names), len(set(names)))

    def test_every_client_tool_has_a_callable_handler(self):
        for t in registry.all_tools():
            if t.kind == "client":
                self.assertTrue(callable(t.handler), "%s has no handler" % t.name)

    def test_schema_name_matches_the_registry_key(self):
        for t in registry.all_tools():
            self.assertEqual(t.schema.get("name"), t.name)

    def test_client_schemas_declare_an_input_schema(self):
        for t in registry.all_tools():
            if t.kind == "client":
                self.assertIn("input_schema", t.schema, "%s lacks input_schema" % t.name)
                self.assertIn("description", t.schema, "%s lacks description" % t.name)

    def test_schemas_are_json_serialisable(self):
        import json
        json.dumps(registry.schemas())


class KeylessInfoTools(unittest.TestCase):
    """agent_tools' home identity + the one handler that works fully offline."""

    def test_home_shape(self):
        for k in ("label", "lat", "lon", "tz"):
            self.assertIn(k, agent_tools.HOME)

    def test_home_comes_from_config(self):
        self.assertEqual(agent_tools.HOME["label"], dashboard.cfg.server.home.label)

    def test_get_time_offline_home(self):
        out = agent_tools.get_time()          # None -> HOME tz, resolved via zoneinfo
        self.assertIsInstance(out, str)
        self.assertIn(agent_tools.HOME["label"], out)

    def test_every_schema_is_well_formed(self):
        for schema in agent_tools.TOOLS:
            self.assertIn("name", schema)
            self.assertIn("description", schema)
            self.assertIn("input_schema", schema)


class _NoBoard(unittest.TestCase):
    """Base for handlers that talk to the board: make every board call fail."""

    def setUp(self):
        self._cmd = dashboard.board.command

        def _dead(*_a, **_k):
            raise ConnectionError("stubbed: no board in tests")

        dashboard.board.command = _dead

    def tearDown(self):
        dashboard.board.command = self._cmd


class DeviceToolsOffline(_NoBoard):
    """With no board reachable, every device tool must say so plainly."""

    def test_set_brightness(self):
        self.assertEqual(dashboard._tool_set_brightness({"level": 50}), dashboard._OFFLINE)

    def test_set_volume(self):
        self.assertEqual(dashboard._tool_set_volume({"level": 50}), dashboard._OFFLINE)

    def test_chime(self):
        self.assertEqual(dashboard._tool_chime({"style": "ding"}), dashboard._OFFLINE)

    def test_set_light_rainbow(self):
        self.assertEqual(dashboard._tool_set_light({"color": "rainbow"}), dashboard._OFFLINE)

    def test_set_light_named_colour(self):
        self.assertEqual(dashboard._tool_set_light({"color": "blue"}), dashboard._OFFLINE)


class SetLight(_NoBoard):

    def test_unknown_colour_is_rejected_before_touching_the_board(self):
        out = dashboard._tool_set_light({"color": "burnt sienna"})
        self.assertIn("don't know the colour", out)
        self.assertIn("rainbow", out)              # offers the valid set

    def test_colour_names_are_case_and_space_insensitive(self):
        self.assertEqual(dashboard._tool_set_light({"color": "  BLUE "}), dashboard._OFFLINE)

    def test_rainbow_synonyms_all_clear_the_mood(self):
        for name in ("rainbow", "auto", "default", "", "animate"):
            self.assertEqual(dashboard._tool_set_light({"color": name}), dashboard._OFFLINE)

    def test_palette_entries_are_valid_rgb(self):
        for name, rgb in dashboard.COLORS.items():
            self.assertEqual(len(rgb), 3, name)
            self.assertTrue(all(0 <= c <= 255 for c in rgb), name)


class ResultFormatters(unittest.TestCase):
    """`_light_result` / `_fw_result` — merged in the refactor, so pin them now."""

    def test_none_means_offline(self):
        self.assertEqual(dashboard._light_result(None, "x"), dashboard._OFFLINE)
        self.assertEqual(dashboard._fw_result(None, "x"), dashboard._OFFLINE)

    def test_err_asks_for_a_firmware_update(self):
        self.assertIn("firmware update", dashboard._light_result("ERR unknown", "x"))
        self.assertIn("firmware update", dashboard._fw_result("ERR unknown", "x"))

    def test_ok_reports_what_happened(self):
        self.assertEqual(dashboard._light_result("OK", "the ring is now blue"),
                         "Done — the ring is now blue.")
        self.assertEqual(dashboard._fw_result("OK", "volume set"), "Done — volume set.")


class MusicToolsWithoutDevice(unittest.TestCase):
    """The music tools report device availability so Claude can be honest."""

    def setUp(self):
        self._connected = dashboard.active.get("connected")
        dashboard.active["connected"] = False

    def tearDown(self):
        dashboard.active["connected"] = self._connected

    def test_play_music_says_the_device_is_not_connected(self):
        self.assertEqual(dashboard._tool_play_music({"track": "anything"}),
                         "The device isn't connected right now, so I can't play it.")

    def test_play_playlist_says_the_device_is_not_connected(self):
        self.assertEqual(dashboard._tool_play_playlist({}),
                         "The device isn't connected right now, so I can't play it.")

    def test_search_works_without_a_device(self):
        """Searching is local — it must not require the speaker to be present."""
        out = dashboard._tool_search_music({"query": ""})
        self.assertIsInstance(out, str)
        self.assertTrue(out)


class DeviceReachability(unittest.TestCase):
    """Was B12: `connected` was set True and never cleared, so the playback tools kept
    promising a vanished board. Intent ("connected") and observed reachability
    ("online") are now tracked separately."""

    def setUp(self):
        self._active = dict(dashboard.active)
        self._cmd = dashboard.board.command

    def tearDown(self):
        dashboard.active.clear()
        dashboard.active.update(self._active)
        dashboard.board.command = self._cmd

    def test_no_session_means_unavailable(self):
        dashboard.active.update(connected=False, online=True)
        self.assertFalse(dashboard._device_available())

    def test_unknown_reachability_is_optimistic(self):
        """A fresh start must not refuse the very first command."""
        dashboard.active.update(connected=True, online=None)
        self.assertTrue(dashboard._device_available())

    def test_observed_online(self):
        dashboard.active.update(connected=True, online=True)
        self.assertTrue(dashboard._device_available())

    def test_observed_offline(self):
        dashboard.active.update(connected=True, online=False)
        self.assertFalse(dashboard._device_available())

    def test_board_cmd_records_failure(self):
        dashboard.active.update(connected=True, online=True)

        def _dead(*_a, **_k):
            raise ConnectionError("gone")

        dashboard.board.command = _dead
        self.assertIsNone(dashboard._board_cmd("STATUS"))
        self.assertIs(dashboard.active["online"], False)

    def test_board_cmd_records_success(self):
        dashboard.active.update(connected=True, online=False)
        dashboard.board.command = lambda *_a, **_k: "OK"
        self.assertEqual(dashboard._board_cmd("STATUS"), "OK")
        self.assertIs(dashboard.active["online"], True)

    def test_playback_tools_refuse_a_vanished_board(self):
        """The whole point: connected-but-unreachable must be reported honestly."""
        dashboard.active.update(connected=True, online=False)
        self.assertEqual(dashboard._tool_play_music({"track": "x"}),
                         "The device isn't connected right now, so I can't play it.")
        self.assertEqual(dashboard._tool_play_playlist({}),
                         "The device isn't connected right now, so I can't play it.")

    def test_a_failed_command_makes_the_next_playback_attempt_honest(self):
        """End to end: a dead board is discovered by a tool call, and the next
        play_music says so instead of queueing into the void."""
        dashboard.active.update(connected=True, online=None)

        def _dead(*_a, **_k):
            raise ConnectionError("gone")

        dashboard.board.command = _dead
        dashboard._tool_set_volume({"level": 50})          # discovers the board is gone
        self.assertEqual(dashboard._tool_play_music({"track": "x"}),
                         "The device isn't connected right now, so I can't play it.")


class MusicControlMapping(unittest.TestCase):
    """The tool's vocabulary ('previous'/'skip') differs from the internal one."""

    def setUp(self):
        self._task, self._cmd = dashboard._music_task, dashboard._music_cmd
        dashboard._music_task = None

    def tearDown(self):
        dashboard._music_task, dashboard._music_cmd = self._task, self._cmd

    def test_no_player_running(self):
        self.assertEqual(dashboard._tool_music_control({"action": "next"}),
                         "There's no music playing right now.")

    def test_aliases_map_onto_internal_actions(self):
        class _Running:
            def done(self):
                return False

        dashboard._music_task = _Running()
        for tool_action, internal in (("previous", "prev"), ("skip", "next")):
            dashboard._music_cmd = None
            dashboard._tool_music_control({"action": tool_action})
            self.assertEqual(dashboard._music_cmd, internal)


class SpeakTextValidation(unittest.TestCase):

    def test_missing_text_asks_what_to_say(self):
        if dashboard.gemini_tts is None:
            self.skipTest("gemini_tts unavailable")
        self.assertEqual(dashboard._tool_speak_text({"text": "  "}),
                         "What should I say, and in which language?")


class EndCallTool(unittest.TestCase):

    def setUp(self):
        self._active, self._hangup = dashboard._call_active, dashboard._hangup_requested

    def tearDown(self):
        dashboard._call_active, dashboard._hangup_requested = self._active, self._hangup

    def test_no_call_is_harmless(self):
        dashboard._call_active = False
        dashboard._hangup_requested = False
        self.assertIn("no active call", dashboard._tool_end_call({}))
        self.assertFalse(dashboard._hangup_requested)

    def test_during_a_call_it_requests_a_hangup_after_the_reply(self):
        dashboard._call_active = True
        dashboard._hangup_requested = False
        out = dashboard._tool_end_call({})
        self.assertIn("goodbye", out)
        self.assertTrue(dashboard._hangup_requested)


if __name__ == "__main__":
    unittest.main(verbosity=2)
