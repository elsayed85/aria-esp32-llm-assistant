"""Endpoint detection — deciding when the speaker has finished.

Pulled out of the recording socket loops so the decision logic can be exercised directly
from a list of loudness values, with no board and no audio. This is where the
"(didn't catch that)" and "it cut me off mid-sentence" behaviour actually lives.

Both detectors consume one 50 ms window's RMS at a time and answer "are we done yet?".
They never touch audio, only the numbers.
"""

WINDOW_MS = 50


class EnergyVad:
    """Noise-calibrated detector for hands-free listening.

    The speaker hasn't signalled anything, so this has to work out both *when speech
    starts* and *when it ends*, in whatever ambient noise the room has:

      * calibrate a noise floor from the first few windows, and set both thresholds
        relative to it (a quiet room and a noisy café need different absolute levels);
      * smooth the energy and require a minimum amount of speech before endpointing, so
        a brief "hmm" pause mid-sentence doesn't cut the speaker off;
      * give up if nothing is ever said (``start_timeout_ms``).

    KNOWN LIMITATION (carried over unchanged from the original implementation, which
    claimed to "require sustained energy so a single blip can't trigger a turn" — it does
    not): both decisions read the *smoothed* envelope, and with SMOOTHING=0.6 a single
    loud window stays above the start threshold for about four windows. That satisfies
    START_WINDOWS=3 on its own, so one transient — a door click, a chair scrape — is
    enough to start a turn, and the same decay tail inflates the speech counter that
    guards endpointing. ``tests/test_device.py`` pins this actual behaviour.

    The principled fix is to gate the START decision on the raw per-window RMS (transient
    rejection needs unsmoothed data) while keeping the smoothed envelope for the STOP
    decision (which is what prevents mid-sentence cutoff). That retunes a live audio path,
    so it wants verifying against the real board in a real room rather than changing blind
    — and it only affects the fallback listener: call mode uses Gemini's speech-aware VAD,
    and push-to-talk deliberately has no start gate at all.
    """

    CALIBRATION_WINDOWS = 6       # ~300 ms of ambient to measure the noise floor
    START_WINDOWS = 3             # >=150 ms of sustained energy to accept a start
    MIN_SPEECH_WINDOWS = 6        # >=300 ms of speech before endpointing is allowed
    PRE_ROLL = 3                  # windows kept BEFORE the detected start
    POST_ROLL = 4                 # windows kept AFTER the last loud one
    SMOOTHING = 0.6               # weight of the previous envelope value
    START_FACTOR, START_FLOOR = 4.0, 350      # start threshold vs the noise floor
    STOP_FACTOR, STOP_FLOOR = 1.8, 150        # (lower) threshold for "still talking"

    def __init__(self, silence_ms=900, start_timeout_ms=5000):
        self.silence_ms = silence_ms
        self.start_timeout_ms = start_timeout_ms
        self.started = False
        self.noise_floor = None
        self._rms = []
        self._env = None
        self._start_thr = None
        self._stop_thr = None
        self._start_run = 0
        self._speech = 0
        self._last_loud = 0
        self._start_idx = 0
        self._n = 0

    @property
    def windows(self):
        """How many windows have been fed."""
        return self._n

    def feed(self, rms):
        """Consume one window's RMS. Returns True when the utterance is complete."""
        idx = self._n
        self._n += 1
        self._rms.append(rms)
        self._env = rms if self._env is None else self._env * self.SMOOTHING + rms * (1 - self.SMOOTHING)

        if self._start_thr is None:
            if idx < self.CALIBRATION_WINDOWS:
                return False                      # still measuring the room
            self._calibrate()

        if not self.started:
            if self._env > self._start_thr:
                self._start_run += 1
                if self._start_run >= self.START_WINDOWS:
                    self.started = True
                    self._start_idx = max(0, idx - self.START_WINDOWS + 1)
                    self._last_loud = idx
                    self._speech = self.START_WINDOWS
            else:
                self._start_run = 0
            return False

        if self._env > self._stop_thr:
            self._last_loud = idx
            self._speech += 1
            return False
        quiet_ms = (idx - self._last_loud) * WINDOW_MS
        return self._speech >= self.MIN_SPEECH_WINDOWS and quiet_ms >= self.silence_ms

    def _calibrate(self):
        """Noise floor = the upper median of the calibration windows, so one loud blip
        during calibration can't raise the thresholds for the whole turn."""
        sample = sorted(self._rms[:self.CALIBRATION_WINDOWS])
        base = sample[self.CALIBRATION_WINDOWS // 2]
        self.noise_floor = base
        self._start_thr = max(base * self.START_FACTOR, self.START_FLOOR)
        self._stop_thr = max(base * self.STOP_FACTOR, self.STOP_FLOOR)

    def timed_out(self, elapsed_ms):
        """True if we should give up waiting for speech to begin."""
        return not self.started and elapsed_ms > self.start_timeout_ms

    def accept_partial(self):
        """The user stopped the turn by hand before speech was detected — keep whatever
        was captured rather than throwing the recording away."""
        if not self.started and self._n:
            self.started = True
            self._start_idx = 0
            self._last_loud = self._n - 1

    def keep_range(self):
        """The ``(start, stop)`` window slice worth transcribing, with roll padding so
        the first consonant and the final syllable aren't clipped."""
        if not self.started:
            return 0, 0
        return (max(0, self._start_idx - self.PRE_ROLL), self._last_loud + self.POST_ROLL + 1)


class TrailingSilenceVad:
    """Detector for push-to-talk, where the press IS the start signal.

    Deliberately much simpler than :class:`EnergyVad`: capture from t0 with no
    start-energy gate (which could reject quiet speech), and endpoint only on trailing
    silence. Everything captured is kept and the transcriber decides — that is what makes
    press-to-talk reliably catch you.
    """

    LOUD_THRESHOLD = 500          # absolute: any real sound arms the silence timer
    NOTHING_SAID_MS = 4000        # pressed but silent this long -> give up

    def __init__(self, silence_ms=1200):
        self.silence_ms = silence_ms
        self.heard = False
        self._last_loud = -1
        self._n = 0

    @property
    def windows(self):
        return self._n

    @property
    def last_loud(self):
        """Index of the last window with real sound in it, or -1 if nothing yet.

        Exposed so a caller can tell whether speech *resumed* after it acted on a pause: if this
        hasn't moved, the silence run is the same one, and anything decided at the start of it
        still holds. That's what makes speculative transcription safe.
        """
        return self._last_loud

    @property
    def silence_ms_so_far(self):
        """Length of the current trailing-silence run in ms; 0 while still speaking."""
        if not self.heard:
            return 0
        return max(0, (self._n - 1 - self._last_loud) * WINDOW_MS)

    def feed(self, rms):
        """Consume one window's RMS. Returns True when the utterance is complete."""
        idx = self._n
        self._n += 1
        if rms > self.LOUD_THRESHOLD:
            self._last_loud = idx
            self.heard = True
        if not self.heard:
            return False
        return (idx - self._last_loud) * WINDOW_MS >= self.silence_ms

    def timed_out(self, elapsed_ms):
        return not self.heard and elapsed_ms > self.NOTHING_SAID_MS


__all__ = ["EnergyVad", "TrailingSilenceVad", "WINDOW_MS"]
