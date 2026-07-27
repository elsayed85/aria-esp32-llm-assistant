"""The Tool contract, the registry, and the handlers that don't need hardware.

A tool is one class carrying its own name, schema and handler, and a registry is an
object — so most of this runs with fakes and never imports the app. The tests that still
reach into `dashboard` are the handlers that haven't moved out of it yet.
"""
import contextlib
import io
import json
import unittest

from server import app as dashboard
from server.tools import (FunctionTool, ServerTool, Tool, ToolRegistry, clamp_int,
                          info_tools, tool_schema)
from server.tools.base import TOOL_FAILED, UNKNOWN_TOOL
from server.tools.sources import places


def fake(name, handler=None, **kw):
    """A one-line stand-in tool."""
    return FunctionTool(name, tool_schema(name, "a fake tool"),
                        handler or (lambda inp: "ran"), **kw)


class Schemas(unittest.TestCase):
    """`tool_schema` writes the scaffolding every tool needs, once."""

    def test_shape(self):
        s = tool_schema("t", "does a thing", {"x": {"type": "integer"}}, required=["x"])
        self.assertEqual(s["name"], "t")
        self.assertEqual(s["description"], "does a thing")
        self.assertEqual(s["input_schema"]["type"], "object")
        self.assertEqual(s["input_schema"]["properties"], {"x": {"type": "integer"}})
        self.assertEqual(s["input_schema"]["required"], ["x"])

    def test_no_arguments_still_declares_an_object(self):
        s = tool_schema("t", "no args")
        self.assertEqual(s["input_schema"], {"type": "object", "properties": {},
                                             "required": []})

    def test_properties_are_copied_not_shared(self):
        props = {"x": {"type": "integer"}}
        tool_schema("t", "d", props)["input_schema"]["properties"]["y"] = 1
        self.assertEqual(props, {"x": {"type": "integer"}})


class ClampInt(unittest.TestCase):
    """Tool arguments are whatever the model felt like emitting."""

    def test_in_range_passes_through(self):
        self.assertEqual(clamp_int(50, 0, 100, 7), 50)

    def test_out_of_range_is_clamped(self):
        self.assertEqual(clamp_int(-5, 0, 100, 7), 0)
        self.assertEqual(clamp_int(500, 0, 100, 7), 100)

    def test_numeric_strings_and_floats_are_accepted(self):
        self.assertEqual(clamp_int("60", 0, 100, 7), 60)
        self.assertEqual(clamp_int(3.7, 0, 100, 7), 3)

    def test_junk_falls_back_to_the_default(self):
        for bad in (None, "", "loud", [], {}, float("nan"), float("inf")):
            self.assertEqual(clamp_int(bad, 0, 100, 7), 7, repr(bad))


class Registry(unittest.TestCase):

    def test_built_in_one_expression(self):
        reg = ToolRegistry(fake("a"), fake("b"))
        self.assertEqual(sorted(reg.names()), ["a", "b"])
        self.assertEqual(len(reg), 2)
        self.assertIn("a", reg)

    def test_unknown_tool(self):
        self.assertEqual(ToolRegistry().dispatch("no_such_tool", {}), UNKNOWN_TOOL)

    def test_server_tools_are_never_dispatched_locally(self):
        """web_search runs on Anthropic's side and returns inline via pause_turn."""
        class Fake(ServerTool):
            name = "srv"
            schema = {"name": "srv", "type": "web_search_x"}

        reg = ToolRegistry(Fake())
        self.assertEqual(reg.dispatch("srv", {}), UNKNOWN_TOOL)
        self.assertIn(Fake.schema, reg.schemas())      # still offered to the model

    def test_handler_receives_a_dict_even_when_input_is_none(self):
        seen = []
        reg = ToolRegistry(fake("probe", lambda inp: seen.append(inp) or "ok"))
        self.assertEqual(reg.dispatch("probe", None), "ok")
        self.assertEqual(seen, [{}])

    def test_adding_the_same_name_replaces_it(self):
        reg = ToolRegistry(fake("dup", lambda inp: "first"))
        reg.add(fake("dup", lambda inp: "second"))
        self.assertEqual(reg.dispatch("dup", {}), "second")
        self.assertEqual(len(reg), 1)

    def test_a_schema_that_disagrees_with_its_tool_is_refused(self):
        """Otherwise the model calls one name and we dispatch on the other, so the tool
        is silently unreachable."""
        with self.assertRaises(ValueError):
            ToolRegistry(FunctionTool("play", tool_schema("plai", "typo"), lambda i: ""))

    def test_a_nameless_tool_is_refused(self):
        with self.assertRaises(ValueError):
            ToolRegistry(FunctionTool(None, tool_schema("x", "d"), lambda i: ""))

    def test_iteration_yields_the_tools(self):
        reg = ToolRegistry(fake("a"))
        self.assertEqual([t.name for t in reg], ["a"])
        self.assertIsNone(reg.get("nope"))


