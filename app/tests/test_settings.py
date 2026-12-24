import json
import os
import unittest

from helpers import FIXTURE_CATALOG, TempDirTestCase
from photoframe.settings import DEFAULTS, SettingsStore, ValidationError
from server import FrameApp

AUSTIN = {"name": "Austin, Texas", "zip": "78701", "latitude": 30.27, "longitude": -97.74, "timeZone": "America/Chicago",
          "countryCode": "US"}

ALBUMS = ["fixture:japan-2024", "fixture:oregon-coast", "fixture:family-mine", "fixture:family-shared"]


class SettingsStoreTests(TempDirTestCase):
    def store(self):
        return SettingsStore(self.state_dir(), ALBUMS)

    def test_defaults_without_file(self):
        self.assertEqual(self.store().get(), DEFAULTS)
        self.assertFalse(os.path.exists(os.path.join(self.state_dir(), "settings.json")))

    def test_update_persists_across_restart(self):
        self.store().update({"selectedAlbums": ["fixture:family-shared", "fixture:japan-2024"],
                             "intervalSeconds": 45, "showCaptions": False,
                             "location": AUSTIN})
        reloaded = self.store().get()
        self.assertEqual(reloaded, {
            "selectedAlbums": ["fixture:japan-2024", "fixture:family-shared"],  # catalog order
            "intervalSeconds": 45, "showCaptions": False, "menuHoldMs": 160,
            "timeZone": "America/Chicago", "location": AUSTIN})
        leftovers = [n for n in os.listdir(self.state_dir()) if n != "settings.json"]
        self.assertEqual(leftovers, [])

    def test_partial_update_keeps_other_fields(self):
        s = self.store()
        s.update({"location": AUSTIN})
        s.update({"intervalSeconds": 12.5})
        self.assertEqual(self.store().get()["location"], AUSTIN)
        self.assertEqual(self.store().get()["intervalSeconds"], 12.5)

    def test_menu_hold_time_persists_and_has_limits(self):
        s = self.store()
        self.assertEqual(s.get()["menuHoldMs"], 160)
        for limit in (50, 600, 120):
            self.assertEqual(s.update({"menuHoldMs": limit})["menuHoldMs"], limit)
        self.assertEqual(self.store().get()["menuHoldMs"], 120)
        for bad in (49, 601, 120.5, True, "120", None):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                s.update({"menuHoldMs": bad})
        self.assertEqual(self.store().get()["menuHoldMs"], 120)

    def test_same_name_albums_selected_independently(self):
        s = self.store()
        s.update({"selectedAlbums": ["fixture:family-shared"]})
        self.assertEqual(self.store().get()["selectedAlbums"], ["fixture:family-shared"])

    def test_unavailable_album_does_not_stop_a_save(self):
        patch = {"selectedAlbums": ["fixture:gone", "fixture:family-shared"], "intervalSeconds": 60}
        saved = self.store().update(patch)
        self.assertEqual((saved["selectedAlbums"], saved["intervalSeconds"]), (["fixture:family-shared"], 60))

    def test_old_timings_clamp_to_inclusive_limits(self):
        store = self.store()
        for previous, limit in ((5, 10), (3600, 300)):
            with open(store.path, "w") as fh:
                json.dump({"intervalSeconds": previous}, fh)
            self.assertEqual(self.store().get()["intervalSeconds"], limit)
            self.assertEqual(store.update({"intervalSeconds": limit})["intervalSeconds"], limit)

    def test_rejections_leave_state_untouched(self):
        s = self.store()
        s.update({"intervalSeconds": 60})
        bad = [
            {"intervalSeconds": 9}, {"intervalSeconds": 301}, {"intervalSeconds": True},
            {"intervalSeconds": "30"}, {"showCaptions": "yes"}, {"timeZone": "America/Chicago"},
            {"location": "Austin"}, {"location": dict(AUSTIN, timeZone="Mars/Base")},
            {"location": dict(AUSTIN, timeZone="../../etc/passwd")}, {"location": dict(AUSTIN, name="a\x07b")},
            {"location": dict(AUSTIN, name="x" * 500)}, {"location": dict(AUSTIN, latitude=91)},
            {"location": dict(AUSTIN, longitude=True)}, {"location": dict(AUSTIN, extra=1)},
            {"location": dict(AUSTIN, zip="7870")}, {"location": dict(AUSTIN, zip=78701)},
            {"weatherLocation": "Oslo"},
            {"selectedAlbums": "fixture:japan-2024"}, {"albums": []}, {"bogus": 1},
            {"intervalSeconds": 20, "bogus": 1}, [], "x",
        ]
        for patch in bad:
            with self.assertRaises(ValidationError, msg=repr(patch)):
                s.update(patch)
        self.assertEqual(self.store().get()["intervalSeconds"], 60)

    def test_location_sets_time_zone(self):
        s = self.store()
        self.assertEqual(s.update({"location": AUSTIN})["timeZone"], "America/Chicago")
        cleared = s.update({"location": None})
        self.assertIsNone(cleared["location"])
        self.assertEqual(cleared["timeZone"], "America/Chicago")

    def test_corrupt_file_falls_back_to_defaults(self):
        os.makedirs(self.state_dir())
        with open(os.path.join(self.state_dir(), "settings.json"), "w") as fh:
            fh.write("{not json")
        self.assertEqual(self.store().get(), DEFAULTS)

    def test_bad_stored_field_does_not_discard_others(self):
        os.makedirs(self.state_dir())
        with open(os.path.join(self.state_dir(), "settings.json"), "w") as fh:
            json.dump({"intervalSeconds": -1, "location": AUSTIN, "timeZone": "America/Chicago",
                       "selectedAlbums": ["fixture:japan-2024", "deleted-album"]}, fh)
        got = self.store().get()
        self.assertEqual(got["intervalSeconds"], 30)
        self.assertEqual(got["location"], AUSTIN)
        self.assertEqual(got["selectedAlbums"], ["fixture:japan-2024"])


class AppPersistenceTests(TempDirTestCase):
    def test_settings_and_slide_survive_restart(self):
        app = FrameApp(self.state_dir(), FIXTURE_CATALOG)
        self.assertEqual(app.slide_view()["photos"], [])
        app.settings.update({"selectedAlbums": ["fixture:oregon-coast"], "intervalSeconds": 20})
        app2 = FrameApp(self.state_dir(), FIXTURE_CATALOG)
        view = app2.settings_view()
        self.assertEqual(view["selectedAlbums"], ["fixture:oregon-coast"])
        slide = app2.slide_view()
        self.assertEqual(slide["intervalSeconds"], 20)
        self.assertTrue(slide["photos"])
        oregon = {"/media/portland-rose-garden", "/media/cannon-beach-rock", "/media/cannon-beach-sunset"}
        for _ in range(30):
            self.assertTrue({p["url"] for p in app2.slide_view()["photos"]} <= oregon)


if __name__ == "__main__":
    unittest.main()
