#!/usr/bin/env python3
"""External tools Aria (the voice assistant) can call.

All keyless — backed by the free Open-Meteo API (open-meteo.com), so nothing
here needs an API key added to .env.

Add a new tool by (1) appending a schema to TOOLS and (2) a branch in
run_tool(). Handlers return a short plain-text string that Claude reads and
turns into a spoken sentence, so keep summaries tight.

Self-test (no board, no keys needed):  ./.venv/bin/python agent_tools.py
"""
import datetime
import json
import urllib.error
import urllib.parse
import urllib.request

from server.config import cfg   # single home identity, shared with the server

# Home comes from config/server.yaml so "what's the weather?" resolves instantly
# without a geocode round-trip — one source of truth shared with the dashboard.
HOME = {"label": cfg.server.home.label, "lat": cfg.server.home.lat,
        "lon": cfg.server.home.lon, "tz": cfg.server.home.tz}

# Canonical WMO weather-interpretation codes (open-meteo returns these as ints).
WMO = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast",
    45: "fog", 48: "depositing rime fog",
    51: "light drizzle", 53: "moderate drizzle", 55: "dense drizzle",
    56: "light freezing drizzle", 57: "dense freezing drizzle",
    61: "slight rain", 63: "moderate rain", 65: "heavy rain",
    66: "light freezing rain", 67: "heavy freezing rain",
    71: "slight snowfall", 73: "moderate snowfall", 75: "heavy snowfall", 77: "snow grains",
    80: "slight rain showers", 81: "moderate rain showers", 82: "violent rain showers",
    85: "slight snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with slight hail", 99: "thunderstorm with heavy hail",
}

VALID_INCLUDE = ["temperature", "humidity", "wind", "precipitation",
                 "cloud", "pressure", "uv", "sunrise_sunset"]
DEFAULT_INCLUDE = ["temperature", "precipitation", "wind", "humidity"]
FORECAST_DAYS = {"today": 1, "tomorrow": 2, "week": 7}


# ---------- low-level helpers ----------
def _get_json(url, timeout=10):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "aria-esp32/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())   # e.g. dbf's 300 "ambiguous" carries JSON
        except Exception:
            return None
    except Exception:
        return None


def _geocode(name):
    """City/place name -> {label, lat, lon, tz} or None if not found."""
    q = urllib.parse.urlencode({"name": name, "count": 1, "language": "en", "format": "json"})
    data = _get_json("https://geocoding-api.open-meteo.com/v1/search?" + q)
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


def _place(location):
    """Resolve a location arg to a place dict, or (None, error_string)."""
    if location and location.strip():
        p = _geocode(location.strip())
        if p is None:
            return None, "I couldn't find a place called '%s'." % location.strip()
        return p, None
    return HOME, None


def _compass(deg):
    return ["north", "northeast", "east", "southeast",
            "south", "southwest", "west", "northwest"][int((deg % 360) / 45 + 0.5) % 8]


def _num(v):
    """Trim a trailing .0 so speech reads '15' not '15.0', keep real decimals."""
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)


def _unit(s):
    """Tidy Open-Meteo's unit labels for reading aloud (it returns 'mp/h')."""
    return {"mp/h": "mph"}.get(s, s)


# ---------- weather ----------
CURRENT_VARS = ["temperature_2m", "relative_humidity_2m", "apparent_temperature", "is_day",
                "precipitation", "weather_code", "cloud_cover", "pressure_msl",
                "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "uv_index"]
DAILY_VARS = ["weather_code", "temperature_2m_max", "temperature_2m_min",
              "precipitation_sum", "precipitation_probability_max",
              "wind_speed_10m_max", "wind_gusts_10m_max", "uv_index_max", "sunrise", "sunset"]


def get_weather(location=None, when="now", units="metric", include=None):
    """Current conditions or a forecast for a place (default: Alex's home).

    when     : 'now' | 'today' | 'tomorrow' | 'week'
    units    : 'metric' (°C, km/h, mm) | 'imperial' (°F, mph, inch)
    include  : subset of VALID_INCLUDE selecting which detail sections to report
    """
    place, err = _place(location)
    if err:
        return err
    when = (when or "now").lower()
    if when not in ("now", "today", "tomorrow", "week"):
        when = "now"
    inc = [i for i in (include or DEFAULT_INCLUDE) if i in VALID_INCLUDE] or DEFAULT_INCLUDE

    params = {"latitude": place["lat"], "longitude": place["lon"], "timezone": place["tz"]}
    if units == "imperial":
        params.update(temperature_unit="fahrenheit", wind_speed_unit="mph", precipitation_unit="inch")
    if when == "now":
        params["current"] = ",".join(CURRENT_VARS)
        params["daily"] = "temperature_2m_max,temperature_2m_min"   # today's range as context
        params["forecast_days"] = 1
    else:
        params["daily"] = ",".join(DAILY_VARS)
        params["forecast_days"] = FORECAST_DAYS[when]

    data = _get_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(params))
    if not data or ("current" not in data and "daily" not in data):
        return "Sorry, I couldn't reach the weather service for %s right now." % place["label"]

    return _fmt_now(place, data, inc) if when == "now" else _fmt_daily(place, data, inc, when)


