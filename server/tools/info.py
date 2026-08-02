"""The keyless information tools: weather, time, holidays, trains.

One class per tool, each a thin shell over its data source in
:mod:`server.tools.sources` — the class owns the schema (what Claude is told it can ask
for) and the argument defaults; the source owns the API call and the wording. Nothing here
needs the board, so these are constructed with no collaborators at all.
"""
from .base import Tool, tool_schema
from .sources import get_holidays, get_time, get_trains, get_weather
from .sources.weather import VALID_INCLUDE

_ANYWHERE = "City or place name. Omit for home."
#: What the dashboard says when a lookup didn't name a place — every one of these tools
#: defaults to Alex's home, so "here" is the honest word for it.
HERE = "here"


class InfoTool(Tool):
    """Base for the four keyless lookups: they share a family and a sense of 'somewhere'."""

    family = "info"

    def at(self, inp, key="location"):
        """The place clause for a caption: "in Cairo", or "here" when none was given.

        Phrased as the clause rather than the bare name so the caption reads either way —
        "Checking the weather in Cairo" and "Checking the weather here" both work, while a
        bare name would need the caller to remember the preposition.
        """
        place = (inp.get(key) or "").strip()
        return "in %s" % place if place else HERE


class WeatherTool(InfoTool):
    name = "get_weather"
    schema = tool_schema(
        "get_weather",
        "Get current weather or a forecast for any place, via the free Open-Meteo API. "
        "Use for anything about temperature, rain, wind, humidity, UV, or the forecast. "
        "Omit 'location' for Alex's home in Springfield, Germany; pass a city name "
        "(e.g. 'Munich', 'Paris', 'Tokyo') for anywhere else.",
        {"location": {"type": "string", "description": _ANYWHERE},
         "when": {"type": "string", "enum": ["now", "today", "tomorrow", "week"],
                  "description": "'now' = current conditions; 'today'/'tomorrow' = that "
                                 "day's forecast; 'week' = next 7 days. Default 'now'."},
         "units": {"type": "string", "enum": ["metric", "imperial"],
                   "description": "metric = °C/km/h (default), imperial = °F/mph."},
         "include": {"type": "array", "items": {"type": "string", "enum": VALID_INCLUDE},
                     "description": "Which details to report. Default: temperature, "
                                    "precipitation, wind, humidity."}})

    #: "tomorrow's weather in Paris" reads better than "weather in Paris"; "now" adds nothing.
    WHEN = {"today": "today's ", "tomorrow": "tomorrow's ", "week": "this week's "}

    def preview(self, inp):
        return "Checking %sweather %s" % (self.WHEN.get(inp.get("when"), "the "),
                                          self.at(inp))

    def run(self, inp):
        return get_weather(inp.get("location"), inp.get("when", "now"),
                           inp.get("units", "metric"), inp.get("include"))


class TimeTool(InfoTool):
    name = "get_time"
    schema = tool_schema(
        "get_time",
        "Get the current local time and date for a place. Omit 'location' for Alex's "
        "home in Springfield, Germany; pass a city name for anywhere else.",
        {"location": {"type": "string", "description": _ANYWHERE}})

    def preview(self, inp):
        return "Checking the time %s" % self.at(inp)

    def run(self, inp):
        return get_time(inp.get("location"))


class HolidaysTool(InfoTool):
    name = "get_holidays"
    schema = tool_schema(
        "get_holidays",
        "Public holidays for a country (default Germany), via the free Nager.Date API. "
        "Use for 'when's the next holiday', 'is X a holiday', or this year's holidays. "
        "Defaults to nationwide + Alex's state, Bavaria.",
        {"country": {"type": "string",
                     "description": "Country name or ISO code. Omit for Germany."},
         "when": {"type": "string", "enum": ["next", "year"],
                  "description": "'next' = upcoming holidays (default); 'year' = all "
                                 "this year."},
         "scope": {"type": "string", "enum": ["local", "national", "all"],
                   "description": "'local' = nationwide + Bavaria (default); 'national' "
                                  "= nationwide only; 'all' = every regional holiday."}})

    def preview(self, inp):
        country = (inp.get("country") or "").strip()
        return "Checking holidays in %s" % country if country \
            else "Checking the public holidays"

    def run(self, inp):
        return get_holidays(inp.get("country"), inp.get("when", "next"),
                            inp.get("scope", "local"))


class TrainsTool(InfoTool):
    name = "get_trains"
    schema = tool_schema(
        "get_trains",
        "Live train and S-Bahn departures from a German station (Deutsche Bahn realtime). "
        "Use for 'when's my next train', departures, or a trip to another city. Omit "
        "'station' for Alex's home station, Springfield. Give 'to' to show only trains "
        "heading toward a city (e.g. Munich).",
        {"station": {"type": "string",
                     "description": "Departure station. Omit for Springfield (home)."},
         "to": {"type": "string",
                "description": "Only trains heading toward this city/station."},
         "count": {"type": "integer",
                   "description": "How many departures to list (default 3)."}})

    def preview(self, inp):
        # The arrow form needs two real place names; with only a destination, "trains to
        # Munich" says the same thing without pretending "here" is a station.
        to = (inp.get("to") or "").strip()
        station = (inp.get("station") or "").strip()
        if to:
            return "Checking trains %s → %s" % (station, to) if station \
                else "Checking trains to %s" % to
        return "Checking trains from %s" % (station or HERE)

    def run(self, inp):
        return get_trains(inp.get("station"), inp.get("to"), inp.get("count", 3))


def info_tools():
    """The four keyless info tools, ready to register."""
    return [WeatherTool(), TimeTool(), HolidaysTool(), TrainsTool()]


__all__ = ["InfoTool", "WeatherTool", "TimeTool", "HolidaysTool", "TrainsTool",
           "info_tools", "HERE"]
