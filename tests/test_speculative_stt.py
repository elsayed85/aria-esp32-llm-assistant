"""Transcribing during the endpoint wait, instead of after it.

Endpointing waits out ``PTT_SILENCE_MS`` of quiet to be sure the speaker has finished. Measured,
that wait and the transcription that followed it were entirely serial: ~900 ms of nothing, then
~1000-2100 ms of work. The recorder now hints partway through the silence so transcription can
start early, and the two overlap.

The correctness question is not "is it faster" but "when is the head start still valid" — if the
speaker paused mid-sentence and carried on, the hinted audio is only half the utterance and using
its transcript would silently drop words. That's what most of this file pins down.
"""
import tempfile
import unittest
import wave
from pathlib import Path

from server.device.recorder import HINT_MS, BoardRecorder
from server.device.vad import WINDOW_MS, TrailingSilenceVad

LOUD = 4000
QUIET = 20


class SilenceRunTracking(unittest.TestCase):
    """What the detector exposes so a caller can reason about a pause."""

    def test_nothing_heard_means_no_silence_run(self):
        vad = TrailingSilenceVad()
        vad.feed(QUIET)
        self.assertEqual(vad.silence_ms_so_far, 0)
        self.assertEqual(vad.last_loud, -1)

    def test_the_run_grows_while_quiet(self):
        vad = TrailingSilenceVad(silence_ms=1000)
        vad.feed(LOUD)
        self.assertEqual(vad.silence_ms_so_far, 0)
        for expected in (1, 2, 3):
            vad.feed(QUIET)
            self.assertEqual(vad.silence_ms_so_far, expected * WINDOW_MS)

    def test_speech_resets_the_run_and_moves_last_loud(self):
        vad = TrailingSilenceVad(silence_ms=1000)
        vad.feed(LOUD)
        vad.feed(QUIET)
        vad.feed(QUIET)
        before = vad.last_loud
        vad.feed(LOUD)
        self.assertEqual(vad.silence_ms_so_far, 0)
        self.assertGreater(vad.last_loud, before)


