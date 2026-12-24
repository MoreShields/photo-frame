import random
import unittest
from collections import Counter

from helpers import FIXTURE_CATALOG, TempDirTestCase, photo
from photoframe.catalog import Catalog, CatalogError
from photoframe import slides


def ids(photos):
    return [p.id for p in photos]


class FixtureCatalogTests(unittest.TestCase):
    def setUp(self):
        self.cat = Catalog.load(FIXTURE_CATALOG)

    def test_all_fixture_files_exist_and_are_png(self):
        self.assertGreaterEqual(len(self.cat.photos), 10)
        orientations = Counter(p.is_portrait for p in self.cat.photos.values())
        self.assertTrue(orientations[True] and orientations[False])
        for p in self.cat.photos.values():
            self.assertTrue(p.is_readable(), p.path)
            with open(p.path, "rb") as fh:
                self.assertEqual(fh.read(8), b"\x89PNG\r\n\x1a\n")

    def test_duplicate_album_names_have_distinct_ids(self):
        names = Counter(a.name for a in self.cat.albums)
        self.assertEqual(names["Family"], 2)
        self.assertEqual(len({a.id for a in self.cat.albums}), len(self.cat.albums))

    def test_captions(self):
        p = self.cat.photos
        self.assertEqual(p["kyoto-temple-gate"].place, "Kyoto, Japan")
        self.assertEqual(p["portland-rose-garden"].place, "Portland, OR")
        self.assertIsNone(p["winter-backyard"].place)
        # Local capture date, not UTC (08:15 +09:00 is Apr 1 in UTC).
        self.assertEqual(p["kyoto-temple-gate"].date_label, "2024-04-02")

    def test_fixture_pairings(self):
        p = self.cat.photos
        japan = [p[i] for i in self.cat.albums_by_id["fixture:japan-2024"].photo_ids]
        # Same city beats nearer same-country; bamboo-close is < 10 minutes away.
        self.assertEqual(slides.find_partner(p["kyoto-bamboo-path"], japan).id, "kyoto-lantern-street")
        # Osaka has no same-city partner: nearest same-country one wins.
        self.assertEqual(slides.find_partner(p["osaka-castle-tower"], japan).id, "kyoto-lantern-street")
        oregon = [p[i] for i in self.cat.albums_by_id["fixture:oregon-coast"].photo_ids]
        # Ten days apart: found in the 14-day window.
        self.assertEqual(slides.find_partner(p["portland-rose-garden"], oregon).id, "cannon-beach-rock")


class CatalogValidationTests(TempDirTestCase):
    def test_rejects_file_outside_catalog_dir(self):
        path = self.write_catalog([], [photo("a", "2024-01-01T00:00:00+00:00", file="img/a.png")])
        import json
        with open(path) as fh:
            doc = json.load(fh)
        doc["photos"][0]["file"] = "../../etc/passwd.png"
        with open(path, "w") as fh:
            json.dump(doc, fh)
        with self.assertRaises(CatalogError):
            Catalog.load(path)

    def test_rejects_naive_timestamp_and_unknown_member(self):
        with self.assertRaises(CatalogError):
            Catalog.load(self.write_catalog([], [photo("a", "2024-01-01T00:00:00")]))
        with self.assertRaises(CatalogError):
            Catalog.load(self.write_catalog([{"id": "x", "name": "X", "photoIds": ["nope"]}], []))


