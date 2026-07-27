"""Read audio tags (title / artist / album / cover art) for the local music library.

Uses mutagen when available and degrades to the filename otherwise, so a missing tag — or
a missing mutagen — never breaks playback. Results are cached by file mtime, since the
library is rescanned on every search and now-playing update.
"""
from pathlib import Path

from server.textutil import pretty

try:
    import mutagen
except Exception:                       # pragma: no cover - optional dependency
    mutagen = None


class TagReader:
    """Tag/artwork reader with an mtime-keyed cache.

    The cache is instance state (it used to be a module-level dict), so tests and
    separate libraries don't share it.
    """

    def __init__(self):
        self._cache = {}

    @property
    def available(self):
        """False when mutagen isn't installed — callers fall back to filenames."""
        return mutagen is not None

    def read(self, path):
        """Return ``{title, artist, album, name, has_art}`` for an audio file."""
        path = str(path)
        mtime = self._mtime(path)
        hit = self._cache.get(path)
        if hit and hit["_mtime"] == mtime:
            return hit
        title, artist, album = self._read_tags(path)
        meta = {"title": title, "artist": artist, "album": album,
                "name": self._compose_name(path, title, artist),
                "has_art": self._has_art(path), "_mtime": mtime}
        self._cache[path] = meta
        return meta

    def name_for(self, path):
        """Human name for a track: 'Artist - Title' from tags, else the tidied filename."""
        return self.read(path)["name"]

    def artwork(self, path):
        """Return ``(bytes, mime)`` of the embedded cover art, or ``(None, None)``."""
        if mutagen is None:
            return None, None
        try:
            f = mutagen.File(path)
            tags = getattr(f, "tags", None)
            if tags:
                for k in tags.keys():                       # ID3 APIC (mp3)
                    if str(k).startswith("APIC"):
                        apic = tags[k]
                        return apic.data, (apic.mime or "image/jpeg")
                if "covr" in tags:                          # MP4 cover (m4a)
                    cover = tags["covr"][0]
                    mime = ("image/png" if getattr(cover, "imageformat", None) == 14
                            else "image/jpeg")
                    return bytes(cover), mime
            pics = getattr(f, "pictures", None)             # FLAC
            if pics:
                return pics[0].data, (pics[0].mime or "image/jpeg")
        except Exception:
            pass
        return None, None

    # ---- internals ----
    @staticmethod
    def _mtime(path):
        try:
            return Path(path).stat().st_mtime
        except OSError:
            return 0

    @staticmethod
    def _first(tags, *keys):
        for k in keys:
            v = tags.get(k)
            if v:
                return str(v[0]) if isinstance(v, list) else str(v)
        return None

    def _read_tags(self, path):
        if mutagen is None:
            return None, None, None
        try:
            ez = mutagen.File(path, easy=True)      # normalises keys across mp3/m4a/flac
            if ez is not None and ez.tags:
                return (self._first(ez.tags, "title"),
                        self._first(ez.tags, "artist", "albumartist"),
                        self._first(ez.tags, "album"))
        except Exception:
            pass
        return None, None, None

    @staticmethod
    def _compose_name(path, title, artist):
        if title and artist:
            return "%s - %s" % (artist, title)
        return title or pretty(Path(path).stem)

    @staticmethod
    def _has_art(path):
        if mutagen is None:
            return False
        try:
            f = mutagen.File(path)
            tags = getattr(f, "tags", None)
            if not tags:
                return False
            if any(str(k).startswith("APIC") for k in tags.keys()):   # ID3 (mp3)
                return True
            if "covr" in tags:                                        # MP4 (m4a)
                return True
            if getattr(f, "pictures", None):                          # FLAC
                return True
        except Exception:
            pass
        return False


__all__ = ["TagReader"]
