"""Public holidays from Nager.Date (date.nager.at), keyless.

Two scoping decisions live here, because they're what makes the answer useful rather than a
list of 40 regional dates: a country given by name or ISO code, and a default scope of
"nationwide plus the home region" (Bavaria), since a Bavarian holiday is a holiday here.
"""
import datetime

from server.config import cfg

from .http import get_json

API = "https://date.nager.at/api/v3/"

COUNTRY_ALIASES = {"germany": "DE", "deutschland": "DE", "france": "FR", "austria": "AT",
                   "switzerland": "CH", "italy": "IT", "spain": "ES", "usa": "US",
                   "united states": "US", "america": "US", "uk": "GB",
                   "united kingdom": "GB", "england": "GB", "netherlands": "NL",
                   "poland": "PL", "ireland": "IE", "portugal": "PT", "belgium": "BE"}
DEFAULT_COUNTRY = "DE"
HOME_REGION = cfg.server.home.region   # e.g. DE-BY (Bavaria) — the regional filter


def country_code(country):
    """Country name or ISO code -> ISO code; None when we don't recognise the name."""
    if not country or not country.strip():
        return DEFAULT_COUNTRY
    c = country.strip()
    if len(c) == 2 and c.isalpha():
        return c.upper()
    return COUNTRY_ALIASES.get(c.lower())     # None -> unknown


def get_holidays(country=None, when="next", scope="local"):
    """Public holidays for a country (default Germany).

    when  : 'next' (upcoming) | 'year' (all this year)
    scope : 'local' (nationwide + home region) | 'national' (nationwide only) | 'all'
    """
    cc = country_code(country)
    if cc is None:
        return "I'm not sure which country you mean for holidays."
    when = (when or "next").lower()
    if when == "year":
        year = datetime.date.today().year
        data = get_json("%sPublicHolidays/%d/%s" % (API, year, cc))
    else:
        data = get_json("%sNextPublicHolidays/%s" % (API, cc))
    if not isinstance(data, list):
        return "Sorry, I couldn't reach the holiday service right now."

    def keep(h):
        if scope == "all" or h.get("global"):
            return True
        if scope == "national":
            return False
        return cc == DEFAULT_COUNTRY and HOME_REGION in (h.get("counties") or [])

    hs = [h for h in data if keep(h)]
    if not hs:
        return "No matching public holidays found."
    where = (country.strip() if (country and country.strip() and cc != DEFAULT_COUNTRY)
             else "Germany")

    def line(h):
        try:
            label = datetime.date.fromisoformat(h["date"]).strftime("%A, %B %d")
        except Exception:
            label = h["date"]
        nm = h["name"]
        if h.get("localName") and h["localName"] != nm:
            nm += " (%s)" % h["localName"]
        return "%s on %s" % (nm, label)

    if when == "year":
        head = "%d has %d public holidays in %s." % (datetime.date.today().year, len(hs), where)
        return head + " Next up: " + "; ".join(line(h) for h in hs[:3]) + "."
    return "Upcoming holidays in %s: " % where + "; ".join(line(h) for h in hs[:3]) + "."


__all__ = ["get_holidays", "country_code", "COUNTRY_ALIASES", "HOME_REGION"]
