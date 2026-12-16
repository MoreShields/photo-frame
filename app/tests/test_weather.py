import unittest

from helpers import TempDirTestCase
from photoframe.weather import (FORECAST_URL, GEOCODE_URL, Weather, WeatherError, forecast, geocode)

PLACES = [
    {"name": "Austin", "latitude": 30.27, "longitude": -97.74, "timezone": "America/Chicago",
     "country_code": "US", "admin1": "Texas", "postcodes": ["78701", "78702"]},
    {"name": "Allston", "latitude": 42.35, "longitude": -71.13, "timezone": "America/New_York",
     "country_code": "US", "admin1": "Massachusetts", "postcodes": ["02134"]},
]

FORECAST = {
    "current": {"temperature_2m": 44.8, "apparent_temperature": 40.1, "relative_humidity_2m": 73,
                "weather_code": 0, "wind_speed_10m": 3.9, "is_day": 0},
    "daily": {"time": ["2026-12-10", "2026-12-11"], "weather_code": [61, 95],
              "temperature_2m_max": [67.7, 68.2], "temperature_2m_min": [41.7, 39.6],
              "precipitation_probability_max": [40, None]},
}


def fake_open_meteo(url, params):
    """Stand-in for Open-Meteo: geocoding by name or postal code, and one fixed forecast."""
    if url == GEOCODE_URL:
        hits = [p for p in PLACES if params["name"] in p["postcodes"]]
        return {"results": hits} if hits else {"generationtime_ms": 0.1}
    if url == FORECAST_URL:
        return FORECAST
    raise AssertionError(url)


class GeocodeTests(unittest.TestCase):
    def test_zip_code(self):
        self.assertEqual(geocode("78701", fake_open_meteo), {
            "name": "Austin, Texas", "zip": "78701", "latitude": 30.27, "longitude": -97.74,
            "timeZone": "America/Chicago", "countryCode": "US"})
        self.assertEqual(geocode("02134", fake_open_meteo)["name"], "Allston, Massachusetts")

    def test_prefers_place_that_lists_the_zip(self):
        other = dict(PLACES[1], postcodes=[])
        found = geocode("78701", lambda url, params: {"results": [other, PLACES[0]]})
        self.assertEqual(found["name"], "Austin, Texas")

    def test_bad_or_unknown_zip(self):
        for query in ("99999", "Austin", "7870", "787011", "", " 78701", "７８７０１", None):
            with self.assertRaises(WeatherError, msg=repr(query)):
                geocode(query, fake_open_meteo)


class ForecastTests(unittest.TestCase):
    def test_units_follow_country(self):
        us = forecast({"latitude": 1, "longitude": 1, "timeZone": "UTC", "countryCode": "US"}, fake_open_meteo)
        self.assertEqual(us["current"], {"temp": 45, "cond": "night", "label": "Clear", "feels": 40,
                                         "wind": 4, "humidity": 73})
        self.assertEqual(us["days"][0], {"date": "2026-12-10", "cond": "rain", "label": "Light rain",
                                         "hi": 68, "lo": 42, "pop": 40})
        self.assertEqual(us["days"][1]["cond"], "storm")
        self.assertEqual(us["days"][1]["pop"], 0)
        self.assertEqual(us["windUnit"], "mph")
        seen = []
        forecast({"latitude": 1, "longitude": 1, "timeZone": "UTC", "countryCode": "NO"},
                 lambda url, params: seen.append(params) or FORECAST)
        self.assertEqual((seen[0]["temperature_unit"], seen[0]["wind_speed_unit"]), ("celsius", "kmh"))

    def test_bad_answer(self):
        with self.assertRaises(WeatherError):
            forecast({"latitude": 1, "longitude": 1, "timeZone": "UTC", "countryCode": "US"},
                     lambda url, params: {"current": {}})


class WeatherCacheTests(TempDirTestCase):
    def test_refresh_caches_per_location(self):
        now = [1000.0]
        place = {"loc": geocode("78701", fake_open_meteo)}
        w = Weather(self.state_dir(), lambda: place["loc"], fake_open_meteo, clock=lambda: now[0])
        self.assertIsNone(w.view())
        self.assertTrue(w.due())
        w.refresh()
        self.assertEqual(w.view()["place"], "Austin, Texas")
        self.assertFalse(w.due())
        now[0] += 901
        self.assertTrue(w.due())

        # The cache survives a restart, and a new location hides the old forecast.
        again = Weather(self.state_dir(), lambda: place["loc"], fake_open_meteo, clock=lambda: now[0])
        self.assertEqual(again.view()["current"]["temp"], 45)
        place["loc"] = geocode("02134", fake_open_meteo)
        self.assertIsNone(again.view())
        place["loc"] = None
        self.assertIsNone(again.view())
        self.assertFalse(again.due())

    def test_failed_refresh_keeps_last_forecast(self):
        now = [1000.0]
        loc = geocode("78701", fake_open_meteo)
        w = Weather(self.state_dir(), lambda: loc, fake_open_meteo, clock=lambda: now[0])
        w.refresh()

        def offline(url, params):
            raise WeatherError("offline")
        w.fetch = offline
        now[0] += 901
        w.refresh()
        self.assertEqual(w.view()["current"]["temp"], 45)
        self.assertFalse(w.due())  # waits before the next try
        now[0] += 60
        self.assertTrue(w.due())


if __name__ == "__main__":
    unittest.main()
