#!/usr/bin/env python3
"""Milestone 2: ask Claude a question, get a short spoken-friendly answer.

Reads ANTHROPIC_API_KEY from the environment (or a local .env file).
Prints Claude's reply to stdout so say.sh can speak it on the board.
"""
import os
import sys
from pathlib import Path

# Optional: load a local .env (KEY=value per line) if the env var isn't set.
_env = Path(__file__).with_name(".env")
if _env.exists():
    for _line in _env.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

import anthropic

SYSTEM = (
    "You are a friendly voice assistant living inside a small ESP32 speaker on "
    "Alex's desk. Answer in at most two or three short sentences of plain, "
    "natural spoken English. Never use markdown, bullet points, emoji, code "
    "blocks, headings, or special symbols. Write only words that sound good read "
    "aloud by a text-to-speech voice."
)


def ask(question: str) -> str:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit(
            "ERROR: ANTHROPIC_API_KEY is not set.\n"
            "Run this from a shell where it's exported, or create /Users/you/iot/.env "
            "with a line:  ANTHROPIC_API_KEY=sk-ant-..."
        )
    client = anthropic.Anthropic()
    resp = client.messages.create(
        model="claude-opus-4-8",
        max_tokens=400,
        system=SYSTEM,
        messages=[{"role": "user", "content": question}],
    )
    return "".join(b.text for b in resp.content if b.type == "text").strip()


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]).strip() or "Introduce yourself in one short sentence."
    print(ask(q))
