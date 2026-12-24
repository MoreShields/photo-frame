"""iCloud integration: HTTP API, settings, slideshow and access control,
exercised against an in-memory provider double (no network, no real account)."""
import email.message
import http.client
import io
import json
import logging
import os
import shutil
import socket
import threading
import unittest
from unittest import mock

from helpers import FIXTURE_CATALOG, PNG_1PX, TempDirTestCase, start_server
from datetime import datetime

from photoframe.catalog import Album, Catalog, Photo, provider_photo_id
from server import ALBUM_CACHE_FILE, APP_DIR, FrameApp, FrameServer, Handler

USER, PASSWORD, CODE = "owner@example.test", "fake-password-not-real", "123456"


class FakeClock(object):
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class ICloudError(Exception):
    pass


class InvalidInput(ICloudError, ValueError):
    pass


class StateConflict(ICloudError):
    pass


VAC, FAM = "icloud:" + "a" * 32, "icloud:" + "b" * 32
JPEG = b"\xff\xd8\xff\xe0" + b"cover-bytes"


class FakeProvider(object):
    """Implements the photoframe.icloud.ICloudProvider contract with canned data."""

    ALBUMS = [{"id": VAC, "name": "Vacation"}, {"id": FAM, "name": "Family"}]
    MEMBERS = {VAC: ["asset/1+x=", "asset/2"], FAM: ["asset/2", "asset/3"]}

    def __init__(self, root, state="disconnected"):
        self.root = root
        self.cache = os.path.join(root, "cache")
        self.state = state
        self.message = ""
        self._selected = None
        self.calls = []
        self.albums_error = None
        self.catalog_error = None
        self.login_error = None
        self.login_kwargs = []
        self.extra_status = {}
        self.account = None          # full account the fake is signed in to (never in status)
        self.covers = {VAC: os.path.join(self.cache, "cover-vac.jpg")}  # album id -> path (FAM: none)
        self.cover_calls = []
        self.cover_error = None
        os.makedirs(self.cache, exist_ok=True)
        for i in (1, 2, 3):
            with open(os.path.join(self.cache, "p%d.png" % i), "wb") as fh:
                fh.write(PNG_1PX)
        with open(os.path.join(self.cache, "cover-vac.jpg"), "wb") as fh:
            fh.write(JPEG)

    def has_account(self):
        return self.state in ("connected", "reauth_required") or bool(self.account)

    def cover(self, album_id):
        self.cover_calls.append(album_id)
        if self.cover_error:
            raise self.cover_error
        return self.covers.get(album_id) if self.state != "disconnected" else None

    @property
    def selected_ids(self):
        return self._selected

    def status(self):
        return dict(self.extra_status, state=self.state, message=self.message)

    def login(self, username, password, **kwargs):
        self.calls.append(("login", username, password))
        self.login_kwargs.append(kwargs)
        if set(kwargs) - {"remember_password"}:
            raise TypeError("unexpected keyword")
        if self.login_error:
            raise self.login_error
        if (username.lower(), password) == (USER, PASSWORD) and self.state == "connected":
            self.message = "Connected."  # same-account recheck: session, albums and photos kept
            return self.status()
        if (username, password) != (USER, PASSWORD):
            self.state, self.message = "error", "Apple rejected the sign-in."
        else:
            self.state, self.message = "needs_code", "Enter the code sent to your devices."
        return self.status()

    def verify(self, code):
        self.calls.append(("verify", code))
        if self.state != "needs_code":
            raise StateConflict("No verification code is expected right now.")
        if code != CODE:
            self.message = "Incorrect code."
            return self.status()
        self.state, self.message, self.account = "connected", "Connected.", USER
        return self.status()

    def matches_account(self, username):
        self.calls.append(("matches_account",))
        return self.account is not None and username.strip().lower() == self.account

    def disconnect(self):
        self.calls.append(("disconnect",))
        shutil.rmtree(self.cache, True)
        self.state, self.message, self._selected, self.account = "disconnected", "", [], None
        return self.status()

    def albums(self):
        if self.albums_error:
            raise self.albums_error
        return list(self.ALBUMS) if self.state in ("connected", "reauth_required", "error") else []

    def selected(self):
        return list(self._selected or [])

    def set_selected(self, ids):
        self.calls.append(("set_selected", list(ids)))
        if self.state == "disconnected":
            raise StateConflict("Sign in to iCloud before choosing albums.")
        unknown = set(ids) - {a["id"] for a in self.ALBUMS}
        if unknown:
            raise InvalidInput("unknown album ids")
        self._selected = list(ids)
        return list(ids)

    def catalog(self):
        """Like the real provider: a Catalog with absolute paths and icloud:<hex> ids."""
        if self.catalog_error:
            raise self.catalog_error
        selected = set(self._selected or [])
        meta = {
            "asset/1+x=": ("p1.png", 600, 900, "2024-06-01T10:00:00-07:00", "Austin", "Texas", "United States"),
            "asset/2": ("p2.png", 600, 900, "2024-06-01T15:00:00-07:00", "Austin", "Texas", "United States"),
            "asset/3": ("p3.png", 900, 600, "2024-07-01T10:00:00+00:00", None, None, None),
        }
        photos, albums = {}, []
        for a in self.ALBUMS:
            ids = []
            if a["id"] in selected and self.state != "disconnected":
                for raw in self.MEMBERS[a["id"]]:
                    f, w, h, t, city, st, country = meta[raw]
                    photos[raw] = Photo(raw, os.path.join(self.cache, f), "image/png", w, h,
                                        datetime.fromisoformat(t), city, st, country)
                    ids.append(raw)
            albums.append(Album(a["id"], a["name"], ids))
        return Catalog(albums, photos)


