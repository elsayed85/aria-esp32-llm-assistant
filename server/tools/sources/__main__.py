"""Live self-test of the keyless sources: `make test-tools` (needs network, no keys).

The unit suite covers the offline behaviour; this is the eyeball check that the four
services still answer in the shape we format, which is the failure mode that actually bites
(an API changes a field name and the spoken answer turns to 'unknown').
"""
from . import get_holidays, get_time, get_trains, get_weather

if __name__ == "__main__":
    print("— default (home, now) —\n", get_weather(), "\n")
    print("— Munich, week —\n", get_weather(location="Munich", when="week"), "\n")
    print("— imperial (unit flip) —\n", get_weather(units="imperial"), "\n")
    print("— include filter (temperature + uv only) —\n",
          get_weather(include=["temperature", "uv"]), "\n")
    print("— tomorrow —\n", get_weather(when="tomorrow"), "\n")
    print("— bad city —\n", get_weather(location="asdfqwerzzz"), "\n")
    print("— time (home) —\n", get_time(), "\n")
    print("— time (Tokyo) —\n", get_time("Tokyo"), "\n")
    print("— holidays (next, Germany, local=home region) —\n", get_holidays(), "\n")
    print("— holidays (year, national only) —\n", get_holidays(when="year", scope="national"), "\n")
    print("— holidays (France) —\n", get_holidays(country="France"), "\n")
    print("— trains (home, next) —\n", get_trains(), "\n")
    print("— trains (home → Munich) —\n", get_trains(to="Munich"), "\n")
    print("— trains (bad station) —\n", get_trains(station="Zzxqwer"))
