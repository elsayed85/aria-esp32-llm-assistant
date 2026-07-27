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
from server.device.presence import DevicePresence
from server.tools import (ChimeTool, EndCallTool, FunctionTool, ServerTool, SpeakTextTool,
                          Tool, ToolRegistry, alert_tools, clamp_int, device_tools,
                          info_tools, music_tools, tool_schema)
from server.tools import device, music, speech
from server.tools.base import TOOL_FAILED, UNKNOWN_TOOL
from server.tools.sources import places

from tests.test_device import StubBoard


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



# ---------------------------------------------------------------------------
# The tools that act on the device. Each takes its collaborators, so these run
# against stubs — no app import, no board, no event loop.
# ---------------------------------------------------------------------------
class _Player:
    """Enough of MusicPlayer for the music tools."""

    def __init__(self, running=False):
        self.queued = []
        self.signals = []
        self.queue = []
        self.shuffle = False
        self._running = running

    @property
    def running(self):
        return self._running

    def enqueue(self, tracks):
        self.queued.extend(tracks)

    def signal(self, action):
        self.signals.append(action)
        return "did %s" % action


class _Track:
    def __init__(self, name):
        self.name = name


class _Library:
    """Enough of MusicLibrary for the music tools."""

    def __init__(self, tracks=("Al Leila", "Tamally Maak"), can_download=True):
        self.tracks = [_Track(t) for t in tracks]
        self.can_download = can_download
        self.downloaded = []

    def is_empty(self):
        return not self.tracks

    def names(self, query="", limit=None):
        return [t.name for t in self.tracks if query.lower() in t.name.lower()]

    def match(self, query):
        names = [t.name for t in self.tracks]
        hit = next((t for t in self.tracks if query and query.lower() in t.name.lower()), None)
        return hit, names

    def search(self, query="", limit=None):
        return [t for t in self.tracks if query.lower() in t.name.lower()]

    def download(self, query):
        self.downloaded.append(query)
        return "/music/%s.m4a" % query

    def display_name(self, path):
        return path.split("/")[-1].rsplit(".", 1)[0]


class _Bus:
    def __init__(self):
        self.events = []

    def emit_threadsafe(self, kind, **data):
        self.events.append((kind, data))


class _Floor:
    streaming = False


class _Turns:
    def __init__(self):
        self.queued = None

    def queue_speech(self, path):
        self.queued = path

    @property
    def speech_pending(self):
        return self.queued is not None


class _Call:
    def __init__(self, active=False):
        self.active = active
        self.hangup_requested = False

    def request_hangup(self):
        if not self.active:
            return False
        self.hangup_requested = True
        return True


def presence_for(board, connected=True, online=None):
    p = DevicePresence(board)
    p.connected, p.online = connected, online
    return p


class DeviceToolsOffline(unittest.TestCase):
    """With no board reachable, every device tool says so plainly — and remembers."""

    def setUp(self):
        self.board = StubBoard(fail=True)
        self.presence = presence_for(self.board)
        self.tools = ToolRegistry(*device_tools(self.presence, _Bus()))

    def test_every_tool_reports_the_board_is_unreachable(self):
        for name, inp in (("set_brightness", {"level": 50}),
                          ("set_volume", {"level": 50}),
                          ("chime", {"style": "ding"}),
                          ("set_light", {"color": "rainbow"}),
                          ("set_light", {"color": "blue"})):
            self.assertEqual(self.tools.dispatch(name, inp), device.OFFLINE, name)

    def test_the_failure_is_remembered_so_playback_stops_promising(self):
        self.tools.dispatch("set_volume", {"level": 50})
        self.assertIs(self.presence.online, False)
        self.assertFalse(self.presence.available)