class Base(TempDirTestCase):
    fixtures = FIXTURE_CATALOG

    def setUp(self):
        TempDirTestCase.setUp(self)
        self.static = os.path.join(self.tmp, "static")
        os.makedirs(self.static)
        for name in ("index.html", "settings.html"):
            with open(os.path.join(self.static, name), "w") as fh:
                fh.write("<h1>page</h1>")
        self.root = os.path.join(self.state_dir(), "icloud")
        self.provider = FakeProvider(self.root)
        self.clock = FakeClock()
        self.start()

    def make_app(self, provider):
        app = FrameApp(self.state_dir(), self.fixtures, self.static, icloud_provider=provider)
        if app.icloud is not None:
            app.icloud.clock = self.clock
        return app

    def start(self, provider="same"):
        self.app = self.make_app(self.provider if provider == "same" else provider)
        self.port = start_server(self, self.app)

    def raw(self, method, path, body=None, headers=None, host=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        hdrs = {"Host": host if host is not None else "127.0.0.1:%d" % self.port}
        hdrs.update(headers or {})
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        data = body.encode("utf-8") if isinstance(body, str) else body
        if data is not None:
            hdrs["Content-Length"] = str(len(data))
        for k, v in hdrs.items():
            if isinstance(v, list):
                for item in v:
                    conn.putheader(k, item)
            else:
                conn.putheader(k, v)
        conn.endheaders(data)
        resp = conn.getresponse()
        return resp, resp.read()

    def call(self, method, path, body=None, headers=None, host=None):
        h = {"Content-Type": "application/json"} if body is not None else {}
        h.update(headers or {})
        resp, data = self.raw(method, path, body, h, host)
        return resp.status, json.loads(data.decode("utf-8"))

    def connect(self):
        self.assertEqual(self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})[0], 200)
        self.assertEqual(self.call("POST", "/api/icloud/verify", {"code": CODE})[0], 200)

    def select(self, ids):
        status, body = self.call("PATCH", "/api/settings", {"selectedAlbums": ids})
        self.assertEqual(status, 200, body)
        return body

    def slide_urls(self, n=60):
        urls = set()
        for _ in range(n):
            urls.update(p["url"] for p in self.call("GET", "/api/slide")[1]["photos"])
        return urls


class LoginFlowTests(Base):
    def test_status_starts_disconnected(self):
        self.assertEqual(self.call("GET", "/api/icloud/status"),
                         (200, {"state": "disconnected", "message": "", "passwordStorageAvailable": False}))

    def test_login_verify_and_albums(self):
        status, body = self.call("POST", "/api/icloud/login", {"username": "  " + USER, "password": PASSWORD})
        self.assertEqual((status, body["state"]), (200, "needs_code"))
        self.assertEqual(self.provider.calls[-1], ("login", USER, PASSWORD))
        status, body = self.call("POST", "/api/icloud/verify", {"code": "123 456"})
        self.assertEqual((status, body["state"]), (200, "connected"))
        self.assertEqual(self.provider.calls[-1], ("verify", CODE))

        albums = self.call("GET", "/api/settings")[1]["albums"]
        icloud = [a for a in albums if a["id"].startswith("icloud:")]
        self.assertEqual(icloud, [{"id": VAC, "name": "Vacation", "provider": "icloud"},
                                  {"id": FAM, "name": "Family", "provider": "icloud"}])
        self.assertEqual(albums[0], {"id": "fixture:japan-2024", "name": "Japan 2024"})

    def test_bad_credentials_and_codes(self):
        status, body = self.call("POST", "/api/icloud/login", {"username": USER, "password": "wrong"})
        self.assertEqual(status, 401)
        self.assertEqual(body["error"], "Apple rejected the sign-in.")
        self.assertEqual(body["status"]["state"], "error")
        self.assertEqual(self.call("POST", "/api/icloud/verify", {"code": CODE})[0], 409)

        self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})
        status, body = self.call("POST", "/api/icloud/verify", {"code": "654321"})
        self.assertEqual((status, body["error"], body["status"]["state"]), (400, "Incorrect code.", "needs_code"))
        for bad in ({"code": "12345"}, {"code": "abcdef"}, {"code": 123456}, {}, {"code": CODE, "x": 1}, []):
            self.assertEqual(self.call("POST", "/api/icloud/verify", bad)[0], 400, bad)
        self.assertEqual(self.call("POST", "/api/icloud/verify", {"code": CODE})[0], 200)
        status, body = self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})
        self.assertEqual(status, 409)

    def test_login_input_validation(self):
        for bad in ({}, {"username": USER}, {"password": PASSWORD}, {"username": "", "password": "x"},
                    {"username": USER, "password": ""}, {"username": "a\nb", "password": "x"},
                    {"username": USER, "password": PASSWORD, "extra": 1},
                    {"username": "x" * 400, "password": "x"}, {"username": 1, "password": 2}):
            status, body = self.call("POST", "/api/icloud/login", bad)
            self.assertEqual(status, 400, bad)
            self.assertIn("error", body)
        self.assertFalse([c for c in self.provider.calls if c[0] == "login"])

    def test_provider_exception_is_not_echoed(self):
        self.provider.login_error = RuntimeError("upstream said: %s / %s" % (USER, PASSWORD))
        self.provider.message = "Couldn't reach iCloud."
        resp, data = self.raw("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD},
                              {"Content-Type": "application/json"})
        self.assertEqual(resp.status, 502)
        self.assertNotIn(PASSWORD.encode(), data)
        self.assertNotIn(USER.encode(), data)
        self.assertEqual(json.loads(data.decode())["error"], "Couldn't reach iCloud.")

    def test_provider_error_classes_map_to_codes(self):
        self.provider.login_error = InvalidInput("Enter your Apple ID email or phone number.")
        status, body = self.call("POST", "/api/icloud/login", {"username": "has space", "password": "x"})
        self.assertEqual((status, body["error"]), (400, "Enter your Apple ID email or phone number."))
        self.provider.login_error = StateConflict("Busy signing in.")
        status, body = self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})
        self.assertEqual((status, body["error"]), (409, "Busy signing in."))

    def test_status_fields_are_allowlisted(self):
        self.provider.extra_status = {"cookie": "X-APPLE-SECRET", "sessionToken": "tok", "account": USER,
                                      "lastSync": "2026-11-28T10:00:00Z", "nested": {"a": 1}}
        body = self.call("GET", "/api/icloud/status")[1]
        self.assertEqual(set(body), {"state", "message", "account", "lastSync", "passwordStorageAvailable"})
        self.provider.state = "weird"
        self.assertEqual(self.call("GET", "/api/icloud/status")[1]["state"], "error")

    def test_methods(self):
        resp, _ = self.raw("GET", "/api/icloud/login")
        self.assertEqual((resp.status, resp.getheader("Allow")), (405, "POST"))
        resp, _ = self.raw("POST", "/api/icloud/status", "{}", {"Content-Type": "application/json"})
        self.assertEqual(resp.status, 405)
        self.assertEqual(self.call("POST", "/api/icloud/disconnect", {"x": 1})[0], 400)


