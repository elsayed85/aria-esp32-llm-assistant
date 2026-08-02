"""The provenance contract: tool families, pipeline steps, and the narration around a turn.

Two kinds of test here. Most pin the behaviour of :class:`server.pipeline.Activity` and the
instrumented dispatcher. The first class is a **lint** — the same role ``check-states`` plays
for the state contract: a tool that ships with a family the dashboard can't draw, or a
preview that blows up on an argument the model invented, is caught here rather than by a
blank shape orbiting the orb in front of someone.
"""
import unittest

from server import pipeline
from server.pipeline import FAMILIES, STEPS, Activity, truncate
from server.tools import (EndCallTool, FunctionTool, ToolRegistry, WebSearchTool,
                          alert_tools, device_tools, info_tools, memory_tools,
                          music_tools, tool_schema)
from server.tools.speech import SpeakTextTool


class _Bus:
    """Records what would have gone out to the dashboards."""

    def __init__(self):
        self.events = []

    def emit_threadsafe(self, kind, **data):
        self.events.append((kind, data))

    def of(self, kind):
        return [data for k, data in self.events if k == kind]


def every_tool():
    """One instance of every tool the app can register.

    Built with ``None`` collaborators: nothing here calls ``run``, and the point is to check
    what each class *declares* — its family, and that its preview survives odd input.
    """
    return [*info_tools(),
            WebSearchTool(city="Testville", region="Teststate", country="DE",
                          tz="Europe/Berlin", max_uses=3),
            *music_tools(None, None, None),
            *device_tools(None, None),
            *alert_tools(None, tz="Europe/Berlin"),
            *memory_tools(None),
            SpeakTextTool(None, None, None, None, None),
            EndCallTool(None)]


class ContractLint(unittest.TestCase):
    """Every tool must be drawable, and the contract must be internally consistent."""

    def test_every_tool_declares_a_family_the_dashboard_knows(self):
        for tool in every_tool():
            with self.subTest(tool=tool.name):
                self.assertIn(tool.family, FAMILIES,
                              "%s declares family %r, which isn't in pipeline.FAMILIES"
                              % (tool.name, tool.family))

    def test_every_family_is_actually_used_by_some_tool(self):
        """A family nobody claims is a shape that can never appear — dead contract."""
        claimed = {t.family for t in every_tool()} | {pipeline.DEFAULT_FAMILY}
        self.assertEqual(set(FAMILIES), claimed)

    def test_families_carry_a_shape_and_a_colour(self):
        for name, family in FAMILIES.items():
            with self.subTest(family=name):
                self.assertTrue(family.shape and family.verb and family.label)
                self.assertEqual(len(family.rgb), 3)
                self.assertTrue(all(0 <= c <= 255 for c in family.rgb))

    def test_steps_carry_a_label_and_a_colour(self):
        for name, step in STEPS.items():
            with self.subTest(step=name):
                self.assertTrue(step.label)
                self.assertEqual(len(step.rgb), 3)

    def test_every_preview_survives_empty_input(self):
        """The model can call a tool with nothing, or with a key of the wrong type. A preview
        is decoration; it must never be the thing that breaks a turn."""
        for tool in every_tool():
            for inp in ({}, {"track": None}, {"level": "loud"}, {"colors": "red"},
                        {"which": 7}, {"minutes": 1e999}):
                with self.subTest(tool=tool.name, inp=inp):
                    self.assertIsInstance(tool.preview(inp), str)

    def test_no_tool_can_put_an_unbounded_phrase_on_the_wire(self):
        """Twenty-five tools compose their own phrases from model-supplied arguments, so the
        bound is enforced where they leave rather than trusted to each of them."""
        bus = _Bus()
        activity = Activity(bus)
        long = "x" * 400
        for tool in every_tool():
            with self.subTest(tool=tool.name):
                label = tool.preview({k: long for k in tool.preview_keys})
                activity.tool_running(tool.name, tool.name, tool.family, label)
                sent = bus.of("tool")[-1]["label"]
                self.assertLessEqual(len(sent), pipeline.PREVIEW_CHARS,
                                     "%s: %d chars reached the wire" % (tool.name, len(sent)))

    def test_contract_is_json_able_and_complete(self):
        c = pipeline.contract()
        self.assertEqual(set(c["families"]), set(FAMILIES))
        self.assertEqual(set(c["steps"]), set(STEPS))
        self.assertEqual(c["families"]["music"]["shape"], FAMILIES["music"].shape)
        self.assertEqual(c["families"]["music"]["rgb"], list(FAMILIES["music"].rgb))


