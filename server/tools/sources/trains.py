"""Live German departures from dbf.finalrewind.org (Deutsche Bahn IRIS realtime), keyless.

Two things make the answer trustworthy rather than technically-correct: a ``to`` filter that
looks at the **onward** route only (a train listed at this station going the other way isn't
a train to Munich), and delay/cancellation/platform read out with the time, which is the
part you actually need on the way out of the door.
"""
import urllib.parse

from server.config import cfg

from .http import get_json

API = "https://dbf.finalrewind.org/%s?mode=json"

STATION_ALIASES = {"munich": "München", "cologne": "Köln", "vienna": "Wien",
                   "nuremberg": "Nürnberg", "zurich": "Zürich", "brussels": "Brüssel",
                   "frankfurt": "Frankfurt(Main)"}


def station_alias(name):
    """English name -> the German one dbf indexes ('munich' -> 'München')."""
    return STATION_ALIASES.get(name.strip().lower(), name.strip())


def _board(query):
    return get_json(API % urllib.parse.quote(query))


def get_trains(station=None, to=None, count=3):
    """Live departures from a German station (default: the home station).

    ``to`` keeps only trains actually heading toward that city, judged by the route
    *after* this station.
    """
    st = station_alias(station) if (station and station.strip()) else cfg.server.home.station
    data = _board(st)
    # dbf answers a plain name with an "ambiguous station" doc carrying candidate codes
    # instead of a departures board — resolve to the first candidate and retry.
    if isinstance(data, dict) and not data.get("departures") and data.get("candidates"):
        c = data["candidates"][0]
        st = c.get("name") or st
        if c.get("code"):
            data = _board(c["code"])
    if not isinstance(data, dict) or not isinstance(data.get("departures"), list):
        return "Sorry, I couldn't reach the train service for %s right now." % st
    deps = data["departures"]
    if not deps:
        return "No trains are departing %s in the next hour or so." % st

    target = station_alias(to).lower() if (to and to.strip()) else None
    picked = []
    for d in deps:
        if target:
            route = [r.get("name", "") for r in d.get("route", [])]
            idx = next((i for i, n in enumerate(route)
                        if st.lower() in n.lower() or n.lower() in st.lower()), None)
            onward = route[idx + 1:] if idx is not None else route   # direction-aware
            hay = " ".join(onward + [d.get("destination", "")]).lower()
            if target not in hay:
                continue
        picked.append(d)
        if len(picked) >= max(1, count):
            break
    if target and not picked:
        return "I don't see an upcoming train from %s toward %s right now." % (st, to)

    def line(d):
        t = d.get("scheduledDeparture") or d.get("scheduledArrival") or "?"
        dest = d.get("destination", "?")
        train = d.get("train", "train")
        if d.get("isCancelled"):
            return "the %s to %s at %s is cancelled" % (train, dest, t)
        dl = d.get("delayDeparture") or 0
        late = ", %d min late" % dl if dl else " on time"
        pl = d.get("platform") or d.get("scheduledPlatform") or "?"
        return "%s to %s at %s%s from platform %s" % (train, dest, t, late, pl)

    head = "Next trains from %s" % st + (" toward %s" % to if target else "")
    return head + ": " + "; ".join(line(d) for d in picked) + "."


__all__ = ["get_trains", "station_alias", "STATION_ALIASES"]