class SlideshowTests(Base):
    def test_selected_icloud_albums_play_and_serve_media_securely(self):
        self.connect()
        self.select([VAC])
        self.assertEqual(self.provider.selected(), [VAC])
        urls = self.slide_urls()
        expected = {"/media/" + provider_photo_id("icloud", r) for r in ("asset/1+x=", "asset/2")}
        self.assertEqual(urls, expected)
        resp, data = self.raw("GET", sorted(urls)[0])
        self.assertEqual((resp.status, data), (200, PNG_1PX))
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")
        self.assertEqual(resp.getheader("Cross-Origin-Resource-Policy"), "same-origin")
        # Two portraits five hours apart in Austin pair up, captions formatted.
        photos = None
        for _ in range(20):
            photos = self.call("GET", "/api/slide")[1]["photos"]
            if len(photos) == 2:
                break
        self.assertEqual([p["place"] for p in photos], ["Austin, TX", "Austin, TX"])
        # asset/3 is only in the unselected album.
        resp, _ = self.raw("GET", "/media/" + provider_photo_id("icloud", "asset/3"))
        self.assertEqual(resp.status, 404)

    def test_mixed_with_fixtures_and_unknown_ids(self):
        self.connect()
        self.select(["fixture:oregon-coast", FAM])
        urls = self.slide_urls(120)
        self.assertIn("/media/" + provider_photo_id("icloud", "asset/3"), urls)
        self.assertIn("/media/cannon-beach-rock", urls)
        self.assertEqual(self.call("PATCH", "/api/settings", {"selectedAlbums": ["icloud:nope"]})[0], 200)

    def test_selection_survives_expiry_restart_and_outage(self):
        self.connect()
        self.select([FAM, "fixture:japan-2024"])
        before = self.slide_urls()
        # Session expires and listing fails; catalog still serves the cache.
        self.provider.state = "reauth_required"
        self.provider.albums_error = RuntimeError("offline")
        self.clock.now += 3600
        body = self.call("GET", "/api/settings")[1]
        self.assertEqual(body["selectedAlbums"], ["fixture:japan-2024", FAM])
        self.assertIn({"id": FAM, "name": "Family", "provider": "icloud"}, body["albums"])
        self.assertTrue(self.slide_urls() & before)
        # Saving other settings (as the portal does, with the full list) keeps it.
        self.select(body["selectedAlbums"])
        # Restart while still expired, provider catalog briefly failing.
        restarted = FakeProvider(self.root, state="reauth_required")
        restarted.catalog_error = OSError("disk busy")
        self.start(restarted)
        self.assertEqual(restarted.selected(), [FAM])
        body = self.call("GET", "/api/settings")[1]
        self.assertEqual(body["selectedAlbums"], ["fixture:japan-2024", FAM])
        self.assertIn("Family", [a["name"] for a in body["albums"] if a["id"] == FAM])
        # Reconnect resumes the same selection.
        restarted.catalog_error = None
        restarted.state = "connected"
        self.clock.now += 3600
        self.assertIn("/media/" + provider_photo_id("icloud", "asset/3"), self.slide_urls(120))

    def test_unlisted_selected_album_is_kept_visible(self):
        os.makedirs(self.state_dir(), exist_ok=True)
        with open(os.path.join(self.state_dir(), "settings.json"), "w") as fh:
            json.dump({"selectedAlbums": ["icloud:GONE-9", "deleted-fixture"]}, fh)
        self.start()
        body = self.call("GET", "/api/settings")[1]
        self.assertEqual(body["selectedAlbums"], ["icloud:GONE-9"])
        self.assertIn({"id": "icloud:GONE-9", "name": "Unavailable iCloud album", "provider": "icloud",
                       "unavailable": True}, body["albums"])
        self.select([])  # owner can still clear it

    def test_membership_removal_stops_scheduling(self):
        self.connect()
        self.select([VAC])
        mid = "/media/" + provider_photo_id("icloud", "asset/1+x=")
        self.assertEqual(self.raw("GET", mid)[0].status, 200)
        self.provider.MEMBERS = {VAC: ["asset/2"], FAM: []}
        self.clock.now += 60
        self.assertEqual(self.raw("GET", mid)[0].status, 404)
        self.assertNotIn(mid, self.slide_urls())

    def test_disconnect_forgets_account(self):
        self.connect()
        self.select([VAC, "fixture:oregon-coast"])
        self.assertTrue(os.path.exists(os.path.join(self.state_dir(), ALBUM_CACHE_FILE)))
        mid = "/media/" + provider_photo_id("icloud", "asset/2")
        status, body = self.call("POST", "/api/icloud/disconnect", {})
        self.assertEqual((status, body["state"]), (200, "disconnected"))
        self.assertEqual(self.provider.selected(), [])
        self.assertFalse(os.path.exists(os.path.join(self.state_dir(), ALBUM_CACHE_FILE)))
        body = self.call("GET", "/api/settings")[1]
        self.assertEqual(body["selectedAlbums"], ["fixture:oregon-coast"])
        self.assertFalse([a for a in body["albums"] if a["id"].startswith("icloud:")])
        self.assertEqual(self.raw("GET", mid)[0].status, 404)


