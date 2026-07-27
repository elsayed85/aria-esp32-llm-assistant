"""The event bus: one structured message per pipeline step, fanned out to every
connected dashboard over its WebSocket.

The browser is a pure reflection of what the server is doing, so *everything* the user
sees arrives as an event here — state transitions, audio levels, transcripts, replies,
telemetry, alerts, now-playing. Nothing polls.
"""
import asyncio
import json
import time


class EventBus:
    """Fan-out to the connected dashboards.

    Owns the client set, so nothing else has to remember to discard a dead socket.
    Sends go out concurrently: they used to be awaited one after another, which let a
    single wedged browser stall events for every other tab.
    """

    def __init__(self):
        self._clients = set()
        self._loop = None

    def bind(self, loop):
        """Remember the main loop so worker threads can publish (see emit_threadsafe)."""
        self._loop = loop

    # ---- membership ----
    def add(self, ws):
        self._clients.add(ws)

    def discard(self, ws):
        self._clients.discard(ws)

    def __len__(self):
        return len(self._clients)

    @property
    def watching(self):
        """True when at least one dashboard is connected. The telemetry poller checks
        this to stay off a weak-WiFi board that nobody is looking at."""
        return bool(self._clients)

    # ---- publishing ----
    @staticmethod
    def frame(t, **data):
        """Encode one event. Every frame carries its type and a server timestamp."""
        return json.dumps({"t": t, "ts": round(time.time(), 3), **data})

    async def emit(self, t, **data):
        """Publish to every client, dropping any that have gone away."""
        if not self._clients:
            return
        msg = self.frame(t, **data)
        targets = list(self._clients)
        results = await asyncio.gather(*(ws.send_text(msg) for ws in targets),
                                       return_exceptions=True)
        for ws, err in zip(targets, results):
            if isinstance(err, BaseException):
                self._clients.discard(ws)

    def emit_threadsafe(self, t, **data):
        """Publish from a worker thread (tool handlers run off the loop).

        Best-effort: a closed loop during shutdown must not raise into a tool call.
        """
        if self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self.emit(t, **data), self._loop)
        except RuntimeError:
            pass

    @staticmethod
    async def send_one(ws, t, **data):
        """Send a single frame to one client — used for the connect replay burst, which
        targets the newly-arrived socket rather than everybody."""
        await ws.send_text(EventBus.frame(t, **data))


__all__ = ["EventBus"]
