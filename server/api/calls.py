"""Hands-free call mode: start and hang up.

Both are one line, because a call is an object that owns its own lifecycle
(:class:`~server.brain.call.CallSession`) — including the four ways it can end and the
phantom-press window its teardown leaves behind. ``/api/call/end`` used to set a flag and
leave the loop to notice, which skipped the teardown entirely.
"""
from fastapi import APIRouter


def router(aria):
    call = aria.call
    api = APIRouter(prefix="/api/call")

    @api.post("/start")
    async def api_call_start():
        await call.start()
        return {"ok": True, "active": True}

    @api.post("/end")
    async def api_call_end():
        await call.end()
        return {"ok": True, "active": False}

    return api
