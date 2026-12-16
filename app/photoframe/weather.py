"""Household location lookup and weather forecast from Open-Meteo (no API key)."""
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

from .provider_files import read_json, write_json

log = logging.getLogger(__name__)

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
REFRESH_SECONDS = 900
RETRY_SECONDS = 60
MAX_RESPONSE = 1 << 20
FORECAST_DAYS = 5

# Countries that use °F and mph.
IMPERIAL = frozenset({"US", "PR", "GU", "VI", "AS", "MP", "UM", "LR", "MM", "BS", "BZ", "KY", "PW", "FM", "MH"})

# WMO weather code -> (icon key, label).
CONDITIONS = {
    0: ("clear", "Clear"), 1: ("clear", "Mostly clear"), 2: ("partly", "Partly cloudy"), 3: ("cloudy", "Cloudy"),
    45: ("fog", "Fog"), 48: ("fog", "Freezing fog"),
    51: ("rain", "Light drizzle"), 53: ("rain", "Drizzle"), 55: ("rain", "Heavy drizzle"),
    56: ("rain", "Freezing drizzle"), 57: ("rain", "Freezing drizzle"),
    61: ("rain", "Light rain"), 63: ("rain", "Rain"), 65: ("rain", "Heavy rain"),
    66: ("rain", "Freezing rain"), 67: ("rain", "Freezing rain"),
    71: ("snow", "Light snow"), 73: ("snow", "Snow"), 75: ("snow", "Heavy snow"), 77: ("snow", "Snow grains"),
    80: ("rain", "Light showers"), 81: ("rain", "Showers"), 82: ("rain", "Heavy showers"),
    85: ("snow", "Snow showers"), 86: ("snow", "Heavy snow showers"),
    95: ("storm", "Thunderstorm"), 96: ("storm", "Thunderstorm"), 99: ("storm", "Thunderstorm"),
}


ZIP_RE = re.compile(r"[0-9]{5}")


class WeatherError(ValueError):
    pass


