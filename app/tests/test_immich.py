"""Exercise the real frame HTTP routes and worker against a local Immich v3 stand-in."""
import http.client
import json
import logging
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from urllib.parse import quote
from uuid import UUID

from helpers import PNG_1PX, TempDirTestCase, start_server
from photoframe.immich import ImmichProvider
from server import FrameApp
from test_icloud_integration import FakeProvider, VAC

OWNER, A, B, P, Q, R = [str(UUID(int=i)) for i in range(1, 7)]
KEY = "stand-in-only-test-key"


def photo(raw, hour):
    return {"id": raw, "type": "IMAGE", "fileCreatedAt": "2009-12-01T%02d:00:00Z" % hour,
            "width": 400, "height": 600}


class StandIn(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, data):
        if isinstance(data, bytes):
            mime = "image/png"
        else:
            data, mime = json.dumps(data).encode(), "application/json"
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        db = self.server
        db.requests.append(self.path)
        db.agents.add(self.headers.get("User-Agent"))
        if self.headers.get("x-api-key") != KEY or db.denied:
            return self.send(401, {"message": KEY})  # never forward upstream errors
        if db.redirect:
            self.send_response(302)
            self.send_header("Location", "/should-never-receive-a-key")
            self.end_headers()
            return
        if db.outage:
            return self.send(503, {})
        if self.path == "/api/users/me":
            return self.send(200, {"id": OWNER})
        if self.path == "/api/api-keys/me":
            return self.send(200, {"permissions": ["user.read", "album.read", "asset.read", "asset.view"]})
        if self.path == "/api/albums":
            return self.send(200, [{"id": aid, "albumName": "Family", "shared": aid == B,
                                    "albumThumbnailAssetId": P} for aid in db.albums])
        if self.path.startswith("/api/assets/") and self.path.endswith(("?size=preview", "?size=thumbnail")):
            return self.send(200, PNG_1PX)
        return self.send(404, {})

    def do_POST(self):
        db = self.server
        db.agents.add(self.headers.get("User-Agent"))
        if self.path != "/api/search/metadata" or self.headers.get("x-api-key") != KEY:
            return self.send(403, {})
        query = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        aid, = query["filter"]["albumIds"]["any"]
        if query["filter"] != {"albumIds": {"any": [aid]}, "type": {"eq": "IMAGE"}} or not query["withExif"]:
            return self.send(400, {})
        db.queries.append(aid)
        if aid == B:
            db.block.wait(5)
        cursor = query.get("cursor")
        if cursor and db.fail_page:
            return self.send(503, {})
        items = db.albums[aid]
        self.send(200, {"assets": {"items": items[1:] if cursor else items[:1],
                                   "nextCursor": "second" if not cursor and len(items) > 1 else None}})


class ImmichTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.db = ThreadingHTTPServer(("127.0.0.1", 0), StandIn)
        self.db.requests, self.db.queries, self.db.agents = [], [], set()
        self.db.outage = self.db.denied = self.db.fail_page = self.db.redirect = False
        self.db.albums = {A: [photo(P, 1)], B: [photo(P, 1), photo(Q, 3)]}
        self.db.block = threading.Event()
        self.db.block.set()
        threading.Thread(target=self.db.serve_forever, daemon=True).start()
        self.addCleanup(self.db.server_close)
        self.addCleanup(self.db.shutdown)
        self.cloud = FakeProvider(self.state_dir("icloud"), "connected")
        self.boot()

    def boot(self, budget=2048):
        self.provider = ImmichProvider(self.tmp, cache_max_bytes=budget)
        self.app = FrameApp(self.tmp, catalog_path=None, icloud_provider=self.cloud, immich_provider=self.provider)
        self.port = start_server(self, self.app)
        self.provider.start()
        self.addCleanup(self.provider.close)
        self.addCleanup(self.db.block.set)

    def request(self, method, path, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, json.dumps(data) if data is not None else None,
                         headers={"Content-Type": "application/json"})
            res = conn.getresponse()
            body = res.read()
            self.assertNotIn(KEY.encode(), body)
            return res.status, json.loads(body) if res.getheader("Content-Type").startswith("application/json") else body
        finally:
            conn.close()

    def connect(self):
        self.url = "http://127.0.0.1:%d" % self.db.server_port
        self.assertEqual(self.request("POST", "/api/immich/connect", {"serverUrl": self.url, "apiKey": KEY})[0], 200)
        self.a, self.b = [x["id"] for x in self.request("GET", "/api/settings")[1]["albums"]
                          if x.get("provider") == "immich"]
        self.assertNotEqual(self.a, self.b)

    def select(self, *ids):
        self.assertEqual(self.request("PATCH", "/api/settings", {"selectedAlbums": ids})[0], 200)

    def eventually(self, predicate):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("timed out waiting for worker")
            time.sleep(.01)

    def cover(self, aid):
        return self.request("GET", "/api/albums/" + quote(aid, safe="") + "/cover")

    def slide(self):
        return self.request("GET", "/api/slide")[1]["photos"]

    def test_gallery_progress_memberships_and_reconciliation(self):
        self.connect()
        self.assertEqual(self.cover(self.b), (200, PNG_1PX))
        self.assertEqual(self.slide(), [])
        self.assertEqual(self.db.queries, [])
        self.db.block.clear()
        self.select(self.a, self.b)
        self.eventually(lambda: B in self.db.queries)
        first, = self.slide()
        self.assertEqual(first["date"], "2009-12-01")
        self.assertEqual(self.request("GET", first["url"]), (200, PNG_1PX))
        self.db.block.set()
        self.eventually(lambda: len(self.slide()) == 2)
        second = self.slide()[1]
        self.assertNotEqual(first["url"], second["url"])
        self.db.albums[A] = []
        self.provider.wake.set()
        self.eventually(lambda: not self.app.current_catalog().albums_by_id[self.a].photo_ids)
        self.assertEqual(self.request("GET", first["url"])[0], 200)
        self.select(self.b)
        self.assertEqual(self.request("GET", first["url"])[0], 200)
        self.db.albums[B] = [photo(Q, 3)]
        self.provider.wake.set()
        self.eventually(lambda: self.request("GET", first["url"])[0] == 404)
        self.assertEqual(self.slide(), [second])
        self.select()
        self.assertEqual(self.slide(), [])
        self.assertEqual(self.request("GET", second["url"])[0], 404)

    def test_starters_join_until_two_albums_have_photos(self):
        directory = Path(self.tmp, "starter-photos")
        directory.mkdir()
        (directory / "family.PNG").write_bytes(PNG_1PX)
        starter, = self.slide()  # iCloud connected without selections
        self.assertEqual(self.request("GET", starter["url"]), (200, PNG_1PX))

        def shown():
            return {p["url"] for _ in range(60) for p in self.slide()}

        self.connect()
        self.assertEqual(self.slide(), [starter])
        self.select(self.a)
        self.eventually(lambda: self.app.current_catalog().photos)
        album_photo, = ("/media/" + pid for pid in self.app.current_catalog().photos)
        self.assertEqual(shown(), {starter["url"], album_photo})
        self.assertEqual(self.request("GET", starter["url"]), (200, PNG_1PX))
        self.assertEqual(self.request("GET", album_photo), (200, PNG_1PX))
        self.assertNotIn("starter", json.dumps(self.request("GET", "/api/settings")[1]))

        self.db.block.clear()
        self.select(self.a, VAC)  # one Immich album and one iCloud album
        self.assertNotIn(starter["url"], shown())
        self.assertEqual(self.request("GET", starter["url"])[0], 404)

        self.db.albums[B] = []
        self.db.block.set()
        self.select(self.a, self.b)  # an album without photos does not count
        self.eventually(lambda: starter["url"] in shown())

        self.db.outage = True
        self.provider.wake.set()
        self.eventually(lambda: self.provider.status()["state"] == "offline")
        self.assertEqual(shown(), {starter["url"], album_photo})

    def test_requests_name_the_frame_app(self):
        # Cloudflare refuses the default Python client name.
        self.connect()
        self.select(self.b)
        self.eventually(lambda: self.db.queries and self.slide())
        self.assertEqual(self.db.agents, {"photo-frame"})

    def test_offline_restart_and_revocation(self):
        self.connect()
        self.select(self.b)
        self.eventually(lambda: len(self.slide()) == 2)
        photos = self.slide()
        self.db.albums[B] = [photo(R, 5), photo(Q, 3)]
        self.db.fail_page = True
        self.provider.wake.set()
        self.eventually(lambda: self.provider.status()["state"] == "offline")
        self.assertEqual(self.slide(), photos)
        self.provider.close()
        self.db.outage = True
        self.boot()
        self.assertEqual(self.slide(), photos)
        self.assertEqual(self.request("GET", photos[1]["url"]), (200, PNG_1PX))
        self.db.denied = True
        self.provider.wake.set()
        self.eventually(lambda: self.provider.status()["state"] == "reauth_required")
        self.assertEqual(self.cover(self.b)[0], 404)
        self.assertEqual(self.slide(), [])
        for p in photos:
            self.assertEqual(self.request("GET", p["url"])[0], 404)
        self.db.denied = self.db.outage = self.db.fail_page = False
        self.connect()
        self.eventually(lambda: len(self.slide()) == 2)
        self.assertEqual(self.request("GET", photos[0]["url"])[0], 404)

    def test_private_connection_coexistence_and_cache_bound(self):
        self.provider.close()
        self.boot(budget=len(PNG_1PX))
        self.select(VAC)
        self.connect()
        wrong = {"serverUrl": self.url, "apiKey": "wrong"}
        self.assertEqual(self.request("POST", "/api/immich/connect", wrong)[0], 401)
        self.assertEqual(self.request("POST", "/api/immich/connect", dict(wrong, serverUrl=self.url+"?secret=x"))[0], 400)
        self.assertEqual(self.provider.config_path.stat().st_mode & 0o777, 0o600)
        self.select(self.a, self.b, VAC)
        self.eventually(lambda: any(p["url"].startswith("/media/immich-") for p in self.slide()))
        self.eventually(lambda: any(p["url"].startswith("/media/icloud-") for p in self.slide()))
        self.assertLessEqual(sum(p.stat().st_size for p in (self.provider.root/"previews").iterdir()), len(PNG_1PX))
        self.assertEqual(self.request("POST", "/api/immich/disconnect", {})[0], 200)
        self.assertEqual(self.request("GET", "/api/settings")[1]["selectedAlbums"], [VAC])
        self.assertEqual(self.cloud.state, "connected")
        self.assertEqual(self.cloud.selected(), [VAC])
        self.assertFalse(self.provider.config_path.exists())
        self.assertFalse(any(KEY in url for url in self.db.requests))
        self.assertFalse(list((self.provider.root/"previews").iterdir()))

    def test_redirect_refused_and_errors_keep_key_out_of_logs(self):
        self.connect()
        self.db.redirect = True
        logging.disable(logging.NOTSET)
        try:
            with self.assertLogs("photoframe", level="INFO") as captured:
                self.assertEqual(self.request("POST", "/api/immich/connect",
                                              {"serverUrl": self.url, "apiKey": KEY})[0], 502)
                self.db.redirect = False
                self.db.denied = True
                self.assertEqual(self.request("POST", "/api/immich/connect",
                                              {"serverUrl": self.url, "apiKey": KEY})[0], 401)
        finally:
            logging.disable(logging.CRITICAL)
        self.assertNotIn("/should-never-receive-a-key", self.db.requests)
        self.assertNotIn(KEY, "".join(captured.output))
