"""The one HTTP helper the data sources share.

Stdlib only (no `requests` dependency for four GET calls), short timeout, and it never
raises: a source that can't reach its service gets ``None`` and says so in words.
"""
import json
import urllib.error
import urllib.request

TIMEOUT = 10
USER_AGENT = "aria-esp32/1.0"


def get_json(url, timeout=TIMEOUT):
    """GET a URL and parse JSON, or None on any failure.

    An HTTP error body is still parsed when it carries JSON: dbf answers "ambiguous
    station" with a 300 whose body holds the candidate list we need.
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return None
    except Exception:
        return None


__all__ = ["get_json", "TIMEOUT"]
