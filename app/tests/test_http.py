import http.client
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import unittest
from unittest import mock

from helpers import APP_DIR, FIXTURE_CATALOG, PNG_1PX, TempDirTestCase, start_server
from server import FrameApp, parse_args
from test_weather import fake_open_meteo


class HttpTests(TempDirTestCase):
    def setUp(self):
        TempDirTestCase.setUp(self)
        self.static = os.path.join(self.tmp, "static")
        os.makedirs(os.path.join(self.static, "css"))
        for name, body in (("index.html", "<h1>frame</h1>"), ("settings.html", "<h1>settings</h1>"),
                           ("css/app.css", "body{}"), (".hidden", "secret")):
            with open(os.path.join(self.static, name), "w") as fh:
                fh.write(body)
        self.app = FrameApp(self.state_dir(), FIXTURE_CATALOG, self.static)
        self.app.weather.fetch = fake_open_meteo
        self.port = start_server(self, self.app)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        if isinstance(body, (dict, list)):
            body = json.dumps(body)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp, data

    def json(self, method, path, body=None, headers=None):
        resp, data = self.request(method, path, body, headers)
        self.assertIn("application/json", resp.getheader("Content-Type"))
        return resp.status, json.loads(data.decode("utf-8"))

    def patch(self, body, **headers):
        h = {"Content-Type": "application/json"}
        h.update(headers)
        return self.json("PATCH", "/api/settings", body, h)

    def test_update_actions_are_fixed_same_origin_writes(self):
        path = "/api/update/install"
        headers = {"Content-Type": "application/json"}
        self.assertEqual(self.json("GET", path)[0], 405)
        self.assertEqual(self.json("POST", path, {}, {"Content-Type": "text/plain"})[0], 415)
        self.assertEqual(self.json("POST", path, {}, dict(headers, Origin="https://elsewhere.test"))[0], 403)
        self.assertEqual(self.json("POST", path, {"url": "https://elsewhere.test"}, headers)[0], 400)
        self.assertEqual(self.json("POST", "/api/update/resume", {}, headers)[0], 404)
        self.assertEqual(self.json("GET", "/api/update/status")[0], 200)

    def test_update_version_tracks_either_component(self):
        for app, system in [("20261216.060104", "20261216.054009"),
                            ("20261216.054009", "20261216.060104")]:
            with mock.patch("server.open", mock.mock_open(read_data=f'SYSEXT_VERSION_ID="{app}"\n')), \
                    mock.patch("server.platform.freedesktop_os_release", return_value={"IMAGE_VERSION": system}):
                status, data = self.json("GET", "/api/update/status")
                self.assertEqual(status, 200)
                self.assertEqual(data["version"], "20261216.060104")

    # -- pages and static --------------------------------------------------
    def test_starters_are_private_unlisted_and_rechecked(self):
        directory = Path(self.state_dir(), "starter-photos")
        directory.mkdir()
        albums = self.app.album_list()
        (directory / "bad.jpg").write_bytes(b"invalid")
        (directory / ".hidden.png").write_bytes(PNG_1PX)
        outside = Path(self.tmp, "outside.png")
        outside.write_bytes(PNG_1PX)
        (directory / "link.png").symlink_to(outside)
        self.assertEqual(self.app.slide_view()["photos"], [])
        photo = directory / "private-name.png"
        photo.write_bytes(PNG_1PX)
        starter, = self.json("GET", "/api/slide")[1]["photos"]
        self.assertEqual(self.app.album_list(), albums)
        self.assertNotIn("private-name", starter["url"])
        self.assertIsNone(starter["date"])
        response, body = self.request("GET", starter["url"])
        self.assertEqual((response.status, body), (200, PNG_1PX))
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        photo.unlink()
        photo.symlink_to(outside)
        self.assertEqual(self.request("GET", starter["url"])[0].status, 404)

    def test_starter_captions_are_optional_and_local(self):
        directory = Path(self.state_dir(), "starter-photos")
        directory.mkdir()
        (directory / "001.png").write_bytes(PNG_1PX)
        path = directory / "captions.json"
        path.write_text(json.dumps({"001.png": {"city": "Edmond", "state": "Oklahoma",
                                               "country": "United States",
                                               "takenAt": "2025-07-30T22:30:00-05:00"}}))
        def caption():
            photo, = self.json("GET", "/api/slide")[1]["photos"]
            return photo["place"], photo["date"]

        self.assertEqual(caption(), ("Edmond, OK", "2025-07-30"))
        for invalid in ("{", "[]", '{"001.png": 1}', '{"001.png": {"takenAt": "bad"}}'):
            path.write_text(invalid)
            self.assertEqual(caption(), (None, None))
        path.unlink()
        outside = Path(self.tmp, "elsewhere.json")
        outside.write_text('{"001.png": {"city": "Private"}}')
        path.symlink_to(outside)
        self.assertEqual(caption(), (None, None))

    def test_pages_and_static(self):
        for path, text in (("/", b"frame"), ("/settings", b"settings"), ("/static/css/app.css", b"body")):
            resp, data = self.request("GET", path)
            self.assertEqual(resp.status, 200, path)
            self.assertIn(text, data)
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        resp, _ = self.request("GET", "/static/css/app.css")
        self.assertTrue(resp.getheader("Content-Type").startswith("text/css"))
        resp, data = self.request("HEAD", "/")
        self.assertEqual((resp.status, data), (200, b""))

    def test_dashboard_inlines_first_paint_data(self):
        with open(os.path.join(self.static, "index.html"), "w") as fh:
            fh.write('<script id="boot" type="application/json">__BOOT__</script>')
        self.patch({"location": "78701"})
        self.app.weather.refresh()
        self.app.calendars.feeds = [{"id": "a", "name": "Home", "events": [
            {"date": "2026-01-02", "span": 1, "time": None, "title": "</script><b>"}]}]
        resp, data = self.request("GET", "/")
        self.assertEqual(resp.status, 200)
        inline = data.decode("utf-8").split(">", 1)[1].rsplit("</script>", 1)[0]
        self.assertNotIn("<", inline)
        boot = json.loads(inline)
        self.assertEqual(boot["settings"]["timeZone"], "America/Chicago")
        self.assertEqual(boot["settings"]["location"]["name"], "Austin, Texas")
        self.assertEqual(boot["weather"], self.json("GET", "/api/weather")[1])
        self.assertEqual(boot["weather"]["place"], "Austin, Texas")
        self.assertEqual(boot["events"], self.json("GET", "/api/calendar-events")[1])
        self.assertEqual(boot["events"][0]["title"], "</script><b>")

    def test_static_traversal_blocked(self):
        for path in ("/static/../server.py", "/static/%2e%2e/server.py", "/static/..%2fserver.py",
                     "/static/.hidden", "/static/", "/static/css", "/static//etc/passwd",
                     "/static/%2fetc%2fpasswd", "/static/css%5c..%5c..%5cserver.py"):
            resp, data = self.request("GET", path)
            self.assertEqual(resp.status, 404, path)
            self.assertNotIn(b"secret", data)

    def test_qr_address_is_the_name_of_this_frame(self):
        with mock.patch("server.socket.gethostname", return_value="Kitchen-Frame.lan"):
            self.assertEqual(self.app.settings_url(8080), "http://kitchen-frame.local:8080/settings")
        with mock.patch.dict(os.environ, {"PHOTO_FRAME_PORTAL_ORIGIN": "https://frames.example:8443"}):
            app = FrameApp(self.state_dir("fixed"), FIXTURE_CATALOG, self.static)
        self.assertEqual(app.settings_url(8080), "https://frames.example:8443/settings")
        for origin in ("http://kitchen-frame.local", "https://localhost", "https://frames.example/path", ""):
            with mock.patch.dict(os.environ, {"PHOTO_FRAME_PORTAL_ORIGIN": origin}):
                self.assertRaises(ValueError, FrameApp, self.state_dir("bad"), FIXTURE_CATALOG, self.static)

    @unittest.skipUnless(importlib.util.find_spec("segno"), "segno is not installed")
    def test_qr_image(self):
        resp, data = self.request("GET", "/settings-qr.svg")
        self.assertEqual((resp.status, resp.getheader("Content-Type")), (200, "image/svg+xml"))
        self.assertIn(b"<svg", data)

    def test_missing_frontend_page_is_404(self):
        os.remove(os.path.join(self.static, "settings.html"))
        resp, _ = self.request("GET", "/settings")
        self.assertEqual(resp.status, 404)

    def test_unknown_route_and_method(self):
        status, body = self.json("GET", "/api/nope")
        self.assertEqual(status, 404)
        self.assertIn("error", body)
        resp, _ = self.request("POST", "/api/settings", "{}", {"Content-Type": "application/json"})
        self.assertEqual(resp.status, 405)
        self.assertIn("PATCH", resp.getheader("Allow"))
        resp, _ = self.request("DELETE", "/api/slide")
        self.assertEqual(resp.status, 405)

    # -- settings API ------------------------------------------------------
    def test_settings_contract(self):
        status, body = self.json("GET", "/api/settings")
        self.assertEqual(status, 200)
        self.assertEqual(set(body), {"albums", "selectedAlbums", "intervalSeconds", "showCaptions",
                                     "timeZone", "location", "menuHoldMs"})
        self.assertEqual(body["menuHoldMs"], 160)
        self.assertEqual(body["albums"][0], {"id": "fixture:japan-2024", "name": "Japan 2024"})
        self.assertEqual(body["selectedAlbums"], [])
        self.assertEqual(body["intervalSeconds"], 30)

    def test_patch_round_trip_and_persistence(self):
        status, body = self.patch({"selectedAlbums": ["fixture:family-mine"], "location": "78701",
                                   "intervalSeconds": 15},
                                  Origin="http://127.0.0.1:%d" % self.port, **{"Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["location"]["name"], "Austin, Texas")
        self.assertEqual(body["location"]["zip"], "78701")
        self.assertEqual(body["timeZone"], "America/Chicago")
        self.assertEqual(self.json("GET", "/api/settings")[1]["selectedAlbums"], ["fixture:family-mine"])
        restarted = FrameApp(self.state_dir(), FIXTURE_CATALOG, self.static)
        self.assertEqual(restarted.settings_view()["intervalSeconds"], 15)

    def test_patch_validation_errors(self):
        for body in ({"intervalSeconds": 1}, {"albums": []}, [1], {"selectedAlbums": ["x"]},
                     {"location": "99999"}, {"location": "Austin"}, {"location": "a\x07b"}, {"timeZone": "UTC"}):
            status, resp = self.patch(body)
            self.assertEqual(status, 400, body)
            self.assertIn("error", resp)
        resp, _ = self.request("PATCH", "/api/settings", "{bad", {"Content-Type": "application/json"})
        self.assertEqual(resp.status, 400)

    def test_cross_site_writes_rejected(self):
        cases = [
            ({"Origin": "http://evil.example"}, 403),
            ({"Origin": "null"}, 403),
            ({"Origin": "http://127.0.0.1:%d.evil.example" % self.port}, 403),
            ({"Sec-Fetch-Site": "cross-site"}, 403),
            ({"Sec-Fetch-Site": "same-site"}, 403),
            ({"Content-Type": "text/plain"}, 415),
            ({"Content-Type": "application/x-www-form-urlencoded"}, 415),
        ]
        for headers, expected in cases:
            h = {"Content-Type": "application/json"}
            h.update(headers)
            resp, _ = self.request("PATCH", "/api/settings", '{"location":"78701"}', h)
            self.assertEqual(resp.status, expected, headers)
            self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))
        self.assertIsNone(self.json("GET", "/api/settings")[1]["location"])
        resp, _ = self.request("OPTIONS", "/api/settings", headers={
            "Origin": "http://evil.example", "Access-Control-Request-Method": "PATCH"})
        self.assertNotEqual(resp.status, 200)
        self.assertIsNone(resp.getheader("Access-Control-Allow-Origin"))

    def test_oversized_body_rejected(self):
        resp, _ = self.request("PATCH", "/api/settings", json.dumps({"location": "x" * 20000}),
                               {"Content-Type": "application/json"})
        self.assertEqual(resp.status, 413)

    # -- slide and media ---------------------------------------------------
    def test_empty_slide(self):
        status, body = self.json("GET", "/api/slide")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"photos": [], "intervalSeconds": 30, "showCaptions": True})

    def test_slide_and_media_follow_selection(self):
        self.patch({"selectedAlbums": ["fixture:japan-2024", "fixture:family-mine"]})
        seen = set()
        for _ in range(60):
            status, body = self.json("GET", "/api/slide")
            self.assertEqual(status, 200)
            self.assertIn(len(body["photos"]), (1, 2))
            for p in body["photos"]:
                self.assertEqual(set(p), {"url", "place", "date"})
                seen.add(p["url"])
        url = sorted(seen)[0]
        resp, data = self.request("GET", url)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("Content-Type"), "image/png")
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")

        # kyoto-temple-gate is in both selected albums; dropping one keeps it.
        self.patch({"selectedAlbums": ["fixture:family-mine"]})
        self.assertEqual(self.request("GET", "/media/kyoto-temple-gate")[0].status, 200)
        self.assertEqual(self.request("GET", "/media/kyoto-bamboo-path")[0].status, 404)
        self.patch({"selectedAlbums": []})
        self.assertEqual(self.request("GET", "/media/kyoto-temple-gate")[0].status, 404)

    def test_media_rejects_bad_ids(self):
        self.patch({"selectedAlbums": ["fixture:japan-2024"]})
        for path in ("/media/../fixtures/catalog.json", "/media/%2e%2e%2fserver.py",
                     "/media/photos%2fkyoto-temple-gate.png", "/media/", "/media/nope"):
            self.assertEqual(self.request("GET", path)[0].status, 404, path)

    # -- album covers --------------------------------------------------------
    def test_fixture_cover_is_independent_of_selection(self):
        from photoframe.catalog import Catalog
        first = Catalog.load(FIXTURE_CATALOG).photos["kyoto-temple-gate"].path
        with open(first, "rb") as fh:
            expected = fh.read()
        for path in ("/api/albums/fixture:japan-2024/cover", "/api/albums/fixture%3Ajapan-2024/cover"):
            resp, data = self.request("GET", path)
            self.assertEqual(resp.status, 200, path)
            self.assertEqual(data, expected)
            self.assertEqual(resp.getheader("Content-Type"), "image/png")
            self.assertEqual(resp.getheader("Cache-Control"), "private, max-age=300")
            self.assertEqual(resp.getheader("Cross-Origin-Resource-Policy"), "same-origin")
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        resp, data = self.request("HEAD", "/api/albums/fixture:oregon-coast/cover")
        self.assertEqual((resp.status, data), (200, b""))
        # Reading covers never touches the owner's settings.
        status, body = self.json("GET", "/api/settings")
        self.assertEqual(body["selectedAlbums"], [])
        self.assertFalse(os.path.exists(os.path.join(self.state_dir(), "settings.json")))
        # Media stays gated on selection even though the cover is served.
        self.assertEqual(self.request("GET", "/media/kyoto-temple-gate")[0].status, 404)

    def test_cover_rejects_unknown_ids_and_paths(self):
        for path in ("/api/albums/nope/cover", "/api/albums//cover", "/api/albums/cover",
                     "/api/albums/fixture:japan-2024", "/api/albums/fixture:japan-2024/cover/x",
                     "/api/albums/fixture:japan-2024/x/cover", "/api/albums/..%2fserver.py/cover",
                     "/api/albums/fixture%3Ajapan-2024%2f..%2fx/cover", "/api/albums/%00/cover",
                     "/api/albums/kyoto-temple-gate/cover", "/api/albums/" + "a" * 400 + "/cover"):
            self.assertEqual(self.request("GET", path)[0].status, 404, path)
        resp, _ = self.request("POST", "/api/albums/fixture:japan-2024/cover", "{}",
                               {"Content-Type": "application/json"})
        self.assertEqual((resp.status, resp.getheader("Allow")), (405, "GET, HEAD"))
        resp, _ = self.request("GET", "/api/albums/fixture:japan-2024/cover",
                               headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "no-cors",
                                        "Sec-Fetch-Dest": "image"})
        self.assertEqual(resp.status, 403)
        resp, _ = self.request("GET", "/api/albums/fixture:japan-2024/cover",
                               headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "image"})
        self.assertEqual(resp.status, 200)

    def test_fixture_cover_is_first_readable_photo(self):
        from helpers import photo
        photos = [photo("gone", "2024-01-01T00:00:00+00:00"), photo("here", "2024-01-02T00:00:00+00:00"),
                  photo("later", "2024-01-03T00:00:00+00:00")]
        catalog = self.write_catalog([{"id": "fixture:a", "name": "A", "photoIds": ["gone", "here", "later"]},
                                      {"id": "fixture:none", "name": "None", "photoIds": ["gone"]},
                                      {"id": "fixture:empty", "name": "Empty", "photoIds": []}],
                                     photos, missing=("gone",))
        with open(os.path.join(os.path.dirname(catalog), "img", "here.png"), "ab") as fh:
            fh.write(b"here")
        port = start_server(self, FrameApp(self.state_dir("s2"), catalog, self.static))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(conn.close)
        for path, status in (("/api/albums/fixture:a/cover", 200), ("/api/albums/fixture:none/cover", 404),
                             ("/api/albums/fixture:empty/cover", 404)):
            conn.request("GET", path)
            resp = conn.getresponse()
            data = resp.read()
            self.assertEqual(resp.status, status, path)
            if status == 200:
                self.assertTrue(data.endswith(b"here"))


class CliTests(TempDirTestCase):
    def test_parse_args(self):
        args = parse_args(["--host", "0.0.0.0", "--port", "9000", "--state-dir", "/tmp/x"])
        self.assertEqual((args.host, args.port, args.state_dir), ("0.0.0.0", 9000, "/tmp/x"))
        self.assertFalse(args.lan)
        self.assertTrue(parse_args(["--host", "::", "--lan"]).lan)

    def test_entry_point_serves(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        proc = subprocess.Popen([sys.executable, os.path.join(APP_DIR, "server.py"), "--host", "127.0.0.1",
                                 "--port", str(port), "--state-dir", self.state_dir()],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(proc.wait, 5)
        self.addCleanup(proc.terminate)
        deadline = time.time() + 10
        while True:
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
                conn.request("GET", "/api/settings")
                body = json.loads(conn.getresponse().read().decode("utf-8"))
                conn.close()
                break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.1)
        self.assertEqual(len(body["albums"]), 4)
        self.assertTrue(os.path.isdir(self.state_dir()))


if __name__ == "__main__":
    unittest.main()
