"""Recording from the board mics.

The board streams raw stereo 16-bit PCM back over the same socket that asked for it. This
module owns the socket loop; when to *stop* is decided by the detectors in
:mod:`server.device.vad`, which know nothing about sockets.

We always ask the board for the full ``max_secs`` and simply close the socket early — the
firmware's record loop breaks cleanly on that.
"""
import audioop
import time
import wave

from .vad import WINDOW_MS, EnergyVad, TrailingSilenceVad

LEVEL_DIVISOR_VAD = 3500.0    # RMS that maps to a full-scale meter while listening
LEVEL_DIVISOR_PTT = 2500.0    # push-to-talk runs a bit hotter
LEVEL_CURVE = 0.6             # <1 lifts quiet speech so the meter looks alive


class BoardRecorder:
    """Captures mic audio and writes a WAV, deciding when the speaker has finished.

    Returns ``{"heard": bool, "dur": seconds}`` — "heard" is whether any speech was
    detected at all, which is how the caller distinguishes "nothing was said" from a real
    short utterance.
    """

    CHANNELS = 2              # the board sends both array mics
    SAMPLE_WIDTH = 2

    def __init__(self, client):
        self.client = client
        self.fs = client.fs

    @property
    def _window_bytes(self):
        """Bytes in one WINDOW_MS slice of stereo 16-bit audio."""
        return int(self.fs * self.CHANNELS * self.SAMPLE_WIDTH * (WINDOW_MS / 1000.0))

    # ---- public recording modes ----
    def record_vad(self, out, max_secs=15, silence_ms=900, start_timeout_ms=5000,
                   on_level=None, should_stop=None, beep=True):
        """Hands-free capture: wait for speech, then stop when it ends.

        ``on_level(v)`` gets 0..1 per window so the dashboard shows live loudness.
        ``should_stop()`` lets the user end the turn early (tap the orb again).
        ``beep=False`` suppresses the board's 'go' cue (call mode, where a cue before
        every turn is just noise).
        """
        vad = EnergyVad(silence_ms=silence_ms, start_timeout_ms=start_timeout_ms)
        windows, stopped_by_user = self._capture(
            max_secs, beep, on_level, LEVEL_DIVISOR_VAD, should_stop, vad)
        if stopped_by_user:
            vad.accept_partial()          # keep what we have rather than discarding it
        lo, hi = vad.keep_range()
        pcm = b"".join(windows[lo:hi]) if vad.started else b""
        self._write(out, pcm)
        return {"heard": vad.started, "dur": self._duration(pcm)}

    def record_ptt(self, out, max_secs=15, silence_ms=1200,
                   on_level=None, should_stop=None, beep=True):
        """Push-to-talk capture: the press was the start, so keep everything.

        No start-energy gate (it could reject quiet speech) and no trimming — the
        transcriber decides. This is what makes press-to-talk reliably catch you.
        """
        vad = TrailingSilenceVad(silence_ms=silence_ms)
        windows, _ = self._capture(
            max_secs, beep, on_level, LEVEL_DIVISOR_PTT, should_stop, vad)
        pcm = b"".join(windows)
        self._write(out, pcm)
        return {"heard": vad.heard, "dur": self._duration(pcm)}

    def record_fixed(self, secs, out):
        """Record exactly ``secs`` with no endpointing — the mic sanity check."""
        chunks = []
        with self.client.session() as s:
            s.sendall(("REC %d\n" % secs).encode())
            while True:
                b = s.recv(4096)
                if not b:
                    break
                chunks.append(b)
        self._write(out, b"".join(chunks))
        return out

    # ---- the shared socket loop ----
    def _capture(self, max_secs, beep, on_level, divisor, should_stop, vad):
        """Stream from the board, feeding whole windows to ``vad`` until it says stop.

        Returns ``(windows, stopped_by_user)``.
        """
        win = self._window_bytes
        windows = []
        buf = b""
        stopped_by_user = False
        with self.client.session() as s:
            s.settimeout(self.client.timeout)
            s.sendall(("REC %d %d\n" % (max_secs, 1 if beep else 0)).encode())
            t0 = time.time()
            done = False
            while not done:
                if should_stop and should_stop():
                    stopped_by_user = True
                    break
                try:
                    b = s.recv(4096)
                except Exception:
                    break                 # socket timeout / reset: keep what we captured
                if not b:
                    break                 # board finished (re-press, or max_secs reached)
                buf += b
                while len(buf) >= win:
                    window, buf = buf[:win], buf[win:]
                    windows.append(window)
                    rms = audioop.rms(window, self.SAMPLE_WIDTH)
                    if on_level:
                        on_level(self._meter(rms, divisor))
                    if vad.feed(rms):
                        done = True
                        break
                    elapsed_ms = (time.time() - t0) * 1000
                    if vad.timed_out(elapsed_ms) or elapsed_ms >= max_secs * 1000:
                        done = True
                        break
        return windows, stopped_by_user

    @staticmethod
    def _meter(rms, divisor):
        v = rms / divisor
        return 1.0 if v > 1 else v ** LEVEL_CURVE

    def _write(self, out, pcm):
        w = wave.open(out, "wb")
        try:
            w.setnchannels(self.CHANNELS)
            w.setsampwidth(self.SAMPLE_WIDTH)
            w.setframerate(self.fs)
            w.writeframes(pcm)
        finally:
            w.close()

    def _duration(self, pcm):
        return len(pcm) / float(self.fs * self.CHANNELS * self.SAMPLE_WIDTH)


__all__ = ["BoardRecorder"]
