"""Pure signal processing — no I/O beyond reading a WAV, no app state.

These are deliberately plain functions rather than a class: there is nothing to own
between calls, and being dependency-free is what makes them cheap to test.
"""
import audioop
import re
import struct
import wave

# Loudness the music normaliser aims for, and the bounds it may not exceed. The cap stops
# a near-silent file being amplified into noise; the floor stops a hot master being crushed.
TARGET_RMS = 6500.0
PEAK_CEILING = 32000.0      # stay below 32767 so scaling can never clip
MIN_GAIN, MAX_GAIN = 0.7, 4.0

_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
MIN_CHUNK_CHARS = 40        # below this, a chunk is glued onto the previous one


def wav_pcm(path):
    """Raw PCM bytes out of a WAV file's data chunk.

    Walks the chunk list rather than assuming a 44-byte header, because afconvert emits
    extra chunks (and a plain header-skip would prepend garbage to the audio).
    """
    with open(path, "rb") as f:
        hdr = f.read(12)
        if hdr[0:4] != b"RIFF" or hdr[8:12] != b"WAVE":
            raise ValueError("not a WAV file: %s" % path)
        while True:
            ch = f.read(8)
            if len(ch) < 8:
                raise ValueError("no data chunk in %s" % path)
            cid, csize = ch[0:4], struct.unpack("<I", ch[4:8])[0]
            if cid == b"data":
                return f.read(csize)
            f.seek(csize + (csize & 1), 1)      # chunks are word-aligned


def wav_levels(path, fps=30, punch=False):
    """Loudness envelope of a WAV as a list of 0..1 values, ``fps`` per second.

    Drives the on-screen visualiser in step with playback (the physical ring reacts
    on-board from the same samples; this is the browser mirror).

    ``punch=True`` gives a transient/beat-emphasis envelope for MUSIC: music RMS is
    nearly constant because masters are heavily compressed, so a plain envelope leaves
    the orb sitting still. We track a slow loudness floor and spike on the energy *above*
    it, so the orb pumps on kicks/snares and eases off between them.
    """
    w = wave.open(path, "rb")
    try:
        sw, ch, fr = w.getsampwidth(), w.getnchannels(), w.getframerate()
        data = w.readframes(w.getnframes())
    finally:
        w.close()
    if ch == 2:
        data = audioop.tomono(data, sw, 0.5, 0.5)
    if sw != 2:
        data = audioop.lin2lin(data, sw, 2)
    step = max(1, fr // fps) * 2                 # bytes per frame (16-bit mono)
    levels = [audioop.rms(data[i:i + step], 2) for i in range(0, len(data), step)]
    if not levels:
        return [0.0]                             # never return an empty envelope
    mx = max(levels) or 1
    norm = [v / mx for v in levels]
    if punch:
        out, base = [], 0.0
        for v in norm:
            base += (v - base) * 0.12            # slow-moving loudness floor
            beat = v - base                      # energy above the floor = a hit
            out.append(min(1.0, 0.22 * v + 2.4 * max(0.0, beat)))
        return out
    return [min(1.0, v ** 0.7) for v in norm]    # speech: punchy low end


def normalize_pcm(pcm):
    """Even out track-to-track loudness: scale toward ``TARGET_RMS``, but never clip.

    Normalises in BOTH directions — a hot master is turned DOWN toward the target, not
    passed through — with the gain clamped to ``MIN_GAIN..MAX_GAIN`` so nothing is
    crushed or boosted into noise. Cheap peak/RMS pass in C (audioop).
    """
    try:
        rms = audioop.rms(pcm, 2) or 1
        peak = audioop.max(pcm, 2) or 1
        gain = min(TARGET_RMS / rms, PEAK_CEILING / peak)
        gain = max(MIN_GAIN, min(MAX_GAIN, gain))
        if abs(gain - 1.0) > 0.05:               # skip a pointless copy for tiny changes
            return audioop.mul(pcm, 2, gain)
    except Exception:
        pass                                     # un-scalable audio plays as-is
    return pcm


def split_sentences(text):
    """Split a spoken reply into sentence-ish chunks for streaming TTS.

    Fragments shorter than ``MIN_CHUNK_CHARS`` are merged into the previous chunk, so we
    never generate a choppy one-word clip.
    """
    text = (text or "").strip()
    parts = [p.strip() for p in _SENTENCE_END.split(text) if p.strip()]
    chunks = []
    for p in parts:
        if chunks and len(chunks[-1]) < MIN_CHUNK_CHARS:
            chunks[-1] = (chunks[-1] + " " + p).strip()
        else:
            chunks.append(p)
    return chunks or ([text] if text else [])


__all__ = ["wav_pcm", "wav_levels", "normalize_pcm", "split_sentences",
           "TARGET_RMS", "MIN_GAIN", "MAX_GAIN", "MIN_CHUNK_CHARS"]