def fetch_json(url, params):
    """GET a JSON document from a fixed Open-Meteo endpoint."""
    req = urllib.request.Request(url + "?" + urlencode(params), headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = resp.read(MAX_RESPONSE + 1)
    except (urllib.error.URLError, OSError) as exc:
        raise WeatherError("Couldn’t reach the weather service. Check the frame’s internet connection.") from exc
    if len(data) > MAX_RESPONSE:
        raise WeatherError("The weather service sent too much data.")
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise WeatherError("The weather service sent an unreadable answer.") from exc


def geocode(zip_code, fetch=fetch_json):
    """Resolve a US ZIP code to {name, zip, latitude, longitude, timeZone, countryCode}."""
    if not isinstance(zip_code, str) or not ZIP_RE.fullmatch(zip_code):
        raise WeatherError("Enter a 5-digit ZIP code.")
    doc = fetch(GEOCODE_URL, {"name": zip_code, "count": 10, "countryCode": "US", "language": "en",
                              "format": "json"})
    results = [r for r in (doc.get("results") or []) if isinstance(r, dict)] if isinstance(doc, dict) else []
    # Prefer the place that lists this ZIP code.
    results.sort(key=lambda r: zip_code not in (r.get("postcodes") or ()))
    for r in results:
        try:
            lat, lon, tz, name = float(r["latitude"]), float(r["longitude"]), r["timezone"], r["name"]
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(tz, str) and tz and isinstance(name, str) and name:
            label = ", ".join(p for p in (name, r.get("admin1")) if isinstance(p, str) and p)
            return {"name": label, "zip": zip_code, "latitude": lat, "longitude": lon, "timeZone": tz,
                    "countryCode": "US"}
    raise WeatherError("Couldn’t find ZIP code %s." % zip_code)


def _round(value):
    return int(round(value)) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _condition(code):
    return CONDITIONS.get(_round(code), ("cloudy", "Cloudy"))


def forecast(location, fetch=fetch_json):
    """Current conditions and a daily forecast for a resolved location."""
    imperial = location.get("countryCode") in IMPERIAL
    doc = fetch(FORECAST_URL, {
        "latitude": location["latitude"], "longitude": location["longitude"], "timezone": location["timeZone"],
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,weather_code,wind_speed_10m,is_day",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
        "temperature_unit": "fahrenheit" if imperial else "celsius",
        "wind_speed_unit": "mph" if imperial else "kmh",
        "forecast_days": FORECAST_DAYS,
    })
    try:
        cur, daily = doc["current"], doc["daily"]
        cond, label = _condition(cur.get("weather_code"))
        if cond == "clear" and cur.get("is_day") == 0:
            cond = "night"
        days = []
        for i, date in enumerate(daily["time"]):
            dcond, dlabel = _condition(daily["weather_code"][i])
            days.append({"date": date, "cond": dcond, "label": dlabel,
                         "hi": _round(daily["temperature_2m_max"][i]), "lo": _round(daily["temperature_2m_min"][i]),
                         "pop": _round((daily.get("precipitation_probability_max") or [None] * (i + 1))[i]) or 0})
        current = {"temp": _round(cur["temperature_2m"]), "cond": cond, "label": label,
                   "feels": _round(cur.get("apparent_temperature")),
                   "wind": _round(cur.get("wind_speed_10m")), "humidity": _round(cur.get("relative_humidity_2m"))}
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise WeatherError("The weather service sent an unexpected answer.") from exc
    if current["temp"] is None or not days:
        raise WeatherError("The weather service sent an incomplete forecast.")
    return {"current": current, "days": days, "windUnit": "mph" if imperial else "km/h"}


def _same_place(a, b):
    keys = ("latitude", "longitude", "timeZone", "countryCode")
    return bool(a and b) and all(a.get(k) == b.get(k) for k in keys)


class Weather:
    """Keeps the latest forecast for the household location in <state_dir>/weather.json.

    `location` is a callable that returns the resolved location dict or None.
    The cache survives restarts, so the dashboard shows the last forecast while offline.
    """

    def __init__(self, state_dir, location, fetch=fetch_json, clock=time.time):
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self.path = os.path.join(state_dir, "weather.json")
        self.location = location
        self.fetch = fetch
        self.clock = clock
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.wake = threading.Event()
        self.cache = read_json(self.path) or {}
        self.last_attempt = 0.0

    def geocode(self, zip_code):
        return geocode(zip_code, self.fetch)

    def view(self):
        """Forecast for the current location, or None when there is none yet."""
        loc = self.location()
        with self.lock:
            cache = self.cache
        if not loc or not _same_place(cache.get("location"), loc) or "forecast" not in cache:
            return None
        return dict(cache["forecast"], place=loc["name"], updated=cache.get("updated"))

    def due(self):
        loc = self.location()
        if not loc:
            return False
        with self.lock:
            cache = self.cache
        if self.clock() - self.last_attempt < RETRY_SECONDS:
            return False
        if not _same_place(cache.get("location"), loc):
            return True
        age = self.clock() - (cache.get("updated") or 0)
        return age >= REFRESH_SECONDS

    def refresh(self):
        loc = self.location()
        if not loc:
            return
        self.last_attempt = self.clock()
        try:
            data = forecast(loc, self.fetch)
        except WeatherError as exc:
            log.warning("weather refresh failed: %s", exc)
            return
        doc = {"location": loc, "forecast": data, "updated": self.clock()}
        with self.lock:
            try:
                write_json(self.path, doc)
            except OSError as exc:
                log.warning("couldn’t save the weather cache: %s", type(exc).__name__)
            self.cache = doc

    def poke(self):
        """Fetch a new forecast now, for example after the location changes."""
        self.last_attempt = 0.0
        self.wake.set()

    def run(self):
        while not self.stop.is_set():
            if self.due():
                self.refresh()
            self.wake.wait(30)
            self.wake.clear()
