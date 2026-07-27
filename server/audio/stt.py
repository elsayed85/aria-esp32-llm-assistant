"""Speech-to-text: normalise the quiet board mic, then Whisper.

Blocking by design — callers run it on a worker thread (``asyncio.to_thread``).
"""
import audioop
import subprocess
import wave

from server.textutil import norm

from .scratch import discard, scratch

# Whisper reliably hallucinates one of these canned phrases when fed a near-silent clip
# (you tapped talk but said nothing). They are dropped ONLY when the raw audio was
# essentially silent, so a genuine short "thanks"/"bye" still gets through.
HALLUCINATIONS = frozenset({
    "", "thank you", "thanks", "thank you so much", "thanks for watching",
    "thank you for watching", "please subscribe", "bye", "you", "so",
    "subtitles by the amaraorg community", "i m sorry",
})


class Transcriber:
    """Wraps the STT provider plus the two corrections the board's mic needs.

    The board mic is far-field and runs quiet, which was the real cause of the old
    "(didn't catch that)" reports — hence the digital normalisation before upload.
    """

    #: below these, a clip counts as "essentially silent" for hallucination filtering
    SILENT_PEAK = 700
    SILENT_RMS = 90
    #: normalise up to this peak, and never amplify by more than this
    TARGET_PEAK = 22000
    MAX_GAIN = 15.0

    def __init__(self, client, model, language):
        self._client = client
        self._model = model
        self._language = language

    def transcribe(self, wav):
        """Transcribe a WAV recording. Returns the text, or '' if nothing was really said."""
        mono = scratch("in_mono")
        try:
            self._to_mono_16k(wav, mono)
            peak, rms = self._normalize_in_place(mono)
            text = self._recognise(mono)
        finally:
            discard(mono)
        if self._is_hallucination(text, peak, rms):
            return ""
        return text

    # ---- steps, split out so each is independently readable/testable ----
    @staticmethod
    def _to_mono_16k(src, dst):
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", src, dst],
                       check=True)

    def _normalize_in_place(self, path):
        """Raise a quiet recording toward ``TARGET_PEAK``. Returns the PRE-normalisation
        (peak, rms), which is what the hallucination check must judge."""
        w = wave.open(path, "rb")
        try:
            pcm = w.readframes(w.getnframes())
        finally:
            w.close()
        peak = audioop.max(pcm, 2) or 1
        rms = audioop.rms(pcm, 2)                # real speech is ~200+
        if 0 < peak < self.TARGET_PEAK:
            pcm = audioop.mul(pcm, 2, min(self.MAX_GAIN, float(self.TARGET_PEAK) / peak))
            w = wave.open(path, "wb")
            try:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(16000)
                w.writeframes(pcm)
            finally:
                w.close()
        return peak, rms

    def _recognise(self, path):
        with open(path, "rb") as f:
            return self._client.audio.transcriptions.create(
                model=self._model, file=f, language=self._language).text.strip()

    def _is_hallucination(self, text, peak, rms):
        """A near-silent clip that came back as one of Whisper's stock phrases."""
        return (peak < self.SILENT_PEAK or rms < self.SILENT_RMS) and norm(text) in HALLUCINATIONS


__all__ = ["Transcriber", "HALLUCINATIONS"]
