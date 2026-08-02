"""The music tools: search the local library, play a track or a playlist, transport
control, and download something new.

These are the tools with two failure modes worth telling the user apart: the library has
nothing matching (local, always answerable) and the speaker isn't there to play it (needs
:class:`~server.device.presence.DevicePresence`). Searching therefore works with no device
at all, while playing says so plainly — the alternative is Claude promising music to a board
that vanished.

Queueing is deliberate: a tool returns as soon as the queue is set, and
:meth:`~server.brain.turn.TurnRunner.respond` starts playback after the spoken reply, so
"play X" is confirmed out loud before the music takes over the speaker.
"""
from .base import Tool, tool_schema
from .device import NO_DEVICE

NO_MUSIC = "There's no music on the device yet — drop audio files into the music folder."
NO_DOWNLOADS = ("Downloading isn't set up on this device — I can only play songs already "
                "in the library.")


class MusicTool(Tool):
    """Base for the five music tools — they differ in collaborators, not in how they show."""

    family = "music"


class SearchMusicLibraryTool(MusicTool):
    name = "search_music_library"
    schema = tool_schema(
        "search_music_library",
        "Search the speaker's local music library and list what's available. Give a "
        "`query` — a song title, artist, or any keyword; partial and misspelled is fine — "
        "to find matching songs, or omit it to list the whole library. Returns the exact "
        "song names, which you then pass to play_music. Use this whenever the user asks "
        "what music or songs are available, or before playing when you're not sure the "
        "requested song is on the device.",
        {"query": {"type": "string",
                   "description": "Title, artist, or keyword to search. Optional — omit "
                                  "to list all songs."}})

    def __init__(self, library):
        self.library = library

    def preview(self, inp):
        query = (inp.get("query") or "").strip()
        return "Searching your music for “%s”" % query if query \
            else "Looking through your music"

    def run(self, inp):
        if self.library.is_empty():
            return NO_MUSIC
        hits = self.library.names(inp.get("query", ""))
        if not hits:
            return ("No songs match that. Available on the device: "
                    + ", ".join(self.library.names()) + ".")
        return "Found %d song(s): %s." % (len(hits), ", ".join(hits))


class PlayMusicTool(MusicTool):
    name = "play_music"
    schema = tool_schema(
        "play_music",
        "Play one specific song from the speaker's local music library. Pass the song name "
        "in `track` (matched loosely against titles/filenames); omit `track` to just play "
        "something. If you're not sure the song is on the device, call "
        "search_music_library first to get exact names. The device plays one thing at a "
        "time; if it's busy or offline you'll be told. On a miss you get the list of "
        "available tracks, so you can offer those instead.",
        {"track": {"type": "string", "description": "Song name to play (optional)."}})

    def __init__(self, library, player, presence):
        self.library = library
        self.player = player
        self.presence = presence

    def preview(self, inp):
        track = (inp.get("track") or "").strip()
        return "Queueing %s" % track if track else "Picking something to play"

    def run(self, inp):
        if not self.presence.available:
            return NO_DEVICE
        track, names = self.library.match(inp.get("track", ""))
        if not names:
            return NO_MUSIC
        if track is None:
            return "I couldn't find that song. Available tracks: " + ", ".join(names) + "."
        self.player.enqueue([track])
        if self.player.running:
            return "Added %s to the queue." % track.name
        return "Playing %s now." % track.name


class PlayPlaylistTool(MusicTool):
    name = "play_playlist"
    schema = tool_schema(
        "play_playlist",
        "Queue several songs from the local library and play them back to back. Use for "
        "'play all my music', 'shuffle everything', or 'play everything by <artist>'. "
        "`filter` is an artist or keyword to pick songs (omit for the whole library); set "
        "`shuffle` true for random order. Adds to the current queue if music is playing.",
        {"filter": {"type": "string",
                    "description": "Artist or keyword to select songs. Optional — omit "
                                   "for all."},
         "shuffle": {"type": "boolean", "description": "Play in random order."}})

    MAX_TRACKS = 500

    def __init__(self, library, player, presence):
        self.library = library
        self.player = player
        self.presence = presence

    def preview(self, inp):
        what = (inp.get("filter") or "").strip() or "everything"
        return "Queueing %s%s" % (what, " on shuffle" if inp.get("shuffle") else "")

    def run(self, inp):
        if not self.presence.available:
            return NO_DEVICE
        tracks = self.library.search(inp.get("filter", ""), limit=self.MAX_TRACKS)
        if not tracks:
            return ("I couldn't find any songs for that. The library has: "
                    + ", ".join(self.library.names()) + ".")
        shuffle = bool(inp.get("shuffle"))
        self.player.shuffle = shuffle
        self.player.enqueue(tracks)
        return "Queued %d songs%s; starting now." % (len(tracks),
                                                    " on shuffle" if shuffle else "")


