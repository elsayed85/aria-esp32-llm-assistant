#!/usr/bin/env python3
"""The HTTP + WebSocket surface: FastAPI routes over one :class:`~server.aria.Aria`.

The Mac is the single hub — it talks to the board, runs the AI pipeline, and broadcasts a
structured event for every step so the browser can show it live. What Aria *is* lives in
server/aria.py; this module is only how the outside world reaches it.

Run:  python -m server        (serves http://127.0.0.1:8000)
"""
import asyncio
import glob
import json

from fastapi import Body, FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from server import session as sess
from server import states       # the UI state contract (single source of truth)
from server.aria import Aria
from server.audio.convert import to_board_wav
from server.audio.scratch import discard, safe_ext, scratch
from server.config import cfg   # loads .env + config/*.yaml; the single source of truth
from server.paths import ROOT   # repo root — anchors web/
from server.tools import clamp_int

app = FastAPI()
# Static dashboard assets (CSS + JS modules). The HTML itself is served by index()
# so it can inject the state contract per request.
app.mount("/assets", StaticFiles(directory=str(ROOT / "web" / "assets")), name="assets")

# The one assistant this server serves. Everything below reads its services off `aria`;
# the short names are module-level shorthand for exactly that (Step 10c moves the routes
# into server/api/ and they go with them).
aria = Aria(cfg)
bus, state, floor, listen_gate = aria.bus, aria.states, aria.floor, aria.listen_gate
board, recorder, presence = aria.board, aria.recorder, aria.presence
library, player, scheduler = aria.library, aria.player, aria.scheduler
tools, brain, turns, call = aria.tools, aria.brain, aria.turns, aria.call
poller, buttons = aria.poller, aria.buttons
emit = bus.emit                              # await emit(type, **data) -> every dashboard
set_state = state.set                        # await this from the event loop
CONNECT_LINE = cfg.server.voice.connect_line
DISCONNECT_LINE = cfg.server.voice.disconnect_line


# ---------- routes ----------
@app.on_event("startup")
async def _startup():
    await aria.start()


@app.on_event("shutdown")
async def _shutdown():
    await aria.stop()


@app.get("/")
async def index():
    # The one dashboard — the "living orb" UI (web/index.html + web/assets/*),
    # served fresh per request so HTML/CSS/JS edits need only a browser refresh.
    # We inject window.__STATES__ (the state contract) so the UI's captions, colours,
    # and animation come from the single source of truth (server/states.py).
    html = (ROOT / "web" / "index.html").read_text()
    inject = "<script>window.__STATES__=%s;</script>" % json.dumps(states.contract())
    return HTMLResponse(html.replace("</head>", inject + "</head>", 1))


@app.get("/api/states")
async def api_states():
    """The UI state contract (single source of truth) — for tooling / the states lint."""
    return states.contract()


@app.get("/api/alerts")
async def api_alerts():
    """Pending + sounding timers/alarms/reminders for the dashboard panel."""
    return {"items": scheduler.payload()}


@app.post("/api/alerts/dismiss")
async def api_alerts_dismiss():
    """Silence every currently-sounding alert."""
    return {"dismissed": scheduler.dismiss()}


@app.post("/api/alerts/snooze")
async def api_alerts_snooze(minutes: int = Body(5, embed=True)):
    """Silence what's sounding and re-arm each one N minutes later (default 5)."""
    mins = clamp_int(minutes, 1, 180, 5)
    labels = [r["label"] for r in scheduler.ringing.values()]
    scheduler.dismiss()
    for label in labels:
        scheduler.schedule(mins * 60, label)
    return {"snoozed": len(labels), "minutes": mins}


@app.post("/api/alerts/{aid}/cancel")
async def api_alert_cancel(aid: int):
    """Cancel one pending timer, or silence it if it's already sounding."""
    if aid in scheduler.ringing:
        scheduler.dismiss(aid)
        return {"ok": True}
    if scheduler.cancel(aid):
        await scheduler.publish()
        return {"ok": True}
    return {"ok": False}