def _fmt_now(place, data, inc):
    cur, cu = data["current"], data["current_units"]
    tu, wu, pu = _unit(cu["temperature_2m"]), _unit(cu["wind_speed_10m"]), _unit(cu["precipitation"])
    cond = WMO.get(cur["weather_code"], "unknown conditions")
    out = ["Weather in %s at %s local time: %s." % (place["label"], cur["time"][-5:], cond)]

    if "temperature" in inc:
        s = "Temperature %s%s, feels like %s%s" % (
            _num(cur["temperature_2m"]), tu, _num(cur["apparent_temperature"]), tu)
        day = data.get("daily", {})
        if day.get("temperature_2m_max"):
            s += " (today's range %s to %s%s)" % (
                _num(day["temperature_2m_min"][0]), _num(day["temperature_2m_max"][0]), tu)
        out.append(s + ".")
    if "humidity" in inc:
        out.append("Humidity %s%%." % cur["relative_humidity_2m"])
    if "wind" in inc:
        out.append("Wind %s%s from the %s, gusting %s%s." % (
            _num(cur["wind_speed_10m"]), wu, _compass(cur["wind_direction_10m"]),
            _num(cur["wind_gusts_10m"]), wu))
    if "precipitation" in inc:
        out.append("No precipitation." if cur["precipitation"] == 0
                   else "Precipitation %s%s." % (_num(cur["precipitation"]), pu))
    if "cloud" in inc:
        out.append("Cloud cover %s%%." % cur["cloud_cover"])
    if "pressure" in inc:
        out.append("Pressure %s%s." % (_num(cur["pressure_msl"]), cu["pressure_msl"]))
    if "uv" in inc:
        out.append("UV index %s." % _num(cur["uv_index"]))
    return " ".join(out)


def _fmt_daily(place, data, inc, when):
    day, du = data["daily"], data["daily_units"]
    tu, wu, pu = _unit(du["temperature_2m_max"]), _unit(du["wind_speed_10m_max"]), _unit(du["precipitation_sum"])
    idxs = [1] if when == "tomorrow" else range(len(day["time"]))
    header = {"today": "Today in", "tomorrow": "Tomorrow in"}.get(when, "7-day forecast for")
    lines = ["%s %s:" % (header, place["label"])]
    for i in idxs:
        try:
            label = datetime.date.fromisoformat(day["time"][i]).strftime("%a %b %d")
        except Exception:
            label = day["time"][i]
        cond = WMO.get(day["weather_code"][i], "unknown")
        seg = ["%s: %s" % (label, cond)]
        if "temperature" in inc:
            seg.append("high %s%s, low %s%s" % (
                _num(day["temperature_2m_max"][i]), tu, _num(day["temperature_2m_min"][i]), tu))
        if "precipitation" in inc:
            seg.append("precipitation %s%s (%s%% chance)" % (
                _num(day["precipitation_sum"][i]), pu, day["precipitation_probability_max"][i]))
        if "wind" in inc:
            seg.append("wind up to %s%s" % (_num(day["wind_speed_10m_max"][i]), wu))
        if "uv" in inc:
            seg.append("UV max %s" % _num(day["uv_index_max"][i]))
        if "sunrise_sunset" in inc:
            seg.append("sunrise %s, sunset %s" % (day["sunrise"][i][-5:], day["sunset"][i][-5:]))
        lines.append(", ".join(seg) + ".")
    return " ".join(lines)


# ---------- time / date ----------
def get_time(location=None):
    """Current local time and date for a place (default: Alex's home)."""
    place, err = _place(location)
    if err:
        return err
    try:
        from zoneinfo import ZoneInfo
        now = datetime.datetime.now(ZoneInfo(place["tz"]))
    except Exception:
        return "Sorry, I couldn't work out the time in %s." % place["label"]
    stamp = now.strftime("%A, %B %d, %I:%M %p").replace(" 0", " ")
    return "In %s it's %s." % (place["label"], stamp)


