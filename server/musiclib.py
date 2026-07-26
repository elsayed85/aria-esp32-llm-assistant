"""Local music library — scan music/ + assets/, fuzzy-search, resolve a spoken name to
a file, and (optionally) download new tracks via yt-dlp.

Self-contained (no app runtime state), so it's easy to test in isolation. The filename
(minus extension) is the song name, or the ID3/MP4 tags via music_meta when available.
"""
import re
from pathlib import Path

from server.paths import ROOT

try:
    from server import music_meta   # ID3/MP4 tag + cover-art reader
except Exception:
    music_meta = None

try:
    import yt_dlp                    # optional: download songs into the library
except Exception:
    yt_dlp = None

MUSIC_DIRS = [ROOT / "music", ROOT / "assets"]
MUSIC_EXTS = {".mp3", ".m4a", ".aac", ".wav", ".aiff", ".aif", ".caf", ".mp4"}


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _pretty(stem):
    return re.sub(r"\s+", " ", re.sub(r"[_\-]+", " ", stem)).strip()


def _display_name(p):
    """Human name for a track: 'Artist - Title' from tags, else the tidied filename."""
    if music_meta is not None:
        try:
            return music_meta.name_for(p)
        except Exception:
            pass
    return _pretty(p.stem)


def _track_index():
    """[(Path, display_name, search_blob)] over music/ then assets/, deduped by stem.
    search_blob folds in filename + tag artist/title/album so search matches either."""
    seen, out = set(), []
    for d in MUSIC_DIRS:
        if d.exists():
            for p in sorted(d.iterdir()):
                if p.suffix.lower() in MUSIC_EXTS:
                    key = _norm(p.stem)
                    if key in seen:
                        continue
                    seen.add(key)
                    name, blob = _pretty(p.stem), p.stem
                    if music_meta is not None:
                        try:
                            m = music_meta.read(p)
                            name = m["name"]
                            blob = " ".join(x for x in (p.stem, m["artist"], m["title"], m["album"]) if x)
                        except Exception:
                            pass
                    out.append((p, name, _norm(blob)))
    return out


def _music_catalog():
    """Truthy iff there's any music (kept for the 'is the library empty?' checks)."""
    return {blob: p for p, _, blob in _track_index()}


def _score(q, qsq, qt, blob):
    s = 0
    if q == blob:                    s = 100      # exact
    elif blob.startswith(q):         s = 90       # prefix
    elif q in blob:                  s = 75       # substring
    elif qsq and (qsq in blob.replace(" ", "") or blob.replace(" ", "") in qsq):  s = 60
    return s + 12 * len(qt & set(blob.split()))   # + shared words


def _match_track(query):
    """Resolve a spoken song name to a file. Returns (Path|None, [display names])."""
    idx = _track_index()
    names = [n for _, n, _ in idx]
    if not idx:
        return None, names
    q = _norm(query)
    if not q:                                     # no name -> just play the first track
        return idx[0][0], names
    best, score = None, 0
    for p, _, blob in idx:
        s = _score(q, q.replace(" ", ""), set(q.split()), blob)
        if s > score:
            best, score = p, s
    return (best if score else None), names


def _search_tracks(query, limit=15):
    """Ranked search over the local library; returns [(Path, display_name)], best first.
    An empty query lists the whole library alphabetically."""
    idx = _track_index()
    if not idx:
        return []
    q = _norm(query)
    if not q:
        return [(p, n) for p, n, _ in sorted(idx, key=lambda t: t[1].lower())][:limit]
    qsq, qt = q.replace(" ", ""), set(q.split())
    scored = [(_score(q, qsq, qt, blob), p, n) for p, n, blob in idx]
    scored = [t for t in scored if t[0] > 0]
    scored.sort(key=lambda t: (-t[0], t[2].lower()))
    return [(p, n) for _, p, n in scored[:limit]]


def _search_music(query, limit=15):
    """Display names only (for the search tool + 'available tracks' messages)."""
    return [name for _, name in _search_tracks(query, limit)]


def _download_song(query):
    """Fetch the best audio match for `query` into music/ via yt-dlp and return its Path.
    Prefers m4a/mp4 so afconvert can decode it without ffmpeg. Blocking — call off-loop.

    NOTE: YouTube's anti-bot may reject anonymous requests ("page needs to be reloaded" /
    "requested format is not available"). Drop a Netscape cookies export at music/cookies.txt
    (from a logged-in browser) to get past it — we pick it up automatically."""
    outdir = ROOT / "music"
    outdir.mkdir(exist_ok=True)
    opts = {
        "format": "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best",
        "outtmpl": str(outdir / "%(title)s.%(ext)s"),
        "noplaylist": True,
        "default_search": "ytsearch1",
        "quiet": True,
        "no_warnings": True,
        "postprocessors": [],            # no ffmpeg on this box — take the container as-is
        "extractor_args": {"youtube": {"player_client": ["ios", "android", "web"]}},
    }
    cookies = outdir / "cookies.txt"
    if cookies.exists():
        opts["cookiefile"] = str(cookies)
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(query, download=True)
        if info.get("entries"):
            info = info["entries"][0]
        return Path(ydl.prepare_filename(info))
