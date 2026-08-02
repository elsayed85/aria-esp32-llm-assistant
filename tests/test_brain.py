"""The LLM tool loop: cue parsing, memory hygiene and its bound, tool rounds, fast-fail.

Brain is exercised directly with a scripted client, so no network and no event loop.
"""
import unittest

import anthropic
import httpx

from server.brain.llm import (FALLBACK_REPLY, OFFLINE_DELIVERY, OFFLINE_REPLY, Brain)

DEFAULT_DELIVERY = "warm, friendly and natural"


# ---- stub Anthropic response objects (only the attributes Brain reads) ----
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


class _Client:
    """Scripted Anthropic client. The last queued response repeats if asked for more."""

    def __init__(self, *responses):
        self.calls = []
        self._queue = list(responses)
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        if self._boom:
            raise self._boom
        return self._queue.pop(0) if len(self._queue) > 1 else self._queue[0]

    _boom = None

    def fail_with(self, exc):
        self._boom = exc

    def fail_after(self, n, exc):
        """Succeed n times, then raise."""
        original = self.create

        def create(**kw):
            if len(self.calls) >= n:
                self.calls.append(kw)
                raise exc
            return original(**kw)

        self.create = create


class _Tools:
    """Stub registry recording dispatches."""

    def __init__(self, result="TOOL OUTPUT"):
        self.result = result
        self.dispatched = []
        self.call_ids = []

    def schemas(self):
        return [{"name": "get_time"}]

    def family_of(self, name):
        return "other"

    def dispatch(self, name, inp, call_id=None):
        self.dispatched.append((name, inp))
        self.call_ids.append(call_id)
        return self.result


class _States:
    def __init__(self):
        self.transitions = []

    def set_threadsafe(self, name):
        self.transitions.append(name)


def make_brain(client, tools=None, max_turns=20):
    return Brain(client, tools or _Tools(), _States(), model="test-model",
                 max_tokens=500, tool_rounds=8, system="SYSTEM PROMPT.",
                 default_delivery=DEFAULT_DELIVERY, tz="Europe/Berlin",
                 city="Springfield", max_turns=max_turns)


class DeliveryCue(unittest.TestCase):
    """`((cue))` marks the start of the spoken reply and must never be spoken."""

    def test_no_cue_uses_the_default(self):
        b = make_brain(_Client(_Resp([_Text("The weather is mild.")])))
        self.assertEqual(b.reply("weather?"), ("The weather is mild.", DEFAULT_DELIVERY))

    def test_leading_cue_is_extracted_and_stripped(self):
        b = make_brain(_Client(_Resp([_Text("((warm and slow)) Hello there.")])))
        self.assertEqual(b.reply("hi"), ("Hello there.", "warm and slow"))

    def test_cue_after_filler_drops_everything_before_it(self):
        """After a server tool the model may emit filler before the cue."""
        b = make_brain(_Client(_Resp([_Text("Let me check. ((excited)) It's sunny!")])))
        self.assertEqual(b.reply("weather?"), ("It's sunny!", "excited"))

    def test_overlong_cue_is_not_a_cue(self):
        long_cue = "x" * 80
        b = make_brain(_Client(_Resp([_Text("((%s)) Hello." % long_cue)])))
        reply, delivery = b.reply("hi")
        self.assertIn(long_cue, reply)
        self.assertEqual(delivery, DEFAULT_DELIVERY)

    def test_multiple_text_blocks_are_joined(self):
        b = make_brain(_Client(_Resp([_Text("First part."), _Text(" Second part.")])))
        self.assertEqual(b.reply("hi")[0], "First part. Second part.")

    def test_empty_response_falls_back_to_something_speakable(self):
        b = make_brain(_Client(_Resp([])))
        self.assertEqual(b.reply("hi")[0], FALLBACK_REPLY)

    def test_whitespace_only_response_falls_back(self):
        b = make_brain(_Client(_Resp([_Text("   ")])))
        self.assertEqual(b.reply("hi")[0], FALLBACK_REPLY)


class Memory(unittest.TestCase):

    def test_clean_turn_is_appended_as_user_plus_assistant(self):
        b = make_brain(_Client(_Resp([_Text("Hi!")])))
        b.reply("hello")
        self.assertEqual(b.history, [{"role": "user", "content": "hello"},
                                     {"role": "assistant", "content": "Hi!"}])

    def test_prior_history_is_sent_to_the_model(self):
        c = _Client(_Resp([_Text("second reply")]))
        b = make_brain(c)
        b.history.extend([{"role": "user", "content": "first"},
                          {"role": "assistant", "content": "reply"}])
        b.reply("second")
        sent = c.calls[0]["messages"]
        self.assertEqual(len(sent), 3)
        self.assertEqual(sent[-1], {"role": "user", "content": "second"})

    def test_tool_plumbing_never_reaches_memory(self):
        """Tool rounds run on a local list; only clean text is remembered."""
        b = make_brain(_Client(_Resp([_ToolUse("get_time")], stop_reason="tool_use"),
                               _Resp([_Text("It's noon.")])))
        b.reply("time?")
        self.assertEqual(b.history, [{"role": "user", "content": "time?"},
                                     {"role": "assistant", "content": "It's noon."}])

    def test_cue_is_stripped_before_being_remembered(self):
        b = make_brain(_Client(_Resp([_Text("((calm)) Sure thing.")])))
        b.reply("hi")
        self.assertEqual(b.history[1]["content"], "Sure thing.")

    def test_forget_clears_it(self):
        b = make_brain(_Client(_Resp([_Text("Hi!")])))
        b.reply("hello")
        b.forget()
        self.assertEqual(b.history, [])


