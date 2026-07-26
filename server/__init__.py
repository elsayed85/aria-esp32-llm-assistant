"""Aria server package — the assistant's "brain" (FastAPI + WebSocket).

Run it from the repo root:

    python -m server            # serves http://127.0.0.1:8000

The brain does speech-to-text -> LLM (+ tools) -> text-to-speech, drives the
device over TCP (see server.boardctl), and serves the dashboard UI.

Refactor note: this package is being carved out of the original top-level
``dashboard.py`` one concern at a time (config, state, tools, pipeline, ...).
``app`` is exposed lazily (via ``__getattr__``) so importing a leaf module such
as ``server.config`` never drags in the whole app / dashboard — which would cause
an import cycle.
"""


def __getattr__(name):
    if name == "app":
        from .app import app
        return app
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


__all__ = ["app"]