class CoverTests(Base):
    def cover_url(self, album_id):
        return "/api/albums/%s/cover" % album_id

    def test_listed_album_cover_without_selection(self):
        self.assertEqual(self.raw("GET", self.cover_url(VAC))[0].status, 404)  # disconnected
        self.connect()
        before = list(self.provider.calls)
        for url in (self.cover_url(VAC), self.cover_url(VAC.replace(":", "%3A"))):
            resp, data = self.raw("GET", url)
            self.assertEqual((resp.status, data), (200, JPEG), url)
            self.assertEqual(resp.getheader("Content-Type"), "image/jpeg")
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertEqual(resp.getheader("Cross-Origin-Resource-Policy"), "same-origin")
        resp, data = self.raw("HEAD", self.cover_url(VAC))
        self.assertEqual((resp.status, data), (200, b""))
        self.assertEqual(self.provider.cover_calls[-1], VAC)
        # No selection change, provider mutation or download triggered by covers.
        self.assertEqual([c for c in self.provider.calls[len(before):] if c[0] != "set_selected"], [])
        self.assertEqual(self.call("GET", "/api/settings")[1]["selectedAlbums"], [])
        self.assertFalse(self.provider.selected())
        self.assertEqual(self.raw("GET", self.cover_url(FAM))[0].status, 404)  # provider has none
        # Still served while the album is selected and playing.
        self.select([VAC])
        self.assertEqual(self.raw("GET", self.cover_url(VAC))[0].status, 200)

    def test_unlisted_and_placeholder_albums_are_not_asked(self):
        os.makedirs(self.state_dir(), exist_ok=True)
        with open(os.path.join(self.state_dir(), "settings.json"), "w") as fh:
            json.dump({"selectedAlbums": ["icloud:GONE-9"]}, fh)
        self.start()
        self.connect()
        self.provider.covers["icloud:GONE-9"] = self.provider.covers[VAC]
        for album_id in ("icloud:GONE-9", "icloud:nope", "icloud:", "fixture:nope"):
            self.assertEqual(self.raw("GET", self.cover_url(album_id))[0].status, 404, album_id)
        self.assertEqual(self.provider.cover_calls, [])

    def test_disconnect_and_expiry(self):
        self.connect()
        self.assertEqual(self.raw("GET", self.cover_url(VAC))[0].status, 200)
        # Expired session: the cached album list still offers it, so its cached cover still shows.
        self.provider.state = "reauth_required"
        self.provider.albums_error = RuntimeError("offline")
        self.clock.now += 3600
        self.assertEqual(self.raw("GET", self.cover_url(VAC))[0].status, 200)
        self.provider.albums_error = None
        self.provider.state = "connected"
        self.assertEqual(self.call("POST", "/api/icloud/disconnect", {})[0], 200)
        self.provider.covers[VAC] = os.path.join(self.root, "late.jpg")
        with open(self.provider.covers[VAC], "wb") as fh:
            fh.write(JPEG)
        self.assertEqual(self.raw("GET", self.cover_url(VAC))[0].status, 404)

    def test_provider_cover_results_are_confined_and_checked(self):
        self.connect()
        outside = os.path.join(self.tmp, "outside.jpg")
        with open(outside, "wb") as fh:
            fh.write(JPEG)
        link = os.path.join(self.provider.cache, "link.jpg")
        os.symlink(outside, link)
        png = os.path.join(self.provider.cache, "p1.png")
        from pathlib import Path
        for value in (outside, link, os.path.join(self.provider.cache, "..", "..", "..", "outside.jpg"),
                      png, os.path.join(self.provider.cache, "missing.jpg"), self.provider.cache,
                      "relative.jpg", os.fsencode(outside), 42):
            self.provider.covers[VAC] = value
            resp, data = self.raw("GET", self.cover_url(VAC))
            self.assertEqual(resp.status, 404, value)
            self.assertNotEqual(data, JPEG)
        self.provider.covers[VAC] = Path(self.provider.cache) / "cover-vac.jpg"
        resp, data = self.raw("GET", self.cover_url(VAC))
        self.assertEqual((resp.status, data), (200, JPEG))
        self.provider.cover_error = RuntimeError("secret token xyz")
        resp, data = self.raw("GET", self.cover_url(VAC))
        self.assertEqual(resp.status, 404)
        self.assertNotIn(b"xyz", data)

    def test_provider_without_cover_and_cross_site(self):
        self.connect()
        resp, _ = self.raw("GET", self.cover_url(VAC), headers={"Sec-Fetch-Site": "cross-site",
                                                                "Sec-Fetch-Mode": "no-cors",
                                                                "Sec-Fetch-Dest": "image"})
        self.assertEqual(resp.status, 403)
        resp, _ = self.raw("GET", self.cover_url(VAC), host="evil.example:%d" % self.port)
        self.assertEqual(resp.status, 403)
        self.assertEqual(self.provider.cover_calls, [])
        FakeProvider.cover, original = None, FakeProvider.cover
        self.addCleanup(setattr, FakeProvider, "cover", original)
        self.assertEqual(self.raw("GET", self.cover_url(VAC))[0].status, 404)
        resp, _ = self.raw("GET", self.cover_url("fixture:japan-2024"))
        self.assertEqual((resp.status, resp.getheader("Content-Type")), (200, "image/png"))


class RealProviderSmokeTests(Base):
    """Wire the real photoframe.icloud.ICloudProvider (worker not started, so no network)."""

    def start(self, provider="same"):
        from photoframe.icloud import ICloudProvider
        self.real = ICloudProvider(self.state_dir(), autostart=False)
        self.addCleanup(self.real.close)
        self.app = FrameApp(self.state_dir(), self.fixtures, self.static, icloud_provider=self.real)
        self.port = start_server(self, self.app)

    def test_contract(self):
        self.assertEqual(self.app.icloud.root, os.path.realpath(os.path.join(self.state_dir(), "icloud")))
        self.assertEqual(self.call("GET", "/api/icloud/status")[1]["state"], "disconnected")
        self.assertFalse([a for a in self.call("GET", "/api/settings")[1]["albums"] if a["id"].startswith("icloud:")])
        self.assertEqual(self.call("POST", "/api/icloud/verify", {"code": CODE})[0], 409)
        status, body = self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})
        self.assertEqual((status, body["state"]), (200, "connecting"))
        self.assertNotIn(USER, json.dumps(body))  # account is masked
        status, body = self.call("POST", "/api/icloud/disconnect", {})
        self.assertEqual((status, body["state"]), (200, "disconnected"))
        self.assertEqual(self.call("GET", "/api/slide")[1]["photos"], [])
        self.assertIs(body["passwordStorageAvailable"], False)
        for name in os.listdir(os.path.join(self.state_dir(), "icloud")):
            self.assertNotIn(PASSWORD, open(os.path.join(self.state_dir(), "icloud", name), errors="ignore").read()
                             if os.path.isfile(os.path.join(self.state_dir(), "icloud", name)) else "")


    def test_remember_contract_without_password_store(self):
        # Real provider built without a password store: the capability is a plain False, opting
        # in is refused before the provider is asked, and a plain sign-in still works.
        body = self.call("GET", "/api/icloud/status")[1]
        self.assertIs(body["passwordStorageAvailable"], False)
        self.assertTrue(callable(getattr(self.real, "matches_account", None)))
        self.assertIs(self.real.matches_account(USER), False)
        status, body = self.call("POST", "/api/icloud/login",
                                 {"username": USER, "password": PASSWORD, "rememberPassword": True})
        self.assertEqual((status, body["status"]["state"]), (409, "disconnected"))
        status, body = self.call("POST", "/api/icloud/login",
                                 {"username": USER, "password": PASSWORD, "rememberPassword": False})
        self.assertEqual((status, body["state"]), (200, "connecting"))


class NoProviderTests(Base):
    fixtures = None

    def start(self, provider="same"):
        self.app = FrameApp(self.state_dir(), None, self.static)
        self.port = start_server(self, self.app)

    def test_unavailable(self):
        self.assertEqual(self.call("GET", "/api/icloud/status")[1],
                         {"state": "unavailable", "message": "iCloud isn't enabled on this frame.",
                          "passwordStorageAvailable": False})
        status, body = self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})
        self.assertEqual(status, 503)
        self.assertIn("error", body)
        self.assertEqual(self.call("GET", "/api/settings")[1]["albums"], [])
        self.assertEqual(self.call("GET", "/api/slide")[1]["photos"], [])


