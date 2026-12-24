"""Offline reverse geocoding: coordinates to the nearest city.

``cities.tsv.gz`` holds one city per line: latitude and longitude in
thousandths of a degree, population in thousands (minimum 1), name, state,
country. Lines are in order of latitude band (0.1 degree), then longitude.
``app/tools/build_cities.py`` makes the file from GeoNames data
(https://www.geonames.org/, CC BY 4.0).
"""
import functools
import gzip
import logging
import math
import os
from array import array
from bisect import bisect_left, bisect_right

log = logging.getLogger(__name__)

DATA_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cities.tsv.gz")
UNITS = 1000                 # file units per degree
BAND = 100                   # file units per latitude band
EARTH_RADIUS_KM = 6371.0
SEARCH_KM = 50


def nearest_city(latitude, longitude):
    """(city, state or None, country) nearest to the coordinates, or None.

    The list has one point for each city, not its borders. A point in the reach
    of a large city can thus be nearer to the center of a small town next to it.
    In its reach, 10 km for 1 million persons with the area in proportion to the
    population, the distance of a city counts less as its population increases.

    None also means coordinates that are not valid, or no usable city file.
    Coordinates of exactly 0,0 mean that a camera had no position.
    """
    for value, limit in ((latitude, 90), (longitude, 180)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not -limit <= value <= limit:
            return None
    if latitude == 0 and longitude == 0:
        return None
    cities = _load(DATA_PATH)
    return cities.nearest(latitude, longitude) if cities else None


@functools.lru_cache(maxsize=1)
def _load(path):
    try:
        return _Cities(path)
    except Exception as exc:
        log.warning("city list is not usable; photos have no place (%s)", type(exc).__name__)
        return None


class _Cities(object):
    """The city file in memory. Lines stay as bytes, to keep memory use low."""

    def __init__(self, path):
        self.text = bytearray()
        self.offsets, self.lats, self.lons = array("I"), array("i"), array("i")
        self.thousands = array("I")  # population
        self.starts = array("I")  # index of the first city of each latitude band
        with gzip.open(path, "rb") as fh:
            for line in fh:
                lat, lon, thousands, _name, _state, _country = line.split(b"\t")
                lat = int(lat)
                band = self._band(lat)
                if not 0 <= band <= self._band(90 * UNITS):
                    raise ValueError("latitude")
                while len(self.starts) <= band:
                    self.starts.append(len(self.lats))
                self.lats.append(lat)
                self.lons.append(int(lon))
                self.thousands.append(int(thousands))
                self.offsets.append(len(self.text))
                self.text += line

    @staticmethod
    def _band(lat):
        return (lat + 90 * UNITS) // BAND

    def nearest(self, latitude, longitude):
        index = self._nearest_index(latitude, longitude)
        if index is None:
            return None
        start = self.offsets[index]
        line = self.text[start:self.text.index(b"\n", start)].decode("utf-8")
        _lat, _lon, _thousands, name, state, country = line.split("\t")
        return name, state or None, country

    def _nearest_index(self, latitude, longitude):
        angle = SEARCH_KM / EARTH_RADIUS_KM
        phi, lam, cos_phi = math.radians(latitude), math.radians(longitude), math.cos(math.radians(latitude))
        # Longitude width of the search circle. A circle over a pole has all longitudes.
        over_pole = abs(phi) + angle >= math.pi / 2
        width = 180 if over_pole else math.degrees(math.asin(math.sin(angle) / cos_phi))
        height = math.degrees(angle)
        first = max(0, self._band(math.floor((latitude - height) * UNITS)))
        last = min(len(self.starts) - 1, self._band(math.ceil((latitude + height) * UNITS)))
        limit, best, index = math.sin(angle / 2) ** 2, math.inf, None
        for band in range(first, last + 1):
            low = self.starts[band]
            high = self.starts[band + 1] if band + 1 < len(self.starts) else len(self.lats)
            for turn in (-360, 0, 360):  # the circle can cross the 180 degree meridian
                west = bisect_left(self.lons, (longitude + turn - width) * UNITS, low, high)
                east = bisect_right(self.lons, (longitude + turn + width) * UNITS, west, high)
                for i in range(west, east):
                    lat, lon = math.radians(self.lats[i] / UNITS), math.radians(self.lons[i] / UNITS)
                    haversine = math.sin((lat - phi) / 2) ** 2 \
                        + cos_phi * math.cos(lat) * math.sin((lon - lam) / 2) ** 2
                    if haversine > limit:
                        continue
                    km = 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(haversine))
                    if km * km <= self.thousands[i] / 10:  # in the reach of the city
                        km /= self.thousands[i] ** 0.25
                    if km < best:
                        best, index = km, i
        return index
