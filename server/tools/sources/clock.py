"""The local time somewhere, from the place's timezone.

No service call: the timezone comes with the geocode result (or from the home config), and
``zoneinfo`` does the rest — so "what time is it?" answers instantly and offline.
"""
import datetime

from .places import place


def get_time(location=None):
    """Current local time and date for a place (default: home)."""
    where, err = place(location)
    if err:
        return err
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo(where["tz"]))
    except Exception:
        return "Sorry, I couldn't work out the time in %s." % where["label"]
    stamp = now.strftime("%A, %B %d, %I:%M %p").replace(" 0", " ")
    return "In %s it's %s." % (where["label"], stamp)


__all__ = ["get_time"]