class _Session:
    """Stands in for the board's socket: replays a scripted sequence of PCM windows."""

    def __init__(self, recorder, levels):
        win = recorder._window_bytes
        # audioop.rms of a block of identical samples is that sample's magnitude, so a window of
        # a constant value is an exact way to script loudness.
        self.chunks = [(int(v).to_bytes(2, "little", signed=True) * (win // 2))
                       for v in levels]
        self.sent = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def settimeout(self, t):
        pass

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, n):
        return self.chunks.pop(0) if self.chunks else b""


class _Client:
    timeout = 5
    fs = 16000

    def __init__(self, levels):
        self.levels = levels
        self.recorder = None

    def session(self):
        return _Session(self.recorder, self.levels)


def recorder_for(levels):
    client = _Client(levels)
    rec = BoardRecorder(client)
    client.recorder = rec
    return rec


def windows_for_ms(ms):
    return max(1, int(round(ms / WINDOW_MS)))


class HintFiring(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.out = str(Path(self._tmp.name) / "rec.wav")
        self.hint_out = str(Path(self._tmp.name) / "hint.wav")
        self.hints = []

    def tearDown(self):
        self._tmp.cleanup()

    def record(self, levels, silence_ms=900, hint_ms=HINT_MS, on_hint=None):
        rec = recorder_for(levels)
        return rec.record_ptt(self.out, max_secs=15, silence_ms=silence_ms, beep=False,
                              hint_out=self.hint_out,
                              on_hint=on_hint if on_hint is not None else self.hints.append,
                              hint_ms=hint_ms)

    def speech_then_silence(self, speech_ms=600, silence_ms=1200):
        return [LOUD] * windows_for_ms(speech_ms) + [QUIET] * windows_for_ms(silence_ms)

    def test_the_hint_fires_once_partway_through_the_silence(self):
        res = self.record(self.speech_then_silence())
        self.assertEqual(len(self.hints), 1)
        self.assertEqual(self.hints[0], self.hint_out)
        self.assertTrue(res["hint_valid"])

    def test_the_hinted_audio_is_trimmed_to_the_speech(self):
        """Trailing silence gives a transcriber nothing and only makes the upload bigger."""
        self.record(self.speech_then_silence(speech_ms=600, silence_ms=1200))
        with wave.open(self.hint_out) as w:
            hinted = w.getnframes() / w.getframerate()
        with wave.open(self.out) as w:
            full = w.getnframes() / w.getframerate()
        self.assertLess(hinted, full)
        self.assertAlmostEqual(hinted, 0.6, delta=WINDOW_MS / 1000.0 * 2)

    def test_a_mid_sentence_pause_invalidates_the_head_start(self):
        """The killer case: pause, carry on, finish. The hint covered only the first half."""
        levels = ([LOUD] * windows_for_ms(500)
                  + [QUIET] * windows_for_ms(500)      # long enough to hint, short of the endpoint
                  + [LOUD] * windows_for_ms(500)       # ...and then they carried on
                  + [QUIET] * windows_for_ms(1200))
        res = self.record(levels)
        self.assertEqual(len(self.hints), 1)           # it did fire
        self.assertFalse(res["hint_valid"])            # but must not be trusted

    def test_no_hint_when_the_silence_is_too_short_to_endpoint_on(self):
        """A brief gap inside speech shouldn't cost an API call."""
        levels = ([LOUD] * windows_for_ms(500)
                  + [QUIET] * windows_for_ms(HINT_MS // 2)
                  + [LOUD] * windows_for_ms(500)
                  + [QUIET] * windows_for_ms(1200))
        res = self.record(levels, hint_ms=HINT_MS)
        self.assertEqual(len(self.hints), 1)     # fires on the final silence, not the brief gap
        self.assertTrue(res["hint_valid"])

    def test_silence_only_recording_never_hints(self):
        """Pressed but said nothing: there is no utterance to get a head start on."""
        res = self.record([QUIET] * windows_for_ms(5000))
        self.assertEqual(self.hints, [])
        self.assertFalse(res["hint_valid"])
        self.assertFalse(res["heard"])

    def test_a_throwing_callback_does_not_break_the_recording(self):
        """The hint is an optimisation; the real capture must be unaffected."""
        def boom(path):
            raise RuntimeError("nope")

        res = self.record(self.speech_then_silence(), on_hint=boom)
        self.assertTrue(res["heard"])
        self.assertGreater(res["dur"], 0.5)
        self.assertFalse(res["hint_valid"])       # cb failed, so don't claim it's usable

    def test_without_a_callback_nothing_changes(self):
        rec = recorder_for(self.speech_then_silence())
        res = rec.record_ptt(self.out, max_secs=15, silence_ms=900, beep=False)
        self.assertTrue(res["heard"])
        self.assertFalse(res["hint_valid"])

    def test_the_full_recording_is_still_written_untrimmed(self):
        """The fallback path transcribes this file, so it must be the whole utterance."""
        res = self.record(self.speech_then_silence(speech_ms=800, silence_ms=1200))
        with wave.open(self.out) as w:
            self.assertGreater(w.getnframes() / w.getframerate(), 0.8)
        self.assertGreater(res["dur"], 0.8)


class EarlyTranscriptHandle(unittest.IsolatedAsyncioTestCase):

    def make(self, text="hello there", boom=False):
        import asyncio

        from server.brain.turn import EarlyTranscript

        class Stt:
            def __init__(self):
                self.calls = []

            def transcribe(self, path):
                self.calls.append(path)
                if boom:
                    raise RuntimeError("stt down")
                return text

        stt = Stt()
        return EarlyTranscript(stt, asyncio.get_running_loop()), stt

    async def test_the_transcript_comes_back(self):
        early, stt = self.make()
        early.start("/tmp/aria-hint.wav")
        self.assertEqual(await early.text(), "hello there")
        self.assertEqual(stt.calls, ["/tmp/aria-hint.wav"])

    async def test_nothing_started_means_no_transcript(self):
        early, _ = self.make()
        self.assertIsNone(await early.text())

    async def test_a_failing_transcription_reports_none_so_the_caller_falls_back(self):
        early, _ = self.make(boom=True)
        early.start("/tmp/aria-hint.wav")
        self.assertIsNone(await early.text())

    async def test_abandon_stops_us_waiting_on_it(self):
        early, _ = self.make()
        early.start("/tmp/aria-hint.wav")
        early.abandon()
        self.assertIsNone(await early.text())


if __name__ == "__main__":
    unittest.main()
