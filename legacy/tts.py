#!/usr/bin/env python3
"""Natural text-to-speech via OpenAI -> WAV. Loads .env for OPENAI_API_KEY.
Usage:  python tts.py "text to speak" /path/out.wav [voice]
"""
import os
import sys
from pathlib import Path

_env = Path(__file__).with_name(".env")
if _env.exists():
    for _l in _env.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from openai import OpenAI

# Pleasant default voice; override per-call or via BOARD_VOICE env.
# Options include: alloy, ash, ballad, coral, echo, fable, nova, onyx, sage, shimmer, verse
DEFAULT_VOICE = os.environ.get("BOARD_VOICE", "nova")


def main():
    text = sys.argv[1]
    out = sys.argv[2]
    voice = sys.argv[3] if len(sys.argv) > 3 else DEFAULT_VOICE
    client = OpenAI()
    with client.audio.speech.with_streaming_response.create(
        model="gpt-4o-mini-tts",
        voice=voice,
        input=text,
        instructions="Speak in a warm, friendly, natural conversational tone.",
        response_format="wav",
    ) as resp:
        resp.stream_to_file(out)


if __name__ == "__main__":
    main()