# ---------- public holidays (Nager.Date) ----------
COUNTRY_ALIASES = {"germany": "DE", "deutschland": "DE", "france": "FR", "austria": "AT",
                   "switzerland": "CH", "italy": "IT", "spain": "ES", "usa": "US",
                   "united states": "US", "america": "US", "uk": "GB",
                   "united kingdom": "GB", "england": "GB", "netherlands": "NL",
                   "poland": "PL", "ireland": "IE", "portugal": "PT", "belgium": "BE"}
HOME_REGION = cfg.server.home.region   # e.g. DE-BY (Bavaria) — regional-holiday filter


def _country_code(country):
    if not country or not country.strip():
        return "DE"
    c = country.strip()
    if len(c) == 2 and c.isalpha():
        return c.upper()
    return COUNTRY_ALIASES.get(c.lower())     # None → unknown


def get_holidays(country=None, when="next", scope="local"):
    """Public holidays for a country (default Germany), via the free Nager.Date API.

    when  : 'next' (upcoming) | 'year' (all this year)
    scope : 'local' (nationwide + Bavaria) | 'national' (nationwide only) | 'all'
    """
    cc = _country_code(country)
    if cc is None:
        return "I'm not sure which country you mean for holidays."
    when = (when or "next").lower()
    if when == "year":
        year = datetime.date.today().year
        data = _get_json("https://date.nager.at/api/v3/PublicHolidays/%d/%s" % (year, cc))
    else:
        data = _get_json("https://date.nager.at/api/v3/NextPublicHolidays/%s" % cc)
    if not isinstance(data, list):
        return "Sorry, I couldn't reach the holiday service right now."

    def keep(h):
        if scope == "all" or h.get("global"):
            return True
        if scope == "national":
            return False
        return cc == "DE" and HOME_REGION in (h.get("counties") or [])   # local = + Bavaria

    hs = [h for h in data if keep(h)]
    if not hs:
        return "No matching public holidays found."
    where = country.strip() if (country and country.strip() and cc != "DE") else "Germany"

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


# ---------- German train departures (dbf.finalrewind.org, IRIS realtime) ----------
STATION_ALIASES = {"munich": "München", "cologne": "Köln", "vienna": "Wien",
                   "nuremberg": "Nürnberg", "zurich": "Zürich", "brussels": "Brüssel",
                   "frankfurt": "Frankfurt(Main)"}


def _station_alias(name):
    return STATION_ALIASES.get(name.strip().lower(), name.strip())


def _dbf(query):
    return _get_json("https://dbf.finalrewind.org/%s?mode=json" % urllib.parse.quote(query))


def get_trains(station=None, to=None, count=3):
    """Live departures from a German station. Default station = Springfield (home).
    `to` filters to trains actually heading toward that city (onward route only)."""
    st = _station_alias(station) if (station and station.strip()) else cfg.server.home.station
    data = _dbf(st)
    # dbf now returns an "ambiguous station" doc with candidate codes instead of a
    # departures board for a plain name — resolve to the first candidate and retry.
    if isinstance(data, dict) and not data.get("departures") and data.get("candidates"):
        c = data["candidates"][0]
        st = c.get("name") or st
        if c.get("code"):
            data = _dbf(c["code"])
    if not isinstance(data, dict) or not isinstance(data.get("departures"), list):
        return "Sorry, I couldn't reach the train service for %s right now." % st
    deps = data["departures"]
    if not deps:
        return "No trains are departing %s in the next hour or so." % st

    target = _station_alias(to).lower() if (to and to.strip()) else None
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


# ---------- tool schemas + dispatch ----------
WEATHER_TOOL = {
    "name": "get_weather",
    "description": (
        "Get current weather or a forecast for any place, via the free Open-Meteo API. "
        "Use for anything about temperature, rain, wind, humidity, UV, or the forecast. "
        "Omit 'location' for Alex's home in Springfield, Germany; pass a city name "
        "(e.g. 'Munich', 'Paris', 'Tokyo') for anywhere else."),
    "input_schema": {
        "type": "object",
        "properties": {
            "location": {"type": "string",
                         "description": "City or place name. Omit for Springfield, Germany (home)."},
            "when": {"type": "string", "enum": ["now", "today", "tomorrow", "week"],
                     "description": "'now' = current conditions; 'today'/'tomorrow' = that day's "
                                    "forecast; 'week' = next 7 days. Default 'now'."},
            "units": {"type": "string", "enum": ["metric", "imperial"],
                      "description": "metric = °C/km/h (default), imperial = °F/mph."},
            "include": {"type": "array", "items": {"type": "string", "enum": VALID_INCLUDE},
                        "description": "Which details to report. Default: temperature, "
                                       "precipitation, wind, humidity."},
        },
        "required": [],
    },
}

