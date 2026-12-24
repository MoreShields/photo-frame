"""ICloudProvider tests against an in-memory stand-in for pyicloud.

The fake mirrors the documented pyicloud surface the provider uses
(PyiCloudService.authenticate / requires_2fa / request_2fa_code /
validate_2fa_code / trust_session / logout, photos.libraries["root"]
.refresh_albums(), PhotoAsset.resources / download), including the upstream
quirk that authenticate(force_refresh=True) still accepts a saved trust token
before checking the password. A fake password store stands in for the
caller-supplied one. No network, no Apple account, no real credentials.
"""
import base64
import http.client
import json
import logging
import os
import pathlib
import plistlib
import stat
import struct
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from helpers import PNG_1PX, TempDirTestCase, start_server
from server import FrameApp
from photoframe import icloud, places, slides
from photoframe.catalog import Catalog, provider_photo_id
from photoframe.icloud import ICLOUD_ID_RE, ICloudProvider, InvalidInput, StateConflict

PASSWORD = "correct horse battery staple"
CODE = "246810"


# -- exceptions named like pyicloud's (the provider classifies by name) -----
class PyiCloudException(Exception):
    pass


class PyiCloudFailedLoginException(PyiCloudException):
    pass


class PyiCloudAPIResponseException(PyiCloudException):
    def __init__(self, reason="", code=None):
        PyiCloudException.__init__(self, reason)
        self.code = code


class PyiCloudConnectionException(PyiCloudAPIResponseException):
    pass


class PhotosAuthError(PyiCloudException):
    pass


def jpeg(w, h, orientation=None):
    out = b"\xff\xd8"
    if orientation is not None:
        tiff = b"MM\x00\x2a" + struct.pack(">I", 8) + struct.pack(">H", 1) \
            + struct.pack(">HHI", 0x0112, 3, 1) + struct.pack(">HH", orientation, 0) + b"\x00" * 4
        app1 = b"Exif\x00\x00" + tiff
        out += b"\xff\xe1" + struct.pack(">H", len(app1) + 2) + app1
    sof = b"\x08" + struct.pack(">HH", h, w) + b"\x03" + b"\x01\x22\x00" * 3
    out += b"\xff\xc0" + struct.pack(">H", len(sof) + 2) + sof
    return out + b"\xff\xda\x00\x02" + b"\x00" * 64 + b"\xff\xd9"


class Res(object):
    def __init__(self, data, type_="public.jpeg", checksum="c1"):
        self.data, self.type, self.checksum = data, type_, checksum
        self.url = "https://example.invalid/asset"
        self.size = len(data)


