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
PROBE_TIMEOUT = 3.0
PROBE_TRIES = 2               # weak-signal boards can miss the first connect (ARP warmup)
CHUNK = 8192                  # audio bytes per send; small enough to stop playback promptly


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

    # ---- connection ----
    def _connect(self, timeout=None):
        s = socket.create_connection((self.host, self.port),
                                     timeout=timeout or self.timeout)
        return s

    def session(self, timeout=None):
        """Context manager holding the lock and yielding a connected socket.

        For callers that stream the protocol themselves (the Gemini mic reader). They used
        to import the module's private lock and connect helper directly.
        """
        return _Session(self, timeout)

    # ---- text commands ----
    def command(self, line):
        """Send one control command, return its single-line reply."""
        with self._lock:
            s = self._connect()
            try:
                s.sendall((line + "\n").encode())
                data = b""
                while b"\n" not in data:
                    b = s.recv(256)
                    if not b:
                        break
                    data += b
            finally:
                s.close()
        return data.decode().strip()

    def probe(self, timeout=PROBE_TIMEOUT, tries=PROBE_TRIES):
        """Is the board reachable? Retries once, because a board on a WiFi extender can
        miss the first TCP connect (ARP warmup) and look falsely offline.

        Takes the same lock as everything else: this used to open its own socket outside
        the lock, so a device listing could collide with a live transaction and make an
        unrelated command time out on a device that only accepts one connection.
        """
        for attempt in range(tries):
            try:
                with self._lock:
                    s = self._connect(timeout=timeout)
                    try:
                        s.sendall(b"STATUS\n")
                        s.recv(64)
                    finally:
                        s.close()
                return True
            except Exception:
                if attempt + 1 < tries:
                    time.sleep(0.2)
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


__all__ = ["BoardClient"]
