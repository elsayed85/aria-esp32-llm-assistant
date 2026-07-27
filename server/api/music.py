"""The dashboard's music controls: what's playing, what's available, and transport.

These are buttons, not voice, so nothing here speaks a confirmation — the UI shows the result.
They also bypass the assistant, which is why they call ``presence.adopt()``: the browser's
one-time spoken greeting is not a prerequisite for pressing play.

Route order matters here. ``/api/music/{action}`` is a catch-all, so the named POSTs
(download, play, play_all) are declared before it or they'd be swallowed as "actions".
"""
import asyncio

from fastapi import APIRouter, Body
from fastapi.responses import JSONResponse, Response

LIBRARY_LIMIT = 500
#: the dashboard's transport vocabulary -> the player's
ALIASES = {"previous": "prev", "skip": "next"}


def router(aria):
    bus, library, player, presence = aria.bus, aria.library, aria.player, aria.presence
    api = APIRouter(prefix="/api/music")

    @api.get("")
    async def api_music_state():
        return player.snapshot()

    @api.get("/library")
    async def api_music_library():
        return {"tracks": library.names("", LIBRARY_LIMIT)}

    @api.get("/artwork")
    async def api_music_artwork():
        """Embedded cover art of the current track, or 404 so the UI shows its placeholder."""
        art_of = player.artwork_path()
        if art_of and library.tags.available:
            data, mime = await asyncio.to_thread(library.tags.artwork, art_of)
            if data:
                return Response(content=data, media_type=mime,
                                headers={"Cache-Control": "no-store"})
        return Response(status_code=404)

    @api.post("/download")
    async def api_music_download(query: str = Body(..., embed=True)):
        """Fetch a song into the local library (yt-dlp). Blocking, ~10-30s."""
        if not library.can_download:
            return JSONResponse({"ok": False, "error": "yt-dlp not installed"},
                                status_code=400)
        try:
            path = await asyncio.to_thread(library.download, query)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)[:200]}, status_code=500)
        return {"ok": True, "name": library.display_name(path)}

    @api.post("/play")
    async def api_music_play(track: str = Body(..., embed=True)):
        """Play one track by name, directly. On a miss the catalogue comes back with the 404,
        so the UI can show what there is instead of just failing."""
        presence.adopt()
        found, names = library.match(track)
        if found is None:
            return JSONResponse({"ok": False, "error": "not found", "tracks": names},
                                status_code=404)
        player.play_now([found])
        await player.publish()
        return {"ok": True, "name": found.name}

    @api.post("/play_all")
    async def api_music_play_all(shuffle: bool = Body(False, embed=True)):
        """Play or shuffle the whole library, directly."""
        presence.adopt()
        tracks = library.search("", LIBRARY_LIMIT)
        if not tracks:
            return JSONResponse({"ok": False, "error": "library empty"}, status_code=404)
        player.play_now(tracks, shuffle=shuffle)
        await player.publish()
        return {"ok": True, "count": len(tracks), "shuffle": shuffle}

    @api.post("/{action}")
    async def api_music(action: str):
        """Transport: start | next | previous | pause | resume | stop | shuffle | repeat."""
        if action == "start":
            if player.queue and not player.running:
                player.start()
            return {"ok": True, **player.snapshot()}
        msg = player.signal(ALIASES.get(action, action))
        await player.publish()
        await bus.emit("info", msg="♪ " + msg)
        return {"ok": True, "msg": msg, **player.snapshot()}

    return api
