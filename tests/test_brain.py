"""The Claude tool loop (`_claude`) — cue parsing, tool dispatch, memory, fast-fail.

The Anthropic client is stubbed, so no network. State transitions are disarmed so a
tool round can't try to broadcast onto a dead event loop.
"""
import unittest

import anthropic
import httpx

from server import app as dashboard
from server.states import StateMachine


# ---- stub Anthropic response objects (only the attributes _claude reads) ----
class _Text:
    type = "text"

    def __init__(self, text):
        self.text = text


class _ToolUse:
    type = "tool_use"

    def __init__(self, name, inp=None, id="tu_1"):
        self.name, self.input, self.id = name, inp or {}, id


class _Resp:
    def __init__(self, content, stop_reason="end_turn"):
        self.content, self.stop_reason = content, stop_reason


class BrainBase(unittest.TestCase):

    def setUp(self):
        self._history = list(dashboard.history)
        dashboard.history.clear()
        self._create = dashboard.claude.messages.create
        # a tool round drives state transitions; give the app a fresh, unconfigured
        # machine so they are inert and can't reach a loop a previous test left behind
        self._state = dashboard.state
        dashboard.state = StateMachine()
        dashboard.set_state_threadsafe = dashboard.state.set_threadsafe
        self.calls = []

    def tearDown(self):
        dashboard.claude.messages.create = self._create
        dashboard.state = self._state
        dashboard.set_state_threadsafe = self._state.set_threadsafe
        dashboard.history.clear()
        dashboard.history.extend(self._history)

    def _respond_with(self, *responses):
        """Queue scripted API responses; the last one repeats if asked for more."""
        queue = list(responses)

        def create(**kw):
            self.calls.append(kw)
            return queue.pop(0) if len(queue) > 1 else queue[0]

        dashboard.claude.messages.create = create


class DeliveryCue(BrainBase):
    """`((cue))` marks the start of the spoken reply and must never be spoken."""

    def test_no_cue_uses_the_default_delivery(self):
        self._respond_with(_Resp([_Text("The weather is mild.")]))
        reply, delivery = dashboard._claude("weather?")
        self.assertEqual(reply, "The weather is mild.")
        self.assertEqual(delivery, dashboard.DEFAULT_DELIVERY)

    def test_leading_cue_is_extracted_and_stripped(self):
        self._respond_with(_Resp([_Text("((warm and slow)) Hello there.")]))
        reply, delivery = dashboard._claude("hi")
        self.assertEqual(reply, "Hello there.")
        self.assertEqual(delivery, "warm and slow")

    def test_cue_after_filler_drops_everything_before_it(self):
        """After a server tool the model may emit filler before the cue."""
        self._respond_with(_Resp([_Text("Let me check. ((excited)) It's sunny!")]))
        reply, delivery = dashboard._claude("weather?")
        self.assertEqual(reply, "It's sunny!")
        self.assertEqual(delivery, "excited")

    def test_overlong_cue_is_not_treated_as_a_cue(self):
        long_cue = "x" * 80
        self._respond_with(_Resp([_Text("((%s)) Hello." % long_cue)]))
        reply, delivery = dashboard._claude("hi")
        self.assertIn(long_cue, reply)             # left in place, not parsed
        self.assertEqual(delivery, dashboard.DEFAULT_DELIVERY)

    def test_multiple_text_blocks_are_joined(self):
        self._respond_with(_Resp([_Text("First part."), _Text(" Second part.")]))
        reply, _ = dashboard._claude("hi")
        self.assertEqual(reply, "First part. Second part.")

    def test_empty_response_falls_back_to_a_speakable_line(self):
        self._respond_with(_Resp([]))
        reply, _ = dashboard._claude("hi")
        self.assertEqual(reply, "Sorry, I got a little tangled up there.")


class Memory(BrainBase):

    def test_clean_turn_is_appended_as_user_plus_assistant(self):
        self._respond_with(_Resp([_Text("Hi!")]))
        dashboard._claude("hello")
        self.assertEqual(dashboard.history, [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "Hi!"}])

    def test_prior_history_is_sent_to_the_model(self):
        dashboard.history.extend([{"role": "user", "content": "first"},
                                  {"role": "assistant", "content": "reply"}])
        self._respond_with(_Resp([_Text("second reply")]))
        dashboard._claude("second")
        sent = self.calls[0]["messages"]
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[-1], {"role": "user", "content": "second"})

    def test_tool_plumbing_never_reaches_memory(self):
        """Tool blocks run on a local list; only clean text is remembered."""
        self._respond_with(
            _Resp([_ToolUse("get_time")], stop_reason="tool_use"),
            _Resp([_Text("It's noon.")]))
        dashboard._claude("time?")
        self.assertEqual(len(dashboard.history), 2)
        self.assertEqual(dashboard.history[0], {"role": "user", "content": "time?"})
        self.assertEqual(dashboard.history[1], {"role": "assistant", "content": "It's noon."})

    def test_cue_is_stripped_before_being_remembered(self):
        self._respond_with(_Resp([_Text("((calm)) Sure thing.")]))
        dashboard._claude("hi")
        self.assertEqual(dashboard.history[1]["content"], "Sure thing.")


