"""Choosing a device, and the greetings that bookend a session.

The picker lists the known WiFi board plus any ESP32 on USB. Only the WiFi board is actually
driven — the USB entries are there because seeing your board enumerate is how you tell a
flashing problem from a network problem.

Connecting and disconnecting are spoken, so they claim the device floor like any other speech
path (B5), and they're the one place ``presence`` intent is set by hand rather than learned.
"""
import asyncio
import glob

from fastapi import APIRouter, Body

from server import session as sess

USB_GLOBS = ("/dev/cu.usbmodem*", "/dev/cu.usbserial*", "/dev/cu.wchusbserial*")
BOARD_NAME = "ESP32-S3 Audio Board"
CONNECT_CHIME = "TONE 880 130"      # quick rising chime
DISCONNECT_CHIME = "TONE 523 150"   # falling chime


def router(aria):
    bus, states, floor = aria.bus, aria.states, aria.floor
    board, presence, call, turns = aria.board, aria.presence, aria.call, aria.turns
    voice = aria.cfg.server.voice
    api = APIRouter()

    @api.get("/api/devices")
    async def api_devices():
        ip, port = board.host, board.port
        # Already streaming or in a call means it's definitely online — and its single TCP
        # connection is busy, so a probe would queue behind the audio. Skipping it is what
        # lets a page refresh mid-music re-connect instead of falling back to the picker.
        if floor.streaming or call.active:
            online = True
        else:
            online = await asyncio.to_thread(board.probe)
        if ip == presence.ip:
            presence.observe(online)      # the picker's probe is a reachability answer too
        devices = [{"id": "wifi:%s" % ip, "name": BOARD_NAME, "kind": "wifi",
                    "addr": "%s : %d" % (ip, port), "ip": ip, "port": port,
                    "online": online, "default": True}]
        for path in sorted(set().union(*(glob.glob(p) for p in USB_GLOBS))):
            devices.append({"id": "usb:%s" % path, "name": "ESP32 (USB serial)",
                            "kind": "usb", "addr": path, "ip": None, "port": None,
                            "online": True, "default": False})
        return {"devices": devices, "active": presence.snapshot()}

    @api.post("/api/select")
    async def api_select(ip: str = Body(...), port: int = Body(8888)):
        """Point control at a board. No probe — the picker already checked, and probing again
        is what made connecting feel slow."""
        presence.select(ip, port)
        return {"ok": True, "ip": ip, "port": int(port)}

    @api.post("/api/connect")
    async def api_connect():
        """Adopt the device and say hello."""
        presence.connect()
        await bus.emit("info", msg="🔌 connected")
        async with floor.claim(sess.SPEECH) as lease:
            await states.set("speaking")
            try:
                await asyncio.to_thread(board.command, CONNECT_CHIME)
                await turns.speak(lease, voice.connect_line, "bright and welcoming")
            except Exception as e:
                await bus.emit("error", msg="connect: %s" % e)
            await states.set("idle")
        return {"ok": True, "connected": True}

    @api.post("/api/disconnect")
    async def api_disconnect():
        """Say goodbye and stand down. Ends a live call first, so its teardown runs."""
        if call.active:
            await call.end()
        presence.disconnect()
        await bus.emit("info", msg="🔌 disconnecting")
        async with floor.claim(sess.SPEECH) as lease:
            await states.set("speaking")
            try:
                await turns.speak(lease, voice.disconnect_line, "soft and calm")
                await asyncio.to_thread(board.command, DISCONNECT_CHIME)
            except Exception as e:
                await bus.emit("error", msg="disconnect: %s" % e)
            await states.set("idle")
        return {"ok": True, "connected": False}

    return api