class AccessControlTests(Base):
    def test_loopback_hosts_on_any_port(self):
        for host in ("localhost:18080", "LOCALHOST:8080", "127.0.0.1", "[::1]:18080", "localhost"):
            resp, _ = self.raw("GET", "/api/icloud/status", host=host)
            self.assertEqual(resp.status, 200, host)

    def test_foreign_hosts_rejected_everywhere(self):
        self.connect()
        self.select([VAC])
        mid = "/media/" + provider_photo_id("icloud", "asset/2")
        for host in ("evil.example", "evil.example:8080", "127.0.0.1.evil.example", "localhost.evil",
                     "localhost.", "photo-frame.local", "[::2]", "localhost:99999", "", "local host"):
            for path in ("/", "/api/settings", "/api/slide", "/api/icloud/status", mid):
                resp, data = self.raw("GET", path, host=host)
                self.assertEqual(resp.status, 403, (host, path))
                self.assertNotIn(PNG_1PX, data)
        resp, _ = self.raw("GET", "/api/settings", headers={"Host": ["localhost", "evil.example"]}, host="localhost")
        self.assertEqual(resp.status, 403)
        status, _ = self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD},
                              host="evil.example")
        self.assertEqual(status, 403)

    def test_missing_host_rejected(self):
        import socket
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(sock.close)
        sock.sendall(b"GET /api/settings HTTP/1.0\r\n\r\n")
        data = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            data += chunk
        self.assertTrue(data.startswith(b"HTTP/1.1 403") or data.startswith(b"HTTP/1.0 403"), data[:40])

    def test_absolute_form_rejected(self):
        resp, _ = self.raw("GET", "http://evil.example/api/settings", host="localhost")
        self.assertEqual(resp.status, 400)

    def test_forwarded_port_same_origin_login(self):
        h = {"Origin": "http://localhost:18080", "Sec-Fetch-Site": "same-origin"}
        status, body = self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD}, h,
                                 host="localhost:18080")
        self.assertEqual((status, body["state"]), (200, "needs_code"))

    def test_cross_site_login_and_writes_rejected(self):
        cases = [
            {"Origin": "http://evil.example"},
            {"Origin": "null"},
            {"Origin": "http://localhost:3000"},  # another local app on the same machine
            {"Origin": "http://localhost:18080.evil.example"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
        ]
        for extra in cases:
            for path in ("/api/icloud/login", "/api/icloud/verify", "/api/icloud/disconnect"):
                status, _ = self.call("POST", path, {"username": USER, "password": PASSWORD}, extra,
                                      host="localhost:18080")
                self.assertEqual(status, 403, (path, extra))
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data"):
            resp, _ = self.raw("POST", "/api/icloud/login", json.dumps({"username": USER, "password": PASSWORD}),
                               {"Content-Type": ctype})
            self.assertEqual(resp.status, 415, ctype)
        self.assertEqual(self.provider.calls, [])

    def test_cross_site_reads_rejected_but_navigation_allowed(self):
        self.connect()
        self.select([VAC])
        mid = "/media/" + provider_photo_id("icloud", "asset/2")
        for site in ("cross-site", "same-site"):
            for path, mode, dest in ((mid, "no-cors", "image"), ("/api/settings", "cors", "empty"),
                                     ("/api/icloud/status", "cors", "empty"), ("/api/slide", "cors", "empty"),
                                     ("/static/x.js", "no-cors", "script"), ("/", "navigate", "iframe"),
                                     (mid, "navigate", "document")):
                resp, data = self.raw("GET", path, headers={"Sec-Fetch-Site": site, "Sec-Fetch-Mode": mode,
                                                            "Sec-Fetch-Dest": dest})
                self.assertEqual(resp.status, 403, (site, path, dest))
                self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))
            resp, _ = self.raw("GET", "/settings", headers={"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "navigate",
                                                            "Sec-Fetch-Dest": "document"})
            self.assertEqual(resp.status, 200)
        resp, _ = self.raw("GET", mid, headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "image"})
        self.assertEqual(resp.status, 200)

    def test_peer_must_be_loopback(self):
        handler = Handler.__new__(Handler)
        for addr, ok in (("127.0.0.1", True), ("127.8.9.1", True), ("::1", True), ("::ffff:127.0.0.1", True),
                         ("192.168.5.2", False), ("10.0.0.7", False), ("::ffff:192.168.1.4", False),
                         ("fe80::1%en0", False), ("garbage", False)):
            handler.client_address = (addr, 1234)
            self.assertEqual(handler._peer_is_loopback(), ok, addr)


class FakeSocket(object):
    """Accepted connection that reports `local` as the frame address."""

    def __init__(self, local):
        self.local = local

    def getsockname(self):
        return (self.local, 8080)