class MemoryBound(unittest.TestCase):
    """Was B6: history grew for the life of the process, so a long session paid rising
    cost and latency and would eventually be rejected once the context filled."""

    def _run(self, turns, max_turns=3):
        b = make_brain(_Client(_Resp([_Text("ok")])), max_turns=max_turns)
        for i in range(turns):
            b.reply("question %d" % i)
        return b

    def test_history_stops_growing(self):
        b = self._run(20, max_turns=3)
        self.assertEqual(len(b.history), 6)          # 3 turns x 2 messages

    def test_the_most_recent_turns_are_the_ones_kept(self):
        b = self._run(20, max_turns=3)
        self.assertEqual(b.history[0]["content"], "question 17")
        self.assertEqual(b.history[-2]["content"], "question 19")

    def test_it_always_starts_with_a_user_message(self):
        """The API requires that, so trimming must happen in whole turns."""
        for turns in range(1, 12):
            b = self._run(turns, max_turns=3)
            self.assertEqual(b.history[0]["role"], "user", turns)
            self.assertEqual(len(b.history) % 2, 0, turns)

    def test_roles_stay_strictly_alternating(self):
        b = self._run(15, max_turns=4)
        expected = ["user", "assistant"] * (len(b.history) // 2)
        self.assertEqual([m["role"] for m in b.history], expected)

    def test_under_the_limit_nothing_is_dropped(self):
        b = self._run(2, max_turns=10)
        self.assertEqual(len(b.history), 4)

    def test_the_bound_is_configurable(self):
        self.assertEqual(len(self._run(20, max_turns=1).history), 2)
        self.assertEqual(len(self._run(20, max_turns=7).history), 14)


class ToolRounds(unittest.TestCase):

    def test_client_tool_is_dispatched_and_the_result_fed_back(self):
        tools = _Tools()
        c = _Client(_Resp([_ToolUse("set_volume", {"level": 40})], stop_reason="tool_use"),
                    _Resp([_Text("Done.")]))
        b = make_brain(c, tools)
        self.assertEqual(b.reply("volume 40")[0], "Done.")
        self.assertEqual(tools.dispatched, [("set_volume", {"level": 40})])
        follow_up = c.calls[1]["messages"][-1]
        self.assertEqual(follow_up["role"], "user")
        self.assertEqual(follow_up["content"][0]["type"], "tool_result")
        self.assertEqual(follow_up["content"][0]["content"], "TOOL OUTPUT")
        self.assertEqual(follow_up["content"][0]["tool_use_id"], "tu_1")

    def test_several_tools_in_one_round_all_run(self):
        tools = _Tools()
        c = _Client(_Resp([_ToolUse("a", id="t1"), _ToolUse("b", id="t2")],
                          stop_reason="tool_use"),
                    _Resp([_Text("Done.")]))
        make_brain(c, tools).reply("do both")
        self.assertEqual([n for n, _ in tools.dispatched], ["a", "b"])
        self.assertEqual(len(c.calls[1]["messages"][-1]["content"]), 2)

    def test_pause_turn_continues_the_loop(self):
        """A server tool (web_search) pauses; we resend and carry on."""
        c = _Client(_Resp([_Text("searching")], stop_reason="pause_turn"),
                    _Resp([_Text("Found it.")]))
        self.assertEqual(make_brain(c).reply("look it up")[0], "Found it.")
        self.assertEqual(len(c.calls), 2)

    def test_the_loop_is_bounded(self):
        """A model stuck in tool_use must not loop forever."""
        c = _Client(_Resp([_ToolUse("get_time")], stop_reason="tool_use"))
        b = make_brain(c)
        b.reply("time?")
        self.assertEqual(len(c.calls), b.tool_rounds)

    def test_ring_goes_orange_then_back_to_amber(self):
        c = _Client(_Resp([_ToolUse("get_time")], stop_reason="tool_use"),
                    _Resp([_Text("Noon.")]))
        b = make_brain(c)
        b.reply("time?")
        self.assertEqual(b.states.transitions, ["tool", "thinking"])

    def test_a_toolless_turn_never_touches_the_ring(self):
        b = make_brain(_Client(_Resp([_Text("Hi.")])))
        b.reply("hi")
        self.assertEqual(b.states.transitions, [])


class SpokenTextSurvivesToolRounds(unittest.TestCase):
    """What the model said in a tool round must not be lost when it says nothing after.

    This was heard on the device rather than found in a test: asking Aria to hang up produced
    "sorry, I got a little tangled up there" instead of a sign-off. `end_call`'s own description
    asks for the sign-off in the same message as the call, and once the tool result comes back
    there is nothing left to add — so the final round was empty and the apology below was all
    that was left to speak.
    """

    def _end_call_turn(self, final):
        """The sign-off and the tool call in one message, then `final` after the tool result."""
        return _Client(_Resp([_Text("((warm and brief)) Goodbye, talk soon!"),
                             _ToolUse("end_call")], stop_reason="tool_use"),
                       final)

    def test_a_sign_off_beside_the_tool_call_is_what_gets_spoken(self):
        b = make_brain(self._end_call_turn(_Resp([])))
        self.assertEqual(b.reply("hang up"), ("Goodbye, talk soon!", "warm and brief"))

    def test_whitespace_after_the_tool_counts_as_nothing_said(self):
        b = make_brain(self._end_call_turn(_Resp([_Text("  \n ")])))
        self.assertEqual(b.reply("hang up")[0], "Goodbye, talk soon!")

    def test_a_real_follow_up_still_wins(self):
        """The carried text is a fallback, not a preference — a preamble must never
        replace the answer that came after it."""
        c = _Client(_Resp([_Text("Let me check that.")], stop_reason="tool_use"),
                    _Resp([_Text("It's noon.")]))
        self.assertEqual(make_brain(c).reply("time?")[0], "It's noon.")

    def test_the_cue_carries_out_of_a_tool_round(self):
        """The cue is emitted once for the whole turn, and just as often lands in front of
        the tool call as in front of the reply."""
        c = _Client(_Resp([_Text("((calm and dry))")], stop_reason="tool_use"),
                    _Resp([_Text("It's noon.")]))
        self.assertEqual(make_brain(c).reply("time?"), ("It's noon.", "calm and dry"))

    def test_the_round_budget_running_out_speaks_the_last_thing_said(self):
        c = _Client(_Resp([_Text("Checking the weather now."), _ToolUse("get_time")],
                          stop_reason="tool_use"))
        b = make_brain(c)
        self.assertEqual(b.reply("weather?")[0], "Checking the weather now.")
        self.assertEqual(len(c.calls), b.tool_rounds)     # still bounded

    def test_a_turn_with_no_prose_anywhere_still_apologises(self):
        """The apology is the last resort, and it is still reachable: this turn is a pure
        tool call followed by an empty answer, so there is genuinely nothing to say."""
        c = _Client(_Resp([_ToolUse("get_time")], stop_reason="tool_use"), _Resp([]))
        self.assertEqual(make_brain(c).reply("time?")[0], FALLBACK_REPLY)

    def test_the_spoken_text_is_what_gets_remembered(self):
        b = make_brain(self._end_call_turn(_Resp([])))
        b.reply("hang up")
        self.assertEqual(b.history[-1], {"role": "assistant", "content": "Goodbye, talk soon!"})


class ApiFailure(unittest.TestCase):
    """A dead uplink must fail fast with something speakable, and not poison memory."""

    def _boom(self):
        return anthropic.APIConnectionError(
            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"))

    def test_returns_a_speakable_apology(self):
        c = _Client(_Resp([_Text("never used")]))
        c.fail_with(self._boom())
        self.assertEqual(make_brain(c).reply("hi"), (OFFLINE_REPLY, OFFLINE_DELIVERY))

    def test_dead_turn_is_not_remembered(self):
        c = _Client(_Resp([_Text("never used")]))
        c.fail_with(self._boom())
        b = make_brain(c)
        b.reply("hi")
        self.assertEqual(b.history, [])

    def test_ring_is_restored_after_failing_mid_tools(self):
        c = _Client(_Resp([_ToolUse("get_time")], stop_reason="tool_use"))
        c.fail_after(1, self._boom())
        b = make_brain(c)
        self.assertEqual(b.reply("time?")[0], OFFLINE_REPLY)
        self.assertEqual(b.states.transitions[-1], "thinking")   # not stuck on 'tool'


class SystemPrompt(unittest.TestCase):

    def setUp(self):
        self.brain = make_brain(_Client(_Resp([_Text("hi")])))

    def test_includes_the_configured_prompt_and_a_live_clock(self):
        p = self.brain.system_prompt()
        self.assertIn("SYSTEM PROMPT.", p)
        self.assertIn("Right now it is", p)
        self.assertIn("Springfield", p)
        self.assertIn("Europe/Berlin", p)

    def test_a_bad_timezone_degrades_to_the_bare_prompt(self):
        self.brain.tz = "Not/AZone"
        self.assertEqual(self.brain.system_prompt(), "SYSTEM PROMPT.")

    def test_sent_with_every_request(self):
        c = _Client(_Resp([_Text("hi")]))
        b = make_brain(c)
        b.reply("hello")
        self.assertIn("SYSTEM PROMPT.", c.calls[0]["system"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
