"""Home, and turning a spoken place name into coordinates.

Shared by the weather and time sources: both answer "here" by default and anywhere else by
geocoding the name. Home comes from ``config/server.yaml`` — the same single home identity
the system prompt and the web-search locality use — so "what's the weather?" resolves with
no geocode round-trip.
"""
import urllib.parse

from server.config import cfg

from .http import get_json

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search?"

HOME = {"label": cfg.server.home.label, "lat": cfg.server.home.lat,
        "lon": cfg.server.home.lon, "tz": cfg.server.home.tz}


def geocode(name):
    """City/place name -> ``{label, lat, lon, tz}``, or None if there's no such place.

    The label is built up to whatever the result actually carries (city, region, country)
    so the spoken answer names the place the way a person would.
    """
    q = urllib.parse.urlencode({"name": name, "count": 1, "language": "en", "format": "json"})
    data = get_json(GEOCODE_URL + q)
    if not data or not data.get("results"):
        return None
    r = data["results"][0]
    label = r["name"]
    if r.get("admin1") and r["admin1"] != r["name"]:
        label += ", " + r["admin1"]
    if r.get("country"):
        label += ", " + r["country"]
    return {"label": label, "lat": r["latitude"], "lon": r["longitude"],
            "tz": r.get("timezone") or "auto"}


def place(location):
    """Resolve a tool's ``location`` argument to ``(place, None)`` or ``(None, message)``.

    An empty/omitted location means home. The message is already phrased for speaking, so
    a caller can return it straight to the model.
    """
    if location and location.strip():
        p = geocode(location.strip())
        if p is None:
            return None, "I couldn't find a place called '%s'." % location.strip()
        return p, None
    return HOME, None


__all__ = ["HOME", "geocode", "place"]