class LanAccessTests(Base):
    def make_app(self, provider):
        app = FrameApp(self.state_dir(), self.fixtures, self.static, icloud_provider=provider, lan=True)
        app.icloud.clock = self.clock
        return app

    def handler(self, peer, local, host=None, lan=True):
        """Handler for one request from `peer` to the frame address `local`."""
        handler = Handler.__new__(Handler)
        handler.client_address = (peer, 1234)
        handler.connection = FakeSocket(local)
        handler.server = type("Server", (), {"app": type("App", (), {"lan": lan, "allowed_hosts": self.app.allowed_hosts})})
        handler.command, handler.path = "GET", "/"
        handler.headers = email.message.Message()
        if host is not None:
            handler.headers["Host"] = host
        return handler

    def test_peer_must_be_on_the_local_network(self):
        for peer, local, ok in (
                ("192.168.5.2", "192.168.5.9", True), ("10.0.0.7", "192.168.5.9", True),
                ("::ffff:192.168.1.4", "::ffff:192.168.1.9", True), ("169.254.3.4", "192.168.5.9", True),
                ("fe80::1%en0", "fe80::2%en0", True), ("fd12:3456::5", "fd12:3456::9", True),
                ("127.0.0.1", "127.0.0.1", True),
                # Public IPv6: only the /64 network of the frame address
                ("2601:1:2:3:aaaa::1", "2601:1:2:3::10", True), ("2601:1:2:4::1", "2601:1:2:3::10", False),
                ("2601:1:2:3::1", "192.168.5.9", False),
                ("8.8.8.8", "192.168.5.9", False), ("::ffff:8.8.8.8", "::ffff:192.168.5.9", False),
                ("100.64.0.1", "192.168.5.9", False), ("garbage", "192.168.5.9", False)):
            self.assertEqual(self.handler(peer, local)._peer_on_lan(), ok, peer)

    def test_gate_refuses_public_peers_and_loopback_only_mode(self):
        self.assertIsNone(self.handler("192.168.5.2", "192.168.5.9", "192.168.5.9:8080")._gate("/"))
        self.assertEqual(self.handler("8.8.8.8", "192.168.5.9", "192.168.5.9:8080")._gate("/")[0], 403)
        self.assertEqual(self.handler("192.168.5.2", "192.168.5.9", "192.168.5.9:8080", lan=False)._gate("/")[0], 403)
        self.assertIsNone(self.handler("127.0.0.1", "127.0.0.1", "localhost:8080", lan=False)._gate("/"))

    def test_host_is_a_name_or_the_address_of_the_frame(self):
        with mock.patch("server.socket.gethostname", return_value="Kitchen-Frame"):
            for host, local, ok in (
                    ("kitchen-frame.local:8080", "192.168.5.9", True), ("KITCHEN-FRAME.LOCAL", "192.168.5.9", True),
                    ("kitchen-frame", "192.168.5.9", True), ("localhost:8080", "127.0.0.1", True),
                    ("192.168.5.9:8080", "192.168.5.9", True), ("192.168.5.9", "::ffff:192.168.5.9", True),
                    ("[2601:1:2:3::10]:8080", "2601:1:2:3::10", True),
                    # Other names and other addresses: DNS rebinding
                    ("kitchen-frame.evil.example", "192.168.5.9", False), ("kitchen-frame.local.", "192.168.5.9", False),
                    ("photo-frame.local", "192.168.5.9", False), ("evil.example", "192.168.5.9", False),
                    ("192.168.5.10", "192.168.5.9", False), ("[2601:1:2:3::11]", "2601:1:2:3::10", False),
                    (".local", "192.168.5.9", False)):
                self.assertEqual(self.handler("192.168.5.2", local, host)._host_allowed(), ok, host)
            self.assertFalse(self.handler("127.0.0.1", "127.0.0.1", "kitchen-frame.local", lan=False)._host_allowed())

    def test_frame_name_over_http(self):
        with mock.patch("server.socket.gethostname", return_value="kitchen-frame"):
            self.assertEqual(self.raw("GET", "/api/settings", host="kitchen-frame.local:8080")[0].status, 200)
            self.assertEqual(self.raw("GET", "/api/settings", host="evil.example")[0].status, 403)
            h = {"Origin": "http://kitchen-frame.local:8080"}
            status, body = self.call("PATCH", "/api/settings", {"intervalSeconds": 30}, h,
                                     host="kitchen-frame.local:8080")
            self.assertEqual((status, body["intervalSeconds"]), (200, 30))
            status, _ = self.call("PATCH", "/api/settings", {"intervalSeconds": 40}, {"Origin": "http://evil.example"},
                                  host="kitchen-frame.local:8080")
            self.assertEqual(status, 403)

    @unittest.skipUnless(socket.has_dualstack_ipv6(), "no IPv4 and IPv6 on one socket")
    def test_all_interfaces_take_ipv4_and_ipv6(self):
        server = FrameServer(("::", 0), self.app)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for address, host in (("127.0.0.1", "127.0.0.1"), ("::1", "[::1]")):
            conn = http.client.HTTPConnection(address, server.server_address[1], timeout=5)
            self.addCleanup(conn.close)
            conn.request("GET", "/api/settings", headers={"Host": host})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 200, address)


class LegacyProvider(FakeProvider):
    """A provider from before password storage: strict two-argument login, no capability,
    no matches_account."""

    matches_account = None

    def login(self, username, password):
        return FakeProvider.login(self, username, password)


