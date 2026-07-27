"""The one conversion into the board's audio format.

The ESP32 speaker takes **16 kHz mono 16-bit PCM** and nothing else, so every source we
play — OpenAI TTS, Gemini TTS, a music file, a clip dropped on the dashboard — goes through
the same afconvert call. That argv was written out five times (the two TTS paths, the
transcriber's mono downmix, the music loader and the upload route); a change to it, like the
sample rate the firmware expects, had to be found in all five.

macOS-only, like the rest of the audio path: afconvert ships with the OS, which is why
there's no ffmpeg dependency here.
"""
import subprocess

RATE = 16000
BOARD_FORMAT = ["-f", "WAVE", "-d", "LEI16@%d" % RATE, "-c", "1"]


def to_board_wav(src, dst):
    """Convert any file afconvert can read into a board-format WAV at ``dst``.

    Blocking (a few hundred ms for a track), so callers on the event loop hand it to
    ``asyncio.to_thread``. Raises ``CalledProcessError`` if the source can't be decoded —
    every caller treats that as "this audio is unusable" and says so.
    """
    subprocess.run(["afconvert"] + BOARD_FORMAT + [src, dst], check=True)
    return dst


__all__ = ["to_board_wav", "BOARD_FORMAT", "RATE"]
