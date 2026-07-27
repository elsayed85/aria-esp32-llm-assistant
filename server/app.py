#!/usr/bin/env python3
"""The running server: one Aria, and the HTTP/WebSocket app in front of it.

That's all this module is now. What Aria consists of is server/aria.py; what the outside
world can ask it is server/api/. Both are importable without starting anything, which is why
this file is the only place a live assistant is built.

Run:  python -m server        (serves http://127.0.0.1:8000)
"""
from server.api import create_app
from server.aria import Aria
from server.config import cfg   # loads .env + config/*.yaml; the single source of truth

aria = Aria(cfg)
app = create_app(aria)

# The entrypoint lives in server/__main__.py. This module used to carry its own
# uvicorn.run() block as well — two copies of the same launch config that could drift.
