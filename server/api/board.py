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

READS = {"status": "STATUS", "scan": "SCAN", "rtc": "RTC", "exio": "EXIO", "btn": "BTN"}
BUSY_READ = "device is busy — telemetry paused"
BUSY_WRITE = "device is busy — controls paused (K1/K3 adjust volume on the device)"


def router(aria):
    bus, board, floor = aria.bus, aria.board, aria.floor
    api = APIRouter()

    def busy(error):
        # `activity` names who has the board (speech/music/alert/upload — server/session.py).
        # Without it the dashboard could only say "busy" and had to guess a reason, which is
        # how the I2C tile came to announce "playing music" while Aria was simply replying.
        return JSONResponse({"ok": False, "busy": True, "activity": floor.activity,
                             "error": error}, status_code=503)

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

    # ---- the rest of the hardware ----
    # Everything below reaches a part of the board the dashboard previously had no way to
    # touch: the I/O expander, the ring as seven individual LEDs rather than one colour, the
    # RTC's alarm, and a remote reset.

    @api.post("/api/pix")
    async def api_pix(pixels: list = Body(..., embed=True)):
        """Paint the ring per-pixel: a list of up to 7 ``[r, g, b]``, or [] to release it.

        Sent as one hex string because the whole frame has to fit in a single short line —
        the board reads commands a byte at a time and this link drops long ones.
        """
        if not pixels:
            return await write("PIXOFF", "PIXOFF", "released")
        if len(pixels) > 7:
            return JSONResponse({"ok": False, "error": "at most 7 pixels"}, status_code=400)
        try:
            frame = "".join("%02x%02x%02x" % tuple(max(0, min(255, int(c))) for c in px)
                            for px in pixels)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "each pixel must be [r, g, b]"},
                                status_code=400)
        return await write("PIX", "PIX %s" % frame, frame)

    @api.post("/api/exio")
    async def api_exio(pin: int = Body(...), level: int = Body(...)):
        """Drive one expander pin. Pin 7 is refused by the firmware, not here — see the
        EXIO_LOCKED note in the firmware: it is the USB mux and the only deploy path."""
        return await write("EXIOSET", "EXIOSET %d %d" % (pin, 1 if level else 0),
                           "%d=%d" % (pin, 1 if level else 0))

    @api.post("/api/alarm")
    async def api_alarm(at: str = Body(None, embed=True)):
        """Arm the board's own alarm at "HH:MM", or clear it when ``at`` is empty.

        This is the manual override; the poller normally keeps this pointed at the next
        pending alert on its own.
        """
        if not at:
            return await write("ALARMOFF", "ALARMOFF", "cleared")
        try:
            hh, mm = (int(x) for x in at.split(":"))
            if not (0 <= hh <= 23 and 0 <= mm <= 59):
                raise ValueError
        except ValueError:
            return JSONResponse({"ok": False, "error": 'expected "HH:MM"'}, status_code=400)
        return await write("ALARM", "ALARM %02d:%02d" % (hh, mm), "%02d:%02d" % (hh, mm))

    @api.post("/api/reboot")
    async def api_reboot():
        """Reset the board. It answers first and resets ~300 ms later, so this returns ok."""
        return await write("REBOOT", "REBOOT", "rebooting")

    return api
