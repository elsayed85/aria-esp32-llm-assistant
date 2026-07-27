"""The keyless data sources behind the information tools.

Everything here is free and needs no API key: weather and geocoding from Open-Meteo, public
holidays from Nager.Date, live German train departures from dbf/IRIS, and the local clock
from ``zoneinfo``. Each module owns one API, returns a short **spoken-shaped** string, and
degrades to an honest sentence when the service can't be reached — Claude reads the result
back almost verbatim, so "Sorry, I couldn't reach the weather service" is the failure mode,
not an exception.

The tool classes that expose these to the model live in :mod:`server.tools.info`; this
package holds no schemas and no dispatch, so it can be exercised on its own::

    ./.venv/bin/python -m server.tools.sources     # or: make test-tools
"""
from .clock import get_time
from .holidays import get_holidays
from .places import HOME, geocode, place
from .trains import get_trains
from .weather import get_weather

__all__ = ["get_weather", "get_time", "get_holidays", "get_trains",
           "HOME", "geocode", "place"]