class OldFirmware(unittest.TestCase):
    """An ERR reply means the board is running firmware older than the command — which
    needs a deploy, not a WiFi check."""

    def tools(self):
        return ToolRegistry(*device_tools(presence_for(StubBoard(reply="ERR unknown")),
                                          _Bus()))

    def test_mood_light_asks_for_the_firmware_update(self):
        self.assertEqual(self.tools().dispatch("set_light", {"color": "blue"}),
                         device.NEEDS_FIRMWARE_LIGHT)

    def test_other_controls_ask_for_the_firmware_update(self):
        self.assertEqual(self.tools().dispatch("set_brightness", {"level": 40}),
                         device.NEEDS_FIRMWARE)

    def test_the_board_is_still_online(self):
        """It answered, after all — this is not a reachability problem."""
        presence = presence_for(StubBoard(reply="ERR unknown"))
        ToolRegistry(*device_tools(presence, _Bus())).dispatch("chime", {})
        self.assertIs(presence.online, True)


class DeviceTools(unittest.TestCase):
    """The happy path: what goes over the wire, and what the user is told."""

    def setUp(self):
        self.board = StubBoard()
        self.bus = _Bus()
        self.tools = ToolRegistry(*device_tools(presence_for(self.board), self.bus))

    def test_volume_is_clamped_and_reported(self):
        self.assertEqual(self.tools.dispatch("set_volume", {"level": 500}),
                         "Speaker volume set to 100%.")
        self.assertEqual(self.board.sent, ["VOL 100"])

    def test_brightness_is_clamped_and_reported(self):
        self.assertEqual(self.tools.dispatch("set_brightness", {"level": -5}),
                         "Done — ring brightness set to 0%.")
        self.assertEqual(self.board.sent, ["BRIGHT 0"])

    def test_a_missing_level_falls_back_to_a_sane_default(self):
        self.tools.dispatch("set_volume", {})
        self.assertEqual(self.board.sent, ["VOL %d" % device.DEFAULT_VOLUME])

    def test_chime_plays_every_note_of_its_sequence(self):
        self.assertEqual(self.tools.dispatch("chime", {"style": "alarm"}),
                         "Played the alarm chime.")
        self.assertEqual(len(self.board.sent), len(ChimeTool.SEQUENCES["alarm"]))

    def test_an_unknown_chime_style_falls_back_to_ding(self):
        self.tools.dispatch("chime", {"style": "klaxon"})
        self.assertEqual(self.board.sent, ["TONE 880 160"])

    def test_a_named_colour_is_sent_as_rgb_and_mirrored_on_the_dashboard(self):
        out = self.tools.dispatch("set_light", {"color": "blue"})
        self.assertEqual(out, "Done — the ring is now blue.")
        self.assertEqual(self.board.sent, ["MOOD 0 90 255"])
        self.assertEqual(self.bus.events, [("mood", {"rgb": [0, 90, 255]})])

    def test_colour_names_are_case_and_space_insensitive(self):
        self.tools.dispatch("set_light", {"color": "  BLUE "})
        self.assertEqual(self.board.sent, ["MOOD 0 90 255"])

    def test_every_rainbow_synonym_clears_the_held_colour(self):
        for name in device.RAINBOW:
            self.board.sent, self.bus.events = [], []
            out = self.tools.dispatch("set_light", {"color": name})
            self.assertIn("rainbow", out, name)
            self.assertEqual(self.board.sent, ["MOODOFF"], name)
            self.assertEqual(self.bus.events, [("mood", {"rgb": None})], name)

    def test_brightness_can_ride_along_with_a_colour(self):
        self.tools.dispatch("set_light", {"color": "red", "brightness": 30})
        self.assertEqual(self.board.sent, ["BRIGHT 30", "MOOD 255 0 0"])

    def test_an_unknown_colour_is_rejected_before_touching_the_board(self):
        out = self.tools.dispatch("set_light", {"color": "burnt sienna"})
        self.assertIn("don't know the colour", out)
        self.assertIn("rainbow", out)              # offers the valid set
        self.assertEqual(self.board.sent, [])
        self.assertEqual(self.bus.events, [])

    def test_the_dashboard_is_not_told_about_a_colour_that_never_landed(self):
        tools = ToolRegistry(*device_tools(presence_for(StubBoard(fail=True)), self.bus))
        tools.dispatch("set_light", {"color": "blue"})
        self.assertEqual(self.bus.events, [])

    def test_the_palette_is_valid_rgb(self):
        for name, rgb in device.COLORS.items():
            self.assertEqual(len(rgb), 3, name)
            self.assertTrue(all(0 <= c <= 255 for c in rgb), name)

    def test_every_suggested_colour_is_in_the_palette(self):
        """The unknown-colour message must not offer something we can't do."""
        for name in device.SUGGESTED:
            self.assertIn(name, device.COLORS)


