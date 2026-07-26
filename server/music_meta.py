"""Read audio tags (title / artist / album / cover art) for the local music library.

Uses mutagen when available and degrades gracefully to the filename otherwise, so a
missing tag — or a missing mutagen — never breaks playback. Results are cached by
file mtime, so scanning the library repeatedly (every search/now-playing) is cheap.
"""
import re
from pathlib import Path

try:
    import mutagen
except Exception:                       # pragma: no cover - optional dependency
    mutagen = None

_cache = {}                             # path -> meta dict (keyed with _mtime for invalidation)


def _pretty(stem):
    return re.sub(r"\s+", " ", re.sub(r"[_\-]+", " ", stem)).strip()


def _first(tags, *keys):
    for k in keys:
        v = tags.get(k)
        if v:
            return str(v[0]) if isinstance(v, list) else str(v)
    return None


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


def read(path):
    """Return {title, artist, album, name, has_art} for an audio file (cached by mtime)."""
    path = str(path)
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        mtime = 0
    hit = _cache.get(path)
    if hit and hit["_mtime"] == mtime:
        return hit
    stem = Path(path).stem
    title = artist = album = None
    if mutagen is not None:
        try:
            ez = mutagen.File(path, easy=True)          # normalizes keys across mp3/m4a/flac
            if ez is not None and ez.tags:
                title = _first(ez.tags, "title")
                artist = _first(ez.tags, "artist", "albumartist")
                album = _first(ez.tags, "album")
        except Exception:
            pass
    if title and artist:
        name = "%s - %s" % (artist, title)
    elif title:
        name = title
    else:
        name = _pretty(stem)
    meta = {"title": title, "artist": artist, "album": album,
            "name": name, "has_art": _has_art(path), "_mtime": mtime}
    _cache[path] = meta
    return meta


def name_for(path):
    return read(path)["name"]


def artwork(path):
    """Return (bytes, mime) of the embedded cover art, or (None, None)."""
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
                mime = "image/png" if getattr(cover, "imageformat", None) == 14 else "image/jpeg"
                return bytes(cover), mime
        pics = getattr(f, "pictures", None)             # FLAC
        if pics:
            return pics[0].data, (pics[0].mime or "image/jpeg")
    except Exception:
        pass
    return None, None


if __name__ == "__main__":
    import sys
    for p in sys.argv[1:]:
        m = read(p)
        art, mime = artwork(p)
        print(p, "->", {k: v for k, v in m.items() if k != "_mtime"},
              "art=%s" % (len(art) if art else 0), mime or "")
