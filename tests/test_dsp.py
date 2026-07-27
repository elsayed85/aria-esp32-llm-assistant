"""Pure signal/format helpers — no board, no network, no event loop.

These are the functions that move into `server/audio/dsp.py` in the refactor, so
locking their behaviour down here is what makes that move verifiable.
"""
import audioop
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from server import app as dashboard


def _write_wav(path, pcm, channels=1, width=2, rate=16000):
    w = wave.open(str(path), "wb")
    w.setnchannels(channels)
    w.setsampwidth(width)
    w.setframerate(rate)
    w.writeframes(pcm)
    w.close()
    return str(path)


def _sine(secs=1.0, hz=440, amp=20000, rate=16000):
    n = int(rate * secs)
    return b"".join(struct.pack("<h", int(amp * math.sin(2 * math.pi * hz * i / rate)))
                    for i in range(n))


class WavLevels(unittest.TestCase):
    """`_wav_levels` — the loudness envelope that drives the browser visualiser."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_silence_is_all_zero_and_never_empty(self):
        p = _write_wav(self.dir / "sil.wav", b"\x00\x00" * 16000)
        lv = dashboard._wav_levels(p, fps=30)
        self.assertTrue(lv)                       # must never return []
        self.assertTrue(all(v == 0.0 for v in lv))

    def test_levels_are_normalised_to_0_1(self):
        p = _write_wav(self.dir / "sine.wav", _sine())
        lv = dashboard._wav_levels(p, fps=30)
        self.assertGreater(len(lv), 20)           # ~30 windows for 1s at 30fps
        self.assertTrue(all(0.0 <= v <= 1.0 for v in lv))
        self.assertAlmostEqual(max(lv), 1.0, places=6)   # peak window normalises to 1

    def test_fps_controls_window_count(self):
        p = _write_wav(self.dir / "sine.wav", _sine(secs=2.0))
        self.assertGreater(len(dashboard._wav_levels(p, fps=60)),
                           len(dashboard._wav_levels(p, fps=15)))

    def test_stereo_is_downmixed_not_rejected(self):
        mono = _sine(secs=0.5)
        stereo = audioop.tostereo(mono, 2, 1.0, 1.0)
        p = _write_wav(self.dir / "st.wav", stereo, channels=2)
        lv = dashboard._wav_levels(p, fps=30)
        self.assertTrue(lv)
        self.assertTrue(all(0.0 <= v <= 1.0 for v in lv))

    def test_punch_envelope_stays_in_range(self):
        """punch=True is the music/beat envelope — different curve, same bounds."""
        p = _write_wav(self.dir / "sine.wav", _sine())
        plain = dashboard._wav_levels(p, fps=30, punch=False)
        punch = dashboard._wav_levels(p, fps=30, punch=True)
        self.assertEqual(len(plain), len(punch))
        self.assertTrue(all(0.0 <= v <= 1.0 for v in punch))
        self.assertNotEqual(plain, punch)


class NormalizePcm(unittest.TestCase):
    """`_normalize_pcm` — evens out track-to-track loudness without clipping."""

    def test_quiet_audio_is_boosted(self):
        quiet = _sine(secs=0.3, amp=800)
        out = dashboard._normalize_pcm(quiet)
        self.assertGreater(audioop.rms(out, 2), audioop.rms(quiet, 2))

    def test_never_clips(self):
        quiet = _sine(secs=0.3, amp=800)
        self.assertLessEqual(audioop.max(dashboard._normalize_pcm(quiet), 2), 32767)

    def test_loud_audio_is_attenuated_toward_the_target_but_only_to_the_floor(self):
        """It normalises toward RMS ~6500 in BOTH directions: a hot master is turned
        down, but never below the 0.7x floor."""
        loud = _sine(secs=0.3, amp=30000)
        out = dashboard._normalize_pcm(loud)
        ratio = audioop.rms(out, 2) / audioop.rms(loud, 2)
        self.assertLess(ratio, 1.0)               # attenuated, not passed through
        self.assertGreaterEqual(ratio, 0.69)      # ...but clamped at the 0.7 floor

    def test_empty_input_does_not_raise(self):
        self.assertEqual(dashboard._normalize_pcm(b""), b"")

    def test_gain_is_capped(self):
        """A quiet buffer must not be boosted without limit into pure noise."""
        quiet = _sine(secs=0.3, amp=800)          # wants ~11x, must be capped at 4x
        out = dashboard._normalize_pcm(quiet)
        ratio = audioop.rms(out, 2) / audioop.rms(quiet, 2)
        self.assertLessEqual(ratio, 4.05)         # the 4.0 cap (+ rounding slack)
        self.assertGreater(ratio, 3.9)


class SentenceSplitting(unittest.TestCase):
    """`_split_sentences` — chunking for streaming TTS."""

    def test_splits_on_sentence_ends(self):
        """A first sentence past the 40-char glue threshold becomes its own clip."""
        self.assertEqual(len(dashboard._split_sentences(
            "This is definitely a long enough first sentence to stand alone. "
            "And here is the second one.")), 2)

    def test_short_fragments_glue_onto_the_previous_chunk(self):
        chunks = dashboard._split_sentences("Yes. No. Absolutely certain about all of it.")
        self.assertEqual(len(chunks), 1)          # all short -> one clip, never choppy

    def test_a_short_lead_sentence_absorbs_the_next(self):
        """'Sure.' is under 40 chars, so it must not become its own choppy clip."""
        chunks = dashboard._split_sentences("Sure. The weather in Munich is mild today.")
        self.assertEqual(len(chunks), 1)
        self.assertTrue(chunks[0].startswith("Sure."))

    def test_empty_and_whitespace(self):
        self.assertEqual(dashboard._split_sentences(""), [])
        self.assertEqual(dashboard._split_sentences("   "), [])
        self.assertEqual(dashboard._split_sentences(None), [])

    def test_no_punctuation_is_a_single_chunk(self):
        self.assertEqual(dashboard._split_sentences("just one clause here"),
                         ["just one clause here"])

    def test_nothing_is_lost(self):
        text = "First sentence is plenty long. Second sentence is also long enough."
        self.assertEqual(" ".join(dashboard._split_sentences(text)), text)


class Clamp(unittest.TestCase):
    """`_clampi` — every tool handler funnels user/LLM numbers through this."""

    def test_clamps_to_range(self):
        self.assertEqual(dashboard._clampi(150, 0, 100, 60), 100)
        self.assertEqual(dashboard._clampi(-5, 0, 100, 60), 0)
        self.assertEqual(dashboard._clampi(50, 0, 100, 60), 50)

    def test_coerces_numeric_strings(self):
        self.assertEqual(dashboard._clampi("50", 0, 100, 60), 50)

    def test_falls_back_on_junk(self):
        self.assertEqual(dashboard._clampi(None, 0, 100, 60), 60)
        self.assertEqual(dashboard._clampi("abc", 0, 100, 60), 60)
        self.assertEqual(dashboard._clampi({}, 0, 100, 60), 60)


class FormatDuration(unittest.TestCase):
    """`_fmt_dur` — spoken durations, so plurals and dropped units matter."""

    def test_seconds(self):
        self.assertEqual(dashboard._fmt_dur(1), "1 second")
        self.assertEqual(dashboard._fmt_dur(30), "30 seconds")

    def test_minutes_and_seconds(self):
        self.assertEqual(dashboard._fmt_dur(60), "1 minute")
        self.assertEqual(dashboard._fmt_dur(90), "1 minute 30 seconds")
        self.assertEqual(dashboard._fmt_dur(120), "2 minutes")

    def test_hours_drop_the_seconds(self):
        self.assertEqual(dashboard._fmt_dur(3600), "1 hour")
        self.assertEqual(dashboard._fmt_dur(3661), "1 hour 1 minute")
        self.assertEqual(dashboard._fmt_dur(7200), "2 hours")

    def test_zero(self):
        self.assertEqual(dashboard._fmt_dur(0), "0 seconds")


if __name__ == "__main__":
    unittest.main(verbosity=2)
