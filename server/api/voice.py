"""Talking to Aria from the browser: type, ask, speak, listen, upload, forget.

Every route here that produces audio claims the device floor first (``sess.SPEECH`` or
``sess.UPLOAD``). That's not ceremony: these paths used to speak without taking the turn lock
at all, so typing "say this" during a call fought the call for the one I2S bus and scrambled
the state machine (B5). The lease is also what makes a stop scoped — cancelling it silences
this and only this.
"""
import asyncio

from fastapi import APIRouter, Body, Request
from fastapi.responses import JSONResponse

from server import session as sess
from server.audio.convert import to_board_wav
from server.audio.scratch import discard, safe_ext, scratch

NOT_HEARD = "(didn’t catch anything — tap and try again)"
BUSY_UPLOAD = "device is already playing — stop it first"


def router(aria):
    bus, states, floor = aria.bus, aria.states, aria.floor
    turns, call, brain, listen_gate = aria.turns, aria.call, aria.brain, aria.listen_gate
    api = APIRouter()

    @api.post("/api/say")
    async def api_say(text: str = Body(..., embed=True)):
        """Speak a typed line, as-is — no LLM turn, no memory."""
        async with floor.claim(sess.SPEECH) as lease:
            await states.set("speaking")
            await bus.emit("info", msg="speaking: %s" % text)
            try:
                await turns.speak(lease, text)
            except Exception as e:
                await bus.emit("error", msg="speak: %s" % e)
            await states.set("idle")
        return {"ok": True}

    @api.post("/api/ask")
    async def api_ask(text: str = Body(..., embed=True)):
        """One text turn: the LLM answers and the device speaks it."""
        await bus.emit("you", text=text)
        await states.set("thinking")
        reply = await turns.respond(text)
        await states.set("idle")
        return {"reply": reply}

    @api.post("/api/converse")
    async def api_converse():
        """One voice turn: listen, then answer. Kept for one-shot use — the orb uses call
        mode, which is this in a loop."""
        text = await turns.listen(hangup_check=call.device_hangup_check)
        if not text:
            await bus.emit("you", text=NOT_HEARD)
            await states.set("idle")
            return {"text": "", "reply": ""}
        await bus.emit("you", text=text)
        reply = await turns.respond(text)
        await states.set("idle")
        return {"text": text, "reply": reply}

    @api.post("/api/stop_listening")
    async def api_stop_listening():
        """End the current listening turn early (the orb tapped again)."""
        listen_gate.stop()
        return {"ok": True}

    @api.post("/api/play_audio")
    async def api_play_audio(request: Request):
        """Play an uploaded audio file through the board, with live visualisation.

        The body is the raw file bytes; ``?ext=`` names the source format. That extension is
        caller-supplied and lands in a filename, so it goes through safe_ext first — it used
        to be concatenated straight in, and ``?ext=../../evil`` escaped the scratch directory.
        """
        ext = safe_ext(request.query_params.get("ext"))
        name = request.query_params.get("name", "audio")
        raw = await request.body()
        if not raw:
            return JSONResponse({"error": "empty body"}, status_code=400)
        if floor.streaming:
            # Half-duplex: something already owns the board. Say so rather than streaming a
            # second source on top of it.
            return JSONResponse({"ok": False, "busy": True, "error": BUSY_UPLOAD},
                                status_code=503)
        src, final = scratch("upload", ext), scratch("upload_pcm")
        with open(src, "wb") as f:
            f.write(raw)
        await bus.emit("info", msg="♪ playing %s (%d KB)" % (name, len(raw) // 1024))
        async with floor.claim(sess.UPLOAD) as lease:
            await states.set("speaking")
            try:
                await asyncio.to_thread(to_board_wav, src, final)
                await turns.play(lease, final)
            except Exception as e:
                await bus.emit("error", msg="audio: %s" % e)
            finally:
                discard(src, final)
            await states.set("idle")
        return {"ok": True}

    @api.post("/api/reset_memory")
    async def api_reset_memory():
        """Start a new conversation (the BOOT button does the same thing)."""
        brain.forget()
        await bus.emit("info", msg="conversation memory cleared")
        return {"ok": True}

    return api
