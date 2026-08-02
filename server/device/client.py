"""Serialized TCP access to the ESP32 board's voice/control server.

The board is **single-connection**: it accepts one socket at a time and is turn-based, so
every transaction here holds one lock. All calls are blocking — the app runs them on a
worker thread (``asyncio.to_thread``).
"""
import socket
import threading
import time

from server.audio.dsp import wav_pcm

DEFAULT_TIMEOUT = 20          # seconds; bounds a wedged board instead of hanging forever
# One control command is a handful of round trips and a little I2C: measured at 50-150ms on a
# healthy link. The generous timeout is deliberately NOT used here, because the failure mode on
# this device is a **lost reply**, not a slow one.
#
# Measured with a minimal echo server on the board, bypassing the firmware entirely: the board
# reported sending every reply ("sent 41 of 41") while the Mac received nothing for some of
# them. Each reply is one small TCP segment and the board closes immediately after writing it,
# so a segment lost on the air is never retransmitted — the caller just waits. On a 2.4GHz link
# with both APs on the same channel, that happens regularly.
#
# So: a short attempt and a couple of extra tries. A lost reply costs ~1.5s and the retry
# almost always lands, instead of one 6s wait ending in a reported failure.
COMMAND_TIMEOUT = 1.5
COMMAND_TRIES = 3
PROBE_TIMEOUT = 3.0
PROBE_TRIES = 2               # weak-signal boards can miss the first connect (ARP warmup)
CHUNK = 8192                  # audio bytes per send; small enough to stop playback promptly
RETRY_PAUSE = 0.25            # let the board finish closing the previous socket
REPLY_LIMIT = 8192            # a control reply is a short JSON line; anything more is wrong
# How long a command may wait for its turn on the wire. The board takes one connection at a
# time and the button watcher polls it every 0.25-0.8s, so a dashboard read almost always has
# to wait for *something* — it just mustn't wait for a 15-second recording. Long enough to
# queue behind a poll, short enough that "busy" is the truth and not a 20-second silence.
LOCK_WAIT = 2.0


class BoardBusy(OSError):
    """The wire was held by a longer operation (a recording, a track) and didn't free up.

    Distinct from a timeout or a refused connection: the board is fine, it's just occupied, and
    the caller should say so rather than report a failure.
    """


