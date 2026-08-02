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


class FreshStatic(StaticFiles):
    """The dashboard's own JS/CSS, always revalidated.

    ``StaticFiles`` sends ``etag`` and ``last-modified`` but no ``Cache-Control``, and a
    response with neither a freshness lifetime nor an explicit directive is one the browser
    gets to guess about. Chrome's guess is heuristic caching — roughly a tenth of the file's
    age — so an asset last edited an hour ago is served from disk cache for about six minutes
    *without contacting the server at all*.

    On a CDN that is a feature. Here it is a trap: this dashboard is read from disk per
    request precisely so that editing ``web/assets/*.js`` and refreshing shows the change, and
    silent heuristic caching quietly broke that promise for everything except the HTML — you
    edit a file, reload, and are shown the previous version with no indication why.

    ``no-store`` rather than ``no-cache``: it's a localhost dashboard serving a few tens of KB
    over loopback, so there is nothing to gain by keeping a copy and one very confusing thing
    to lose. Revalidation still works — the etag is untouched — this only removes the browser's
    licence to skip asking.
    """

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-store"
        return response


def create_app(aria):
    """Build the FastAPI app for one :class:`~server.aria.Aria`.

    A function rather than a module-level app, so a test can build a server over its own
    assistant — same code path as production, no shared state.
    """
    app = FastAPI()
    # Static dashboard assets (CSS + JS modules), served without a cache licence — see
    # FreshStatic. The HTML itself is served by pages.index() so it can inject the contracts
    # per request.
    app.mount("/assets", FreshStatic(directory=str(ROOT / "web" / "assets")), name="assets")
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
