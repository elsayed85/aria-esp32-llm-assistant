#!/usr/bin/env python3
"""One hands-free exchange with the ESP32 voice assistant.

Records ~5s from the board mics -> transcribes (OpenAI) -> asks Claude
(with conversation memory) -> speaks the reply on the board (OpenAI voice).
Run once per turn; conversation memory persists to conversation.json.

  python converse.py            # one exchange (speak right after launching)
  python converse.py --reset    # clear the conversation memory
"""
import json
import os
import subprocess
import sys
from pathlib import Path

DIR = Path(__file__).parent
_env = DIR / ".env"
if _env.exists():
    for _l in _env.read_text().splitlines():
        _l = _l.strip()
        if _l and not _l.startswith("#") and "=" in _l:
            _k, _v = _l.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

import anthropic
from openai import OpenAI

conf = {}
for line in (DIR / "board.conf").read_text().splitlines():
    if "=" in line:
        k, v = line.split("=", 1)
        conf[k.strip()] = v.strip()
HOST, PORT = conf["BOARD_IP"], conf["BOARD_PORT"]
PY = str(DIR / ".venv" / "bin" / "python")
HIST = DIR / "conversation.json"
RECORD_SECS = 5

SYSTEM = (
    "You are Alex's friendly voice assistant living inside a small ESP32 speaker. "
    "Reply in at most two or three short sentences of plain spoken English. "
    "No markdown, lists, emoji, headings, or symbols — only natural words to be read aloud."
)


def main():
    if "--reset" in sys.argv:
        HIST.unlink(missing_ok=True)
        print("Conversation memory cleared.")
        return

    history = json.loads(HIST.read_text()) if HIST.exists() else []

    print("Listening for %d seconds — speak now..." % RECORD_SECS)
    subprocess.run([PY, str(DIR / "stream_audio.py"), "rec", HOST, PORT,
                    str(RECORD_SECS), "/tmp/in.wav"], check=True)
    subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1",
                    "/tmp/in.wav", "/tmp/in_mono.wav"], check=True)

    with open("/tmp/in_mono.wav", "rb") as f:
        text = OpenAI().audio.transcriptions.create(model="whisper-1", file=f).text.strip()
    if not text:
        print("(heard nothing — try again)")
        return
    print("You:", text)

    history.append({"role": "user", "content": text})
    resp = anthropic.Anthropic().messages.create(
        model="claude-opus-4-8", max_tokens=400, system=SYSTEM, messages=history,
    )
    reply = "".join(b.text for b in resp.content if b.type == "text").strip()
    history.append({"role": "assistant", "content": reply})
    HIST.write_text(json.dumps(history))
    print("Claude:", reply)

    subprocess.run(["bash", str(DIR / "say.sh"), reply], check=True)


if __name__ == "__main__":
    main()
