"""Streaming the reply: the first sentence out early, and the text out as it's written.

The latency this buys is real but invisible in a unit test, so what's pinned here is the
*decision* logic — when a sentence is safe to hand to text-to-speech, and when the early clip must
be thrown away instead of played. Both matter: reporting too eagerly means speaking a tool
preamble as if it were the answer, and reusing a stale clip means speaking the wrong sentence.
"""
import asyncio
import unittest

from server.brain.llm import CUE_GRACE_CHARS, Brain, FirstSentence
from server.brain.turn import EarlyHead

DEFAULT_DELIVERY = "warm, friendly and natural"

#: Sentences long enough to survive split_sentences' MIN_CHUNK_CHARS merge, i.e. long enough to
#: be worth their own TTS clip. Anything shorter is deliberately not reported early.
S1 = "I have gone ahead and set that up for you."
S2 = "The timer starts now."


class Collector:
    def __init__(self):
        self.calls = []

    def __call__(self, sentence, delivery):
        self.calls.append((sentence, delivery))


def feed_all(watcher, text, size=7):
    """Push `text` through in small chunks, the way the API delivers it."""
    for i in range(0, len(text), size):
        watcher.feed(text[i:i + size])


class FirstSentenceGating(unittest.TestCase):

    def setUp(self):
        self.got = Collector()
        self.w = FirstSentence(self.got)

    def test_a_finished_sentence_is_reported_with_its_cue(self):
        feed_all(self.w, "((warm and brief)) %s %s" % (S1, S2))
        self.assertEqual(self.got.calls, [(S1, "warm and brief")])

    def test_nothing_is_reported_until_a_second_sentence_starts(self):
        """One sentence so far might still be growing — "Dr." is not a sentence end."""
        feed_all(self.w, "((warm)) %s" % S1)
        self.assertEqual(self.got.calls, [])

    def test_a_short_first_sentence_is_not_worth_its_own_clip(self):
        """split_sentences merges fragments under MIN_CHUNK_CHARS, so a terse reply reports
        nothing and simply takes the normal single-clip path. Choppy two-word clips are worse
        than the latency they would save."""
        feed_all(self.w, "((warm)) Sure thing. Done.")
        self.assertEqual(self.got.calls, [])

    def test_it_reports_only_once(self):
        feed_all(self.w, "((warm)) %s %s %s" % (S1, S2, S2))
        self.assertEqual(len(self.got.calls), 1)
        self.assertEqual(self.got.calls[0][0], S1)

    def test_nothing_is_reported_before_the_cue_closes(self):
        """TTS needs the delivery cue, so an unterminated cue has to be waited out."""
        feed_all(self.w, "((warm and unterminated %s %s" % (S1, S2))
        self.assertEqual(self.got.calls, [])

    def test_a_reply_with_no_cue_falls_back_to_the_default_delivery(self):
        feed_all(self.w, "x" * CUE_GRACE_CHARS + " %s %s" % (S1, S2))
        self.assertEqual(len(self.got.calls), 1)
        self.assertIsNone(self.got.calls[0][1])       # None -> caller's default

    def test_a_tool_call_stops_reporting(self):
        """Text before a tool call is preamble; speaking it as the answer would be wrong."""
        feed_all(self.w, "((warm)) Let me go and check that for you. ")
        self.w.disable()
        feed_all(self.w, "%s %s" % (S1, S2))
        self.assertEqual(self.got.calls, [])

    def test_a_tool_call_after_a_report_cannot_unsay_it(self):
        feed_all(self.w, "((warm)) %s %s" % (S1, S2))
        self.w.disable()
        self.assertEqual(len(self.got.calls), 1)      # already out; disable is not a rollback

    def test_the_cue_is_stripped_from_the_reported_sentence(self):
        feed_all(self.w, "((brisk))%s %s" % (S1, S2))
        self.assertNotIn("((", self.got.calls[0][0])

    def test_deltas_arriving_one_character_at_a_time_still_work(self):
        feed_all(self.w, "((warm)) %s %s" % (S1, S2), size=1)
        self.assertEqual(self.got.calls[0][0], S1)


# ---- a streaming Anthropic stand-in -------------------------------------
class _Text:
    type = "text"

    def __init__(self, text):
        self.text = text