async def _replay(ws):
    """Bring a freshly connected dashboard fully up to date.

    Everything the UI shows is event-driven, so a reconnect (or a tab reopened after a
    WiFi drop) has to be told the current truth or it would sit on its defaults — this is
    what stops the caption showing "Ready" while the device is mid-call, and the tiles
    sitting blank until the next poll cycle.
    """
    await bus.send_one(ws, "info", msg="connected to dashboard")
    await bus.send_one(ws, "state", state=state.current())
    if call.active:
        await bus.send_one(ws, "call", active=True)
    if poller.last_status:
        await bus.send_one(ws, "status", **poller.last_status)
    if poller.last_rtc:
        await bus.send_one(ws, "rtc", **poller.last_rtc)
    if scheduler.pending or scheduler.ringing:   # fill the timer panel right away
        await bus.send_one(ws, "alerts", items=scheduler.payload())
    ms = player.snapshot()                       # re-show the media card mid-track
    if ms.get("track"):
        await bus.send_one(ws, "nowplaying", **ms)
        await bus.send_one(ws, "nowprogress", pos=ms["pos"], total=ms["total"])


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    bus.add(ws)
    await _replay(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        bus.discard(ws)


@app.get("/api/board/{what}")
async def board_read(what):
    op = {"status": "STATUS", "scan": "SCAN", "rtc": "RTC"}.get(what)
    if not op:
        return JSONResponse({"error": "unknown"}, status_code=404)
    if floor.streaming:
        # Half-duplex: music/speech owns the board right now. Don't block on the lock for
        # ~20s and time out — say so, so the UI shows "busy" instead of a fake failure.
        return JSONResponse({"busy": True, "error": "device is playing — telemetry paused"}, status_code=503)
    try:
        raw = await asyncio.to_thread(board.command, op)
        await emit("board", op=op, data=raw)
        try:
            return JSONResponse(json.loads(raw))
        except Exception:
            return JSONResponse({"raw": raw})
    except Exception as e:
        await emit("error", msg="%s: %s" % (op, e))
        return JSONResponse({"error": str(e)}, status_code=502)


async def _board_write(op, line, echo):
    """Run one fire-and-forget board command for the dashboard controls.

    Mirrors what /api/board/{what} already did, which these four routes never had:
      * refuse while the half-duplex board is streaming, instead of blocking on the TCP
        lock until the track ends (or timing out after 20s) with the UI stuck waiting;
      * turn an unreachable board into a handled 502 plus an `error` event, instead of
        letting the exception escape as an unhandled 500 with a stack trace — the
        dashboard's post() helper only surfaced that as a bare "HTTP 500" toast.
    """
    if floor.streaming:
        return JSONResponse({"ok": False, "busy": True,
                             "error": "device is playing — controls paused "
                                      "(K1/K3 adjust volume on the device)"},
                            status_code=503)
    try:
        await asyncio.to_thread(board.command, line)
    except Exception as e:
        await emit("error", msg="%s: %s" % (op, e))
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)
    await emit("board", op=op, data=echo)
    return {"ok": True}


@app.post("/api/led")
async def api_led(r: int = Body(0), g: int = Body(0), b: int = Body(0)):
    return await _board_write("LED", "LED %d %d %d" % (r, g, b), "%d %d %d" % (r, g, b))


@app.post("/api/tone")
async def api_tone(freq: int = Body(880), ms: int = Body(400)):
    return await _board_write("TONE", "TONE %d %d" % (freq, ms), "%dHz %dms" % (freq, ms))


@app.post("/api/vol")
async def api_vol(v: int = Body(70, embed=True)):
    return await _board_write("VOL", "VOL %d" % v, str(v))


@app.post("/api/gain")
async def api_gain(g: int = Body(12, embed=True)):
    return await _board_write("GAIN", "GAIN %d" % g, str(g))


@app.post("/api/say")
async def api_say(text: str = Body(..., embed=True)):
    # Claims the floor like every other speech path. It used to speak without taking the
    # turn lock at all, so typing "say this" during a call fought the call for the board.
    async with floor.claim(sess.SPEECH) as lease:
        await set_state("speaking")
        await emit("info", msg="speaking: %s" % text)
        try:
            await turns.speak(lease, text)
        except Exception as e:
            await emit("error", msg="speak: %s" % e)
        await set_state("idle")
    return {"ok": True}


