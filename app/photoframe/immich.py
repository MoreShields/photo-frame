"""Immich API client and offline album provider, independent of the portal and renderer."""
import hashlib
import http.client
import json
import random
import re
import threading
from collections import OrderedDict
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler, Request

from .provider_files import atomic_write, image_info, private_dir, read_json, write_json

MIB = 1024 * 1024
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
FORMATS = {"jpg": "image/jpeg", "webp": "image/webp", "png": "image/png"}


class ImmichError(Exception):
    """Only local, owner-facing text is allowed in this exception."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def identifier(value):
    if not isinstance(value, str) or not UUID.fullmatch(value):
        raise ImmichError(502, "Immich returned an invalid identifier.")
    return value


class ImmichClient:
    def __init__(self, url, key):
        try:
            parsed = urlsplit(url.strip()) if isinstance(url, str) else None
            if (not parsed or parsed.scheme not in ("http", "https") or not parsed.hostname
                    or parsed.username is not None or parsed.password is not None or parsed.query
                    or parsed.fragment or parsed.path.rstrip("/") not in ("", "/api")
                    or parsed.port == 0 or any(ord(c) < 33 or ord(c) > 126 for c in url.strip())):
                raise ValueError
        except ValueError:
            raise ImmichError(400, "Enter the Immich server address, including http:// or https://.") from None
        if not isinstance(key, str) or not 1 <= len(key) <= 1024 or not re.fullmatch(r"[!-~]+", key):
            raise ImmichError(400, "Enter a valid Immich API key.")
        self.url = parsed.scheme + "://" + parsed.netloc.lower()
        self.key = key
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, payload=None, image=False, limit=8*MIB):
        data = json.dumps(payload).encode() if payload is not None else None
        req = Request(self.url + "/api/" + path, data=data,
                      headers={"x-api-key": self.key, "Content-Type": "application/json",
                               # Cloudflare refuses the default Python client name.
                               "User-Agent": "photo-frame"})
        try:
            with self.opener.open(req, timeout=12) as response:
                raw = response.read(limit + 1)
                if len(raw) > limit:
                    raise ImmichError(413, "The Immich response exceeds the frame’s size limit.")
                if response.length is not None and response.length != 0:
                    raise ValueError
                return raw if image else json.loads(raw)
        except HTTPError as exc:
            exc.close()
            if exc.code in (401, 403):
                raise ImmichError(exc.code, "Check the Immich API key and its permissions.") from None
            if exc.code == 404:
                raise ImmichError(404, "The requested Immich resource is unavailable.") from None
        except (OSError, ValueError, URLError, http.client.HTTPException):
            pass
        raise ImmichError(502, "Couldn’t read from Immich. Check the server address and connection.")

    def check_permissions(self):
        required = {"user.read", "album.read", "asset.read", "asset.view"}
        permissions = self.request("api-keys/me")["permissions"]
        if not isinstance(permissions, list) or ("all" not in permissions and not required.issubset(permissions)):
            raise ImmichError(403, "The key needs user.read, album.read, asset.read and asset.view permissions.")

    def list_albums(self):
        rows = self.request("albums")
        if not isinstance(rows, list):
            raise ValueError
        albums = {}
        for row in rows:
            name, cover = row["albumName"], row["albumThumbnailAssetId"]
            if not isinstance(name, str):
                raise ValueError
            albums[identifier(row["id"])] = {"name": name, "cover": identifier(cover) if cover else None}
        return albums

    def member_pages(self, album):
        query = {"filter": {"albumIds": {"any": [album]}, "type": {"eq": "IMAGE"}},
                 "withExif": True, "size": 250}
        cursors = set()
        while True:
            photos = {}
            page = self.request("search/metadata", query)["assets"]
            if not isinstance(page["items"], list):
                raise ValueError
            for a in page["items"]:
                if a["type"] != "IMAGE" or a.get("isTrashed"):
                    continue
                exif = a.get("exifInfo") or {}
                photos[identifier(a["id"])] = {
                    "takenAt": a.get("localDateTime") or exif.get("dateTimeOriginal") or a["fileCreatedAt"],
                    "width": a.get("width"), "height": a.get("height"),
                    **{k: exif.get(k) for k in ("city", "state", "country")}}
            cursor = page["nextCursor"]
            yield photos
            if cursor is None:
                return
            if not isinstance(cursor, str) or not cursor or cursor in cursors:
                raise ValueError
            query["cursor"] = cursor
            cursors.add(cursor)

    def rendition(self, asset, size, limit):
        return self.request("assets/%s/thumbnail?size=%s" % (identifier(asset), size),
                            image=True, limit=limit)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def image_extension(data):
    if (len(data) >= 20 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
            and data[12:16] in (b"VP8 ", b"VP8L", b"VP8X")
            and int.from_bytes(data[4:8], "little") + 8 == len(data)):
        return "webp"
    info = image_info(data)
    if info:
        extension = info[1]
        trailer = {"jpg": bytes.fromhex("ffd9"), "png": bytes.fromhex("49454e44ae426082")}[extension]
        if data.endswith(trailer):
            return extension
    return None


class Renditions:
    """FIFO byte budget. Reconstruct the index from completed atomic files on restart."""
    def __init__(self, directory, capacity):
        self.directory, self.capacity = directory, capacity
        self.files, self.used = OrderedDict(), 0
        private_dir(directory)
        for path in sorted(directory.iterdir(), key=lambda p: p.lstat().st_mtime_ns):
            if path.is_symlink() or path.suffix[1:] not in FORMATS or not re.fullmatch("[0-9a-f]{64}", path.stem):
                path.unlink()
                continue
            size = path.stat().st_size
            self.files[path.stem] = path, size
            self.used += size
        self.trim(0)

    def trim(self, needed):
        while self.files and self.used + needed > self.capacity:
            self.remove(next(iter(self.files)))

    def remove(self, key):
        if key in self.files:
            path, size = self.files[key]
            path.unlink(missing_ok=True)
            del self.files[key]
            self.used -= size

    def path(self, key):
        entry = self.files.get(key)
        if entry and not entry[0].is_symlink() and entry[0].is_file():
            return entry[0]
        self.remove(key)
        return None

    def put(self, key, data):
        ext = image_extension(data)
        if ext and len(data) <= self.capacity and key not in self.files:
            path = self.directory / (key + "." + ext)
            atomic_write(path, data)
            self.trim(len(data))
            self.files[key] = path, len(data)
            self.used += len(data)


class Superseded(Exception):
    pass


class ImmichProvider:
    """One background refresher. Publish complete album memberships and each finished preview."""
    def __init__(self, state_dir, refresh_interval=900, cache_max_bytes=1024*MIB,
                 cover_max_bytes=16*MIB):
        self.root = Path(state_dir).resolve() / "immich"
        private_dir(self.root)
        self.previews = Renditions(self.root / "previews", cache_max_bytes)
        self.covers = Renditions(self.root / "covers", cover_max_bytes)
        self.config_path = self.root / "connection.json"
        self.manifest_path = self.root / "albums.json"
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.refresh_interval = refresh_interval
        self.closed = False
        self.generation = 0
        self.connection_revision = 0
        self.selected = set()
        self.client = None
        self.scope = None
        self.listing, self.memberships = {}, {}
        self.snapshot = None
        self.state = "disconnected"
        config = read_json(self.config_path)
        if config:
            self.client = ImmichClient(config["url"], config["key"])
            self.scope = config["scope"]
            saved = read_json(self.manifest_path) or {}
            if saved.get("scope") == self.scope:
                self.listing = saved["albums"]
                self.memberships = saved["members"]
            self.state = "offline"
        self.worker = threading.Thread(target=self._run, name="immich-sync", daemon=True)

    def start(self):
        self.wake.set()
        self.worker.start()

    def close(self):
        with self.lock:
            self.closed = True
            self._changed()
        if self.worker.is_alive():
            self.worker.join(timeout=15)

    def _changed(self):
        self.generation += 1
        self.snapshot = None
        self.wake.set()

    def _save(self):
        self.snapshot = None
        write_json(self.manifest_path, {"scope": self.scope, "albums": self.listing, "members": self.memberships})

    def status(self):
        with self.lock:
            return {"state": self.state, "serverUrl": self.client.url if self.client else ""}

    def connect(self, url, key):
        with self.lock:
            revision = self.connection_revision
        client = ImmichClient(url, key)
        try:
            client.check_permissions()
            user = identifier(client.request("users/me")["id"])
            listing = client.list_albums()
        except (KeyError, ValueError, TypeError, AttributeError):
            raise ImmichError(502, "The server returned an invalid Immich response.") from None
        scope = digest(client.url + "\0" + user)
        with self.lock:
            if revision != self.connection_revision:
                raise ImmichError(409, "The Immich connection changed. Try again.")
            if self.scope and scope != self.scope:
                raise ImmichError(409, "Disconnect the current Immich account before switching accounts.")
            write_json(self.config_path, {"url": client.url, "key": key, "scope": scope})
            self.connection_revision += 1
            self.client, self.scope, self.state = client, scope, "connected"
            self._changed()
            self._publish_albums(listing)
            return self.status()

    def disconnect(self):
        with self.lock:
            self.config_path.unlink(missing_ok=True)
            self.connection_revision += 1
            self.client, self.scope, self.state = None, None, "disconnected"
            self.selected.clear()
            self._changed()
            self._publish_albums({})
            for cache in (self.covers, self.previews):
                for key in list(cache.files):
                    cache.remove(key)
            return self.status()

    def _publish_albums(self, listing):
        self.listing = listing
        self.memberships = {k: v for k, v in self.memberships.items() if k in listing}
        self._save()

    def _album_id(self, raw):
        return "immich:" + self.scope + ":" + raw

    def albums(self):
        with self.lock:
            return [{"id": self._album_id(k), "name": row["name"]} for k, row in self.listing.items()]

    def set_selected(self, ids):
        with self.lock:
            wanted = {x for x in ids if x.startswith("immich:")}
            if wanted != self.selected or (not wanted and self.memberships):
                self.selected = wanted
                self._changed()
                self.memberships = {k: v for k, v in self.memberships.items() if self._album_id(k) in wanted}
                self._save()

    def catalog(self):
        with self.lock:
            if self.snapshot is None:
                albums, photos = [], {}
                for aid, members in self.memberships.items():
                    if self._album_id(aid) not in self.selected:
                        continue
                    ids = []
                    for raw, meta in members.items():
                        pid = digest(self.scope + raw)
                        path = self.previews.path(pid)
                        if path:
                            ids.append(pid)
                            photos[pid] = dict(meta, id=pid, file=str(path))
                    albums.append({"id": self._album_id(aid), "name": self.listing[aid]["name"], "photoIds": ids})
                self.snapshot = {"albums": albums, "photos": photos}
            return self.snapshot

    def cover(self, album_id):
        with self.lock:
            raw = album_id.rsplit(":", 1)[-1]
            if raw not in self.listing or self._album_id(raw) != album_id:
                return None
            asset = self.listing[raw]["cover"]
            if not asset:
                return None
            key = digest(self.scope + asset)
            path = self.covers.path(key)
            if path:
                return path
            client = self.client
        try:
            data = client.rendition(asset, "thumbnail", min(MIB, self.covers.capacity))
        except ImmichError as exc:
            if exc.status in (401, 403):
                with self.lock:
                    if self.client is client:
                        self._deny()
            return None
        with self.lock:
            if self.client is client and self.listing.get(raw, {}).get("cover") == asset:
                self.covers.put(key, data)
                return self.covers.path(key)
        return None

    def _deny(self):
        self.state = "reauth_required"
        self.generation += 1
        self._publish_albums({})

    def _check(self, gen):
        if gen != self.generation or self.closed:
            raise Superseded

    def _refresh(self, client, gen):
        client.check_permissions()
        listing = client.list_albums()
        with self.lock:
            self._check(gen)
            self._publish_albums(listing)
            selected = [aid for aid in listing if self._album_id(aid) in self.selected]
            scope = self.scope
        candidates = set()
        attempted = set()
        received = 0
        incomplete = None
        for aid in selected:
            members = {}
            try:
                self._check(gen)
                for page in client.member_pages(aid):
                    members.update(page)
                    with self.lock:
                        self._check(gen)
                        first_page = bool(page) and not self.memberships.get(aid)
                        if first_page:
                            self.memberships[aid] = page
                            self._save()
                    if first_page and received < self.previews.capacity:
                        raw = random.choice(list(page))
                        received += self._fetch_preview(client, gen, scope, raw)
                        attempted.add(raw)
                    self._check(gen)
            except ImmichError as exc:
                if exc.status in (401, 403):
                    raise
                if exc.status != 404:
                    incomplete = exc
                    continue
                members = {}
            with self.lock:
                self._check(gen)
                self.memberships[aid] = members
                self._save()
            candidates.update(members)
        with self.lock:
            self._check(gen)
            missing = [raw for raw in candidates - attempted if not self.previews.path(digest(scope + raw))]
        random.shuffle(missing)
        for raw in missing:
            if received >= self.previews.capacity:
                break
            received += self._fetch_preview(client, gen, scope, raw)
        if incomplete:
            raise incomplete

    def _fetch_preview(self, client, gen, scope, raw):
        with self.lock:
            self._check(gen)
            if self.previews.path(digest(scope + raw)):
                return 0
        try:
            data = client.rendition(raw, "preview", min(16*MIB, self.previews.capacity))
        except ImmichError as exc:
            if exc.status in (404, 413):
                return 0
            raise
        with self.lock:
            self._check(gen)
            self.previews.put(digest(scope + raw), data)
            self.snapshot = None
        return len(data)

    def _run(self):
        delay = self.refresh_interval
        while True:
            self.wake.wait(delay)
            with self.lock:
                self.wake.clear()
                if self.closed:
                    return
                gen, client = self.generation, self.client
                if not client or self.state == "reauth_required":
                    continue
            try:
                self._refresh(client, gen)
                with self.lock:
                    self._check(gen)
                    self.state = "connected"
                delay = self.refresh_interval
            except Superseded:
                continue
            except (ImmichError, ValueError, KeyError, TypeError, OSError, AttributeError) as exc:
                with self.lock:
                    if gen != self.generation:
                        continue
                    if isinstance(exc, ImmichError) and exc.status in (401, 403):
                        self._deny()
                    else:
                        self.state = "offline"
                delay = min(60, self.refresh_interval)