class Truncation(unittest.TestCase):

    def test_a_short_phrase_is_left_alone(self):
        self.assertEqual(truncate("Checking the weather"), "Checking the weather")

    def test_whitespace_is_collapsed(self):
        self.assertEqual(truncate("a  b\n c"), "a b c")

    def test_a_long_phrase_is_cut_and_marked(self):
        out = truncate("x" * 200, limit=20)
        self.assertEqual(len(out), 20)
        self.assertTrue(out.endswith("…"))

    def test_none_is_empty(self):
        self.assertEqual(truncate(None), "")


class Turns(unittest.TestCase):

    def setUp(self):
        self.bus = _Bus()
        self.activity = Activity(self.bus)

    def test_a_turn_brackets_itself(self):
        turn = self.activity.begin_turn("button")
        self.activity.end_turn()
        self.assertEqual([(d["id"], d["phase"]) for d in self.bus.of("turn")],
                         [(turn, "start"), (turn, "end")])

    def test_turn_ids_advance(self):
        first = self.activity.begin_turn()
        self.activity.end_turn()
        self.assertGreater(self.activity.begin_turn(), first)

    def test_an_unknown_trigger_falls_back_rather_than_shipping_junk(self):
        self.activity.begin_turn("telepathy")
        self.assertEqual(self.bus.of("turn")[0]["trigger"], "orb")

    def test_ensure_turn_continues_an_open_one(self):
        turn = self.activity.begin_turn("orb")
        self.assertEqual(self.activity.ensure_turn("typed"), turn)
        self.assertEqual(len(self.bus.of("turn")), 1)      # no second start

    def test_ensure_turn_opens_one_when_nothing_is_running(self):
        self.assertTrue(self.activity.ensure_turn("typed"))
        self.assertEqual(self.bus.of("turn")[0]["trigger"], "typed")

    def test_ending_twice_only_reports_once(self):
        """The turn runner ends a turn it may not have opened; a double close must not
        invent a second bracket for the timeline to draw."""
        self.activity.begin_turn()
        self.activity.end_turn()
        self.activity.end_turn()
        self.assertEqual(len([d for d in self.bus.of("turn") if d["phase"] == "end"]), 1)

    def test_ending_with_no_turn_is_harmless(self):
        self.activity.end_turn()
        self.assertEqual(self.bus.events, [])


class Steps(unittest.TestCase):

    def setUp(self):
        self.bus = _Bus()
        self.activity = Activity(self.bus)
        self.activity.begin_turn()

    def test_a_step_reports_a_duration_and_its_turn(self):
        token = self.activity.step_start("transcribe")
        self.activity.step_end("transcribe", token, speculative=True)
        start, end = self.bus.of("step")
        self.assertEqual((start["name"], start["at"]), ("transcribe", "start"))
        self.assertEqual(end["at"], "end")
        self.assertEqual(end["turn"], self.activity.turn)
        self.assertIsInstance(end["ms"], int)
        self.assertTrue(end["speculative"])

    def test_a_step_closed_without_a_token_has_no_duration(self):
        self.activity.step_end("think", None)
        self.assertIsNone(self.bus.of("step")[0]["ms"])


class Inert(unittest.TestCase):
    """Everything must be safe to call with no bus — that is what a unit test gets."""

    def test_nothing_raises_without_a_bus(self):
        a = Activity()
        a.begin_turn()
        a.step_end("think", a.step_start("think"))
        a.tool_decided("id", "get_time", "info")
        a.tool_running("id", "get_time", "info", "Checking the time")
        a.tool_done("id", "get_time", "info", ok=True, detail="It's 3pm")
        a.end_turn()
        self.assertTrue(a.turn)


def fake(name, handler=None, **kw):
    return FunctionTool(name, tool_schema(name, "test"), handler or (lambda inp: "ok"), **kw)