class _Resp:
    def __init__(self, content, stop_reason="end_turn"):
        self.content, self.stop_reason = content, stop_reason


class _Delta:
    type = "content_block_delta"

    def __init__(self, text):
        self.delta = type("D", (), {"text": text})()


class _Block:
    def __init__(self, kind):
        self.type = kind


class _NoText:
    text = None


class _ToolStart:
    type = "content_block_start"
    content_block = _Block("tool_use")


class _ToolInputDelta:
    """A tool's JSON arguments arrive as deltas too, and must not be mistaken for prose."""
    type = "content_block_delta"
    delta = _NoText()


class _Stream:
    def __init__(self, events, final):
        self._events, self._final = events, final

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._events)

    def get_final_message(self):
        return self._final


class _StreamingClient:
    """Scripted client that streams. `messages.stream` is what Brain looks for."""

    def __init__(self, text, events=None):
        self.messages = self
        final = _Resp([_Text(text)])
        self._events = events if events is not None else [
            _Delta(text[i:i + 5]) for i in range(0, len(text), 5)]
        self._final = final
        self.streamed = 0
        self.created = 0

    def stream(self, **kw):
        self.streamed += 1
        return _Stream(self._events, self._final)

    def create(self, **kw):
        """Also offered, so a test can prove which of the two paths was taken."""
        self.created += 1
        return self._final


class _NonStreamingClient:
    """No `stream` attribute at all — the path a scripted test client takes."""

    def __init__(self, text):
        self.messages = self
        self._resp = _Resp([_Text(text)])
        self.created = 0

    def create(self, **kw):
        self.created += 1
        return self._resp


class _Tools:
    @staticmethod
    def schemas():
        return []


def brain(client):
    return Brain(client, _Tools(), None, "model", 100, 3, "You are Aria.",
                 DEFAULT_DELIVERY, tz="UTC", city="Berlin")


class BrainStreaming(unittest.TestCase):

    def test_the_first_sentence_is_reported_during_generation(self):
        got = Collector()
        client = _StreamingClient("((warm)) %s %s" % (S1, S2))
        reply, delivery = brain(client).reply("hi", on_sentence=got)
        self.assertEqual(got.calls, [(S1, "warm")])
        self.assertEqual(reply, "%s %s" % (S1, S2))
        self.assertEqual(delivery, "warm")

    def test_deltas_are_reported_for_the_captions(self):
        seen = []
        client = _StreamingClient("((warm)) %s %s" % (S1, S2))
        brain(client).reply("hi", on_delta=seen.append)
        self.assertEqual("".join(seen), "((warm)) %s %s" % (S1, S2))

    def test_tool_argument_deltas_are_not_treated_as_prose(self):
        seen = []
        got = Collector()
        client = _StreamingClient("unused", events=[
            _Delta("((warm)) %s " % S1), _ToolInputDelta(), _Delta(S2)])
        brain(client).reply("hi", on_sentence=got, on_delta=seen.append)
        self.assertNotIn(None, seen)
        self.assertEqual("".join(seen), "((warm)) %s %s" % (S1, S2))

    def test_a_tool_call_in_the_stream_suppresses_the_early_sentence(self):
        got = Collector()
        client = _StreamingClient("unused", events=[
            _Delta("((warm)) Let me go and look that up. "), _ToolStart(), _Delta(S2)])
        brain(client).reply("hi", on_sentence=got)
        self.assertEqual(got.calls, [])

    def test_no_callbacks_means_the_unstreamed_path(self):
        client = _StreamingClient("((warm)) Hello.")
        brain(client).reply("hi")
        self.assertEqual(client.streamed, 0)

    def test_a_client_without_streaming_still_works(self):
        """The scripted clients in the rest of the suite have no `stream` — must not break."""
        got = Collector()
        client = _NonStreamingClient("((warm)) %s %s" % (S1, S2))
        reply, delivery = brain(client).reply("hi", on_sentence=got)
        self.assertEqual(client.created, 1)
        self.assertEqual(reply, "%s %s" % (S1, S2))
        self.assertEqual(got.calls, [])          # nothing streamed, so nothing reported early