class RememberPasswordTests(Base):
    """Optional "remember password": opt-in, capability-gated, and a non-destructive opt-in
    for an owner who is already connected (same account only)."""

    def login(self, body):
        return self.call("POST", "/api/icloud/login", body)

    def enable(self):
        self.provider.extra_status = {"passwordStorageAvailable": True}

    def connected_with_albums(self):
        self.connect()
        self.select([VAC, "fixture:oregon-coast"])
        self.media = "/media/" + provider_photo_id("icloud", "asset/1+x=")
        self.assertEqual(self.raw("GET", self.media)[0].status, 200)
        del self.provider.calls[:]
        del self.provider.login_kwargs[:]

    def assert_account_kept(self):
        self.assertEqual(self.provider.state, "connected")
        self.assertNotIn(("disconnect",), self.provider.calls)
        self.assertEqual(self.provider.selected(), [VAC])
        self.assertTrue(os.path.exists(os.path.join(self.state_dir(), ALBUM_CACHE_FILE)))
        body = self.call("GET", "/api/settings")[1]
        self.assertEqual(body["selectedAlbums"], ["fixture:oregon-coast", VAC])
        self.assertIn({"id": VAC, "name": "Vacation", "provider": "icloud"}, body["albums"])
        self.assertEqual(self.raw("GET", self.media)[0].status, 200)

    # -- capability in status ----------------------------------------------------
    def test_capability_is_a_strict_boolean(self):
        for raw, expected in ((None, False), (True, True), (False, False), ("true", False), (1, False),
                              ({"x": 1}, False)):
            self.provider.extra_status = {} if raw is None else {"passwordStorageAvailable": raw}
            body = self.call("GET", "/api/icloud/status")[1]
            self.assertIs(body["passwordStorageAvailable"], expected, raw)
        # Login/verify/error responses carry it too.
        self.provider.extra_status = {"passwordStorageAvailable": True}
        self.assertIs(self.login({"username": USER, "password": PASSWORD})[1]["passwordStorageAvailable"], True)
        self.provider.login_error = RuntimeError("boom")
        self.provider.state = "disconnected"
        self.assertIs(self.login({"username": USER, "password": PASSWORD})[1]["status"]["passwordStorageAvailable"],
                      True)

    def test_status_failure_reports_no_capability(self):
        self.enable()
        self.provider.status = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        body = self.call("GET", "/api/icloud/status")[1]
        self.assertEqual((body["state"], body["passwordStorageAvailable"]), ("error", False))

    # -- opt-in, validation ------------------------------------------------------
    def test_default_is_not_to_remember(self):
        self.enable()
        self.assertEqual(self.login({"username": USER, "password": PASSWORD})[0], 200)
        self.assertEqual(self.login({"username": USER, "password": PASSWORD, "rememberPassword": False})[0], 200)
        # The keyword is not even passed when false (keeps older providers working).
        self.assertEqual(self.provider.login_kwargs, [{}, {}])

    def test_opt_in_is_passed_to_provider(self):
        self.enable()
        status, body = self.login({"username": " " + USER, "password": PASSWORD, "rememberPassword": True})
        self.assertEqual((status, body["state"]), (200, "needs_code"))
        self.assertEqual(self.provider.calls[-1], ("login", USER, PASSWORD))
        self.assertEqual(self.provider.login_kwargs, [{"remember_password": True}])

    def test_remember_must_be_boolean(self):
        self.enable()
        for bad in ("true", "false", 1, 0, None, [], {}):
            status, body = self.login({"username": USER, "password": PASSWORD, "rememberPassword": bad})
            self.assertEqual(status, 400, bad)
            self.assertIn("error", body)
        for bad in ({"rememberPassword": True}, {"username": USER, "rememberPassword": True},
                    {"username": USER, "password": PASSWORD, "rememberPassword": True, "remember": True}):
            self.assertEqual(self.login(bad)[0], 400, bad)
        self.assertFalse([c for c in self.provider.calls if c[0] == "login"])

    def test_remember_refused_without_capability(self):
        for extra in ({}, {"passwordStorageAvailable": False}, {"passwordStorageAvailable": "yes"}):
            self.provider.extra_status = extra
            status, body = self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
            self.assertEqual(status, 409, extra)
            self.assertIn("can't remember", body["error"])
            self.assertIs(body["status"]["passwordStorageAvailable"], False)
        self.assertFalse([c for c in self.provider.calls if c[0] == "login"])
        self.assertEqual(self.provider.state, "disconnected")

    def test_legacy_provider_still_signs_in(self):
        legacy = LegacyProvider(self.root)
        self.provider = legacy
        self.start(legacy)
        body = self.call("GET", "/api/icloud/status")[1]
        self.assertIs(body["passwordStorageAvailable"], False)
        self.assertEqual(self.login({"username": USER, "password": PASSWORD})[0], 200)
        self.assertEqual(self.login({"username": USER, "password": PASSWORD, "rememberPassword": False})[0], 200)
        self.assertEqual(self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})[0], 409)
        self.assertEqual(self.call("POST", "/api/icloud/verify", {"code": CODE})[0], 200)
        # Connected without matches_account: an opt-in can't be confirmed, so it is refused.
        legacy.extra_status = {"passwordStorageAvailable": True}
        self.assertEqual(self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})[0], 409)
        self.assertEqual(legacy.state, "connected")

    # -- already-connected owner -------------------------------------------------
    def test_connected_owner_opts_in_without_losing_anything(self):
        self.connected_with_albums()
        self.enable()
        status, body = self.login({"username": USER.upper(), "password": PASSWORD, "rememberPassword": True})
        self.assertEqual((status, body["state"]), (200, "connected"), body)
        self.assertEqual(self.provider.calls[-1], ("login", USER.upper(), PASSWORD))
        self.assertEqual(self.provider.login_kwargs, [{"remember_password": True}])
        self.assert_account_kept()

    def test_connected_owner_recheck_may_need_a_code_and_keeps_albums(self):
        self.connected_with_albums()
        self.enable()

        def login(username, password, **kw):
            self.provider.calls.append(("login", username, password))
            self.provider.login_kwargs.append(kw)
            self.provider.state, self.provider.message = "needs_code", "Enter the code."
            return self.provider.status()
        self.provider.login = login
        status, body = self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
        self.assertEqual((status, body["state"]), (200, "needs_code"))
        # While Apple asks for a code the albums stay listed and selected.
        body = self.call("GET", "/api/settings")[1]
        self.assertEqual(body["selectedAlbums"], ["fixture:oregon-coast", VAC])
        self.assertIn(VAC, [a["id"] for a in body["albums"]])
        self.assertEqual(self.call("POST", "/api/icloud/verify", {"code": CODE})[0], 200)
        self.assert_account_kept()

    def test_connected_refuses_other_accounts_and_plain_relogin(self):
        self.connected_with_albums()
        self.enable()
        cases = (({"username": "someone.else@example.test", "password": PASSWORD, "rememberPassword": True},
                  "isn't the Apple Account"),
                 ({"username": USER, "password": PASSWORD}, "already connected"),
                 ({"username": USER, "password": PASSWORD, "rememberPassword": False}, "already connected"))
        for body, why in cases:
            status, resp = self.login(body)
            self.assertEqual(status, 409, body)
            self.assertIn(why, resp["error"])
            self.assertEqual(resp["status"]["state"], "connected")
        self.assertFalse([c for c in self.provider.calls if c[0] == "login"])
        self.assert_account_kept()

    def test_connected_account_check_fails_closed(self):
        self.connected_with_albums()
        self.enable()
        for check in (None, lambda u: "yes", lambda u: 1,
                      lambda u: (_ for _ in ()).throw(RuntimeError("upstream %s %s" % (USER, PASSWORD)))):
            self.provider.matches_account = check
            status, body = self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
            self.assertEqual(status, 409)
            self.assertNotIn(PASSWORD, json.dumps(body))
            self.assertNotIn(USER, json.dumps(body))
        self.assertFalse([c for c in self.provider.calls if c[0] == "login"])
        self.assert_account_kept()

    def test_failed_recheck_does_not_disconnect(self):
        self.connected_with_albums()
        self.enable()
        self.provider.login_error = StateConflict("Busy refreshing; try again in a moment.")
        status, body = self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
        self.assertEqual((status, body["error"]), (409, "Busy refreshing; try again in a moment."))
        self.assert_account_kept()

    def test_remember_secrets_never_logged(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        old_level = root.level
        logging.disable(logging.NOTSET)
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.enable()
            self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
            self.call("POST", "/api/icloud/verify", {"code": CODE})
            self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
            self.provider.matches_account = lambda u: (_ for _ in ()).throw(ValueError(PASSWORD + USER))
            self.login({"username": USER, "password": PASSWORD, "rememberPassword": True})
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
            logging.disable(logging.CRITICAL)
        text = stream.getvalue()
        self.assertIn("account check failed: ValueError", text)
        for secret in (USER, PASSWORD, CODE, "owner@"):
            self.assertNotIn(secret, text)


class PortalSourceTests(unittest.TestCase):
    """Guards on the shipped owner portal (app/static), read as source."""

    @classmethod
    def setUpClass(cls):
        static = os.path.join(APP_DIR, "static")
        with open(os.path.join(static, "settings.html"), encoding="utf-8") as fh:
            cls.html = fh.read()
        with open(os.path.join(static, "js", "icloud.js"), encoding="utf-8") as fh:
            cls.js = fh.read()

    def tag(self, element_id):
        import re
        m = re.search(r"<[a-z]+\b[^>]*\bid=\"%s\"[^>]*>" % re.escape(element_id), self.html)
        self.assertIsNotNone(m, element_id)
        return m.group(0)

    def test_portal_remembers_automatically_when_storage_available(self):
        self.assertNotIn("icRemember", self.html)
        self.assertNotIn("icRemember", self.js)
        self.assertIn("canRemember: d.passwordStorageAvailable === true", self.js)
        self.assertIn("if (status?.canRemember) body.rememberPassword = true", self.js)

    def test_secret_inputs_have_no_name_and_sit_outside_the_settings_form(self):
        for element_id in ("icUser", "icPass", "icCodeInput"):
            self.assertNotIn("name=", self.tag(element_id), element_id)
        start = self.html.index('<form id="form"')
        settings_form = self.html[start:self.html.index("</form>", start)]
        for element_id in ("icPass", "icCodeInput"):
            self.assertNotIn('id="%s"' % element_id, settings_form)

    def test_password_form_explains_storage(self):
        start = self.html.index('id="icLogin"')
        login = self.html[start:self.html.index("</form>", start)]
        self.assertIn('id="icPassHelp"', login)
        self.assertIn('aria-describedby="icPassHelp"', self.tag("icPass"))
        self.assertIn("encrypts and saves your password", self.js)
        self.assertIn("without saving it", self.js)
        self.assertIn('type="password"', login)
        icloud_panel = self.html.split('id="icloud"', 1)[1].split("</details>", 1)[0]
        self.assertEqual(icloud_panel.count('type="password"'), 1)

    def test_disconnect_prompts_match_what_disconnect_does(self):
        self.assertNotIn("album choices stay saved", self.js)
        self.assertNotIn("You can connect again any time.", self.js)
        effects = self.js[self.js.index("const DISCONNECT_EFFECTS"):self.js.index(";", self.js.index("const DISCONNECT_EFFECTS"))]
        for phrase in ("stored password", "iCloud album choices", "iCloud photos cached"):
            self.assertIn(phrase, effects)
        self.assertEqual(self.js.count("DISCONNECT_EFFECTS"), 3)

    def test_cancel_sign_in_guards_existing_albums(self):
        guard = self.js[self.js.index("const cancelSignIn"):self.js.index("};", self.js.index("const cancelSignIn"))]
        self.assertIn("if (accountAtStake()) return;", guard)
        self.assertIn('$("icCancelWorking").addEventListener("click", cancelSignIn)', self.js)
        self.assertIn('$("icCancelCode").addEventListener("click", cancelSignIn)', self.js)


class CredentialLoggingTests(Base):
    def test_secrets_never_logged(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.DEBUG)
        root = logging.getLogger()
        old_level = root.level
        logging.disable(logging.NOTSET)
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            self.call("POST", "/api/icloud/login?password=%s" % PASSWORD, {"username": USER, "password": PASSWORD})
            self.call("POST", "/api/icloud/verify", {"code": CODE})
            self.call("POST", "/api/icloud/disconnect", {})
            self.provider.state = "disconnected"
            self.provider.login_error = ValueError("bad password %s for %s" % (PASSWORD, USER))
            self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD})
            self.call("POST", "/api/icloud/login", {"username": USER, "password": PASSWORD},
                      {"Origin": "http://evil.example"})
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
            logging.disable(logging.CRITICAL)
        text = stream.getvalue()
        self.assertIn("/api/icloud/login", text)  # access log present
        for secret in (USER, PASSWORD, CODE, "owner@"):
            self.assertNotIn(secret, text)


