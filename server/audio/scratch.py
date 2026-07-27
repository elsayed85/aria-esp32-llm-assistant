"""Temp audio scratch space.

Every audio stage writes a UNIQUE filename inside one private directory, then deletes it
when done. The old arrangement used a handful of fixed ``/tmp/dash_*.wav`` paths shared
between unrelated stages: the upload endpoint converted into the same file the music
player loaded each track through, and both listening paths wrote one recording path — so
concurrent activities could read audio another stage was mid-write on.

Unique names remove the collisions; ``discard()`` keeps disk use bounded, which the fixed
paths did implicitly by overwriting (a 5-minute track is ~10 MB as 16 kHz mono WAV).
"""
import atexit
import itertools
import shutil
import tempfile
from pathlib import Path

SCRATCH_DIR = Path(tempfile.mkdtemp(prefix="aria-"))
_seq = itertools.count()

atexit.register(lambda: shutil.rmtree(SCRATCH_DIR, ignore_errors=True))


def scratch(name, ext="wav"):
    """A fresh unique path in the private scratch dir, e.g. ``<tmp>/aria-x/rec-7.wav``."""
    return str(SCRATCH_DIR / ("%s-%d.%s" % (name, next(_seq), ext)))


def discard(*paths):
    """Delete scratch files once their audio has been played or decoded into memory.
    Missing paths (and ``None``) are ignored, so this is safe in a ``finally``."""
    for p in paths:
        if p:
            try:
                Path(p).unlink()
            except OSError:
                pass


def safe_ext(ext, default="bin"):
    """Sanitise a caller-supplied source extension before it lands in a filename.

    The upload endpoint used to concatenate ``?ext=`` straight into a path, so
    ``?ext=../../evil`` escaped the scratch directory. Only a short alphanumeric suffix
    means anything to afconvert.
    """
    ext = (ext or "").strip().lstrip(".").lower()
    return ext if (ext.isalnum() and 0 < len(ext) <= 5) else default


__all__ = ["SCRATCH_DIR", "scratch", "discard", "safe_ext"]
