"""Current conditions and forecasts from Open-Meteo (open-meteo.com), keyless.

The formatting is the point: the result is read aloud, so numbers lose a trailing ".0",
wind directions become compass words, and the caller picks which sections to include
instead of getting a wall of every variable.
"""
import datetime
import urllib.parse

from .http import get_json
from .places import place

FORECAST_URL = "https://api.open-meteo.com/v1/forecast?"

# Canonical WMO weather-interpretation codes (Open-Meteo returns these as ints).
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
WHENS = ("now", "today", "tomorrow", "week")

CURRENT_VARS = ["temperature_2m", "relative_humidity_2m", "apparent_temperature", "is_day",
                "precipitation", "weather_code", "cloud_cover", "pressure_msl",
                "wind_speed_10m", "wind_direction_10m", "wind_gusts_10m", "uv_index"]
DAILY_VARS = ["weather_code", "temperature_2m_max", "temperature_2m_min",
              "precipitation_sum", "precipitation_probability_max",
              "wind_speed_10m_max", "wind_gusts_10m_max", "uv_index_max", "sunrise", "sunset"]


# ---------- speech-shaped formatting ----------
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


# ---------- the source ----------
def get_weather(location=None, when="now", units="metric", include=None):
    """Current conditions or a forecast for a place (default: home).

    when     : 'now' | 'today' | 'tomorrow' | 'week'
    units    : 'metric' (°C, km/h, mm) | 'imperial' (°F, mph, inch)
    include  : subset of VALID_INCLUDE selecting which detail sections to report
    """
    where, err = place(location)
    if err:
        return err
    when = (when or "now").lower()
    if when not in WHENS:
        when = "now"
    inc = [i for i in (include or DEFAULT_INCLUDE) if i in VALID_INCLUDE] or DEFAULT_INCLUDE

    params = {"latitude": where["lat"], "longitude": where["lon"], "timezone": where["tz"]}
    if units == "imperial":
        params.update(temperature_unit="fahrenheit", wind_speed_unit="mph",
                      precipitation_unit="inch")
    if when == "now":
        params["current"] = ",".join(CURRENT_VARS)
        params["daily"] = "temperature_2m_max,temperature_2m_min"   # today's range as context
        params["forecast_days"] = 1
    else:
        params["daily"] = ",".join(DAILY_VARS)
        params["forecast_days"] = FORECAST_DAYS[when]

    data = get_json(FORECAST_URL + urllib.parse.urlencode(params))
    if not data or ("current" not in data and "daily" not in data):
        return "Sorry, I couldn't reach the weather service for %s right now." % where["label"]

    return _fmt_now(where, data, inc) if when == "now" else _fmt_daily(where, data, inc, when)


def _fmt_now(where, data, inc):
    cur, cu = data["current"], data["current_units"]
    tu, wu, pu = (_unit(cu["temperature_2m"]), _unit(cu["wind_speed_10m"]),
                  _unit(cu["precipitation"]))
    cond = WMO.get(cur["weather_code"], "unknown conditions")
    out = ["Weather in %s at %s local time: %s." % (where["label"], cur["time"][-5:], cond)]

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


def _fmt_daily(where, data, inc, when):
    day, du = data["daily"], data["daily_units"]
    tu, wu, pu = (_unit(du["temperature_2m_max"]), _unit(du["wind_speed_10m_max"]),
                  _unit(du["precipitation_sum"]))
    idxs = [1] if when == "tomorrow" else range(len(day["time"]))
    header = {"today": "Today in", "tomorrow": "Tomorrow in"}.get(when, "7-day forecast for")
    lines = ["%s %s:" % (header, where["label"])]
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


__all__ = ["get_weather", "WMO", "VALID_INCLUDE", "DEFAULT_INCLUDE", "WHENS"]