class MusicControlTool(MusicTool):
    name = "music_control"
    schema = tool_schema(
        "music_control",
        "Control music already playing on the speaker: skip to the next track, go to the "
        "previous one, pause, resume, stop it entirely, toggle shuffle, or toggle 'repeat' "
        "(continuous play — keep music going vs. stop after the queue). Use for 'next', "
        "'skip', 'pause the music', 'resume', 'stop', 'shuffle', or 'keep playing'/'stop "
        "after this'.",
        {"action": {"type": "string",
                    "enum": ["next", "previous", "pause", "resume", "stop", "shuffle",
                             "repeat"]}},
        required=["action"])

    #: the tool's spoken vocabulary -> the player's internal actions
    ALIASES = {"previous": "prev", "skip": "next"}

    def __init__(self, player):
        self.player = player

    #: the transport actions, said the way a person would
    PHRASES = {"next": "Skipping to the next track", "previous": "Going back a track",
               "pause": "Pausing the music", "resume": "Resuming the music",
               "stop": "Stopping the music", "shuffle": "Toggling shuffle",
               "repeat": "Toggling continuous play"}

    def preview(self, inp):
        return self.PHRASES.get((inp.get("action") or "").strip(), "Controlling the music")

    def run(self, inp):
        action = inp.get("action", "")
        return self.player.signal(self.ALIASES.get(action, action))


class AddToLibraryTool(MusicTool):
    name = "add_to_library"
    schema = tool_schema(
        "add_to_library",
        "Download a song from the internet into the device's local music library so it can "
        "be played. Give the title and artist in `query`. Use this when the user asks to "
        "add or download a song that search_music_library couldn't find. It takes a few "
        "seconds; once done, play it with play_music.",
        {"query": {"type": "string",
                   "description": "Song and artist to fetch, e.g. 'Amr Diab Tamally "
                                  "Maak'."}},
        required=["query"])

    offline_msg = NO_DOWNLOADS

    def __init__(self, library):
        self.library = library

    def preview(self, inp):
        # This is the one music tool that takes tens of seconds, so the caption saying what
        # it's fetching is the difference between "downloading X" and an orb that just sits.
        query = (inp.get("query") or "").strip()
        return "Downloading %s" % query if query else "Downloading a song"

    def available(self):
        """Needs yt-dlp. Without it the tool isn't offered, so Claude doesn't promise a
        download it can't do."""
        return self.library.can_download

    def run(self, inp):
        q = (inp.get("query", "") or "").strip()
        if not q:
            return "Which song should I add? Give me the title and artist."
        try:
            # Blocking, ~10-30s: we're on the tool worker thread, and the user is waiting
            # for the reply, which is why the description warns the model it takes a moment.
            path = self.library.download(q)
        except Exception as e:
            return "I couldn't download that one: %s" % str(e)[:160]
        nm = self.library.display_name(path)
        return "Added %s to the library — say 'play %s' to hear it." % (nm, nm)


def music_tools(library, player, presence):
    """Every music tool, ready to register."""
    return [SearchMusicLibraryTool(library),
            PlayMusicTool(library, player, presence),
            PlayPlaylistTool(library, player, presence),
            MusicControlTool(player),
            AddToLibraryTool(library)]


__all__ = ["MusicTool", "SearchMusicLibraryTool", "PlayMusicTool", "PlayPlaylistTool",
           "MusicControlTool", "AddToLibraryTool", "music_tools",
           "NO_MUSIC", "NO_DOWNLOADS"]