class DispatchIsNarrated(unittest.TestCase):
    """The single choke point every one of the tools passes through."""

    def setUp(self):
        self.bus = _Bus()
        self.activity = Activity(self.bus)
        self.activity.begin_turn()

    def registry(self, *tools):
        return ToolRegistry(*tools, activity=self.activity)

    def test_a_call_reports_running_then_done(self):
        reg = self.registry(fake("probe", family="info"))
        reg.dispatch("probe", {}, call_id="toolu_1")
        phases = [(d["phase"], d["id"], d["name"], d["family"]) for d in self.bus.of("tool")]
        self.assertEqual(phases, [("running", "toolu_1", "probe", "info"),
                                  ("done", "toolu_1", "probe", "info")])

    def test_the_result_is_reported_as_the_detail(self):
        reg = self.registry(fake("probe", lambda inp: "It is 3pm."))
        reg.dispatch("probe", {})
        self.assertEqual(self.bus.of("tool")[1]["detail"], "It is 3pm.")

    def test_the_preview_is_reported_as_the_label(self):
        reg = ToolRegistry(*info_tools(), activity=self.activity)
        reg.dispatch("get_time", {"location": "Tokyo"})
        self.assertEqual(self.bus.of("tool")[0]["label"], "Checking the time in Tokyo")

    def test_a_failing_handler_is_reported_as_not_ok(self):
        def boom(inp):
            raise ValueError("nope")

        reg = self.registry(fake("bad", boom))
        reg.dispatch("bad", {})
        done = self.bus.of("tool")[-1]
        self.assertFalse(done["ok"])
        self.assertIn("bad", done["detail"])

    def test_an_unavailable_tool_still_reports_a_failed_call(self):
        """The model tried; "nothing happened" is the one thing the dashboard must not show."""
        reg = self.registry(fake("gated", available=lambda: False))
        reg.dispatch("gated", {})
        phases = [(d["phase"], d.get("ok")) for d in self.bus.of("tool")]
        self.assertEqual(phases, [("running", None), ("done", False)])

    def test_an_unknown_tool_reports_nothing(self):
        self.registry().dispatch("no_such_tool", {})
        self.assertEqual(self.bus.of("tool"), [])

    def test_a_dispatch_with_no_block_id_gets_a_synthetic_one(self):
        reg = self.registry(fake("probe"))
        reg.dispatch("probe", {})
        reg.dispatch("probe", {})
        ids = {d["id"] for d in self.bus.of("tool")}
        self.assertEqual(len(ids), 2, "two calls must not share an id")

    def test_a_duration_is_measured(self):
        reg = self.registry(fake("probe"))
        reg.dispatch("probe", {})
        self.assertIsInstance(self.bus.of("tool")[-1]["ms"], int)

    def test_a_preview_that_raises_does_not_break_the_call(self):
        class Rude(FunctionTool):
            def preview(self, inp):
                raise RuntimeError("preview exploded")

        tool = Rude("rude", tool_schema("rude", "t"), lambda inp: "fine")
        self.assertEqual(self.registry(tool).dispatch("rude", {}), "fine")
        self.assertEqual(self.bus.of("tool")[0]["label"], "")

    def test_memory_results_are_withheld_from_the_dashboard(self):
        """A recall answer is facts from past conversations, not what was just said here."""
        class Store:
            items = [1]

            def search(self, about):
                return [{"id": 1, "text": "prefers tea over coffee"}]

        reg = ToolRegistry(*memory_tools(Store()), activity=self.activity)
        result = reg.dispatch("recall", {})
        self.assertIn("prefers tea", result)                    # Claude still gets it
        self.assertEqual(self.bus.of("tool")[-1]["detail"], "")  # the screen does not

    def test_a_registry_with_no_activity_is_silent(self):
        self.assertEqual(ToolRegistry(fake("probe")).dispatch("probe", {}), "ok")
        self.assertEqual(self.bus.of("tool"), [])


class FamilyLookup(unittest.TestCase):

    def test_a_registered_tool_reports_its_own_family(self):
        self.assertEqual(ToolRegistry(*info_tools()).family_of("get_time"), "info")

    def test_a_name_the_model_invented_falls_back(self):
        """Looked up straight off the model's stream, so it must tolerate anything."""
        self.assertEqual(ToolRegistry().family_of("teleport"), pipeline.DEFAULT_FAMILY)


if __name__ == "__main__":
    unittest.main()