class OverlapTests(TempDirTestCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        photos = [photo("shared", "2024-01-01T12:00:00+00:00", w=900, h=600),
                  photo("only-a", "2024-02-01T12:00:00+00:00", w=900, h=600),
                  photo("only-b", "2024-03-01T12:00:00+00:00", w=900, h=600)]
        albums = [{"id": "a", "name": "Same", "photoIds": ["shared", "only-a"]},
                  {"id": "b", "name": "Same", "photoIds": ["shared", "only-b"]}]
        self.cat = Catalog.load(self.write_catalog(albums, photos))

    def test_photo_in_two_selected_albums_has_two_entries(self):
        entries = slides.eligible_entries(self.cat, ["a", "b"])
        self.assertEqual(Counter(p.id for _, p in entries),
                         Counter({"shared": 2, "only-a": 1, "only-b": 1}))

    def test_deselecting_one_album_leaves_one_entry(self):
        entries = slides.eligible_entries(self.cat, ["b"])
        self.assertEqual(sorted(p.id for _, p in entries), ["only-b", "shared"])
        self.assertEqual(slides.eligible_photo_ids(self.cat, ["a"]), {"shared", "only-a"})

    def test_draw_is_weighted_by_entries(self):
        rng = random.Random(1234)
        counts = Counter(ids(slides.pick_slide(self.cat, ["a", "b"], rng))[0] for _ in range(8000))
        ratio = counts["shared"] / float(counts["only-a"])
        self.assertAlmostEqual(ratio, 2.0, delta=0.2)

    def test_empty_selection_is_empty_rotation(self):
        self.assertEqual(slides.pick_slide(self.cat, []), [])
        self.assertEqual(slides.pick_slide(self.cat, ["missing-album"]), [])


class PairingTests(TempDirTestCase):
    def load(self, photos, members=None, missing=()):
        albums = [{"id": "trip", "name": "Trip", "photoIds": members or [p["id"] for p in photos]}]
        if members:
            albums.append({"id": "other", "name": "Other",
                           "photoIds": [p["id"] for p in photos if p["id"] not in members]})
        return Catalog.load(self.write_catalog(albums, photos, missing))

    def always_first(self):
        class First(object):
            def choice(self, seq):
                return seq[0]
        return First()

    def test_three_day_window_beats_closer_city_in_fourteen(self):
        cat = self.load([
            photo("p", "2024-05-10T12:00:00+00:00", city="Rome", country="Italy"),
            photo("near", "2024-05-12T12:00:00+00:00", city="Milan", country="Italy"),
            photo("far-city", "2024-05-18T12:00:00+00:00", city="Rome", country="Italy"),
        ])
        self.assertEqual(ids(slides.pick_slide(cat, ["trip"], self.always_first())), ["p", "near"])

    def test_undated_portraits_are_shown_alone(self):
        cat = self.load([photo("p", "2024-05-10T12:00:00+00:00"), photo("undated", "2024-05-11T12:00:00+00:00")])
        cat.photos["undated"].taken_at = None
        photos = list(cat.photos.values())
        for p in photos:
            self.assertIsNone(slides.find_partner(p, photos))

    def test_city_then_country_then_time(self):
        cat = self.load([
            photo("p", "2024-05-10T12:00:00+00:00", city="Rome", country="Italy"),
            photo("elsewhere", "2024-05-10T13:00:00+00:00", city="Paris", country="France"),
            photo("country", "2024-05-10T14:00:00+00:00", city="Milan", country="Italy"),
            photo("city", "2024-05-11T20:00:00+00:00", city="Rome", country="Italy"),
        ])
        candidates = list(cat.photos.values())
        self.assertEqual(slides.find_partner(cat.photos["p"], candidates).id, "city")
        candidates = [c for c in candidates if c.id != "city"]
        self.assertEqual(slides.find_partner(cat.photos["p"], candidates).id, "country")
        candidates = [c for c in candidates if c.id != "country"]
        self.assertEqual(slides.find_partner(cat.photos["p"], candidates).id, "elsewhere")

    def test_partner_must_be_ten_minutes_apart_and_portrait(self):
        cat = self.load([
            photo("p", "2024-05-10T12:00:00+00:00"),
            photo("burst", "2024-05-10T12:09:59+00:00"),
            photo("wide", "2024-05-10T15:00:00+00:00", w=900, h=600),
        ])
        self.assertEqual(ids(slides.pick_slide(cat, ["trip"], self.always_first())), ["p"])

    def test_beyond_fourteen_days_shows_alone(self):
        cat = self.load([photo("p", "2024-05-01T12:00:00+00:00"),
                         photo("late", "2024-05-16T12:00:01+00:00")])
        self.assertEqual(ids(slides.pick_slide(cat, ["trip"], self.always_first())), ["p"])

    def test_older_photo_on_left(self):
        cat = self.load([photo("newer", "2024-05-02T12:00:00+00:00"),
                         photo("older", "2024-05-01T12:00:00+00:00")])
        self.assertEqual(ids(slides.pick_slide(cat, ["trip"], self.always_first())), ["older", "newer"])

    def test_partner_restricted_to_selected_albums(self):
        cat = self.load([photo("p", "2024-05-01T12:00:00+00:00"),
                         photo("unselected", "2024-05-01T15:00:00+00:00")], members=["p"])
        self.assertEqual(ids(slides.pick_slide(cat, ["trip"], self.always_first())), ["p"])
        self.assertEqual(ids(slides.pick_slide(cat, ["trip", "other"], self.always_first())),
                         ["p", "unselected"])

    def test_unreadable_photos_are_skipped(self):
        cat = self.load([photo("gone", "2024-05-01T12:00:00+00:00"),
                         photo("ok", "2024-05-01T15:00:00+00:00")], missing=("gone",))
        for _ in range(20):
            self.assertEqual(ids(slides.pick_slide(cat, ["trip"])), ["ok"])

    def test_describe_shape(self):
        cat = self.load([photo("p", "2024-05-01T23:30:00-07:00", city="Austin",
                               state="Texas", country="United States of America")])
        self.assertEqual(slides.describe(cat.photos["p"]),
                         {"url": "/media/p", "place": "Austin, TX", "date": "2024-05-01"})


if __name__ == "__main__":
    unittest.main()