class Asset(object):
    def __init__(self, apple, aid, taken, w=1200, h=800, item_type="image", data=None, offset=32400):
        self.apple, self.id, self.item_type = apple, aid, item_type
        self.asset_date = taken
        self.asset_record = {"fields": {"timeZoneOffset": {"value": offset}}}
        self.resources = {"medium": Res(data if data is not None else jpeg(w, h))}
        if data is None:
            self.resources["thumb"] = Res(jpeg(w // 10, h // 10), checksum="t-" + aid)

    def locate(self, lat, lon):
        """Set the location as a raw CloudKit record holds it: a base64 binary plist."""
        raw = plistlib.dumps({"lat": lat, "lon": lon, "alt": 1.0}, fmt=plistlib.FMT_BINARY)
        self.asset_record["fields"]["locationEnc"] = {
            "type": "ENCRYPTED_BYTES", "value": base64.b64encode(raw).decode("ascii")}

    def download(self, version="original"):
        self.apple.check_network()
        if self.apple.fail_download_of == self.id:
            raise PyiCloudConnectionException("reset")
        if version.startswith("thumb"):
            self.apple.thumb_downloads.append((self.id, version))
        else:
            self.apple.downloads.append(self.id)
        return self.resources[version].data


class Album(object):
    def __init__(self, apple, rid, name, ordinary=True):
        self.apple, self.id, self.name, self.fullname, self.ordinary = apple, rid, name, name, ordinary
        self.assets = []
        self.record_change_tag = "t1"

    def photo(self, index):
        """pyicloud's BasePhotoAlbum.photo: next() over a page, so StopIteration past the end."""
        self.apple.check_network()
        self.apple.photo_lookups.append((self.id, index))
        if index >= len(self.assets):
            raise StopIteration
        return self.assets[index]

    @property
    def photos(self):
        for a in list(self.assets):
            self.apple.check_network()
            yield a


class FakeApple(object):
    """Shared upstream state: accounts, trusted sessions and the photo library."""

    def __init__(self):
        self.accounts = {"owner@example.com": {"password": PASSWORD, "mfa": True}}
        self.down = False
        self.expired = False
        self.photos_auth_error = False
        self.fail_download_of = None
        self.downloads = []              # photo-sync renditions
        self.thumb_downloads = []        # (id, version) of thumbnail renditions (covers)
        self.photo_lookups = []
        self.factory_calls = []
        self.logouts = 0
        self.albums = []
        self.block = None
        self.flaky = 0                 # next N authenticate() calls fail with a network error
        self.flaky_password = 0        # next N password checks fail with a network error
        self.password_attempts = []    # (apple_id, accepted) per password check
        self.auth_calls = 0

    def check_network(self):
        if self.down:
            raise PyiCloudConnectionException("offline")

    def album(self, rid, name, ordinary=True):
        a = Album(self, rid, name, ordinary)
        self.albums.append(a)
        return a

    def factory(self, apple_id, password, cookie_directory):
        self.factory_calls.append((apple_id, password is not None))
        return FakeService(self, apple_id, password, cookie_directory)


class _Session(object):
    def close(self):
        pass


class _Library(object):
    def __init__(self, apple):
        self.apple = apple

    def refresh_albums(self):
        self.apple.check_network()
        if self.apple.expired or self.apple.photos_auth_error:
            raise PhotosAuthError("401")
        return list(self.apple.albums)


class _Photos(object):
    def __init__(self, apple):
        self.libraries = {"root": _Library(apple)}
        if getattr(apple, "shared", None) is not None:
            self.libraries["shared"] = _Library(apple.shared)


class FakeService(object):
    def __init__(self, apple, apple_id, password, cookie_directory):
        self.apple, self.apple_id, self._password = apple, apple_id, password
        self.token = os.path.join(cookie_directory, "trusted")
        self.requires_2fa = self.requires_2sa = False
        self.is_trusted_session = False
        self.security_key_names = None
        self.two_factor_delivery_method = "trusted_device"
        self.two_factor_delivery_notice = None
        self.session = _Session()

    def authenticate(self, force_refresh=False):
        self.apple.auth_calls += 1
        if self.apple.block is not None:
            self.apple.block.wait(5)
        self.apple.check_network()
        if self.apple.flaky:
            self.apple.flaky -= 1
            raise PyiCloudConnectionException("reset")
        # Like upstream pyicloud: the saved token is tried first, even when
        # force_refresh=True, so a wrong password "works" in a trusted dir.
        if os.path.exists(self.token) and not self.apple.expired:
            with open(self.token) as fh:
                if fh.read() == self.apple_id:
                    self.is_trusted_session = True
                    return
        if self._password is None:
            raise PyiCloudFailedLoginException("No password set")
        if self.apple.flaky_password:
            self.apple.flaky_password -= 1
            raise PyiCloudConnectionException("reset")
        acct = self.apple.accounts.get(self.apple_id)
        ok = acct is not None and acct["password"] == self._password
        self.apple.password_attempts.append((self.apple_id, ok))
        if not ok:
            raise PyiCloudFailedLoginException("Invalid email/password combination.")
        if acct["mfa"]:
            self.requires_2fa = True
        else:
            self.trust_session()

    def request_2fa_code(self):
        return True

    def validate_2fa_code(self, code):
        if code != CODE:
            return False
        self.trust_session()
        return True

    def trust_session(self):
        with open(self.token, "w") as fh:
            fh.write(self.apple_id)
        self.apple.expired = False
        self.is_trusted_session = True
        self.requires_2fa = False
        return True

    def logout(self):
        self.apple.logouts += 1

    @property
    def photos(self):
        self.apple.check_network()
        return _Photos(self.apple)


class FakeStore(object):
    """In-memory password store with the injected-store interface."""

    def __init__(self, fail=False):
        self.data, self.calls, self.fail = {}, [], fail

    def get(self, account):
        self.calls.append(("get", account))
        if self.fail:
            raise OSError("store unavailable")
        return self.data.get(account)

    def save(self, account, password):
        self.calls.append(("save", account))
        if self.fail:
            raise OSError("store unavailable")
        self.data[account] = password

    def clear(self):
        self.calls.append(("clear",))
        if self.fail:
            raise OSError("store unavailable")
        self.data.clear()

    def ops(self, name):
        return [c for c in self.calls if c[0] == name]


TAKEN = datetime(2024, 4, 2, 0, 0, tzinfo=timezone.utc)


class ProviderFixture(TempDirTestCase):
    """Fake Apple account/library plus helpers; no tests of its own."""

    def setUp(self):
        TempDirTestCase.setUp(self)
        self.apple = FakeApple()
        a = self.apple
        self.trip = a.album("REC-TRIP", "Trip")
        self.family = a.album("REC-FAM", "Family")
        self.family2 = a.album("REC-FAM2", "Family")
        a.album("Favorites", "Favorites", ordinary=False)
        self.p1 = Asset(a, "A1", TAKEN, 1200, 800)
        self.p2 = Asset(a, "A2", TAKEN + timedelta(hours=1), 720, 1080)
        self.p3 = Asset(a, "A3", TAKEN + timedelta(days=1), 720, 1080)
        self.trip.assets = [self.p1, self.p2]
        self.family.assets = [self.p2, self.p3]

    def provider(self, **kw):
        kw.setdefault("refresh_interval", 3600)
        kw.setdefault("retry_base_delay", 0.001)
        p = ICloudProvider(self.state_dir(), service_factory=self.apple.factory,
                           album_filter=lambda album: album.ordinary, **kw)
        self.addCleanup(p.close)
        return p

    def wait(self, p, pred=None, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            with p._cond:
                idle = not p._jobs and p._busy is None and \
                    (p._next_refresh is None or p._next_refresh > p._clock())
            if idle and (pred is None or pred(p.status())):
                return p.status()
            time.sleep(0.01)
        self.fail("timed out; status=%r" % (p.status(),))

    def connect(self, p, **kw):
        p.login("owner@example.com", PASSWORD, **kw)
        self.assertEqual(self.wait(p)["state"], "needs_code")
        p.verify(CODE)
        return self.wait(p, lambda s: s["state"] == "connected")

    def ids(self, p):
        return {a["name"] + ":" + a["id"] for a in p.albums()}

    def album_id(self, p, rid):
        return icloud.album_id_for(rid)



class ICloudProviderTests(ProviderFixture):
    # -- auth --------------------------------------------------------------
    def test_starters_through_first_sign_in_and_restart(self):
        p = self.provider()
        directory = pathlib.Path(self.state_dir(), "starter-photos")
        directory.mkdir()
        (directory / "first.png").write_bytes(PNG_1PX)
        app = FrameApp(self.state_dir(), catalog_path=None, icloud_provider=p)
        starter, = app.slide_view()["photos"]
        self.assertEqual(app.album_list(), [])
        p.login("owner@example.com", PASSWORD)
        self.assertEqual(self.wait(p)["state"], "needs_code")
        self.assertEqual(app.slide_view()["photos"], [starter])
        p.verify(CODE)
        self.wait(p, lambda s: s["state"] == "connected")
        self.assertEqual(app.slide_view()["photos"], [starter])
        p.close()
        resumed = self.provider(autostart=False)
        self.assertTrue(resumed.has_account())
        resumed.disconnect()
        self.assertFalse(resumed.has_account())

    def test_starts_disconnected(self):
        p = self.provider()
        s = p.status()
        self.assertEqual(s["state"], "disconnected")
        self.assertEqual(p.albums(), [])
        self.assertEqual(p.catalog().photos, {})
        self.assertIn(s["state"], icloud.STATES)

    def test_shared_albums_appear_before_selection_and_sync_after_selection(self):
        self.apple.shared = FakeApple()
        shared = self.apple.shared.album(self.trip.id, self.trip.name, ordinary=False)
        # IDs may overlap between Apple's personal and shared-stream endpoints.
        shared.assets = [Asset(self.apple.shared, self.p1.id, TAKEN, 800, 600)]
        p = self.provider()
        self.connect(p)
        shared_id = icloud.album_id_for(shared.id, shared=True)
        trip_ids = {a["id"] for a in p.albums() if a["name"] == self.trip.name}
        self.assertEqual(trip_ids, {icloud.album_id_for(self.trip.id), shared_id})
        self.assertEqual(self.apple.shared.downloads, [])
        p.set_selected([shared_id])
        self.wait(p)
        self.assertEqual(self.apple.downloads, [])
        self.assertEqual(self.apple.shared.downloads, [self.p1.id])
        self.assertEqual(set(p.eligible_photo_ids()), {icloud.photo_id_for(self.p1.id, shared=True)})
        self.apple.shared.albums.clear()
        p.refresh_now()
        self.wait(p)
        self.assertNotIn(shared_id, {a["id"] for a in p.albums()})
        self.assertFalse(p.eligible_photo_ids())

    def test_two_factor_login_lists_ordinary_albums_and_keeps_no_password(self):
        p = self.provider()
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        handler = Grab()
        logging.disable(logging.NOTSET)
        logging.getLogger().addHandler(handler)
        old_level = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)

        def restore():
            logging.getLogger().removeHandler(handler)
            logging.getLogger().setLevel(old_level)
            logging.disable(logging.CRITICAL)
        self.addCleanup(restore)

        s = p.login("owner@example.com", PASSWORD)
        self.assertEqual(s["state"], "connecting")
        s = self.wait(p)
        self.assertEqual(s["state"], "needs_code")
        self.assertEqual(s["account"], "o•••@example.com")
        p.verify("111 111")
        s = self.wait(p)
        self.assertEqual(s["state"], "needs_code")
        self.assertIn("did not accept", s["message"])
        p.verify("246-810")
        s = self.wait(p, lambda s: s["state"] == "connected")
        names = sorted(a["name"] for a in p.albums())
        self.assertEqual(names, ["Family", "Family", "Trip"])
        for a in p.albums():
            self.assertRegex(a["id"], ICLOUD_ID_RE)
        # The adopted session was re-opened from disk without the password.
        self.assertEqual(self.apple.factory_calls[-1], ("owner@example.com", False))
        # Nothing on disk or in logs holds the password or the code.
        for root, dirs, files in os.walk(self.state_dir()):
            for d in dirs:
                self.assertEqual(stat.S_IMODE(os.stat(os.path.join(root, d)).st_mode), 0o700)
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    blob = fh.read()
                self.assertNotIn(PASSWORD.encode(), blob, f)
                self.assertNotIn(CODE.encode(), blob, f)
        joined = "\n".join(records)
        for secret in (PASSWORD, CODE, "owner@example.com"):
            self.assertNotIn(secret, joined)

    def test_wrong_password_is_an_error(self):
        p = self.provider()
        p.login("owner@example.com", "nope")
        s = self.wait(p)
        self.assertEqual(s["state"], "error")
        self.assertIn("did not accept", s["message"])
        self.assertFalse(os.path.exists(p.account_path))

    def test_network_down_during_login(self):
        p = self.provider()
        self.apple.down = True
        p.login("owner@example.com", PASSWORD)
        s = self.wait(p)
        self.assertEqual(s["state"], "error")
        self.assertIn("internet", s["message"])

    def test_input_validation_and_state_conflicts(self):
        p = self.provider()
        for user, pw in (("", "x"), ("a b@c", "x"), ("a@b.c", ""), (None, "x"), ("a@b.c", None)):
            with self.assertRaises(InvalidInput):
                p.login(user, pw)
        with self.assertRaises(StateConflict):
            p.verify("123456")
        with self.assertRaises(InvalidInput):
            p.verify("12345")
        with self.assertRaises(StateConflict):
            p.set_selected([])
        self.assertTrue(issubclass(InvalidInput, ValueError))

    def test_login_returns_immediately_while_apple_is_slow(self):
        self.apple.block = threading.Event()
        p = self.provider()
        t0 = time.time()
        self.assertEqual(p.login("owner@example.com", PASSWORD)["state"], "connecting")
        self.assertTrue(p.status()["busy"] or p._jobs)
        self.assertLess(time.time() - t0, 0.5)
        self.apple.block.set()
        self.assertEqual(self.wait(p)["state"], "needs_code")

    def test_code_expires(self):
        now = [1000.0]
        p = self.provider(clock=lambda: now[0])
        p.login("owner@example.com", PASSWORD)
        self.wait(p)
        now[0] += icloud.CODE_TTL + 1
        with p._cond:
            p._cond.notify_all()
        s = self.wait(p, lambda s: s["state"] != "needs_code")
        self.assertEqual(s["state"], "disconnected")
        self.assertIn("expired", s["message"])
        with self.assertRaises(StateConflict):
            p.verify(CODE)

    def test_security_key_only_account(self):
        p = self.provider()
        orig = FakeService.authenticate

        def auth(svc, force_refresh=False):
            orig(svc, force_refresh)
            svc.security_key_names = ["YubiKey"]
        FakeService.authenticate = auth
        self.addCleanup(setattr, FakeService, "authenticate", orig)
        p.login("owner@example.com", PASSWORD)
        s = self.wait(p)
        self.assertEqual(s["state"], "error")
        self.assertIn("security key", s["message"])

    # -- resume ------------------------------------------------------------
    def test_resume_after_restart_keeps_selection(self):
        p = self.provider()
        self.connect(p)
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        self.wait(p)
        p.close()
        self.apple.factory_calls = []
        q = self.provider()
        s = self.wait(q, lambda s: s["state"] == "connected")
        self.assertEqual(self.apple.factory_calls, [("owner@example.com", False)])
        self.assertEqual(s["selectedAlbums"], [icloud.album_id_for("REC-TRIP")])
        self.assertEqual(s["photoCount"], 2)

    def test_expired_session_requires_reauth_but_keeps_playing(self):
        p = self.provider()
        self.connect(p)
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        self.wait(p)
        p.close()
        self.apple.expired = True
        q = self.provider()
        s = self.wait(q, lambda s: s["state"] != "connecting")
        self.assertEqual(s["state"], "reauth_required")
        self.assertEqual(len(q.eligible_photo_ids()), 2)
        # Signing in again resumes the saved selection.
        self.connect(q)
        s = self.wait(q)
        self.assertEqual(s["selectedAlbums"], [icloud.album_id_for("REC-TRIP")])

    def test_offline_at_boot_serves_cache_and_retries(self):
        p = self.provider()
        self.connect(p)
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        self.wait(p)
        p.close()
        self.apple.down = True
        q = self.provider()
        s = self.wait(q, lambda s: s["state"] == "connecting" and "Retrying" in s["message"])
        self.assertEqual(len(q.eligible_photo_ids()), 2)
        with q._cond:
            self.assertIsNotNone(q._next_refresh)

    # -- sync --------------------------------------------------------------
    def test_selection_membership_and_reconcile(self):
        p = self.provider()
        self.connect(p)
        self.assertEqual(self.apple.downloads, [])  # empty selection: no downloads
        trip, fam = icloud.album_id_for("REC-TRIP"), icloud.album_id_for("REC-FAM")
        with self.assertRaises(InvalidInput):
            p.set_selected(["icloud:" + "0" * 32])
        self.assertEqual(p.set_selected([fam, trip, trip]), [trip, fam])
        self.wait(p)
        pid = lambda a: icloud.photo_id_for(a.id)  # noqa: E731
        self.assertEqual(p.eligible_photo_ids(), {pid(self.p1), pid(self.p2), pid(self.p3)})
        self.assertEqual(sorted(self.apple.downloads), ["A1", "A2", "A3"])  # shared photo once

        snap = p.catalog()
        raw = snap.photos[pid(self.p2)]
        self.assertEqual((raw.width, raw.height), (720, 1080))  # plain ints
        self.assertEqual(raw.taken_at.utcoffset(), timedelta(hours=9))
        self.assertEqual(raw.content_type, "image/jpeg")
        # The provider snapshot ingests into the service catalog unchanged.
        cat = Catalog.from_provider(snap, p.root, "icloud")
        photo = cat.photos[provider_photo_id("icloud", pid(self.p2))]
        self.assertTrue(photo.is_portrait)
        self.assertEqual(photo.taken_at, raw.taken_at)
        self.assertEqual(photo.source, "icloud")
        entries = slides.eligible_entries(cat, p.selected())
        self.assertEqual(len(entries), 4)  # p2 is in both selected albums
        self.assertTrue(slides.pick_slide(cat, p.selected()))
        m = p.media(pid(self.p1))
        self.assertIsNotNone(m)
        self.assertTrue(m.path.startswith(p.cache_dir))
        self.assertIsNone(p.media("icloud:../../etc"))

        # Removing p2 from one album leaves it eligible; from both removes it.
        self.trip.assets = [self.p1]
        p.refresh_now()
        self.wait(p)
        self.assertIn(pid(self.p2), p.eligible_photo_ids())
        self.family.assets = [self.p3]
        p.refresh_now()
        self.wait(p)
        self.assertNotIn(pid(self.p2), p.eligible_photo_ids())
        self.assertIsNone(p.media(pid(self.p2)))
        self.assertEqual(len(os.listdir(p.cache_dir)), 2)  # its cached bytes are purged

        # An old photo added to a selected album becomes eligible; no re-downloads.
        old = Asset(self.apple, "OLD", datetime(1999, 1, 1, tzinfo=timezone.utc))
        self.trip.assets.append(old)
        self.apple.downloads = []
        p.refresh_now()
        self.wait(p)
        self.assertIn(pid(old), p.eligible_photo_ids())
        self.assertEqual(self.apple.downloads, ["OLD"])

        # Deselecting takes effect immediately, before any refresh.
        p.set_selected([fam])
        self.assertEqual(p.eligible_photo_ids(), {pid(self.p3)})
        self.wait(p)
        p.set_selected([])
        self.assertEqual(p.eligible_photo_ids(), set())
        self.assertEqual(slides.pick_slide(Catalog.from_provider(p.catalog(), p.root), p.selected()), [])

    def test_frame_can_play_both_albums_while_first_sync_is_still_fetching(self):
        p = self.provider()
        self.connect(p)
        self.trip.assets = [self.p1, self.p2]
        self.family.assets = [self.p3]
        blocked, release = threading.Event(), threading.Event()
        original = self.p2.download

        def slow_download(version):
            blocked.set()
            release.wait(5)
            return original(version)

        self.p2.download = slow_download
        try:
            p.set_selected([icloud.album_id_for("REC-TRIP"), icloud.album_id_for("REC-FAM")])
            self.assertTrue(blocked.wait(4))
            self.assertEqual(p.eligible_photo_ids(), {icloud.photo_id_for(self.p1.id),
                                                      icloud.photo_id_for(self.p3.id)})
            self.assertTrue(p.status()["busy"])
        finally:
            release.set()
        self.wait(p)

    def test_interrupted_refresh_preserves_last_manifest(self):
        p = self.provider()
        self.connect(p)
        trip = icloud.album_id_for("REC-TRIP")
        p.set_selected([trip])
        self.wait(p)
        before = p.eligible_photo_ids()
        self.trip.assets.append(Asset(self.apple, "NEW", TAKEN))
        self.apple.fail_download_of = "NEW"
        p.refresh_now()
        s = self.wait(p)
        self.assertEqual(s["state"], "connected")
        self.assertIn("Retrying", s["message"])
        self.assertEqual(p.eligible_photo_ids(), before)
        # The persisted manifest is still the old one too.
        p.close()
        self.apple.fail_download_of = None
        self.apple.down = True
        q = self.provider()
        self.wait(q, lambda s: "Retrying" in s["message"])
        self.assertEqual(q.eligible_photo_ids(), before)

    def test_photos_auth_error_on_refresh_requires_reauth(self):
        p = self.provider()
        self.connect(p)
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        self.wait(p)
        self.apple.photos_auth_error = True
        p.refresh_now()
        s = self.wait(p)
        self.assertEqual(s["state"], "reauth_required")
        self.assertEqual(len(p.eligible_photo_ids()), 2)

    def test_skips_undisplayable_items_and_respects_cache_budget(self):
        self.trip.assets = [
            self.p1,
            Asset(self.apple, "HEIC", TAKEN, data=b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32),
            Asset(self.apple, "MOV", TAKEN, item_type="movie"),
            self.p2,
        ]
        budget = len(self.p1.resources["medium"].data) + 10
        p = self.provider(cache_max_bytes=budget)
        self.connect(p)
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        s = self.wait(p)
        self.assertEqual(p.eligible_photo_ids(), {icloud.photo_id_for("A1")})
        self.assertNotIn("MOV", self.apple.downloads)
        self.assertIn("not stored", s["message"])

    def test_disconnect_forgets_everything(self):
        p = self.provider()
        self.connect(p)
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        self.wait(p)
        s = p.disconnect()
        self.assertEqual(s["state"], "disconnected")
        self.assertEqual(p.eligible_photo_ids(), set())
        self.assertEqual(p.albums(), [])
        self.wait(p)
        self.assertEqual(self.apple.logouts, 1)
        self.assertEqual(os.listdir(p.cache_dir), [])
        self.assertEqual(os.listdir(p.session_root), [])
        self.assertFalse(os.path.exists(p.account_path))
        self.assertFalse(os.path.exists(p.manifest_path))

    def test_disconnect_then_immediate_login(self):
        p = self.provider()
        self.connect(p)
        p.disconnect()
        p.login("owner@example.com", PASSWORD)
        self.assertEqual(self.wait(p)["state"], "needs_code")
        self.assertEqual(self.apple.logouts, 1)


class PasswordStoreTests(ProviderFixture):
    """Optional injected password store: save/clear policy, expiry, races."""

    USER = "owner@example.com"
    TRIP = icloud.album_id_for("REC-TRIP")

    def setUp(self):
        ProviderFixture.setUp(self)
        self.store = FakeStore()

    def provider(self, **kw):
        kw.setdefault("password_store", self.store)
        return ProviderFixture.provider(self, **kw)

    def connected_with_trip(self, p, **kw):
        self.connect(p, **kw)
        p.set_selected([self.TRIP])
        self.wait(p)
        self.assertEqual(len(p.eligible_photo_ids()), 2)

    def restart(self, p, **kw):
        p.close()
        return self.provider(**kw)

    def assert_no_secret_on_disk(self, *secrets):
        for root, _dirs, files in os.walk(self.state_dir()):
            for f in files:
                with open(os.path.join(root, f), "rb") as fh:
                    blob = fh.read()
                for secret in secrets:
                    self.assertNotIn(secret.encode(), blob, f)

    # -- capability and input ---------------------------------------------
    def test_capability_flag_and_remember_validation(self):
        self.assertTrue(self.provider().status()["passwordStorageAvailable"])
        bare = ProviderFixture.provider(self, password_store=None)
        self.assertFalse(bare.status()["passwordStorageAvailable"])
        with self.assertRaises(InvalidInput):
            bare.login(self.USER, PASSWORD, remember_password=True)
        with self.assertRaises(InvalidInput):
            self.provider().login(self.USER, PASSWORD, remember_password="yes")
        self.assertEqual(self.store.calls, [])

    def test_matches_account(self):
        p = self.provider()
        self.assertFalse(p.matches_account(self.USER))
        self.connect(p)
        self.assertTrue(p.matches_account(self.USER))
        self.assertTrue(p.matches_account("  Owner@Example.COM "))
        for other in ("other@example.com", "owner@example.co", "", None, 5):
            self.assertFalse(p.matches_account(other))

    # -- saving only after a verified sign-in ------------------------------
    def test_saved_only_after_successful_verification(self):
        p = self.provider()
        p.login(self.USER, PASSWORD, remember_password=True)
        self.assertEqual(self.wait(p)["state"], "needs_code")
        self.assertEqual(self.store.ops("save"), [])   # not before the code
        p.verify("111111")
        self.assertEqual(self.wait(p)["state"], "needs_code")
        self.assertEqual(self.store.ops("save"), [])   # not on a wrong code
        p.verify(CODE)
        self.wait(p, lambda s: s["state"] == "connected")
        self.assertEqual(self.store.data, {self.USER: PASSWORD})
        self.assertEqual(self.store.ops("save"), [("save", self.USER)])
        # The code is never handed to the store, and nothing hits the disk.
        self.assertNotIn(CODE, repr(self.store.calls) + repr(self.store.data))
        self.assert_no_secret_on_disk(PASSWORD, CODE)

    def test_not_saved_when_login_or_code_fails(self):
        p = self.provider()
        p.login(self.USER, "typo", remember_password=True)
        self.assertEqual(self.wait(p)["state"], "error")
        now = [1000.0]
        q = self.restart(p, clock=lambda: now[0])
        q.login(self.USER, PASSWORD, remember_password=True)
        self.wait(q)
        now[0] += icloud.CODE_TTL + 1
        with q._cond:
            q._cond.notify_all()
        self.wait(q, lambda s: s["state"] != "needs_code")
        self.assertEqual(self.store.ops("save"), [])
        self.assertEqual(self.store.data, {})

    def test_same_account_typo_with_trusted_session_is_not_saved(self):
        # Regression: pyicloud accepts a saved trust token even with
        # force_refresh=True, so re-signing in inside the existing session
        # directory would accept any password.
        p = self.provider()
        self.connected_with_trip(p)
        self.assertEqual(self.store.data, {})
        attempts = len(self.apple.password_attempts)
        self.assertTrue(p.matches_account(self.USER))
        p.login(self.USER, "typo", remember_password=True)
        s = self.wait(p, lambda s: s["state"] != "connecting")
        self.assertEqual(s["state"], "error")
        self.assertIn("did not accept", s["message"])
        self.assertIn("kept", s["message"])
        self.assertEqual(self.apple.password_attempts[attempts:], [(self.USER, False)])
        self.assertEqual(self.store.ops("save"), [])
        # The existing session survives: photos keep playing and syncing.
        self.assertEqual(len(p.eligible_photo_ids()), 2)
        with p._cond:
            self.assertIsNotNone(p._api)
        p.refresh_now()
        with p._cond:
            p._schedule(0)
        self.assertEqual(self.wait(p, lambda s: s["state"] == "connected")["selectedAlbums"], [self.TRIP])
        # ...and still resumes after a restart without any password.
        self.apple.factory_calls = []
        q = self.restart(p)
        self.wait(q, lambda s: s["state"] == "connected")
        self.assertEqual(self.apple.factory_calls, [(self.USER, False)])

    def test_same_account_opt_in_preserves_selection_and_cache(self):
        p = self.provider()
        self.connected_with_trip(p)
        before = p.eligible_photo_ids()
        self.apple.downloads = []
        p.login(self.USER, PASSWORD, remember_password=True)
        self.assertEqual(self.wait(p)["state"], "needs_code")  # fresh dir: Apple re-checks
        self.assertEqual(p.eligible_photo_ids(), before)          # still playing meanwhile
        p.verify(CODE)
        s = self.wait(p, lambda s: s["state"] == "connected")
        self.assertEqual(self.store.data, {self.USER: PASSWORD})
        self.assertEqual(s["selectedAlbums"], [self.TRIP])
        self.assertEqual(p.eligible_photo_ids(), before)
        self.assertEqual(self.apple.downloads, [])                 # cache reused
        self.assertEqual(len(os.listdir(p.session_root)), 1)       # old session dir removed

    def test_opt_out_account_switch_and_disconnect_clear(self):
        p = self.provider()
        self.connect(p, remember_password=True)
        self.assertEqual(self.store.data, {self.USER: PASSWORD})
        self.connect(p)                         # same account, remember=False: opt out
        self.assertEqual(self.store.data, {})
        self.connect(p, remember_password=True)
        self.apple.accounts["second@example.com"] = {"password": "pw-two", "mfa": False}
        p.login("second@example.com", "pw-two")  # switch without remembering
        self.wait(p, lambda s: s["state"] == "connected")
        self.assertEqual(self.store.data, {})
        p.login(self.USER, PASSWORD, remember_password=True)
        self.wait(p)
        p.verify(CODE)
        self.wait(p, lambda s: s["state"] == "connected")
        self.assertEqual(self.store.data, {self.USER: PASSWORD})
        p.disconnect()
        self.wait(p)
        self.assertEqual(self.store.data, {})
        self.assertEqual(self.store.calls[-1], ("clear",))

    def test_disconnect_during_remembered_sign_in_saves_nothing(self):
        p = self.provider()
        self.apple.accounts[self.USER]["mfa"] = False
        self.apple.block = threading.Event()
        p.login(self.USER, PASSWORD, remember_password=True)
        deadline = time.time() + 5
        while p._busy != "login" and time.time() < deadline:
            time.sleep(0.005)
        p.disconnect()
        self.apple.block.set()
        s = self.wait(p)
        self.assertEqual(s["state"], "disconnected")
        self.assertEqual(self.store.data, {})
        self.assertEqual(self.store.ops("save"), [])
        self.assertEqual(os.listdir(p.session_root), [])

    # -- expired sessions ---------------------------------------------------
    def test_restart_with_expired_session_uses_stored_password_once(self):
        self.apple.accounts[self.USER]["mfa"] = False
        p = self.provider()
        p.login(self.USER, PASSWORD, remember_password=True)
        self.wait(p, lambda s: s["state"] == "connected")
        p.set_selected([self.TRIP])
        self.wait(p)
        self.apple.expired = True
        attempts = len(self.apple.password_attempts)
        q = self.restart(p)
        s = self.wait(q, lambda s: s["state"] == "connected" and s["photoCount"] == 2)
        self.assertEqual(self.apple.password_attempts[attempts:], [(self.USER, True)])
        self.assertEqual(s["selectedAlbums"], [self.TRIP])
        self.assertEqual(self.store.data, {self.USER: PASSWORD})  # kept, not re-saved
        self.assertEqual(len(self.store.ops("save")), 1)

    def test_expired_session_requests_real_2fa_and_keeps_playing(self):
        p = self.provider()
        self.connected_with_trip(p, remember_password=True)
        self.apple.expired = True
        q = self.restart(p)
        s = self.wait(q, lambda s: s["state"] != "connecting")
        self.assertEqual(s["state"], "needs_code")
        self.assertEqual(len(q.eligible_photo_ids()), 2)
        q.verify(CODE)
        s = self.wait(q, lambda s: s["state"] == "connected" and s["photoCount"] == 2)
        self.assertEqual(self.store.data, {self.USER: PASSWORD})
        self.assertEqual(s["selectedAlbums"], [self.TRIP])

    def test_unanswered_2fa_is_not_repeated_across_restarts(self):
        now = [1000.0]
        p = self.provider(clock=lambda: now[0])
        self.connected_with_trip(p, remember_password=True)
        self.apple.expired = True
        q = self.restart(p, clock=lambda: now[0])
        self.assertEqual(self.wait(q, lambda s: s["state"] != "connecting")["state"], "needs_code")
        now[0] += icloud.CODE_TTL + 1
        with q._cond:
            q._cond.notify_all()
        self.assertEqual(self.wait(q, lambda s: s["state"] != "needs_code")["state"], "reauth_required")
        attempts = len(self.apple.password_attempts)
        r = self.restart(q, clock=lambda: now[0])
        s = self.wait(r, lambda s: s["state"] != "connecting")
        self.assertEqual(s["state"], "reauth_required")
        self.assertEqual(len(self.apple.password_attempts), attempts)  # no new 2FA push
        self.assertEqual(len(r.eligible_photo_ids()), 2)
        # A manual sign-in re-arms the automatic attempt.
        self.connect(r)
        with r._cond:
            self.assertFalse(r._auto_used)

    def test_rejected_stored_password_is_cleared_and_not_retried(self):
        p = self.provider()
        self.connected_with_trip(p, remember_password=True)
        self.apple.accounts[self.USER]["password"] = "changed elsewhere"
        self.apple.expired = True
        attempts = len(self.apple.password_attempts)
        q = self.restart(p)
        s = self.wait(q, lambda s: s["state"] != "connecting")
        self.assertEqual(s["state"], "reauth_required")
        self.assertIn("saved password", s["message"])
        self.assertEqual(self.apple.password_attempts[attempts:], [(self.USER, False)])
        self.assertEqual(self.store.data, {})
        self.assertEqual(len(q.eligible_photo_ids()), 2)
        self.store.data[self.USER] = "still wrong"  # even if the store kept it
        r = self.restart(q)
        self.wait(r, lambda s: s["state"] != "connecting")
        self.assertEqual(len(self.apple.password_attempts), attempts + 1)

    def test_mid_sync_expiry_reauths_once_without_looping(self):
        self.apple.accounts[self.USER]["mfa"] = False
        p = self.provider()
        p.login(self.USER, PASSWORD, remember_password=True)
        self.wait(p, lambda s: s["state"] == "connected")
        p.set_selected([self.TRIP])
        self.wait(p)
        attempts = len(self.apple.password_attempts)
        # Photos keep answering 401 even after a fresh password sign-in.
        self.apple.photos_auth_error = True
        p.refresh_now()
        s = self.wait(p, lambda s: s["state"] in ("reauth_required", "error"))
        self.assertEqual(s["state"], "reauth_required")
        self.assertEqual(self.apple.password_attempts[attempts:], [(self.USER, True)])
        self.assertEqual(len(p.eligible_photo_ids()), 2)
        # Once Photos works again, the next expiry may use the password again.
        self.apple.photos_auth_error = False
        self.connect_no_mfa(p)
        with p._cond:
            self.assertFalse(p._auto_used)

    def connect_no_mfa(self, p):
        p.login(self.USER, PASSWORD, remember_password=True)
        return self.wait(p, lambda s: s["state"] == "connected")

    def test_network_errors_retry_boundedly_and_do_not_consume_attempt(self):
        p = self.provider(network_retries=2)
        self.apple.flaky = 3
        calls = self.apple.auth_calls
        p.login(self.USER, PASSWORD, remember_password=True)
        s = self.wait(p)
        self.assertEqual(s["state"], "error")
        self.assertEqual(self.apple.auth_calls - calls, 3)  # 1 + 2 retries, then give up
        self.apple.flaky = 2
        p.login(self.USER, PASSWORD, remember_password=True)
        self.assertEqual(self.wait(p)["state"], "needs_code")  # recovered within budget
        p.verify(CODE)
        self.wait(p, lambda s: s["state"] == "connected")
        p.set_selected([self.TRIP])
        self.wait(p)
        # Expired at boot and offline during the stored-password attempt: not
        # a verdict on the password, so it stays stored and is tried later.
        self.apple.expired = True
        self.apple.accounts[self.USER]["mfa"] = False
        now = [5000.0]
        p.close()
        self.apple.flaky_password = 1  # the stored-password sign-in hits a network error
        q = self.provider(clock=lambda: now[0], network_retries=0)
        s = self.wait(q, lambda s: "Retrying" in s["message"])
        self.assertEqual(s["state"], "connecting")
        self.assertEqual(self.store.data, {self.USER: PASSWORD})
        with q._cond:
            self.assertFalse(q._auto_used)
        now[0] += 3600
        with q._cond:
            q._cond.notify_all()
        self.wait(q, lambda s: s["state"] == "connected" and s["photoCount"] == 2)

    def test_store_errors_never_block_sign_in_or_leak(self):
        self.store.fail = True
        records = []

        class Grab(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        handler = Grab()
        logging.disable(logging.NOTSET)
        logging.getLogger().addHandler(handler)
        old_level = logging.getLogger().level
        logging.getLogger().setLevel(logging.DEBUG)

        def restore():
            logging.getLogger().removeHandler(handler)
            logging.getLogger().setLevel(old_level)
            logging.disable(logging.CRITICAL)
        self.addCleanup(restore)
        p = self.provider()
        self.connected_with_trip(p, remember_password=True)
        self.apple.expired = True
        q = self.restart(p)
        self.assertEqual(self.wait(q, lambda s: s["state"] != "connecting")["state"], "reauth_required")
        q.disconnect()
        self.assertEqual(self.wait(q)["state"], "disconnected")
        joined = "\n".join(records)
        self.assertIn("password store", joined)
        for secret in (PASSWORD, CODE, self.USER):
            self.assertNotIn(secret, joined)
        self.assert_no_secret_on_disk(PASSWORD, CODE)


class PlaceTests(ProviderFixture):
    PORTLAND, KYOTO = (45.5202, -122.6742), (35.0116, 135.7681)

    def sync(self, p):
        """Refresh and return {asset id: (city, state, country)} for the Trip album."""
        p.refresh_now()
        self.wait(p)
        return self.places(p)

    def places(self, p):
        photos = p.catalog().photos
        return {a.id: (m.city, m.state, m.country) for a in self.trip.assets
                for m in [photos[icloud.photo_id_for(a.id)]]}

    def start(self):
        p = self.provider()
        self.connect(p)
        p.set_selected([self.album_id(p, "REC-TRIP")])
        self.wait(p)
        return p

    def test_place_follows_the_location_without_a_new_download(self):
        self.p1.locate(*self.PORTLAND)
        p = self.start()
        none = (None, None, None)
        self.assertEqual(self.places(p), {"A1": ("Portland", "Oregon", "United States"), "A2": none})
        self.p1.locate(*self.KYOTO)
        self.assertEqual(self.sync(p)["A1"], ("Kyoto", "Kyoto", "Japan"))
        del self.p1.asset_record["fields"]["locationEnc"]
        self.assertEqual(self.sync(p)["A1"], none)
        self.assertEqual(sorted(self.apple.downloads), ["A1", "A2"])

    def test_old_manifest_gets_places_and_places_survive_a_restart(self):
        p = self.start()
        p.close()
        doc = icloud._read_json(p.manifest_path)
        for meta in doc["photos"].values():
            for key in ("city", "state", "country"):
                meta.pop(key, None)
        icloud._write_json(p.manifest_path, doc)
        self.p1.locate(*self.PORTLAND)
        self.apple.downloads = []
        q = self.provider()
        self.wait(q, lambda s: s["state"] == "connected")
        self.assertEqual(self.places(q)["A1"], ("Portland", "Oregon", "United States"))
        self.assertEqual(self.apple.downloads, [])
        q.close()
        offline = self.provider(autostart=False)
        self.assertEqual(self.places(offline)["A1"], ("Portland", "Oregon", "United States"))

    def test_bad_locations_never_skip_a_photo(self):
        def enc(value):
            return {"locationEnc": {"type": "ENCRYPTED_BYTES", "value": value}}

        def plist(value):
            return enc(base64.b64encode(plistlib.dumps(value)).decode("ascii"))
        bad = [enc("%%%"), enc(""), enc(None), enc(7), enc("bm90IGEgcGxpc3Q="), {"locationEnc": "x"},
               plist([1, 2]), plist({}), plist({"lat": 45.5}), plist({"lat": "45.5", "lon": "-122.6"}),
               plist({"lat": 0.0, "lon": 0.0}), plist({"lat": float("nan"), "lon": 1.0}),
               plist({"lat": 91.0, "lon": 1.0}), plist({"lat": 45.5, "lon": float("inf")})]
        self.trip.assets = []
        for i, fields in enumerate(bad):
            asset = Asset(self.apple, "B%d" % i, TAKEN)
            asset.asset_record["fields"].update(fields)
            self.trip.assets.append(asset)
        no_record = Asset(self.apple, "NR", TAKEN)
        no_record.asset_record = None
        self.trip.assets.append(no_record)
        p = self.start()
        self.assertEqual(set(self.places(p).values()), {(None, None, None)})
        self.assertEqual(p.status()["photoCount"], len(bad) + 1)

    def test_other_field_forms(self):
        raw = plistlib.dumps({"lat": 35.0116, "lon": 135.7681})
        for fields in ({"locationEnc": {"value": raw}},
                       {"locationLatitude": {"type": "DOUBLE", "value": 35.0116},
                        "locationLongitude": {"type": "DOUBLE", "value": 135.7681}}):
            self.p1.asset_record["fields"] = fields
            self.assertEqual(icloud._place(self.p1)["city"], "Kyoto")

    def test_typed_cloudkit_record(self):
        try:
            from pyicloud.common.cloudkit import CKRecord
        except ImportError:
            self.skipTest("pyicloud is not installed")
        self.p1.locate(*self.KYOTO)
        self.p1.asset_record = CKRecord.model_validate(
            {"recordName": "A1", "recordType": "CPLAsset", "fields": self.p1.asset_record["fields"]})
        self.assertEqual(icloud._place(self.p1)["city"], "Kyoto")

    def test_missing_city_file_does_not_stop_the_sync(self):
        self.p1.locate(*self.PORTLAND)
        with mock.patch.object(places, "DATA_PATH", os.path.join(self.tmp, "none.gz")):
            p = self.start()
        self.assertEqual(p.status()["photoCount"], 2)
        self.assertEqual(self.places(p)["A1"], (None, None, None))

    def test_coordinates_are_not_stored_and_places_are_not_logged(self):
        self.p1.locate(*self.PORTLAND)
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, logging.CRITICAL)
        with self.assertLogs(level=logging.DEBUG) as logs:
            p = self.start()
        with open(p.manifest_path, encoding="utf-8") as fh:
            manifest = fh.read()
        self.assertIn("Portland", manifest)
        for text in ("45.5", "122.6"):
            self.assertNotIn(text, manifest)
        for text in ("45.5", "122.6", "Portland"):
            self.assertNotIn(text, "\n".join(logs.output))

    def test_slide_caption_over_http(self):
        self.p1.locate(*self.PORTLAND)
        self.trip.assets = [self.p1]
        p = self.provider()
        self.connect(p)
        app = FrameApp(self.state_dir(), catalog_path=None, icloud_provider=p)
        port = start_server(self, app)
        app.album_list()
        app.update_settings({"selectedAlbums": [self.album_id(p, "REC-TRIP")]})
        self.wait(p)
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/api/slide")
        photo, = json.loads(conn.getresponse().read())["photos"]
        self.assertEqual((photo["place"], photo["date"]), ("Portland, OR", "2024-04-02"))


class HelperTests(unittest.TestCase):
    def test_image_info(self):
        self.assertEqual(icloud.image_info(jpeg(640, 480)), ("image/jpeg", "jpg", 640, 480))
        self.assertEqual(icloud.image_info(jpeg(640, 480, orientation=6)), ("image/jpeg", "jpg", 480, 640))
        png = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x0dIHDR" + struct.pack(">II", 3, 5) + b"\x08\x02\x00\x00\x00"
        self.assertEqual(icloud.image_info(png), ("image/png", "png", 3, 5))
        self.assertIsNone(icloud.image_info(b"\x00\x00\x00\x18ftypheic"))
        self.assertIsNone(icloud.image_info(b"\xff\xd8\xff"))

    def test_classify(self):
        self.assertEqual(icloud.classify(PyiCloudConnectionException())[0], "network")
        self.assertEqual(icloud.classify(PyiCloudFailedLoginException())[0], "auth")
        self.assertEqual(icloud.classify(PyiCloudAPIResponseException("x", 421))[0], "auth")
        self.assertEqual(icloud.classify(PyiCloudAPIResponseException("x", 503))[0], "network")
        self.assertEqual(icloud.classify(OSError())[0], "network")
        self.assertEqual(icloud.classify(KeyError("owner@example.com"))[0], "fatal")
        self.assertNotIn("owner@example.com", icloud.classify(KeyError("owner@example.com"))[1])

    def test_ids_are_stable_and_prefixed(self):
        self.assertEqual(icloud.album_id_for("X"), icloud.album_id_for("X"))
        self.assertNotEqual(icloud.album_id_for("X"), icloud.photo_id_for("X"))
        self.assertRegex(icloud.photo_id_for("AVbLPC/+="), ICLOUD_ID_RE)


if __name__ == "__main__":
    unittest.main()


class CoverTests(ProviderFixture):
    """cover(album_id): local JPEG thumbnails for every listed album."""

    def setUp(self):
        ProviderFixture.setUp(self)
        self.thumb1 = self.p1.resources["thumb"].data
        del self.p2.resources["thumb"]   # Family's first item: no thumbnail
        self.apple.shared = FakeApple()
        self.shared = self.apple.shared.album("REC-TRIP", "Trip", ordinary=False)
        self.shared.record_change_tag = None
        self.shared._album_ctag = "c1"
        sa = Asset(self.apple.shared, "S1", TAKEN, 800, 600)
        self.shared.assets = [sa]
        self.shared_id = icloud.album_id_for("REC-TRIP", shared=True)
        self.now = [1000000.0]

    def make(self, **kw):
        kw.setdefault("clock", lambda: self.now[0])
        return self.provider(**kw)

    def wait_cover(self, p, aid, timeout=5):
        deadline = time.time() + timeout
        while time.time() < deadline:
            path = p.cover(aid)
            if path is not None:
                return path
            time.sleep(0.01)
        self.fail("no cover for %s" % aid)

    def read(self, path):
        with open(str(path), "rb") as fh:
            return fh.read()

    def test_unselected_personal_and_shared_albums_get_thumbnail_covers(self):
        p = self.make()
        self.connect(p)
        self.wait(p)
        trip, fam = icloud.album_id_for("REC-TRIP"), icloud.album_id_for("REC-FAM")
        with open(p.account_path, "rb") as fh:
            account_before = fh.read()
        for aid in (trip, fam, self.shared_id):
            path = p.cover(aid)
            self.assertIsInstance(path, pathlib.Path)
            self.assertEqual(str(path.parent), p.covers_dir)
            self.assertEqual(icloud.image_info(self.read(path))[0], "image/jpeg")
            self.assertEqual(stat.S_IMODE(os.stat(str(path)).st_mode), 0o600)
        self.assertEqual(self.read(p.cover(trip)), self.thumb1)
        # Family's first item has no thumbnail: the medium rendition stands in.
        self.assertEqual(self.read(p.cover(fam)), self.p2.resources["medium"].data)
        # Nothing selected, nothing synced, selection untouched.
        self.assertEqual(p.selected(), [])
        self.assertEqual(os.listdir(p.cache_dir), [])
        self.assertEqual(self.apple.shared.thumb_downloads, [("S1", "thumb")])
        self.assertEqual(self.apple.shared.downloads, [])
        with open(p.account_path, "rb") as fh:
            self.assertEqual(fh.read(), account_before)
        self.assertEqual(stat.S_IMODE(os.stat(p.covers_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(p.covers_path).st_mode), 0o600)

    def test_only_current_listing(self):
        p = self.make()
        self.assertIsNone(p.cover(icloud.album_id_for("REC-TRIP")))  # signed out
        self.connect(p)
        self.wait(p)
        for bad in (None, 5, "", "REC-TRIP", "icloud:" + "0" * 32, "icloud:../../etc/passwd",
                    icloud.album_id_for("Favorites")):  # smart albums are not listed
            self.assertIsNone(p.cover(bad))
        trip = icloud.album_id_for("REC-TRIP")
        path = p.cover(trip)
        self.assertIsNotNone(path)
        self.apple.albums.remove(self.trip)
        p.refresh_now()
        self.wait(p)
        self.assertIsNone(p.cover(trip))
        self.assertFalse(path.exists())

    def test_empty_and_undisplayable_albums_have_no_cover_and_are_not_hammered(self):
        empty = self.apple.album("REC-EMPTY", "Empty")
        heic = self.apple.album("REC-HEIC", "HEIC")
        bad = Asset(self.apple, "H1", TAKEN, data=b"\x00\x00\x00\x18ftypheic" + b"\x00" * 32)
        movie = Asset(self.apple, "M1", TAKEN, item_type="movie")
        movie.resources = {"thumb_image": Res(jpeg(64, 36), checksum="m")}
        heic.assets = [bad, movie]
        p = self.make()
        self.connect(p)
        self.wait(p)
        self.assertIsNone(p.cover(icloud.album_id_for("REC-EMPTY")))
        # The movie's JPEG poster frame stands in for the undisplayable first item.
        self.assertEqual(self.read(p.cover(icloud.album_id_for("REC-HEIC"))),
                         movie.resources["thumb_image"].data)
        lookups = len(self.apple.photo_lookups)
        for _ in range(5):
            self.assertIsNone(p.cover(icloud.album_id_for("REC-EMPTY")))
        self.wait(p)
        self.assertEqual(len(self.apple.photo_lookups), lookups)
        # After the retry interval, an album that gained a photo gets a cover on demand.
        empty.assets = [self.p3]
        self.now[0] += icloud.COVER_RETRY + 1
        self.assertIsNone(p.cover(icloud.album_id_for("REC-EMPTY")))
        self.assertEqual(self.read(self.wait_cover(p, icloud.album_id_for("REC-EMPTY"))),
                         self.p3.resources["thumb"].data)

    def test_storage_is_bounded(self):
        big = self.apple.album("REC-BIG", "Big")
        huge = Asset(self.apple, "B1", TAKEN)
        huge.resources = {"thumb": Res(jpeg(10, 10) + b"\x00" * icloud.MAX_COVER_BYTES)}
        big.assets = [huge]
        budget = len(self.thumb1) + 10
        p = self.make(cover_max_bytes=budget)
        self.connect(p)
        self.wait(p)
        self.assertIsNotNone(p.cover(icloud.album_id_for("REC-TRIP")))  # first in listing order
        self.assertIsNone(p.cover(icloud.album_id_for("REC-FAM")))      # over budget
        self.assertIsNone(p.cover(icloud.album_id_for("REC-BIG")))      # over the per-cover cap
        self.assertEqual(self.apple.thumb_downloads, [("A1", "thumb")])
        self.assertEqual(self.apple.downloads, [])
        total = sum(os.path.getsize(os.path.join(p.covers_dir, n)) for n in os.listdir(p.covers_dir))
        self.assertLessEqual(total, budget)

    def test_unchanged_covers_are_not_downloaded_again_and_changes_are_picked_up(self):
        p = self.make()
        self.connect(p)
        self.wait(p)
        trip = icloud.album_id_for("REC-TRIP")
        self.assertIsNotNone(p.cover(trip))
        count, lookups = len(self.apple.thumb_downloads), len(self.apple.photo_lookups)
        p.refresh_now()
        self.wait(p)
        self.assertEqual(len(self.apple.photo_lookups), lookups)  # not due yet: no lookups
        self.now[0] += icloud.COVER_RECHECK + 1
        p.refresh_now()
        self.wait(p)
        self.assertGreater(len(self.apple.photo_lookups), lookups)
        self.assertEqual(len(self.apple.thumb_downloads), count)  # re-checked, same thumbnail
        new = jpeg(90, 90)
        self.trip.assets = [self.p3, self.p1]
        self.trip.record_change_tag = "t2"                       # album changed: re-checked now
        self.p3.resources["thumb"] = Res(new, checksum="t-new")
        p.refresh_now()
        self.wait(p)
        self.assertEqual(self.read(p.cover(trip)), new)

    def test_covers_survive_restart_and_are_wiped_on_disconnect_and_switch(self):
        p = self.make()
        self.connect(p)
        self.wait(p)
        trip = icloud.album_id_for("REC-TRIP")
        path = p.cover(trip)
        p.close()
        q = self.make()
        self.assertEqual(q.cover(trip), path)                    # served before any network
        self.wait(q, lambda s: s["state"] == "connected")
        q.disconnect()
        self.wait(q)
        self.assertIsNone(q.cover(trip))
        self.assertEqual(os.listdir(q.covers_dir), [])
        self.assertFalse(os.path.exists(q.covers_path))
        # Switching accounts drops the previous account's covers too.
        self.connect(q)
        self.wait(q)
        self.assertIsNotNone(q.cover(trip))
        self.apple.accounts["other@example.com"] = {"password": PASSWORD, "mfa": False}
        self.assertEqual(len(os.listdir(q.covers_dir)), 3)  # Family2 is empty
        self.apple.albums[:] = [self.family]
        self.apple.shared.albums.clear()
        q.login("other@example.com", PASSWORD)
        self.wait(q, lambda s: s["state"] == "connected")
        self.assertIsNone(q.cover(trip))
        fam = icloud.album_id_for("REC-FAM")
        self.assertIsNotNone(q.cover(fam))
        self.assertEqual(os.listdir(q.covers_dir), [fam[len("icloud:"):] + ".jpg"])

    def test_network_failure_keeps_state_and_recovers_on_demand(self):
        p = self.make(network_retries=0)
        real = Album.photo

        def flaky(album, index):
            if album.id == "REC-FAM" and self.apple.down_covers:
                raise PyiCloudConnectionException("reset")
            return real(album, index)
        self.apple.down_covers = True
        Album.photo = flaky
        self.addCleanup(setattr, Album, "photo", real)
        self.connect(p)
        s = self.wait(p)
        self.assertEqual(s["state"], "connected")
        self.assertIsNotNone(p.cover(icloud.album_id_for("REC-TRIP")))
        fam = icloud.album_id_for("REC-FAM")
        self.assertIsNone(p.cover(fam))
        self.apple.down_covers = False
        self.assertIsNone(p.cover(fam))                          # paused right after a failure
        self.wait(p)
        self.now[0] += icloud.MIN_RETRY_DELAY + 1
        self.assertIsNotNone(self.wait_cover(p, fam))
        self.assertEqual(p.status()["state"], "connected")

    def test_missing_file_is_fetched_again(self):
        p = self.make()
        self.connect(p)
        self.wait(p)
        trip = icloud.album_id_for("REC-TRIP")
        path = p.cover(trip)
        os.unlink(str(path))
        self.assertIsNone(p.cover(trip))
        self.assertEqual(self.wait_cover(p, trip), path)

    def test_corrupt_cover_index_is_ignored(self):
        p = self.make()
        self.connect(p)
        self.wait(p)
        p.close()
        with open(p.covers_path, "w") as fh:
            fh.write('{"covers": {"icloud:%s": {"file": "../../x.jpg", "checked": 1}}}' % ("a" * 32))
        q = self.make()
        self.assertIsNone(q.cover("icloud:" + "a" * 32))
        self.wait(q, lambda s: s["state"] == "connected")
        self.assertIsNotNone(self.wait_cover(q, icloud.album_id_for("REC-TRIP")))

    def test_cover_pass_yields_to_a_new_selection(self):
        gate, entered = threading.Event(), threading.Event()
        real = Album.photo

        def slow(album, index):
            if album.id == "REC-FAM":
                entered.set()
                gate.wait(5)
            return real(album, index)
        Album.photo = slow
        self.addCleanup(setattr, Album, "photo", real)
        p = self.make()
        p.login("owner@example.com", PASSWORD)
        self.assertEqual(self.wait(p)["state"], "needs_code")
        p.verify(CODE)
        self.assertTrue(entered.wait(5))              # first refresh is busy fetching covers
        p.set_selected([icloud.album_id_for("REC-TRIP")])
        gate.set()
        self.wait(p, lambda s: s["photoCount"] == 2)
        # The in-flight Family cover (A2's medium) finishes, then the photo sync runs.
        self.assertEqual(self.apple.downloads, ["A2", "A1", "A2"])
        for aid in (icloud.album_id_for("REC-FAM"), self.shared_id):
            self.assertIsNotNone(self.wait_cover(p, aid))
