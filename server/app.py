"""The FastAPI application object.

For now this re-exports the app defined in the legacy top-level ``dashboard.py``.
Later refactor steps move the routes, WebSocket, background loops, and pipeline
into dedicated modules in this package (``state``, ``config``, ``tools``,
``pipeline``, ...); importers should always use ``server.app.app`` so nothing
breaks as that carve happens.
"""
from dashboard import app

__all__ = ["app"]
