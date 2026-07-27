"""The local music library: scan, fuzzy-search, resolve a spoken name to a file, and
optionally download new tracks.

Self-contained (filesystem + tags only, no app runtime state), so it is easy to test in
isolation. A track's name comes from its ID3/MP4 tags when readable, else the tidied
filename.
"""
from pathlib import Path

from server.paths import ASSETS_DIR, MUSIC_DIR
from server.textutil import norm, pretty

from .tags import TagReader

try:
    import yt_dlp                    # optional: download songs into the library
except Exception:
    yt_dlp = None

MUSIC_EXTS = frozenset({".mp3", ".m4a", ".aac", ".wav", ".aiff", ".aif", ".caf", ".mp4"})

# Match scores, highest wins. Deliberately coarse: spoken song titles arrive misheard and
# partial, so a shared-word bonus matters more than precise ranking between tiers.
SCORE_EXACT, SCORE_PREFIX, SCORE_SUBSTRING, SCORE_SQUASHED = 100, 90, 75, 60
SCORE_PER_SHARED_WORD = 12


class Track:
    """One library entry: where it lives, what to call it, and what to match against."""

    __slots__ = ("path", "name", "blob")

    def __init__(self, path, name, blob):
        self.path = path
        self.name = name
        self.blob = blob        # normalised filename + tags, the haystack for search

    def __repr__(self):
        return "Track(%r)" % self.name


class MusicLibrary:
    """Searchable view over the music directories.

    Scans on demand rather than caching an index, so dropping a file into ``music/`` is
    picked up immediately with no restart. `TagReader` caches the expensive part (tag
    reads) by mtime, which is what keeps repeated scans cheap.
    """

    def __init__(self, dirs=None, tags=None, exts=MUSIC_EXTS):
        self.dirs = list(dirs) if dirs is not None else [MUSIC_DIR, ASSETS_DIR]
        self.tags = tags if tags is not None else TagReader()
        self.exts = exts

    # ---- scanning ----
    def tracks(self):
        """Every track across the configured dirs, deduped by normalised filename stem."""
        seen, out = set(), []
        for d in self.dirs:
            if not d.exists():
                continue
            for p in sorted(d.iterdir()):
                if p.suffix.lower() not in self.exts:
                    continue
                key = norm(p.stem)
                if key in seen:
                    continue
                seen.add(key)
                out.append(self._describe(p))
        return out

    def _describe(self, path):
        """Build a Track, folding filename + tags into one searchable blob so a query
        matches either the file's name or its metadata."""
        name, blob = pretty(path.stem), path.stem
        if self.tags.available:
            try:
                m = self.tags.read(path)
                name = m["name"]
                blob = " ".join(x for x in (path.stem, m["artist"], m["title"], m["album"]) if x)
            except Exception:
                pass                       # unreadable tags: filename is good enough
        return Track(path, name, norm(blob))

    def is_empty(self):
        return not self.tracks()

    def display_name(self, path):
        """Human name for a path, whether or not it is currently in the index."""
        if self.tags.available:
            try:
                return self.tags.name_for(path)
            except Exception:
                pass
        return pretty(Path(path).stem)

    # ---- searching ----
    @staticmethod
    def score(query, track_blob):
        """How well ``query`` (already normalised) matches a track blob. 0 = no match."""
        squashed = query.replace(" ", "")
        words = set(query.split())
        s = 0
        if query == track_blob:
            s = SCORE_EXACT
        elif track_blob.startswith(query):
            s = SCORE_PREFIX
        elif query in track_blob:
            s = SCORE_SUBSTRING
        elif squashed and (squashed in track_blob.replace(" ", "")
                           or track_blob.replace(" ", "") in squashed):
            s = SCORE_SQUASHED
        return s + SCORE_PER_SHARED_WORD * len(words & set(track_blob.split()))

    def search(self, query, limit=15):
        """Ranked search; returns ``[Track]`` best first. An empty query lists the whole
        library alphabetically."""
        idx = self.tracks()
        if not idx:
            return []
        q = norm(query)
        if not q:
            return sorted(idx, key=lambda t: t.name.lower())[:limit]
        scored = [(self.score(q, t.blob), t) for t in idx]
        scored = [(s, t) for s, t in scored if s > 0]
        scored.sort(key=lambda st: (-st[0], st[1].name.lower()))
        return [t for _, t in scored[:limit]]

    def names(self, query="", limit=15):
        """Display names only — for the search tool and 'available tracks' messages."""
        return [t.name for t in self.search(query, limit)]

    def match(self, query):
        """Resolve one spoken song name to a track.

        Returns ``(Track|None, [all display names])``: the names come back either way so
        a miss can offer the catalogue instead of a dead end.
        """
        idx = self.tracks()
        names = [t.name for t in idx]
        if not idx:
            return None, names
        q = norm(query)
        if not q:                                 # no name given -> just play something
            return idx[0], names
        best, best_score = None, 0
        for t in idx:
            s = self.score(q, t.blob)
            if s > best_score:
                best, best_score = t, s
        return (best if best_score else None), names

    def random_other(self, exclude=None, rng=None):
        """A random track other than ``exclude`` (a path) — the 'radio' refill."""
        import random
        pool = [t for t in self.tracks() if str(t.path) != str(exclude)]
        return (rng or random).choice(pool) if pool else None

    # ---- downloading ----
    @property
    def can_download(self):
        return yt_dlp is not None

    def download(self, query):
        """Fetch the best audio match for ``query`` into the music dir; return its Path.

        Prefers m4a/mp4 so afconvert can decode it without ffmpeg. Blocking — call
        off-loop.

        NOTE: YouTube's anti-bot may reject anonymous requests ("page needs to be
        reloaded" / "requested format is not available"). Drop a Netscape cookies export
        at ``music/cookies.txt`` (from a logged-in browser) to get past it — it is picked
        up automatically.
        """
        if yt_dlp is None:
            raise RuntimeError("yt-dlp is not installed")
        outdir = self.dirs[0]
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


__all__ = ["MusicLibrary", "Track", "MUSIC_EXTS"]
