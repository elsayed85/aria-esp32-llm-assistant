"""The WebSocket the dashboard lives on, and the replay that brings a new one up to date."""
from fastapi import APIRouter, WebSocket, WebSocketDisconnect


def router(aria):
    bus, states, call, scheduler, player, poller = (aria.bus, aria.states, aria.call,
                                                    aria.scheduler, aria.player, aria.poller)
    api = APIRouter()

    async def replay(ws):
        """Tell a freshly connected dashboard the current truth.

        Everything the UI shows is event-driven, so a reconnect — a reopened tab, a laptop
        waking up, a WiFi drop — would otherwise sit on its defaults until something happened.
        This is what stops the caption reading "Ready" while a call is live, and the tiles
        sitting blank until the next poll cycle.
        """
        await bus.send_one(ws, "info", msg="connected to dashboard")
        await bus.send_one(ws, "state", state=states.current())
        if call.active:
            await bus.send_one(ws, "call", active=True)
        if poller.last_status:
            await bus.send_one(ws, "status", **poller.last_status)
        if poller.last_rtc:
            await bus.send_one(ws, "rtc", **poller.last_rtc)
        if scheduler.pending or scheduler.ringing:      # fill the timer panel right away
            await bus.send_one(ws, "alerts", items=scheduler.payload())
        snapshot = player.snapshot()                    # re-show the media card mid-track
        if snapshot.get("track"):
            await bus.send_one(ws, "nowplaying", **snapshot)
            await bus.send_one(ws, "nowprogress", pos=snapshot["pos"],
                               total=snapshot["total"])

    @api.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        bus.add(ws)
        await replay(ws)
        try:
            while True:
                await ws.receive_text()     # the browser only listens; this waits for the close
        except WebSocketDisconnect:
            bus.discard(ws)

    api.replay = replay                       # exposed for the tests that assert the burst
    return api