class ProviderCatalogImportTests(TempDirTestCase):
    def test_files_confined_to_provider_root(self):
        root = os.path.join(self.tmp, "icloud")
        os.makedirs(os.path.join(root, "cache"))
        outside = os.path.join(self.tmp, "outside.png")
        for p in (outside, os.path.join(root, "cache", "ok.png")):
            with open(p, "wb") as fh:
                fh.write(PNG_1PX)
        os.symlink(outside, os.path.join(root, "cache", "link.png"))
        base = {"takenAt": "2024-01-01T00:00:00Z", "width": 10, "height": 20}
        doc = {"albums": [{"id": "A", "name": "A", "photoIds": ["ok", "abs", "dotdot", "link", "txt", "bad"]}],
               "photos": [dict(base, id="ok", file="cache/ok.png"),
                          dict(base, id="abs", file=outside),
                          dict(base, id="dotdot", file="../outside.png"),
                          dict(base, id="link", file="cache/link.png"),
                          dict(base, id="txt", file="cache/notes.txt"),
                          {"id": "bad", "file": "cache/ok.png", "takenAt": "nope"},
                          dict(base, id="naive", file="cache/ok.png", takenAt="2024-01-01T00:00:00")]}
        cat = Catalog.from_provider(doc, root)
        self.assertEqual([a.id for a in cat.albums], ["icloud:A"])
        self.assertEqual(cat.albums[0].photo_ids, [provider_photo_id("icloud", "ok")])
        self.assertEqual(len(cat.photos), 2)  # ok + naive (assumed UTC)
        for p in cat.photos.values():
            self.assertTrue(p.path.startswith(os.path.realpath(root)))
            self.assertEqual(p.source, "icloud")
        self.assertEqual(len(Catalog.from_provider(dict(doc, root="../"), root).photos), 0)

    def test_catalog_object_and_missing_dimensions(self):
        root = os.path.join(self.tmp, "icloud")
        os.makedirs(root)
        with open(os.path.join(root, "a.jpg"), "wb") as fh:
            fh.write(b"\xff\xd8\xff")

        class Obj(object):
            pass
        ph, al, src = Obj(), Obj(), Obj()
        ph.id, ph.path, ph.taken_at = "a", "a.jpg", "2024-03-03T03:03:03+01:00"
        al.id, al.name, al.photo_ids = "icloud:X", "", ["a"]
        src.albums, src.photos = [al], {"a": ph}
        cat = Catalog.from_provider(src, root)
        photo = cat.photos[provider_photo_id("icloud", "a")]
        self.assertEqual((photo.content_type, photo.is_portrait, photo.date_label), ("image/jpeg", False, "2024-03-03"))
        self.assertEqual((cat.albums[0].id, cat.albums[0].name), ("icloud:X", "icloud:X"))


if __name__ == "__main__":
    unittest.main()