# ---- the early clip ------------------------------------------------------
class _Speech:
    def __init__(self):
        self.synthesised = []

    def synth(self, text, delivery=None, slot=""):
        self.synthesised.append((text, delivery, slot))
        return "/tmp/aria-test-%s.wav" % (len(self.synthesised))

    def plan(self, text):
        from server.audio.dsp import split_sentences
        chunks = split_sentences(text)
        return chunks if len(chunks) <= 1 else [chunks[0], " ".join(chunks[1:])]


class _Bus:
    def __init__(self):
        self.chunks = []

    async def emit(self, kind, **kw):
        if kind == "reply_delta":
            self.chunks.append(kw["text"])


class DeltaCaptions(unittest.IsolatedAsyncioTestCase):
    """What reaches the transcript while the model is still writing."""

    def reporter(self):
        from server.brain.turn import TurnRunner
        bus = _Bus()
        runner = TurnRunner(None, None, None, None, None, bus, None, None, None, None)
        return runner._delta_reporter(asyncio.get_running_loop()), bus

    async def drain(self, bus):
        await asyncio.sleep(0.05)
        return "".join(bus.chunks)

    async def test_the_delivery_cue_never_reaches_the_browser(self):
        """It's an instruction to the voice. Streaming it raw made it flash in the transcript."""
        on_delta, bus = self.reporter()
        for part in ["((friendly and ", "informative)) ", S1, " ", S2]:
            on_delta(part)
        text = await self.drain(bus)
        self.assertNotIn("((", text)
        self.assertNotIn("friendly", text)
        self.assertIn(S1[:20], text)

    async def test_a_reply_with_no_cue_is_forwarded_whole(self):
        on_delta, bus = self.reporter()
        body = "x" * CUE_GRACE_CHARS + " " + S1
        on_delta(body)
        self.assertIn("x" * 20, await self.drain(bus))

    async def test_fragments_are_coalesced_not_sent_one_by_one(self):
        on_delta, bus = self.reporter()
        on_delta("((warm)) ")
        for ch in S1:
            on_delta(ch)
        await asyncio.sleep(0.05)
        self.assertLess(len(bus.chunks), len(S1))      # far fewer frames than characters

    async def test_an_unterminated_cue_holds_everything_back(self):
        """Better to show nothing than to show "((warm and" in the transcript."""
        on_delta, bus = self.reporter()
        on_delta("((warm and never closed")
        self.assertEqual(await self.drain(bus), "")


class EarlyHeadReuse(unittest.IsolatedAsyncioTestCase):

    async def test_a_matching_head_is_awaited_not_resynthesised(self):
        speech = _Speech()
        head = EarlyHead(speech, asyncio.get_running_loop())
        head.start("Hello there.", "warm")
        self.assertTrue(head.matches("Hello there."))
        self.assertEqual(await head.wav(), "/tmp/aria-test-1.wav")
        self.assertEqual(len(speech.synthesised), 1)

    async def test_a_mismatched_head_does_not_match(self):
        """The reply changed course, so the clip is for a sentence nobody is going to say."""
        speech = _Speech()
        head = EarlyHead(speech, asyncio.get_running_loop())
        head.start("Hello there.", "warm")
        self.assertFalse(head.matches("Something else entirely."))

    async def test_an_unstarted_head_never_matches(self):
        head = EarlyHead(_Speech(), asyncio.get_running_loop())
        self.assertFalse(head.matches("Hello there."))

    async def test_abandon_discards_the_clip_rather_than_leaking_it(self):
        """Cancelling would only detach the future; the thread still writes the file."""
        import server.brain.turn as turn_mod
        binned = []
        original, turn_mod.discard = turn_mod.discard, binned.append
        try:
            speech = _Speech()
            head = EarlyHead(speech, asyncio.get_running_loop())
            future = head.start("Hello there.", "warm")
            head.abandon()
            await asyncio.wrap_future(future)
            await asyncio.sleep(0)               # let the done-callback run
            self.assertEqual(binned, ["/tmp/aria-test-1.wav"])
        finally:
            turn_mod.discard = original

    async def test_abandon_is_safe_when_nothing_was_started(self):
        EarlyHead(_Speech(), asyncio.get_running_loop()).abandon()      # must not raise


if __name__ == "__main__":
    unittest.main()
