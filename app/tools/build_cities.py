"""Make app/photoframe/cities.tsv.gz from GeoNames data (CC BY 4.0). Stdlib only.

Usage: python3 -I app/tools/build_cities.py DIRECTORY
DIRECTORY holds cities500.zip, admin1CodesASCII.txt and countryInfo.txt from
https://download.geonames.org/export/dump/. See photoframe/places.py for the
output format.
"""
import collections
import gzip
import io
import math
import os
import re
import sys
import zipfile

OUTPUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "photoframe", "cities.tsv.gz")
# Cities, towns, villages and seats of government. Other codes are city
# sections, farms, localities, and historical, abandoned or destroyed places.
FEATURES = {"PPL", "PPLA", "PPLA2", "PPLA3", "PPLA4", "PPLA5", "PPLC", "PPLG", "PPLS"}
# Lists, remarks, numbered sections, and Greek, Cyrillic or other non-Latin letters.
BAD_NAME = re.compile("[/(;,\u0370-\u1dff]|[^0-9] [0-9]")
BIG_CITY = 100000  # population


def table(path, value_column):
    with open(path, encoding="utf-8") as fh:
        rows = [line.rstrip("\n").split("\t") for line in fh if line.strip() and not line.startswith("#")]
    return {row[0]: row[value_column].strip() for row in rows}


def without_sections(cities):
    """Remove the places that are part of a big city.

    GeoNames gives many city sections the code of a town. A place is a section
    if it has less than 10% of the population of a big city in the same state
    and is in its built-up area: a circle of 5 km for 1 million persons, with
    the area in proportion to the population.
    """
    states = collections.defaultdict(list)
    for city in cities:
        states[city["country"], city["state"]].append(city)
    kept = []
    for group in states.values():
        big = [c for c in group if c["population"] >= BIG_CITY]
        for city in group:
            lat_km, lon_km = 111.2, 111.2 * math.cos(math.radians(city["lat"]))
            if not any(city["population"] < b["population"] / 10
                       and math.hypot((city["lat"] - b["lat"]) * lat_km, (city["lon"] - b["lon"]) * lon_km)
                       <= 5 * math.sqrt(b["population"] / 1e6) for b in big):
                kept.append(city)
    return kept


def main(directory):
    states = table(os.path.join(directory, "admin1CodesASCII.txt"), 1)
    countries = table(os.path.join(directory, "countryInfo.txt"), 4)
    cities = []
    with zipfile.ZipFile(os.path.join(directory, "cities500.zip")) as archive, \
            archive.open("cities500.txt") as raw:
        for line in io.TextIOWrapper(raw, encoding="utf-8", newline="\n"):
            row = line.rstrip("\n").split("\t")
            name, feature, country, state = row[1].strip(), row[7], row[8], row[10]
            if feature not in FEATURES or not name or BAD_NAME.search(name):
                continue
            cities.append({"name": name, "lat": float(row[4]), "lon": float(row[5]), "population": int(row[14]),
                           "state": states.get(country + "." + state, ""), "country": countries[country]})
    lines = set()
    for city in without_sections(cities):
        lat, lon = round(city["lat"] * 1000), round(city["lon"] * 1000)
        lines.add(((lat + 90000) // 100, lon, lat, max(1, city["population"] // 1000),
                   city["name"], city["state"], city["country"]))
    text = "".join("%d\t%d\t%d\t%s\t%s\t%s\n" % (lat, lon, thousands, name, state, country)
                   for _band, lon, lat, thousands, name, state, country in sorted(lines))
    data = gzip.compress(text.encode("utf-8"), 9, mtime=0)
    with open(OUTPUT, "wb") as fh:
        fh.write(data)
    print("%d cities, %d bytes" % (len(lines), len(data)))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    main(sys.argv[1])
