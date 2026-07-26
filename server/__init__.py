"""Aria server package — the assistant's "brain" (FastAPI + WebSocket).

Run it from the repo root:

    python -m server            # serves http://127.0.0.1:8000

The brain does speech-to-text -> LLM (+ tools) -> text-to-speech, drives the
device over TCP (see server.boardctl), and serves the dashboard UI.

Refactor note: this package is being carved out of the original top-level
``dashboard.py`` one concern at a time (config, state, tools, pipeline, ...).
Until that carve completes, ``server.app`` re-exports the app from
``dashboard`` so the entrypoint is stable throughout.
"""
from .app import app

__all__ = ["app"]
