"""Offline city lookup: the packaged GeoNames list and small written lists."""
import gzip
import os
import unittest
from unittest import mock

from helpers import TempDirTestCase
from photoframe import places
from photoframe.catalog import US_STATES


class PackagedCitiesTests(unittest.TestCase):
    def test_cities(self):
        for lat, lon, expected in (
                (45.5202, -122.6742, ("Portland", "Oregon", "United States")),
                (35.0116, 135.7681, ("Kyoto", "Kyoto", "Japan")),
                (-33.8568, 151.2153, ("Sydney", "New South Wales", "Australia")),
                (78.2232, 15.6267, ("Longyearbyen", "Svalbard", "Svalbard and Jan Mayen"))):
            self.assertEqual(places.nearest_city(lat, lon), expected)

    def test_landmarks_give_the_city_and_not_a_section_of_it(self):
        for lat, lon, expected in ((35.0394, 135.7292, "Kyoto"), (48.8584, 2.2945, "Paris"),
                                   (51.5007, -0.1246, "London"), (43.2540, 5.3760, "Marseille")):
            self.assertEqual(places.nearest_city(lat, lon)[0], expected)

    def test_large_city_is_preferred_to_a_near_small_place(self):
        for lat, lon, expected in ((40.7484, -73.9857, "New York"), (41.9484, -87.6553, "Illinois"),
                                   (42.3467, -71.0972, "Massachusetts"), (37.7594, -122.5107, "California")):
            name, state, _country = places.nearest_city(lat, lon)
            self.assertEqual(state, expected)
            self.assertIn(name, ("New York City", "Manhattan", "Chicago", "Boston", "San Francisco"))

    def test_towns_near_a_large_city_keep_their_names(self):
        for lat, lon, expected in ((40.7440, -74.0324, "Hoboken"), (42.3736, -71.1097, "Cambridge"),
                                   (42.0451, -87.6877, "Evanston"), (35.6528, -97.4781, "Edmond"),
                                   (37.8716, -122.2727, "Berkeley"), (45.6387, -122.6615, "Vancouver")):
            self.assertEqual(places.nearest_city(lat, lon)[0], expected)

    def test_middle_of_an_ocean_has_no_city(self):
        self.assertIsNone(places.nearest_city(30.0, -45.0))
        self.assertIsNone(places.nearest_city(-48.9, -123.4))

    def test_file_is_complete_and_in_search_order(self):
        with gzip.open(places.DATA_PATH, "rt", encoding="utf-8", newline="\n") as fh:
            rows = [line.rstrip("\n").split("\t") for line in fh]
        order = [((int(lat) + 90000) // 100, int(lon)) for lat, lon, *_ in rows]
        self.assertEqual(order, sorted(order))
        self.assertTrue(all(len(r) == 6 and int(r[2]) > 0 and r[3] and r[5] for r in rows))
        self.assertEqual({r[4] for r in rows if r[5] == "United States"}, set(US_STATES))


class WrittenCitiesTests(TempDirTestCase):
    def use(self, data, name="cities.tsv.gz"):
        path = os.path.join(self.tmp, name)
        if data is not None:
            with open(path, "wb") as fh:
                fh.write(data)
        patcher = mock.patch.object(places, "DATA_PATH", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def use_rows(self, *rows):
        """Each row is (latitude, longitude, name) and an optional population in thousands."""
        self.use(gzip.compress("".join("%d\t%d\t%d\t%s\t\tX\n" % (r[0], r[1], (r[3:] or (1,))[0], r[2])
                                       for r in rows).encode("utf-8")))

    def name(self, lat, lon):
        place = places.nearest_city(lat, lon)
        return place and place[0]

    def test_nearest_city_across_the_180_degree_meridian(self):
        self.use_rows((-17000, -179990, "East"), (-17000, 179700, "West"))
        self.assertEqual(self.name(-17.0, 179.99), "East")
        self.assertEqual(self.name(-17.0, 180.0), "East")
        self.assertEqual(self.name(-17.0, -180.0), "East")
        self.assertEqual(self.name(-17.0, 179.8), "West")

    def test_high_latitudes_use_true_distance(self):
        # At 85 N, 4 degrees of longitude (39 km) is less than 0.4 degrees of latitude (44 km).
        self.use_rows((85000, 4000, "Beside"), (85400, 0, "North"))
        self.assertEqual(self.name(85.0, 0.0), "Beside")
        self.assertEqual(self.name(85.0, -1.0), "North")

    def test_search_goes_over_the_pole(self):
        self.use_rows((89900, 0, "Pole"))  # 22 km
        self.assertEqual(self.name(89.9, 180.0), "Pole")
        self.assertEqual(self.name(89.9, -90.0), "Pole")

    def test_limit_is_50_km(self):
        self.use_rows((0, 10000, "Equator"))
        self.assertEqual(self.name(0.44, 10.0), "Equator")  # 48.9 km
        self.assertIsNone(self.name(0.46, 10.0))            # 51.1 km
        self.assertEqual(self.name(0.0, 9.56), "Equator")
        self.assertIsNone(self.name(0.0, 9.54))

    def test_population_counts_only_in_the_reach_of_the_city(self):
        self.use_rows((0, 10000, "Metropolis", 1000), (0, 10120, "Village"))
        self.assertEqual(self.name(0.0, 10.08), "Metropolis")  # 8.9 km, reach 10 km
        self.assertEqual(self.name(0.0, 10.095), "Village")    # 10.6 km
        self.assertEqual(self.name(0.0, 10.12), "Village")

    def test_missing_state_is_none(self):
        self.use_rows((0, 10000, "Equator"))
        self.assertEqual(places.nearest_city(0, 10), ("Equator", None, "X"))

    def test_invalid_coordinates_have_no_city(self):
        self.use_rows((0, 0, "Null Island"), (90000, 180000, "Corner"))
        for lat, lon in ((0, 0), (0.0, -0.0), (None, None), (1, None), ("0.1", "0.1"), (True, True),
                         (float("nan"), 0.1), (0.1, float("inf")), (90.1, 180), (90, 180.1), (10 ** 400, 1)):
            self.assertIsNone(places.nearest_city(lat, lon), (lat, lon))
        self.assertEqual(self.name(0.0, 0.01), "Null Island")
        self.assertEqual(self.name(90, 180), "Corner")

    def test_missing_or_damaged_file_means_no_place(self):
        good = gzip.compress(b"0\t10000\t1\tEquator\t\tX\n" * 500)
        for i, data in enumerate((None, b"", b"not gzip", good[:-12], good[:20] + b"\x00\xff" + good[22:],
                                  gzip.compress(b"0\t10000\n"), gzip.compress(b"x\ty\t1\tz\t\tX\n"),
                                  gzip.compress(b"999999\t10000\t1\tBad\t\tX\n"))):
            with self.subTest(i):
                self.use(data, "damaged-%d.gz" % i)
                self.assertIsNone(places.nearest_city(0.0, 10.0))


if __name__ == "__main__":
    unittest.main()