class FailingHandlers(unittest.TestCase):
    """Was B20: an exception in a handler travelled out of Brain.reply and out of the
    turn, so the user heard nothing at all. The dispatcher answers in words instead."""

    def boom(self, inp):
        raise RuntimeError("disk on fire")

    def dispatch(self, tool, name=None, debug=None):
        """Dispatch with stderr captured, and hand back both halves of the answer."""
        log = io.StringIO()
        reg = ToolRegistry(tool, debug=debug)
        with contextlib.redirect_stderr(log):
            return reg.dispatch(name or tool.name, {}), log.getvalue()

    def test_a_raising_handler_becomes_a_speakable_result(self):
        out, _ = self.dispatch(fake("play_music", self.boom))
        self.assertEqual(out, TOOL_FAILED % ("play_music", "disk on fire"))

    def test_the_traceback_still_reaches_the_server_log(self):
        """The model gets a sentence; whoever's debugging gets the stack."""
        _, log = self.dispatch(fake("play_music", self.boom))
        self.assertIn("RuntimeError: disk on fire", log)
        self.assertIn("Traceback", log)

    def test_the_failure_is_reported_on_the_debug_hook(self):
        seen = []
        self.dispatch(fake("play_music", self.boom), debug=seen.append)
        self.assertTrue(any("play_music" in m for m in seen), seen)

    def test_a_long_message_is_bounded(self):
        def long_boom(inp):
            raise RuntimeError("x" * 500)

        out, _ = self.dispatch(fake("t", long_boom))
        self.assertLess(len(out), 220)


class Availability(unittest.TestCase):
    """Optional deps (e.g. yt-dlp) must degrade to an honest message, not an error."""

    def test_unavailable_tool_returns_its_offline_message(self):
        reg = ToolRegistry(fake("gated", available=lambda: False,
                                offline_msg="Not set up here."))
        self.assertEqual(reg.dispatch("gated", {}), "Not set up here.")

    def test_unavailable_tool_is_not_offered_to_the_model(self):
        reg = ToolRegistry(fake("gated", available=lambda: False))
        self.assertNotIn("gated", {s["name"] for s in reg.schemas()})

    def test_available_tool_is_offered_and_runs(self):
        reg = ToolRegistry(fake("open", available=lambda: True))
        self.assertIn("open", {s["name"] for s in reg.schemas()})
        self.assertEqual(reg.dispatch("open", {}), "ran")

    def test_availability_is_re_checked_every_time(self):
        """yt-dlp can be installed while the server is running."""
        state = {"ok": False}
        reg = ToolRegistry(fake("gated", available=lambda: state["ok"]))
        self.assertEqual(reg.schemas(), [])
        state["ok"] = True
        self.assertEqual(len(reg.schemas()), 1)


