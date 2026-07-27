"""The HTTP + WebSocket surface, one router per area of the dashboard.

Each module here exposes ``router(aria)``: it takes the assembled assistant and returns a
FastAPI ``APIRouter`` closed over exactly the services those routes use. That's what keeps a
route honest — ``server/api/music.py`` can reach the player and the library and nothing else,
so "which routes touch the scheduler?" is answered by looking at one file.

Routes are thin by rule: validate the request, ask a service, shape the answer. Anything that
needs to decide something belongs in the service. The three recurring answers are worth
knowing before reading any of them:

* **503 busy** — the board is half-duplex and something owns it. Say so, rather than blocking
  on the TCP lock for ~20s and then timing out.
* **502** — the board didn't answer. Handled, with an ``error`` event so the dashboard can say
  why, instead of an unhandled 500 and a bare "HTTP 500" toast.
* **404** — asked for something that isn't there (unknown board op, missing track, no artwork).
"""
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from server.paths import ROOT

from . import alerts, board, calls, devices, music, pages, voice, ws

ROUTERS = (pages, ws, board, voice, calls, music, devices, alerts)


def create_app(aria):
    """Build the FastAPI app for one :class:`~server.aria.Aria`.

    A function rather than a module-level app, so a test can build a server over its own
    assistant — same code path as production, no shared state.
    """
    app = FastAPI()
    # Static dashboard assets (CSS + JS modules). The HTML itself is served by pages.index()
    # so it can inject the state contract per request.
    app.mount("/assets", StaticFiles(directory=str(ROOT / "web" / "assets")), name="assets")
    for module in ROUTERS:
        app.include_router(module.router(aria))

    @app.on_event("startup")
    async def _startup():
        await aria.start()

    @app.on_event("shutdown")
    async def _shutdown():
        await aria.stop()

    return app


__all__ = ["create_app", "ROUTERS"]