class ToolRounds(BrainBase):

    def test_client_tool_is_dispatched_and_the_result_fed_back(self):
        seen = {}

        def fake_dispatch(name, inp):
            seen["name"], seen["inp"] = name, inp
            return "TOOL OUTPUT"

        orig = dashboard.tool_registry.dispatch
        dashboard.tool_registry.dispatch = fake_dispatch
        try:
            self._respond_with(
                _Resp([_ToolUse("set_volume", {"level": 40})], stop_reason="tool_use"),
                _Resp([_Text("Done.")]))
            reply, _ = dashboard._claude("volume 40")
        finally:
            dashboard.tool_registry.dispatch = orig

        self.assertEqual(reply, "Done.")
        self.assertEqual(seen, {"name": "set_volume", "inp": {"level": 40}})
        follow_up = self.calls[1]["messages"][-1]
        self.assertEqual(follow_up["role"], "user")
        self.assertEqual(follow_up["content"][0]["type"], "tool_result")
        self.assertEqual(follow_up["content"][0]["content"], "TOOL OUTPUT")
        self.assertEqual(follow_up["content"][0]["tool_use_id"], "tu_1")

    def test_pause_turn_continues_the_loop(self):
        """A server tool (web_search) pauses; we resend and carry on."""
        self._respond_with(
            _Resp([_Text("searching")], stop_reason="pause_turn"),
            _Resp([_Text("Found it.")]))
        reply, _ = dashboard._claude("look it up")
        self.assertEqual(reply, "Found it.")
        self.assertEqual(len(self.calls), 2)

    def test_tool_loop_is_bounded(self):
        """A model stuck in tool_use must not loop forever."""
        orig = dashboard.tool_registry.dispatch
        dashboard.tool_registry.dispatch = lambda n, i: "again"
        try:
            self._respond_with(_Resp([_ToolUse("get_time")], stop_reason="tool_use"))
            dashboard._claude("time?")
        finally:
            dashboard.tool_registry.dispatch = orig
        self.assertEqual(len(self.calls), dashboard.TOOL_ROUNDS)

    def test_ring_returns_to_thinking_after_tools(self):
        orig = dashboard.tool_registry.dispatch
        dashboard.tool_registry.dispatch = lambda n, i: "ok"
        try:
            self._respond_with(
                _Resp([_ToolUse("get_time")], stop_reason="tool_use"),
                _Resp([_Text("Noon.")]))
            dashboard._claude("time?")
        finally:
            dashboard.tool_registry.dispatch = orig
        self.assertEqual(dashboard.state.current(), "thinking")


class ApiFailure(BrainBase):
    """A dead uplink must fail fast with something speakable, and not poison memory."""

    def _boom(self, **_kw):
        raise anthropic.APIConnectionError(
            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))

    def test_returns_a_speakable_apology(self):
        dashboard.claude.messages.create = self._boom
        reply, delivery = dashboard._claude("hi")
        self.assertIn("can't reach the network", reply)
        self.assertEqual(delivery, "apologetic and brief")

    def test_dead_turn_is_not_remembered(self):
        dashboard.claude.messages.create = self._boom
        dashboard._claude("hi")
        self.assertEqual(dashboard.history, [])

    def test_ring_is_restored_after_a_failure_mid_tools(self):
        calls = []

        def create(**kw):
            calls.append(kw)
            if len(calls) == 1:
                return _Resp([_ToolUse("get_time")], stop_reason="tool_use")
            self._boom()

        orig = dashboard.tool_registry.dispatch
        dashboard.tool_registry.dispatch = lambda n, i: "ok"
        dashboard.claude.messages.create = create
        try:
            reply, _ = dashboard._claude("time?")
        finally:
            dashboard.tool_registry.dispatch = orig
        self.assertIn("can't reach the network", reply)
        self.assertEqual(dashboard.state.current(), "thinking")   # not left stuck on 'tool'


class SystemPrompt(unittest.TestCase):

    def test_includes_a_live_clock_line(self):
        p = dashboard._system_prompt()
        self.assertIn(dashboard.SYSTEM, p)
        self.assertIn("Right now it is", p)
        self.assertIn(dashboard.cfg.server.home.city, p)
        self.assertIn(dashboard.HOME_TZ, p)

    def test_rebuilt_each_call(self):
        self.assertEqual(dashboard._system_prompt(), dashboard._system_prompt())


if __name__ == "__main__":
    unittest.main(verbosity=2)
