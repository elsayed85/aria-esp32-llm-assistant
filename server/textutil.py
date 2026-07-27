"""Small text helpers shared by the music library and the transcriber.

Leaf module: stdlib only, no project imports, so anything may depend on it.
`_pretty` used to exist twice (musiclib.py and music_meta.py) and `_norm` was imported
out of musiclib by the speech-to-text hallucination filter, which had nothing to do with
music — both now live here.
"""
import re

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_SEPARATORS = re.compile(r"[_\-]+")
_RUNS = re.compile(r"\s+")


def norm(s):
    """Fold a string to lowercase alphanumeric words for matching/comparison.

    >>> norm("Amr Diab - Al Leila!")
    'amr diab al leila'
    """
    return _NON_ALNUM.sub(" ", (s or "").lower()).strip()


def pretty(stem):
    """Turn a filename stem into something readable: underscores and dashes to spaces.

    >>> pretty("Amr_Diab-Al_Leila")
    'Amr Diab Al Leila'
    """
    return _RUNS.sub(" ", _SEPARATORS.sub(" ", stem or "")).strip()


__all__ = ["norm", "pretty"]