@app.post("/api/ask")
async def api_ask(text: str = Body(..., embed=True)):
    await emit("you", text=text)
    await set_state("thinking")
    reply = await turns.respond(text)
    await set_state("idle")
    return {"reply": reply}




@app.post("/api/stop_listening")
async def api_stop_listening():
    listen_gate.stop()
    return {"ok": True}


@app.post("/api/converse")
async def api_converse():
    """Single voice turn (kept for one-shot use; the orb uses call mode)."""
    text = await turns.listen(hangup_check=call.device_hangup_check)
    if not text:
        await emit("you", text="(didn’t catch anything — tap and try again)")
        await set_state("idle")
        return {"text": "", "reply": ""}
    await emit("you", text=text)
    reply = await turns.respond(text)
    await set_state("idle")
    return {"text": text, "reply": reply}


@app.post("/api/call/start")
async def api_call_start():
    await call.start()
    return {"ok": True, "active": True}


@app.post("/api/call/end")
async def api_call_end():
    await call.end()
    return {"ok": True, "active": False}


@app.get("/api/music")
async def api_music_state():
    return player.snapshot()


@app.get("/api/music/library")
async def api_music_library():
    return {"tracks": library.names("", 500)}


@app.get("/api/music/artwork")
async def api_music_artwork():
    """Embedded cover art of the currently-playing track (or 404 for the UI placeholder)."""
    art_of = player.artwork_path()
    if art_of and library.tags.available:
        data, mime = await asyncio.to_thread(library.tags.artwork, art_of)
        if data:
            return Response(content=data, media_type=mime, headers={"Cache-Control": "no-store"})
    return Response(status_code=404)


@app.post("/api/music/download")            # must precede the {action} catch-all below
async def api_music_download(query: str = Body(..., embed=True)):
    if not library.can_download:
        return JSONResponse({"ok": False, "error": "yt-dlp not installed"}, status_code=400)
    try:
        path = await asyncio.to_thread(library.download, query)
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=500)
    return {"ok": True, "name": library.display_name(path)}


@app.post("/api/music/play")                # play one track by name, directly (no Claude)
async def api_music_play(track: str = Body(..., embed=True)):
    # Direct playback doesn't need the browser's one-time greeting, just a board to
    # stream to (presence.adopt explains why). An unreachable board degrades inside the
    # player — an error event and a drained queue — rather than a confusing 404 here.
    presence.adopt()
    found, names = library.match(track)
    if found is None:
        return JSONResponse({"ok": False, "error": "not found", "tracks": names}, status_code=404)
    player.play_now([found])
    await player.publish()
    return {"ok": True, "name": found.name}


@app.post("/api/music/play_all")            # play/shuffle the whole library, directly (no Claude)
async def api_music_play_all(shuffle: bool = Body(False, embed=True)):
    presence.adopt()
    tracks = library.search("", 500)
    if not tracks:
        return JSONResponse({"ok": False, "error": "library empty"}, status_code=404)
    player.play_now(tracks, shuffle=shuffle)
    await player.publish()
    return {"ok": True, "count": len(tracks), "shuffle": shuffle}


@app.post("/api/music/{action}")
async def api_music(action: str):
    """Dashboard music controls — no spoken confirmation (buttons, not voice):
    start | next | previous | pause | resume | stop | shuffle."""
    if action == "start":
        if player.queue and not player.running:
            player.start()
        return {"ok": True, **player.snapshot()}
    action = {"previous": "prev", "skip": "next"}.get(action, action)
    msg = player.signal(action)
    await player.publish()
    await emit("info", msg="♪ " + msg)
    return {"ok": True, "msg": msg, **player.snapshot()}


