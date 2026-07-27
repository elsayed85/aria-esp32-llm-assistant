"""The background music player: a queue with live controls.

The board is half-duplex, so the player takes the device floor around each **streaming
segment** rather than for a whole track. That is what lets pausing free the device: while
paused the floor is released, so the button watcher and telemetry resume and you can talk
to the speaker. Resuming simply waits for the floor again.

Controls (next/prev/pause/resume/stop/shuffle/repeat) arrive as one-shot commands — from
the dashboard buttons, the HTTP API, or the ``music_control`` tool — and are consumed by
the player between chunks.
"""
import asyncio
import random
import subprocess
import time

from server import session as sess
from server.audio.dsp import normalize_pcm, wav_levels, wav_pcm
from server.audio.scratch import discard, scratch

# What a track finished *because of*. Drives the queue decision in the run loop.
ENDED, NEXT, PREV, STOPPED = "end", "next", "prev", "stop"

TRANSPORT = ("next", "prev", "stop", "pause", "resume")
CONFIRMATIONS = {"next": "Skipping ahead.", "prev": "Going back a track.",
                 "stop": "Stopped the music.", "pause": "Paused.", "resume": "Resumed."}


class MusicPlayer:
    """Owns the queue, the now-playing state, and the streaming loop."""

    HISTORY_LIMIT = 50        # tracks kept for 'previous'
    FPS = 30                  # visualiser updates per second
    PROGRESS_EVERY = 0.25     # seconds between now-playing bar updates
    PAUSE_POLL = 0.1

    def __init__(self, board, library, bus, states, floor, in_call=None):
        self.board = board
        self.library = library
        self.bus = bus
        self.states = states
        self.floor = floor
        # A call owns the interaction even between its turns (it is listening), so the
        # player asks before resuming into one. Injected because call state is not ours.
        self._in_call = in_call or (lambda: False)

        self.queue = []           # upcoming [(path, display_name), ...]
        self.current = None       # (path, name) now playing, or None
        self.history = []         # played tracks, for 'previous'
        self.played = []          # everything queued this session, for repeat/loop
        self.paused = False
        self.shuffle = False
        self.repeat = True        # keep music going when the queue empties (radio)
        self.offset = 0           # resume byte offset into the current track's PCM
        self.total = 1            # total PCM bytes (progress denominator)
        self._task = None
        self._cmd = None          # one-shot control the player consumes

    # ---------- queue ----------
    @staticmethod
    def _entry(track):
        """Library Track -> the (path, display name) pair the queue holds."""
        return (str(track.path), track.name)

    def enqueue(self, tracks):
        """Append library tracks to the queue. Returns how many were added.

        Also recorded in ``played`` so repeat/loop can refill the queue when it runs dry.
        """
        items = [self._entry(t) for t in tracks]
        self.queue.extend(items)
        self.played.extend(items)
        return len(items)

    def play_now(self, tracks, shuffle=None):
        """Play these tracks straight away — no AI. Replaces the queue and skips the
        current track if one is playing, else starts the player. Used by the UI browser."""
        items = [self._entry(t) for t in tracks]
        if not items:
            return False
        if shuffle is not None:
            self.shuffle = shuffle
        self.queue[:] = items
        self.played[:] = items
        if self.running:
            self._cmd = "next"        # stop the current track and roll into the new queue
        else:
            self.start()
        return True

    def start(self):
        """Ensure the background player task is running (call from the event loop)."""
        if not self.running:
            self._task = asyncio.create_task(self._run())

    @property
    def running(self):
        return self._task is not None and not self._task.done()

    def _pop(self):
        """Take the next track (random if shuffle), recording the last one in history."""
        if self.current is not None:
            self.history.append(self.current)
            del self.history[:-self.HISTORY_LIMIT]
        if not self.queue:
            return None
        i = random.randrange(len(self.queue)) if self.shuffle else 0
        return self.queue.pop(i)

    def _replenish(self, exclude=None):
        """Keep music going when the queue runs dry (repeat on): loop the session playlist
        if it had more than one track, otherwise pull another library track (radio).

        No-op when repeat is off, so playback then ends naturally. This is what makes it
        feel like a real speaker instead of stopping dead. Returns True if it queued
        something.
        """
        if not self.repeat:
            return False
        before = len(self.queue)
        if len(self.played) > 1:
            self.queue.extend(self.played)     # loop the playlist (shuffle handled at pop)
        else:
            extra = self.library.random_other(exclude=exclude)
            if extra:
                self.queue.append(self._entry(extra))
        return len(self.queue) > before

    # ---------- controls ----------
    def signal(self, action):
        """Queue a one-shot control; return a short spoken-friendly confirmation.

        Shuffle and repeat are settings, so they apply with or without a running player;
        the transport controls need something to control.
        """
        if action == "shuffle":
            self.shuffle = not self.shuffle
            return "Shuffle turned %s." % ("on" if self.shuffle else "off")
        if action == "repeat":
            self.repeat = not self.repeat
            return "Continuous play turned %s." % ("on" if self.repeat else "off")
        if not self.running:
            return "There's no music playing right now."
        if action == "pause" and self.paused:
            return "It's already paused."
        if action == "resume" and not self.paused:
            return "It's already playing."
        if action not in TRANSPORT:
            return "I can skip, go back, pause, resume, stop, shuffle, or toggle continuous play."
        self._cmd = action
        return CONFIRMATIONS[action]

    # ---------- reporting ----------
    def snapshot(self):
        """JSON-able now-playing state, replayed to every reconnecting browser tab."""
        artist = title = None
        art = False
        if self.current and self.library.tags.available:
            try:
                m = self.library.tags.read(self.current[0])
                artist, title, art = m["artist"], m["title"], m["has_art"]
            except Exception:
                pass                      # unreadable tags must not break the media card
        return {"track": self.current[1] if self.current else None,
                "artist": artist, "title": title, "art": bool(art),
                "queue": [n for _, n in self.queue],
                "paused": self.paused, "shuffle": self.shuffle, "repeat": self.repeat,
                "pos": self.offset, "total": self.total}

    async def publish(self):
        await self.bus.emit("nowplaying", **self.snapshot())

    def artwork_path(self):
        """Path of the track whose cover art the dashboard should show, or None."""
        return self.current[0] if self.current else None

    # ---------- the run loop ----------
    async def _run(self):
        """Play through the queue, auto-advancing, until it's empty or stopped."""
        # One cancel token for the whole session: the floor is claimed and released per
        # streaming segment, but a stop must reach us across those gaps.
        lease = sess.Lease(sess.MUSIC)
        try:
            while True:
                nxt = self._pop()
                if nxt is None:
                    break
                self.current = nxt
                path, name = nxt
                loaded = await self._load(path)
                if loaded is None:
                    continue
                pcm, levels = loaded
                self.total = max(1, len(pcm))
                await self.bus.emit("info", msg="♪ playing %s" % name)
                await self.publish()
                outcome = await self._play(lease, pcm, levels)
                if outcome == STOPPED:
                    self.queue.clear()
                    break
                if outcome == PREV:                     # replay the track before this one
                    previous = self.history.pop() if self.history else None
                    self.queue[:0] = ([previous] if previous else []) + [(path, name)]
                elif not self.queue:
                    self._replenish(exclude=path)
        finally:
            self.current = None
            self._task = None
            self.paused = False
            self.offset = 0
            self.total = 1
            self.played.clear()          # fresh session next time playback starts
            await self.publish()
            await self.states.set("idle")

    async def _load(self, path):
        """Decode a track to PCM + its beat envelope, or None if it can't be read.

        The scratch WAV is dropped as soon as both are in memory: playback streams from
        the PCM, so the file only needs to exist for this load.
        """
        wav = scratch("music")
        try:
            await asyncio.to_thread(subprocess.run,
                ["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", path, wav],
                check=True)
            pcm = await asyncio.to_thread(wav_pcm, wav)
            pcm = await asyncio.to_thread(normalize_pcm, pcm)   # even out track loudness
            levels = await asyncio.to_thread(wav_levels, wav, self.FPS, True)
            return pcm, levels
        except Exception as e:
            await self.bus.emit("error", msg="music: %s" % e)
            return None
        finally:
            discard(wav)

    async def _play(self, lease, pcm, levels):
        """Stream one track, honouring pause/resume/next/prev/stop. Returns the outcome."""
        dt = 1.0 / self.FPS
        n = max(1, len(pcm))
        self.offset = 0
        while self.offset < len(pcm):
            reached = await self._stream_segment(lease, pcm, levels, n, dt)
            cmd, self._cmd = self._cmd, None
            if lease.stopped:
                return STOPPED
            if cmd is None:
                # the streamer returned on its own: finished, or the board closed early
                # (on-device K2 barge-in) — stop in the latter case so the user can talk.
                return ENDED if reached >= len(pcm) else STOPPED
            if cmd != "pause":
                return cmd                              # next / prev / stop
            outcome = await self._wait_while_paused(lease)
            if outcome is not None:
                return outcome
        return ENDED

    async def _stream_segment(self, lease, pcm, levels, n, dt):
        """Feed the board from ``self.offset`` until it finishes or a control arrives.

        Claims the floor for the duration, so nothing else drives the device mid-segment.
        Returns the byte offset reached.
        """
        async with self.floor.claim(sess.MUSIC, lease):
            await self.states.set("music")   # its own state, not "speaking" (that's Aria)
            with lease.streaming():
                box = {"off": self.offset, "stop": False}
                play_task = asyncio.create_task(asyncio.to_thread(
                    self.board.stream_pcm, pcm, self.offset,
                    lambda: box["stop"], lambda i: box.__setitem__("off", i)))
                last_progress = 0.0
                while not play_task.done():
                    if self._cmd in TRANSPORT or lease.stopped:
                        box["stop"] = True
                        break
                    # keep the live position visible to snapshot(), so a refreshed tab or
                    # API reader sees the true position rather than a stale 0
                    self.offset = box["off"]
                    i = min(len(levels) - 1, int(box["off"] / n * len(levels)))
                    await self.bus.emit("level", v=round(levels[i], 3))
                    now = time.time()
                    if now - last_progress > self.PROGRESS_EVERY:
                        await self.bus.emit("nowprogress", pos=box["off"], total=len(pcm))
                        last_progress = now
                    await asyncio.sleep(dt)
                await play_task
                self.offset = box["off"]
                await self.bus.emit("level", v=0)
                return box["off"]

    async def _wait_while_paused(self, lease):
        """Hold here while paused. Returns an outcome to propagate, or None to resume.

        The floor was released when the streaming segment exited, so the device is free:
        this is what makes the speaker usable while music is paused.
        """
        self.paused = True
        await self.states.set("idle")
        await self.publish()
        while self.paused and self._cmd is None and not lease.stopped:
            await asyncio.sleep(self.PAUSE_POLL)
        cmd, self._cmd = self._cmd, None
        self.paused = False
        if lease.stopped:
            return STOPPED
        if cmd in ("next", "prev", "stop"):
            return cmd
        # Resuming: don't cut into a live call, which owns the interaction even between its
        # turns. An in-progress reply needs no check — re-claiming the floor waits for it.
        while self._in_call() and not lease.stopped:
            await asyncio.sleep(self.PAUSE_POLL)
        if lease.stopped:
            return STOPPED
        await self.publish()
        return None


__all__ = ["MusicPlayer", "ENDED", "NEXT", "PREV", "STOPPED"]
