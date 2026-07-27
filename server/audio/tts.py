"""Text-to-speech: generate a 16 kHz mono WAV the board can stream.

Synthesis only — no playback, no board, no event bus, so this stays testable in
isolation. Blocking by design; callers run it on a worker thread.
"""
import subprocess

from .dsp import split_sentences
from .scratch import discard, scratch


class Speech:
    """Wraps the TTS provider and the resample the board's I2S bus requires.

    The device wants 16 kHz mono PCM, so every clip goes through afconvert regardless of
    what the provider returns.
    """

    def __init__(self, client, model, voice, default_delivery):
        self._client = client
        self._model = model
        self._voice = voice
        self._default_delivery = default_delivery

    def synth(self, text, delivery=None, slot=""):
        """Generate speech and return a 16 kHz mono WAV path (no playback).

        ``delivery`` is the adaptive per-reply tone cue. ``slot`` only labels the scratch
        file, so a prefetched sentence is easy to spot in the scratch dir; the filenames
        are unique regardless.
        """
        raw, final = scratch("tts%s" % slot), scratch("speech%s" % slot)
        try:
            with self._client.audio.speech.with_streaming_response.create(
                    model=self._model, voice=self._voice, input=text,
                    instructions=self.instructions(delivery),
                    response_format="wav") as r:
                r.stream_to_file(raw)
            self._to_board_format(raw, final)
        finally:
            discard(raw)              # the caller plays `final`, then discards it
        return final

    def instructions(self, delivery=None):
        return ("Speak in a %s tone — natural, human and conversational."
                % (delivery or self._default_delivery))

    def plan(self, text):
        """Split a reply into the clips to speak, in order.

        Two clips at most (head + remainder): the board pre-buffers ~0.4 s per playback,
        so more splits would put an audible gap before every sentence. Time-to-first-word
        becomes one short TTS call instead of the whole reply.
        """
        chunks = split_sentences(text)
        if len(chunks) <= 1:
            return chunks
        return [chunks[0], " ".join(chunks[1:])]

    @staticmethod
    def _to_board_format(src, dst):
        subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", src, dst],
                       check=True)


__all__ = ["Speech"]