class AppRegistry(unittest.TestCase):
    """Guards against a tool silently disappearing during the refactor."""

    EXPECTED = {
        "get_weather", "get_time", "get_holidays", "get_trains", "web_search",
        "search_music_library", "play_music", "play_playlist", "music_control",
        "set_light", "set_brightness", "set_volume", "chime", "speak_text",
        "set_timer", "set_alarm", "set_reminder", "list_alerts", "cancel_alert",
        "end_call",
    }

    def test_every_expected_tool_is_registered(self):
        self.assertTrue(self.EXPECTED <= set(dashboard.tools.names()))

    def test_every_tool_is_a_tool(self):
        for t in dashboard.tools:
            self.assertIsInstance(t, Tool)

    def test_schema_name_matches_the_dispatch_name(self):
        for t in dashboard.tools:
            self.assertEqual(t.schema.get("name"), t.name)

    def test_client_schemas_declare_a_description_and_an_input_schema(self):
        for t in dashboard.tools:
            if t.kind == "client":
                self.assertIn("input_schema", t.schema, "%s lacks input_schema" % t.name)
                self.assertIn("description", t.schema, "%s lacks description" % t.name)

    def test_schemas_are_json_serialisable(self):
        json.dumps(dashboard.tools.schemas())      # this is what goes over the wire


class KeylessInfoTools(unittest.TestCase):
    """The four info tools and the home identity they default to."""

    def test_home_shape(self):
        for k in ("label", "lat", "lon", "tz"):
            self.assertIn(k, places.HOME)

    def test_home_comes_from_config(self):
        self.assertEqual(places.HOME["label"], dashboard.cfg.server.home.label)

    def test_no_location_means_home(self):
        self.assertEqual(places.place(None), (places.HOME, None))
        self.assertEqual(places.place("   "), (places.HOME, None))

    def test_get_time_needs_no_network(self):
        out = ToolRegistry(*info_tools()).dispatch("get_time", {})
        self.assertIn(places.HOME["label"], out)     # HOME tz, resolved via zoneinfo

    def test_the_four_tools_are_offered_with_well_formed_schemas(self):
        reg = ToolRegistry(*info_tools())
        self.assertEqual(sorted(reg.names()),
                         ["get_holidays", "get_time", "get_trains", "get_weather"])
        for schema in reg.schemas():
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
    """The tool's vocabulary ('previous'/'skip') differs from the player's."""

    class _Running:
        def done(self):
            return False

    def setUp(self):
        self.player = dashboard.player
        self._task, self._cmd = self.player._task, self.player._cmd
        self.player._task = None

    def tearDown(self):
        self.player._task, self.player._cmd = self._task, self._cmd

    def test_no_player_running(self):
        self.assertEqual(dashboard._tool_music_control({"action": "next"}),
                         "There's no music playing right now.")

    def test_aliases_map_onto_player_actions(self):
        self.player._task = self._Running()
        for tool_action, internal in (("previous", "prev"), ("skip", "next")):
            self.player._cmd = None
            dashboard._tool_music_control({"action": tool_action})
            self.assertEqual(self.player._cmd, internal)


class SpeakTextValidation(unittest.TestCase):

    def test_missing_text_asks_what_to_say(self):
        if dashboard.gemini_tts is None:
            self.skipTest("gemini_tts unavailable")
        self.assertEqual(dashboard._tool_speak_text({"text": "  "}),
                         "What should I say, and in which language?")


class EndCallTool(unittest.TestCase):

    def setUp(self):
        self.call = dashboard.call
        self._active = self.call._active
        self._hangup = self.call._hangup_requested

    def tearDown(self):
        self.call._active, self.call._hangup_requested = self._active, self._hangup

    def test_no_call_is_harmless(self):
        self.call._active = False
        self.call._hangup_requested = False
        self.assertIn("no active call", dashboard._tool_end_call({}))
        self.assertFalse(self.call._hangup_requested)

    def test_during_a_call_it_requests_a_hangup_after_the_reply(self):
        self.call._active = True
        self.call._hangup_requested = False
        self.assertIn("goodbye", dashboard._tool_end_call({}))
        self.assertTrue(self.call._hangup_requested)


if __name__ == "__main__":
    unittest.main(verbosity=2)