TIME_TOOL = {
    "name": "get_time",
    "description": ("Get the current local time and date for a place. Omit 'location' for "
                    "Alex's home in Springfield, Germany; pass a city name for anywhere else."),
    "input_schema": {
        "type": "object",
        "properties": {
            "location": {"type": "string",
                         "description": "City or place name. Omit for Springfield, Germany (home)."},
        },
        "required": [],
    },
}

HOLIDAYS_TOOL = {
    "name": "get_holidays",
    "description": ("Public holidays for a country (default Germany), via the free Nager.Date "
                    "API. Use for 'when's the next holiday', 'is X a holiday', or this year's "
                    "holidays. Defaults to nationwide + Alex's state, Bavaria."),
    "input_schema": {
        "type": "object",
        "properties": {
            "country": {"type": "string", "description": "Country name or ISO code. Omit for Germany."},
            "when": {"type": "string", "enum": ["next", "year"],
                     "description": "'next' = upcoming holidays (default); 'year' = all this year."},
            "scope": {"type": "string", "enum": ["local", "national", "all"],
                      "description": "'local' = nationwide + Bavaria (default); 'national' = "
                                     "nationwide only; 'all' = every regional holiday."},
        },
        "required": [],
    },
}

TRAINS_TOOL = {
    "name": "get_trains",
    "description": ("Live train and S-Bahn departures from a German station (Deutsche Bahn "
                    "realtime). Use for 'when's my next train', departures, or a trip to another "
                    "city. Omit 'station' for Alex's home station, Springfield. Give 'to' to show "
                    "only trains heading toward a city (e.g. Munich)."),
    "input_schema": {
        "type": "object",
        "properties": {
            "station": {"type": "string", "description": "Departure station. Omit for Springfield (home)."},
            "to": {"type": "string", "description": "Only trains heading toward this city/station."},
            "count": {"type": "integer", "description": "How many departures to list (default 3)."},
        },
        "required": [],
    },
}

TOOLS = [WEATHER_TOOL, TIME_TOOL, HOLIDAYS_TOOL, TRAINS_TOOL]


def run_tool(name, inp):
    """Execute one of this module's tools. Returns a string, or None if `name`
    isn't ours (so the caller can try its own tools, e.g. play_music)."""
    inp = inp or {}
    if name == "get_weather":
        return get_weather(inp.get("location"), inp.get("when", "now"),
                           inp.get("units", "metric"), inp.get("include"))
    if name == "get_time":
        return get_time(inp.get("location"))
    if name == "get_holidays":
        return get_holidays(inp.get("country"), inp.get("when", "next"), inp.get("scope", "local"))
    if name == "get_trains":
        return get_trains(inp.get("station"), inp.get("to"), inp.get("count", 3))
    return None


if __name__ == "__main__":
    print("— default (Springfield, now) —\n", get_weather(), "\n")
    print("— Munich, week —\n", get_weather(location="Munich", when="week"), "\n")
    print("— imperial (unit flip) —\n", get_weather(units="imperial"), "\n")
    print("— include filter (temperature + uv only) —\n",
          get_weather(include=["temperature", "uv"]), "\n")
    print("— tomorrow —\n", get_weather(when="tomorrow"), "\n")
    print("— bad city —\n", get_weather(location="asdfqwerzzz"), "\n")
    print("— time (home) —\n", get_time(), "\n")
    print("— time (Tokyo) —\n", get_time("Tokyo"), "\n")
    print("— holidays (next, Germany, local=Bavaria) —\n", get_holidays(), "\n")
    print("— holidays (year, national only) —\n", get_holidays(when="year", scope="national"), "\n")
    print("— holidays (France) —\n", get_holidays(country="France"), "\n")
    print("— trains (Springfield, next) —\n", get_trains(), "\n")
    print("— trains (Springfield → Munich) —\n", get_trains(to="Munich"), "\n")
    print("— trains (bad station) —\n", get_trains(station="Zzxqwer"))