@app.get("/api/devices")
async def api_devices():
    """List selectable devices: the known WiFi board (default) + any ESP32
    attached over USB. The WiFi board is what the dashboard actually controls."""
    devs = []
    ip, port = board.host, board.port
    # If we're already streaming to the board (music/speech) or in a call, it's
    # definitely online — and its single TCP connection is busy, so a STATUS probe
    # would just queue behind the stream. Skip it and report online, so a page refresh
    # mid-music still auto-connects instead of falling back to the picker.
    if floor.streaming or call.active:
        online = True
    else:
        online = await asyncio.to_thread(board.probe)
    if ip == presence.ip:
        presence.observe(online)         # the picker's probe is a reachability answer too
    devs.append({"id": "wifi:%s" % ip, "name": "ESP32-S3 Audio Board", "kind": "wifi",
                 "addr": "%s : %d" % (ip, port), "ip": ip, "port": port,
                 "online": online, "default": True})
    for p in sorted(set(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/cu.usbserial*")
                        + glob.glob("/dev/cu.wchusbserial*"))):
        devs.append({"id": "usb:%s" % p, "name": "ESP32 (USB serial)", "kind": "usb",
                     "addr": p, "ip": None, "port": None, "online": True, "default": False})
    return {"devices": devs, "active": presence.snapshot()}


@app.post("/api/select")
async def api_select(ip: str = Body(...), port: int = Body(8888)):
    # Selecting a (verified-online) device points control at it and marks it functionally
    # connected, so tools like play_music work even when the one-time spoken greeting is
    # skipped (e.g. a page refresh after a server restart). The greeting stays gated on the
    # client, and there's no probe here — the picker already checked.
    presence.select(ip, port)
    return {"ok": True, "ip": ip, "port": int(port)}


@app.post("/api/connect")
async def api_connect():
    presence.connect()
    await emit("info", msg="🔌 connected")
    async with floor.claim(sess.SPEECH) as lease:      # greeting is speech like any other
        await set_state("speaking")
        try:
            await asyncio.to_thread(board.command, "TONE 880 130")    # quick chime
            await turns.speak(lease, CONNECT_LINE, "bright and welcoming")
        except Exception as e:
            await emit("error", msg="connect: %s" % e)
        await set_state("idle")
    return {"ok": True, "connected": True}


@app.post("/api/disconnect")
async def api_disconnect():
    if call.active:
        await call.end()
    presence.disconnect()
    await emit("info", msg="🔌 disconnecting")
    async with floor.claim(sess.SPEECH) as lease:
        await set_state("speaking")
        try:
            await turns.speak(lease, DISCONNECT_LINE, "soft and calm")
            await asyncio.to_thread(board.command, "TONE 523 150")    # falling chime
        except Exception as e:
            await emit("error", msg="disconnect: %s" % e)
        await set_state("idle")
    return {"ok": True, "connected": False}


@app.post("/api/play_audio")
async def api_play_audio(request: Request):
    """Play an uploaded audio file (mp3/m4a/wav/…) through the board with live
    visualisation. Body is the raw file bytes; ?ext= sets the source extension."""
    ext = safe_ext(request.query_params.get("ext"))
    name = request.query_params.get("name", "audio")
    raw = await request.body()
    if not raw:
        return JSONResponse({"error": "empty body"}, status_code=400)
    if floor.streaming:
        # Half-duplex: music/speech already owns the board. Say so instead of streaming
        # a second source on top of it (both used to convert into the same scratch WAV).
        return JSONResponse({"ok": False, "busy": True,
                             "error": "device is already playing — stop it first"},
                            status_code=503)
    src, final = scratch("upload", ext), scratch("upload_pcm")
    with open(src, "wb") as f:
        f.write(raw)
    await emit("info", msg="♪ playing %s (%d KB)" % (name, len(raw) // 1024))
    async with floor.claim(sess.UPLOAD) as lease:
        await set_state("speaking")
        try:
            await asyncio.to_thread(to_board_wav, src, final)
            await turns.play(lease, final)
        except Exception as e:
            await emit("error", msg="audio: %s" % e)
        finally:
            discard(src, final)
        await set_state("idle")
    return {"ok": True}


@app.post("/api/reset_memory")
async def api_reset_memory():
    brain.forget()
    await emit("info", msg="conversation memory cleared")
    return {"ok": True}


# The entrypoint lives in server/__main__.py (`python -m server`). This module used to
# carry its own uvicorn.run() block as well — two copies of the same launch config that
# could drift apart.
