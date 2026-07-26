#!/usr/bin/env python3
"""Gemini multilingual text-to-speech for Aria.

Voices arbitrary text in any language (Gemini auto-detects the language from the
text — Arabic, German, Japanese, …) using a Gemini TTS model, and writes a mono
WAV at the model's native 24 kHz. The dashboard resamples it to 16 kHz for the
board. Requires GOOGLE_API_KEY + google-genai (both already used by gemini_ears).

Self-test:  ./.venv/bin/python gemini_tts.py "Guten Morgen, wie geht's?" [voice]
"""
import os
import re
import wave
from pathlib import Path

# Load .env so this works standalone too (dashboard already sets these when it
# imports us; setdefault won't clobber an already-set key).
_env = Path(__file__).resolve().parent.parent / ".env"   # repo root
if _env.exists():
    for _l in _env.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from google import genai
from google.genai import types

MODEL = os.environ.get("GEMINI_TTS_MODEL", "gemini-2.5-flash-preview-tts")
DEFAULT_VOICE = os.environ.get("GEMINI_TTS_VOICE", "Kore")
# A few of Gemini's ~30 prebuilt voices (all are multilingual).
VOICES = ["Kore", "Puck", "Charon", "Zephyr", "Aoede", "Fenrir", "Leda", "Orus", "Callirrhoe"]
_client = None


def _get_client():
    global _client
    if _client is None:
        _client = genai.Client(http_options={"api_version": "v1beta"})
    return _client


def synthesize(text, voice=None, style=None, out="/tmp/gemini_tts.wav"):
    """Generate speech for `text` and write a 24 kHz mono WAV; return its path.

    `text` should already be in the target language (Gemini voices it, it does not
    translate). `voice` = a Gemini voice name; `style` = an optional delivery note
    (e.g. 'cheerful', 'slow and clear') prepended as a natural-language cue.
    """
    # A leading directive is treated by the TTS model as a control cue (not spoken)
    # and forces it to voice the transcript instead of "generating text" (which 400s
    # on some inputs, e.g. a bare non-English phrase).
    cue = ("in a %s voice" % style) if style else "clearly in a natural voice"
    prompt = "Read the following text aloud %s, exactly as written: %s" % (cue, text)
    r = _get_client().models.generate_content(
        model=MODEL, contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=voice or DEFAULT_VOICE)))))
    part = r.candidates[0].content.parts[0].inline_data
    if not part or not part.data:
        raise RuntimeError("Gemini returned no audio")
    rate = 24000
    m = re.search(r"rate=(\d+)", part.mime_type or "")
    if m:
        rate = int(m.group(1))
    w = wave.open(out, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(rate)
    w.writeframes(part.data)
    w.close()
    return out


if __name__ == "__main__":
    import sys
    txt = sys.argv[1] if len(sys.argv) > 1 else "Hello! Guten Tag. مرحبا بك."
    vc = sys.argv[2] if len(sys.argv) > 2 else None
    print("model:", MODEL, "voice:", vc or DEFAULT_VOICE)
    p = synthesize(txt, voice=vc)
    import os as _os
    print("wrote", p, "(%d bytes)" % _os.path.getsize(p))