class MusicTools(unittest.TestCase):

    def setUp(self):
        self.library = _Library()
        self.player = _Player()
        self.presence = presence_for(StubBoard())
        self.tools = ToolRegistry(*music_tools(self.library, self.player, self.presence))

    def dispatch(self, name, **inp):
        return self.tools.dispatch(name, inp)

    def test_search_works_without_a_device(self):
        """Searching is local — it must not require the speaker to be present."""
        self.presence.connected = False
        out = self.dispatch("search_music_library", query="leila")
        self.assertIn("Al Leila", out)

    def test_search_lists_everything_when_nothing_matches(self):
        out = self.dispatch("search_music_library", query="zzz")
        self.assertIn("No songs match that", out)
        self.assertIn("Tamally Maak", out)

    def test_an_empty_library_says_so(self):
        self.library.tracks = []
        self.assertEqual(self.dispatch("search_music_library"), music.NO_MUSIC)

    def test_play_queues_the_match(self):
        self.assertEqual(self.dispatch("play_music", track="leila"), "Playing Al Leila now.")
        self.assertEqual([t.name for t in self.player.queued], ["Al Leila"])

    def test_play_while_already_playing_says_queued(self):
        self.player._running = True
        self.assertIn("Added Al Leila to the queue", self.dispatch("play_music", track="leila"))

    def test_a_miss_offers_what_is_available(self):
        out = self.dispatch("play_music", track="never heard of it")
        self.assertIn("couldn't find that song", out)
        self.assertIn("Al Leila", out)
        self.assertEqual(self.player.queued, [])

    def test_playlist_queues_everything_and_sets_shuffle(self):
        out = self.dispatch("play_playlist", shuffle=True)
        self.assertIn("Queued 2 songs on shuffle", out)
        self.assertTrue(self.player.shuffle)
        self.assertEqual(len(self.player.queued), 2)

    def test_playback_tools_refuse_a_vanished_board(self):
        """Was B12: connected-but-unreachable must be reported, not queued into the void."""
        self.presence.observe(False)
        self.assertEqual(self.dispatch("play_music", track="leila"), device.NO_DEVICE)
        self.assertEqual(self.dispatch("play_playlist"), device.NO_DEVICE)
        self.assertEqual(self.player.queued, [])

    def test_a_failed_device_command_makes_the_next_play_honest(self):
        """End to end: a dead board is discovered by one tool, and the next tool knows."""
        board = StubBoard(fail=True)
        presence = presence_for(board)
        tools = ToolRegistry(*music_tools(self.library, self.player, presence),
                             *device_tools(presence, _Bus()))
        tools.dispatch("set_volume", {"level": 50})        # discovers the board is gone
        self.assertEqual(tools.dispatch("play_music", {"track": "leila"}), device.NO_DEVICE)

    def test_control_aliases_map_onto_the_players_vocabulary(self):
        for spoken, internal in (("previous", "prev"), ("skip", "next"), ("pause", "pause")):
            self.dispatch("music_control", action=spoken)
        self.assertEqual(self.player.signals, ["prev", "next", "pause"])

    def test_downloading_is_offered_only_when_it_can_work(self):
        self.assertIn("add_to_library", {s["name"] for s in self.tools.schemas()})
        self.library.can_download = False
        self.assertNotIn("add_to_library", {s["name"] for s in self.tools.schemas()})
        self.assertEqual(self.dispatch("add_to_library", query="anything"),
                         music.NO_DOWNLOADS)

    def test_a_download_reports_how_to_play_it(self):
        out = self.dispatch("add_to_library", query="Amr Diab Tamally Maak")
        self.assertEqual(self.library.downloaded, ["Amr Diab Tamally Maak"])
        self.assertIn("say 'play Amr Diab Tamally Maak'", out)

    def test_a_download_asks_what_to_fetch(self):
        self.assertIn("Which song", self.dispatch("add_to_library", query="  "))

    def test_a_failed_download_is_reported_not_raised(self):
        def boom(query):
            raise RuntimeError("yt-dlp exploded")

        self.library.download = boom
        self.assertIn("yt-dlp exploded", self.dispatch("add_to_library", query="x"))


