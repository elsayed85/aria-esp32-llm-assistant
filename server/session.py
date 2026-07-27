"""Who owns the device right now, and how to stop them.

The board is **half-duplex**: one I2S bus, one TCP connection, so exactly one activity may
drive audio at a time. This module makes that ownership explicit instead of spread across
three module-level booleans (``_dispatching`` / ``_interrupt`` / ``_stop_listen``), which
caused two real bugs:

* several speech paths (typed "say this", the connect/disconnect greetings, uploaded
  audio) never took the turn lock at all, so they fought a live call for the board and
  scrambled the state machine;
* ``_interrupt`` was a single global "stop", so silencing a timer also killed unrelated
  music and speech that had nothing to do with the alert.

A :class:`Lease` is one activity's claim. Cancelling a lease stops **only that activity**,
which is what makes scoped stops possible. Holding the floor is separate from actively
streaming: an assistant turn owns the floor for its whole duration (LLM included) so
nothing can interleave, but it is only *streaming* while audio is really going to the
board — which is what the telemetry poller, the button watcher and the "device is busy"
responses actually care about.
"""
import asyncio
import contextlib

IDLE = "idle"
SPEECH = "speech"       # an assistant reply / greeting / typed say
MUSIC = "music"         # the background music player
ALERT = "alert"         # a timer/alarm announcement
UPLOAD = "upload"       # audio uploaded from the dashboard


class Lease:
    """One activity's claim on the device's audio path.

    ``stopped`` is what the playback loops poll, so a cancel is scoped: cancelling the
    alert lease cannot stop the music lease.
    """

    __slots__ = ("activity", "_cancelled", "_streaming")

    def __init__(self, activity):
        self.activity = activity
        self._cancelled = False
        self._streaming = 0

    def cancel(self):
        """Ask this activity to stop. Playback drains and falls silent."""
        self._cancelled = True

    @property
    def stopped(self):
        return self._cancelled

    @contextlib.contextmanager
    def streaming(self):
        """Mark audio as actively going to the board for the duration of the block.

        Counted rather than boolean, so nested playback (a reply followed by a queued
        multilingual clip, both under one lease) reports correctly.
        """
        self._streaming += 1
        try:
            yield self
        finally:
            self._streaming -= 1

    @property
    def is_streaming(self):
        return self._streaming > 0

    def __repr__(self):
        return "Lease(%s%s%s)" % (self.activity,
                                 ", streaming" if self.is_streaming else "",
                                 ", cancelled" if self._cancelled else "")


class DeviceFloor:
    """The single owner of the device's audio path.

    ``async with floor.claim(SPEECH) as lease:`` serialises against every other activity.
    The lock is created lazily because asyncio primitives bind to the running loop on
    Python 3.9, and this object is built at import time.
    """

    def __init__(self):
        self._lock = None
        self._lease = None

    def _get_lock(self):
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def claim(self, activity, lease=None):
        """Async context manager yielding a :class:`Lease`.

        Pass an existing ``lease`` to keep ONE cancel token across several claims. The
        music player needs this: pausing has to release the floor (so you can talk to the
        device while music is paused) but the player must stay cancellable across that gap.
        """
        return _Claim(self, activity, lease)

    @property
    def lease(self):
        """The active lease, or None."""
        return self._lease

    @property
    def activity(self):
        return self._lease.activity if self._lease is not None else IDLE

    @property
    def busy(self):
        """True while any activity holds the floor (including LLM thinking time)."""
        return self._lease is not None

    @property
    def streaming(self):
        """True only while audio is actually being fed to the board.

        This is the question "is the device mid-playback?" — used to pause telemetry, stand
        the button watcher down, and answer 503 on the direct board controls.
        """
        return self._lease is not None and self._lease.is_streaming

    def cancel(self, activity=None):
        """Cancel the current lease, optionally only if it belongs to ``activity``.

        Returns True if something was cancelled. Passing an activity is what keeps a stop
        scoped: ``cancel(ALERT)`` silences a ringing timer and leaves music alone.
        """
        lease = self._lease
        if lease is None:
            return False
        if activity is not None and lease.activity != activity:
            return False
        lease.cancel()
        return True


class _Claim:
    """The async context manager returned by :meth:`DeviceFloor.claim`."""

    def __init__(self, floor, activity, lease=None):
        self._floor = floor
        self._activity = activity
        self._lease = lease

    async def __aenter__(self):
        await self._floor._get_lock().acquire()
        if self._lease is None:
            self._lease = Lease(self._activity)
        self._floor._lease = self._lease
        return self._lease

    async def __aexit__(self, *exc):
        self._floor._lease = None
        self._floor._get_lock().release()
        return False


class ListenGate:
    """Ends the current listening turn early.

    Separate from the floor: "stop listening" (the orb tapped again, or a hang-up) is a
    different question from "stop playing". Reset at the start of every listen.
    """

    def __init__(self):
        self._stop = False

    def reset(self):
        self._stop = False

    def stop(self):
        self._stop = True

    @property
    def stopped(self):
        return self._stop


__all__ = ["DeviceFloor", "Lease", "ListenGate",
           "IDLE", "SPEECH", "MUSIC", "ALERT", "UPLOAD"]
