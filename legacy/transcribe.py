#!/usr/bin/env python3
"""Speech-to-text via OpenAI. Loads .env for OPENAI_API_KEY.
Usage:  python transcribe.py <file.wav>   -> prints the transcript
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


def transcribe(path):
    client = OpenAI()
    with open(path, "rb") as f:
        tr = client.audio.transcriptions.create(model="whisper-1", file=f)
    return tr.text.strip()


if __name__ == "__main__":
    print(transcribe(sys.argv[1]))