class BoardClient:
    """One board, one lock.

    The lock is the whole point: the telemetry poller, the button watcher, the music
    player, the recorder and every tool all reach for the same single-connection device.
    Anything that needs to drive the raw socket itself (the mic reader) takes
    :meth:`session` so it holds the same lock rather than opening a second connection.
    """

    def __init__(self, host, port, fs, timeout=DEFAULT_TIMEOUT):
        self.host = host
        self.port = int(port)
        self.fs = fs                      # board mic/speaker sample rate (16 kHz)
        self.timeout = timeout
        self._lock = threading.Lock()

    def set_target(self, host, port=8888):
        """Point control at a different board, used by the device picker."""
        self.host, self.port = host, int(port)

    @property
    def target(self):
        return self.host, self.port

    @property
    def busy(self):
        """Is a transaction in flight right now?

        The one honest answer to "can I talk to the device this instant?", and it covers every
        long operation — recording, playback, a streamed track — without each one having to
        remember to announce itself. The dashboard's telemetry routes ask this so they can say
        "busy" immediately instead of queueing behind a 15-second recording and then reporting
        a timeout, which is what they used to do.
        """
        return self._lock.locked()

    # ---- connection ----
    def _connect(self, timeout=None):
        s = socket.create_connection((self.host, self.port),
                                     timeout=timeout or self.timeout)
        try:
            # Replies are a few dozen bytes; Nagle would sit on them waiting for more.
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        return s

    def session(self, timeout=None):
        """Context manager holding the lock and yielding a connected socket.

        For callers that stream the protocol themselves (the Gemini mic reader). They used
        to import the module's private lock and connect helper directly.
        """
        return _Session(self, timeout)

    # ---- text commands ----
    def command(self, line, timeout=COMMAND_TIMEOUT, tries=COMMAND_TRIES, wait=LOCK_WAIT):
        """Send one control command, return its single-line reply.

        Retries once by default: the board serves a single connection, so a command issued
        while a recording or a track is finishing waits in the backlog and can time out
        through no fault of its own. The retried commands are all either idempotent
        (STATUS/STATE/VOL/MOOD…) or already lost if the first attempt failed — a BTNGET whose
        reply never arrived has consumed that press either way.
        """
        last = None
        for attempt in range(tries):
            try:
                return self._command_once(line, timeout, wait)
            except BoardBusy:
                raise                          # occupied, not broken: don't burn a retry on it
            except OSError as e:               # timeout, refused, reset — all worth one retry
                last = e
                if attempt + 1 < tries:
                    time.sleep(RETRY_PAUSE)
        raise last

    def _command_once(self, line, timeout, wait=LOCK_WAIT):
        """One attempt, bounded twice over: by a deadline and by a reply size.

        The socket timeout alone was not enough. It applies per ``recv``, so a peer that keeps
        dribbling bytes without ever sending a newline resets it forever — and this loop then
        never returns, holding the lock and making every later access report a busy device.
        That is exactly how a desynced board (audio still streaming from an interrupted REC
        into a socket we're reading a text reply on) wedged the whole server.
        """
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=wait):
            raise BoardBusy("device busy: no turn on the wire within %.1fs" % wait)
        try:
            s = self._connect(timeout=timeout)
            try:
                s.sendall((line + "\n").encode())
                data = b""
                while b"\n" not in data:
                    if time.monotonic() > deadline:
                        raise socket.timeout("no reply to %r within %.1fs" % (line, timeout))
                    if len(data) > REPLY_LIMIT:
                        raise OSError("%r answered %d bytes with no line ending"
                                      % (line, len(data)))
                    s.settimeout(max(0.05, deadline - time.monotonic()))
                    b = s.recv(256)
                    if not b:
                        break
                    data += b
            finally:
                s.close()
        finally:
            self._lock.release()
        return data.decode(errors="replace").strip()

    def probe(self, timeout=PROBE_TIMEOUT, tries=PROBE_TRIES, wait=LOCK_WAIT):
        """Is the board reachable? Retries once, because a board on a WiFi extender can
        miss the first TCP connect (ARP warmup) and look falsely offline.

        Takes the same lock as everything else: this used to open its own socket outside
        the lock, so a device listing could collide with a live transaction and make an
        unrelated command time out on a device that only accepts one connection.

        A wire it can't get answers **True** without touching the board, and the wait for it is
        bounded like every other caller's. Something already mid-transaction is the strongest
        evidence of reachability there is — whereas blocking on the lock unbounded, which is
        what this did, meant a probe issued during a 15-second recording waited out the whole
        recording and then reported the board *offline*. That is a listening turn making the
        picker say "Device offline", and a page refreshed mid-turn dropping back to it.
        """
        for attempt in range(tries):
            if not self._lock.acquire(timeout=wait):
                return True
            try:
                s = self._connect(timeout=timeout)
                try:
                    s.sendall(b"STATUS\n")
                    s.recv(64)
                    return True
                finally:
                    s.close()
            except Exception:
                pass
            finally:
                self._lock.release()
            if attempt + 1 < tries:
                time.sleep(RETRY_PAUSE)     # let the board finish closing the last socket
        return False

    # ---- playback ----
    def play_wav(self, path, should_stop=None):
        """Stream a WAV's PCM to the board speaker, returning the byte count sent.

        Chunked so playback can be interrupted (hang-up / barge-in). TCP flow-control
        paces the send to roughly real time, so when ``should_stop()`` goes true we stop
        feeding and the board drains its ~1.25 s buffer and falls silent.
        """
        return self.stream_pcm(wav_pcm(path), should_stop=should_stop)

    def stream_pcm(self, pcm, start=0, should_stop=None, on_offset=None, chunk=CHUNK):
        """Stream raw 16 kHz mono 16-bit PCM from byte ``start``; return the offset reached.

        Takes bytes and an offset rather than a file, so the music player can pause and
        resume from where it left off. ``on_offset(i)`` reports progress for the
        now-playing bar.
        """
        mv = memoryview(pcm)
        n = len(mv)
        i = max(0, min(start, n))
        with self._lock:
            s = self._connect()
            try:
                s.sendall(b"PLAY\n")
                while i < n:
                    if should_stop and should_stop():
                        break
                    j = min(i + chunk, n)
                    try:
                        s.sendall(mv[i:j])
                    except OSError:
                        break     # board closed first (on-device barge-in) — not an error
                    i = j
                    if on_offset:
                        on_offset(i)
            finally:
                s.close()
        return i


class _Session:
    """Lock-holding raw socket, yielded by :meth:`BoardClient.session`."""

    def __init__(self, client, timeout=None):
        self._client = client
        self._timeout = timeout
        self._sock = None

    def __enter__(self):
        self._client._lock.acquire()
        try:
            self._sock = self._client._connect(timeout=self._timeout)
        except Exception:
            self._client._lock.release()
            raise
        return self._sock

    def __exit__(self, *exc):
        try:
            if self._sock is not None:
                try:
                    self._sock.close()
                except Exception:
                    pass
        finally:
            self._client._lock.release()
        return False


__all__ = ["BoardClient", "BoardBusy"]
