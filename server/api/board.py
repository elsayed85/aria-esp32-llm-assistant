"""Direct board access: telemetry reads and the dashboard's four manual controls.

These bypass the assistant entirely — they're the "is the hardware alive?" panel. Both halves
answer the same three ways: 503 while something owns the half-duplex board, 502 (plus an
``error`` event) when it doesn't answer, and the board's own reply when it does.
"""
import asyncio
import json

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse

from server.device.client import BoardBusy

READS = {"status": "STATUS", "scan": "SCAN", "rtc": "RTC"}
BUSY_READ = "device is busy — telemetry paused"
BUSY_WRITE = "device is busy — controls paused (K1/K3 adjust volume on the device)"


def router(aria):
    bus, board, floor = aria.bus, aria.board, aria.floor
    api = APIRouter()

    def busy(error):
        return JSONResponse({"ok": False, "busy": True, "error": error}, status_code=503)

    # Two different "not now"s, and both matter:
    #
    #   floor.streaming — our own bookkeeping: music or speech owns the audio path, so don't
    #                     even reach for the wire.
    #   BoardBusy       — the wire itself: the client waited its turn for a couple of seconds
    #                     and a longer operation (a **recording**, up to 15 s) still had it.
    #                     Recording was the gap: it is not "streaming", so a telemetry read
    #                     issued during a listen turn used to queue behind it and come back as
    #                     `{"error": "timed out"}` twenty seconds later.
    #
    # Waiting briefly rather than testing a flag is deliberate: the button watcher polls the
    # board every 0.25-0.8 s, so a read that refused the instant the wire was in use would
    # almost never get through on a slow link.

    async def write(op, line, echo):
        """Run one fire-and-forget board command for the dashboard controls.

        Was B13/B15: these four had neither guard, so a control pressed during playback
        blocked on the TCP lock until the track ended, and an unreachable board escaped as an
        unhandled 500 that the UI could only report as "HTTP 500".
        """
        if floor.streaming:
            return busy(BUSY_WRITE)
        try:
            await asyncio.to_thread(board.command, line)
        except BoardBusy:
            return busy(BUSY_WRITE)
        except Exception as e:
            await bus.emit("error", msg="%s: %s" % (op, e))
            return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
        await bus.emit("board", op=op, data=echo)
        return {"ok": True}

    @api.get("/api/board/{what}")
    async def board_read(what):
        op = READS.get(what)
        if not op:
            return JSONResponse({"error": "unknown"}, status_code=404)
        if floor.streaming:
            return busy(BUSY_READ)
        try:
            raw = await asyncio.to_thread(board.command, op)
            await bus.emit("board", op=op, data=raw)
            try:
                return JSONResponse(json.loads(raw))
            except Exception:
                return JSONResponse({"raw": raw})       # SCAN answers plain text
        except BoardBusy:
            return busy(BUSY_READ)
        except Exception as e:
            await bus.emit("error", msg="%s: %s" % (op, e))
            return JSONResponse({"error": str(e)}, status_code=502)

    @api.post("/api/led")
    async def api_led(r: int = Body(0), g: int = Body(0), b: int = Body(0)):
        return await write("LED", "LED %d %d %d" % (r, g, b), "%d %d %d" % (r, g, b))

    @api.post("/api/tone")
    async def api_tone(freq: int = Body(880), ms: int = Body(400)):
        return await write("TONE", "TONE %d %d" % (freq, ms), "%dHz %dms" % (freq, ms))

    @api.post("/api/vol")
    async def api_vol(v: int = Body(70, embed=True)):
        return await write("VOL", "VOL %d" % v, str(v))

    @api.post("/api/gain")
    async def api_gain(g: int = Body(12, embed=True)):
        return await write("GAIN", "GAIN %d" % g, str(g))

    return api
