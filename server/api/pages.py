"""The dashboard page itself, and the state contract it's built from."""
import json

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from server import pipeline, states
from server.paths import ROOT


def router(aria):
    api = APIRouter()

    @api.get("/")
    async def index():
        """The one dashboard — the "living orb" UI (web/index.html + web/assets/*).

        Read from disk per request, so an HTML/CSS/JS edit needs only a browser refresh, and
        both contracts are injected so the UI derives everything it draws from the same
        declarations the server and firmware use:

          ``window.__STATES__``    what she feels  (server/states.py)
          ``window.__ACTIVITY__``  what she's doing (server/pipeline.py) — the tool families'
                                   shapes and colours, and the pipeline steps
        """
        html = (ROOT / "web" / "index.html").read_text()
        # One tag per contract: each stays independently greppable, which is what the
        # injection tests read them back with.
        inject = "".join("<script>window.%s=%s;</script>" % (name, json.dumps(body))
                         for name, body in (("__STATES__", states.contract()),
                                            ("__ACTIVITY__", pipeline.contract())))
        return HTMLResponse(html.replace("</head>", inject + "</head>", 1))

    @api.get("/api/states")
    async def api_states():
        """The UI state contract — for tooling and the states lint."""
        return states.contract()

    @api.get("/api/activity")
    async def api_activity():
        """The tool-family + pipeline-step contract, same role as /api/states."""
        return pipeline.contract()

    return api