class SpeakText(unittest.TestCase):
    """The multilingual clip is generated now and played after the reply."""

    class _Tts:
        def __init__(self, fail=False):
            self.calls = []
            self.fail = fail

        def synthesize(self, text, voice=None, style=None):
            self.calls.append((text, voice, style))
            if self.fail:
                raise RuntimeError("gemini said no")
            return "/tmp/gemini.wav"

    #: distinct from None, which is a real case here (no Gemini SDK installed)
    DEFAULT_TTS = object()

    def build(self, tts=DEFAULT_TTS, connected=True, busy=False):
        self.tts = self._Tts() if tts is self.DEFAULT_TTS else tts
        self.turns = _Turns()
        self.player = _Player()
        if busy:
            self.player.queue = ["something"]
        self.converted = []
        tool = SpeakTextTool(self.tts, presence_for(StubBoard(), connected=connected),
                             _Floor(), self.player, self.turns,
                             convert=lambda src, dst: self.converted.append((src, dst)) or dst)
        return ToolRegistry(tool)

    def test_a_clip_is_converted_and_queued_for_after_the_reply(self):
        out = self.build().dispatch("speak_text", {"text": "こんにちは", "voice": "Kore"})
        self.assertIn("right after this", out)
        self.assertEqual(self.tts.calls, [("こんにちは", "Kore", None)])
        self.assertEqual(self.converted[0][0], "/tmp/gemini.wav")
        self.assertEqual(self.turns.queued, self.converted[0][1])

    def test_missing_text_asks_what_to_say(self):
        self.assertEqual(self.build().dispatch("speak_text", {"text": "  "}),
                         "What should I say, and in which language?")

    def test_no_device_means_no_clip_is_generated(self):
        out = self.build(connected=False).dispatch("speak_text", {"text": "hola"})
        self.assertEqual(out, device.NO_DEVICE)
        self.assertEqual(self.tts.calls, [])

    def test_a_busy_speaker_is_told_to_try_again(self):
        out = self.build(busy=True).dispatch("speak_text", {"text": "hola"})
        self.assertEqual(out, speech.BUSY)
        self.assertEqual(self.tts.calls, [])

    def test_a_failed_synthesis_is_reported_and_nothing_is_queued(self):
        out = self.build(self._Tts(fail=True)).dispatch("speak_text", {"text": "hola"})
        self.assertIn("gemini said no", out)
        self.assertIsNone(self.turns.queued)

    def test_without_the_gemini_sdk_the_tool_is_not_offered_at_all(self):
        tools = self.build(tts=None)
        self.assertEqual(tools.schemas(), [])
        self.assertEqual(tools.dispatch("speak_text", {"text": "hola"}), speech.NO_VOICE)


class EndCall(unittest.TestCase):

    def tools(self, active):
        self.call = _Call(active=active)
        return ToolRegistry(EndCallTool(self.call))

    def test_no_call_is_harmless(self):
        self.assertIn("no active call", self.tools(False).dispatch("end_call", {}))
        self.assertFalse(self.call.hangup_requested)

    def test_during_a_call_it_asks_for_a_hangup_after_the_sign_off(self):
        self.assertIn("goodbye", self.tools(True).dispatch("end_call", {}))
        self.assertTrue(self.call.hangup_requested)


if __name__ == "__main__":
    unittest.main(verbosity=2)
