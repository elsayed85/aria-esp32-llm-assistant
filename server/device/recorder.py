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

#: How much trailing silence counts as "they've probably finished" for the purposes of starting
#: transcription early (see the hint mechanism in ``record_ptt``). Well short of the real endpoint
#: threshold, because the whole point is to get a head start — but not so short that every natural
#: mid-sentence pause fires one and wastes an API call.
HINT_MS = 350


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
                   on_level=None, should_stop=None, beep=True,
                   hint_out=None, on_hint=None, hint_ms=HINT_MS):
        """Push-to-talk capture: the press was the start, so keep everything.

        No start-energy gate (it could reject quiet speech) and no trimming — the
        transcriber decides. This is what makes press-to-talk reliably catch you.

        **The hint.** Endpointing means waiting out ``silence_ms`` of quiet to be sure the speaker
        has finished, and that wait used to be dead time — over a second of it, before transcription
        had even started. So once silence reaches ``hint_ms``, the audio captured so far is written
        to ``hint_out`` and ``on_hint(path)`` fires, letting the caller transcribe it while this
        method is still waiting.

        ``hint_valid`` in the result says whether that head start is still usable: it is False if
        speech *resumed* after the hint, in which case the hinted audio was only part of the
        utterance and the caller must transcribe the real file instead.
        """
        vad = TrailingSilenceVad(silence_ms=silence_ms)
        hint = {"tried": False, "fired": False, "at_last_loud": None}
        if hint_out and on_hint:
            hint["out"], hint["cb"], hint["ms"] = hint_out, on_hint, hint_ms
        windows, _ = self._capture(
            max_secs, beep, on_level, LEVEL_DIVISOR_PTT, should_stop, vad, hint)
        pcm = b"".join(windows)
        self._write(out, pcm)
        return {"heard": vad.heard, "dur": self._duration(pcm),
                # Same silence run as when we hinted => no speech came back => the head start holds.
                "hint_valid": bool(hint["fired"]
                                   and hint["at_last_loud"] == vad.last_loud)}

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
    def _capture(self, max_secs, beep, on_level, divisor, should_stop, vad, hint=None):
        """Stream from the board, feeding whole windows to ``vad`` until it says stop.

        Returns ``(windows, stopped_by_user)``. ``hint``, when given, is the mutable
        bookkeeping dict described in :meth:`record_ptt` — it fires at most once, and only for
        detectors that track a trailing-silence run (press-to-talk).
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
                    self._maybe_hint(hint, vad, windows)
                    elapsed_ms = (time.time() - t0) * 1000
                    if vad.timed_out(elapsed_ms) or elapsed_ms >= max_secs * 1000:
                        done = True
                        break
        return windows, stopped_by_user

    def _maybe_hint(self, hint, vad, windows):
        """Fire the one-shot "they've probably finished" hint, if it's due.

        Deliberately forgiving: a failure here (unwritable scratch dir, a callback that raises)
        must not disturb the recording, because the hint is only ever an optimisation — the real
        file is still being captured and can still be transcribed the ordinary way.
        """
        if not hint or hint["tried"] or "cb" not in hint:
            return
        if getattr(vad, "silence_ms_so_far", 0) < hint["ms"]:
            return
        # Attempted-once regardless of outcome, so a persistent failure can't retry every window.
        hint["tried"] = True
        try:
            # Everything up to and including the last loud window: the trailing silence adds
            # nothing a transcriber can use, and trimming it keeps the upload small.
            self._write(hint["out"], b"".join(windows[:vad.last_loud + 1]))
            hint["cb"](hint["out"])
        except Exception as e:
            print("transcription hint failed (harmless): %s" % e)
            return
        # Only claimed as fired once the caller genuinely has it in flight: `hint_valid` promises
        # there is a usable head start, and saying so when there isn't would be a lie the caller
        # acts on.
        hint["fired"] = True
        hint["at_last_loud"] = vad.last_loud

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
