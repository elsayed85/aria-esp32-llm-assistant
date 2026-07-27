"""The dashboard page itself, and the state contract it's built from."""
import json

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from server import states
from server.paths import ROOT


def router(aria):
    api = APIRouter()

    @api.get("/")
    async def index():
        """The one dashboard — the "living orb" UI (web/index.html + web/assets/*).

        Read from disk per request, so an HTML/CSS/JS edit needs only a browser refresh, and
        window.__STATES__ is injected so the UI's captions, colours and animation come from
        the same contract the server and firmware use (server/states.py).
        """
        html = (ROOT / "web" / "index.html").read_text()
        inject = "<script>window.__STATES__=%s;</script>" % json.dumps(states.contract())
        return HTMLResponse(html.replace("</head>", inject + "</head>", 1))

    @api.get("/api/states")
    async def api_states():
        """The UI state contract — for tooling and the states lint."""
        return states.contract()

    return api
