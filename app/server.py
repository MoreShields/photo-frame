#!/usr/bin/env python3
"""Photo frame local PoC backend (fixture baseline + iCloud and Immich providers, stdlib HTTP).

Routes
  GET  /                 app/static/index.html (slideshow) with the first-paint data inlined
  GET  /settings         app/static/settings.html (owner portal)
  GET  /static/<path>    files under app/static
  GET  /settings-qr.svg  QR code of the settings address for a phone:
                         http://<host name>.local:<port>/settings, or the HTTPS
                         origin in PHOTO_FRAME_PORTAL_ORIGIN
  GET  /media/<photoId>  image bytes, only while eligible for playback
  GET  /api/settings     {albums, selectedAlbums, intervalSeconds, showCaptions, menuHoldMs, timeZone,
                         location}
                         albums: fixture albums plus authorized iCloud albums ("icloud:<id>")
                         location: {name, zip, latitude, longitude, timeZone, countryCode} | null;
                         timeZone follows the location
  PATCH /api/settings    partial update of the editable fields; same-origin JSON only.
                         location is a 5-digit US ZIP code ("" clears it); the frame resolves
                         it with Open-Meteo and answers 400 when it finds no place
  GET  /api/weather      {place, current, days, windUnit, updated} | null (no location or no forecast yet)
  GET  /api/slide        {photos: [{url, place, date}], intervalSeconds, showCaptions}
                         place: "City, Country" | "City, ST" (US) | null; date: local capture date YYYY-MM-DD
  GET  /api/albums/<albumId>/cover
                         cover image for an album currently offered in /api/settings albums
                         (selected or not; albumId may be percent-encoded). Fixture albums use
                         their first readable photo; iCloud albums use provider.cover(albumId),
                         a local JPEG under the provider dir. 404 when there is none.
  GET  /api/immich/status       {state, serverUrl}
  POST /api/immich/connect      {serverUrl, apiKey} -> status
  POST /api/immich/disconnect   {} -> status
  GET  /api/icloud/status       {state, message, passwordStorageAvailable, ...}; state is one of
                                disconnected, connecting, needs_code, connected, error,
                                reauth_required (or unavailable); passwordStorageAvailable is a
                                boolean (false unless the provider reports it is true)
  POST /api/icloud/login        {username, password, rememberPassword?} -> status | {error, status}
                                rememberPassword: optional boolean, default false (opt-in). While
                                connected, login is accepted only with rememberPassword true for
                                the connected account (re-enter it to opt in without disconnecting).
  POST /api/icloud/verify       {code}               -> status | {error, status}
  POST /api/icloud/disconnect   {}                   -> status | {error, status}
  GET  /api/wifi/status         {state, ssid, scanning, networks: [{ssid, security, signal, known,
                                connected}]}; state is one of unavailable, disconnected,
                                connecting, connected; security is open or psk; signal is 1 to 4
  POST /api/wifi/scan           {}                             -> status | {error}
  POST /api/wifi/connect        {ssid, security, password?}    -> status | {error}
                                password: only for a psk network that is not saved (known false)
  POST /api/wifi/forget         {ssid, security}               -> status | {error}

Access model: by default the frame is reached only through loopback (SSH/T3
port forwards, e.g. http://localhost:18080 forwarded to guest 127.0.0.1:8080).
Every request must come from a loopback peer and carry a loopback Host (any
port), which blocks LAN access and DNS rebinding. With --lan, the frame also
serves clients on its own network: the peer must have a local address, and the
Host must be the frame's host name (alone or with .local) or the IP address
that the client connected to. LAN access has no login and no encryption.
Writes must be same-origin JSON; private reads (API, media) refuse cross-site
fetches. Request bodies are never logged.

Usage: python3 app/server.py [--host 127.0.0.1] [--port 8080] [--state-dir DIR]
                             [--no-fixtures] [--no-icloud] [--allowed-host NAME ...]
                             [--lan]
       On a frame: --host :: --lan (all interfaces, IPv4 and IPv6).
"""
import argparse
import io
import ipaddress
import json
import logging
import mimetypes
import os
import platform
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from photoframe.catalog import PHOTO_ID_RE, Album, Catalog, provider_album_id, starter_photos  # noqa: E402
from photoframe.settings import SettingsStore, ValidationError  # noqa: E402
from photoframe.immich import FORMATS, ImmichError, ImmichProvider
from photoframe.calendars import Calendars, CalendarError
from photoframe.weather import Weather, WeatherError
from photoframe.wifi import UNAVAILABLE as WIFI_UNAVAILABLE, Wifi, WifiError
from photoframe import slides  # noqa: E402

log = logging.getLogger("photoframe")

DEFAULT_CATALOG = os.path.join(APP_DIR, "fixtures", "catalog.json")
DEFAULT_STATIC = os.path.join(APP_DIR, "static")
DEFAULT_STATE_DIR = os.path.join(os.path.expanduser("~"), ".local", "state", "photo-frame")
MAX_BODY = 16 * 1024
MEDIA_PREFIX = "/media/"
STATIC_PREFIX = "/static/"
ALBUMS_PREFIX, COVER_SUFFIX = "/api/albums/", "/cover"
# Starter photos are in the slideshow until this number of selected albums have photos.
STARTER_ALBUM_LIMIT = 2
STARTER_ALBUM = "starter"  # internal album id, never listed in the settings
MAX_ALBUM_ID = 300
JPEG_MAGIC = b"\xff\xd8\xff"
PAGES = {"/": "index.html", "/settings": "settings.html"}
BOOT_TOKEN = b"__BOOT__"  # index.html placeholder for the first-paint data
ALLOWED_FETCH_SITES = ("same-origin", "none")
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
HOST_RE = re.compile(r"^(?:\[(?P<v6>[0-9A-Fa-f:.]+)\]|(?P<name>[A-Za-z0-9.-]+))(?::(?P<port>[0-9]{1,5}))?$")

ICLOUD_PREFIX = "icloud"
IMMICH_ROUTES = ("/api/immich/connect", "/api/immich/disconnect")
ICLOUD_ROUTES = ("/api/icloud/login", "/api/icloud/verify", "/api/icloud/disconnect")
UPDATE_ROUTES = ("/api/update/check", "/api/update/install")
WIFI_ROUTES = ("/api/wifi/scan", "/api/wifi/connect", "/api/wifi/forget")
ICLOUD_STATES = ("disconnected", "connecting", "needs_code", "connected", "error", "reauth_required")
# Only these status fields reach the browser; anything else a provider reports
# (cookies, tokens, trust data, raw errors) stays on the frame.
STATUS_FIELDS = ("state", "message", "account", "busy", "lastSync", "lastRefresh", "syncing",
                 "photoCount", "albumCount")
# Always present in status responses, as a strict boolean (absent/non-true -> False), so older
# providers that don't report it never offer the remember-password option.
CAPABILITY_FIELD = "passwordStorageAvailable"
MAX_USERNAME, MAX_PASSWORD = 320, 1024
CODE_RE = re.compile(r"^[0-9]{6}$")
ALBUM_TTL, CATALOG_TTL = 60.0, 10.0
ALBUM_CACHE_FILE = "icloud-albums.json"


def _write_private_json(directory, name, data):
    fd, tmp = tempfile.mkstemp(prefix="." + name + "-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, os.path.join(directory, name))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class ProviderError(Exception):
    """A provider call failed; carries an HTTP status and a browser-safe message."""

    def __init__(self, status, message, provider_status=None):
        Exception.__init__(self, message)
        self.status = status
        self.message = message
        self.provider_status = provider_status


class ICloudIntegration(object):
    """Adapts an ICloudProvider to the HTTP API, settings and slideshow.

    Provider contract (photoframe.icloud.ICloudProvider): status() -> {state,
    message, passwordStorageAvailable?, ...}; login(username, password,
    remember_password=False) (the keyword is only passed when true, so providers
    without password storage keep working); matches_account(username) -> bool
    (full, case-normalized comparison with the connected account; needed to opt
    in while connected); has_account() -> bool; verify(code); disconnect();
    albums() -> [{id, name}] with ids "icloud:..."; set_selected([album ids]);
    optional cover(album_id) -> local JPEG path (str/PathLike) under the
    provider's directory, or None (album_id as listed by albums());
    catalog() -> Catalog (or fixture-format dict) whose files live under the
    provider's directory. Provider errors whose class derives from ICloudError
    carry owner-safe messages; InvalidInput -> 400, StateConflict -> 409.

    The settings store owns the owner's selection; it is pushed to the provider
    (restricted to albums the provider lists) whenever it or the album list
    changes. The last authorized album list is cached in the frame's private
    state dir so the selection stays visible and playable from cache while the
    session is offline or expired. An explicit disconnect forgets the cache and
    the iCloud selections.
    """

    def __init__(self, provider, provider_root, state_dir, selection=lambda: [], clock=time.monotonic):
        self.provider = provider
        self.selection = selection  # callable -> currently selected album ids (all providers)
        self.root = os.path.realpath(provider_root)
        self.state_dir = state_dir
        self.clock = clock
        self._lock = threading.RLock()        # serializes login/verify/disconnect
        self._cache_lock = threading.Lock()
        self._albums = self._load_album_cache()
        self._albums_at = None
        self._catalog = Catalog.empty()
        self._catalog_at = None

    # -- helpers -------------------------------------------------------------
    @staticmethod
    def is_icloud_id(album_id):
        return album_id.startswith(ICLOUD_PREFIX + ":")

    def _load_album_cache(self):
        try:
            with open(os.path.join(self.state_dir, ALBUM_CACHE_FILE), encoding="utf-8") as fh:
                data = json.load(fh)
            return [{"id": a["id"], "name": a["name"]} for a in data
                    if isinstance(a.get("id"), str) and isinstance(a.get("name"), str)]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            log.warning("ignoring unreadable iCloud album cache")
            return []

    def _store_album_cache(self, albums):
        try:
            _write_private_json(self.state_dir, ALBUM_CACHE_FILE, albums)
        except OSError as exc:
            log.warning("cannot persist iCloud album cache: %s", type(exc).__name__)

    def forget(self):
        """Drop every cached trace of the account (after disconnect)."""
        with self._cache_lock:
            self._albums, self._albums_at = [], None
            self._catalog, self._catalog_at = Catalog.empty(), None
        try:
            os.unlink(os.path.join(self.state_dir, ALBUM_CACHE_FILE))
        except FileNotFoundError:
            pass
        except OSError as exc:
            log.warning("cannot remove iCloud album cache: %s", type(exc).__name__)

    def invalidate(self):
        with self._cache_lock:
            self._albums_at = None
            self._catalog_at = None

    # -- status ----------------------------------------------------------------
    @staticmethod
    def clean_status(raw):
        if not isinstance(raw, dict):
            raw = {}
        out = {k: raw[k] for k in STATUS_FIELDS
               if k in raw and isinstance(raw[k], (str, int, float, bool, type(None)))}
        if out.get("state") not in ICLOUD_STATES:
            out["state"] = "error"
        if not isinstance(out.get("message"), str):
            out["message"] = ""
        out[CAPABILITY_FIELD] = raw.get(CAPABILITY_FIELD) is True
        return out

    def status(self):
        try:
            return self.clean_status(self.provider.status())
        except Exception as exc:
            log.warning("iCloud status failed: %s", type(exc).__name__)
            return {"state": "error", "message": "The frame couldn't read the iCloud connection status.",
                    CAPABILITY_FIELD: False}

    # -- albums and catalog ------------------------------------------------------
    def albums(self):
        """Authorized iCloud albums as [{id: "icloud:...", name}] (cached)."""
        now = self.clock()
        with self._cache_lock:
            # The first sync is asynchronous. An empty snapshot mustn't hide
            # newly discovered albums on the next portal request.
            if self._albums and self._albums_at is not None and now - self._albums_at < ALBUM_TTL:
                return list(self._albums)
        state = self.status()["state"]
        if state == "disconnected":
            return []
        try:
            raw = self.provider.albums() or []
        except Exception as exc:
            log.warning("iCloud album listing failed: %s", type(exc).__name__)
            raw = None
        if raw is None or (not raw and state != "connected"):
            # Offline, expired or still resuming: keep the last authorized list.
            with self._cache_lock:
                if raw is None:
                    self._albums_at = now - ALBUM_TTL + 5  # retry soon, not on every request
                return list(self._albums)
        fresh, seen = [], set()
        for a in raw:
            rid = a.get("id") if isinstance(a, dict) else getattr(a, "id", None)
            name = a.get("name") if isinstance(a, dict) else getattr(a, "name", None)
            if not isinstance(rid, (str, int)) or str(rid) == "":
                continue
            aid = provider_album_id(ICLOUD_PREFIX, rid)
            if aid in seen:
                continue
            seen.add(aid)
            fresh.append({"id": aid, "name": name if isinstance(name, str) and name else "Untitled album"})
        with self._cache_lock:
            changed = fresh != self._albums
            self._albums, self._albums_at = fresh, now
        if changed:
            self._store_album_cache(fresh)
            self.push_selection(self.selection(), listed=fresh)
        return list(fresh)

    def catalog(self):
        """Last usable provider catalog, imported and confined to the provider dir."""
        now = self.clock()
        with self._cache_lock:
            if self._catalog.photos and self._catalog_at is not None and now - self._catalog_at < CATALOG_TTL:
                return self._catalog
        try:
            raw = self.provider.catalog()
            fresh = Catalog.from_provider(raw, self.root, ICLOUD_PREFIX) if raw is not None else Catalog.empty()
        except Exception as exc:
            # Keep playing from the last usable manifest (outage, partial refresh).
            log.warning("iCloud catalog read failed: %s", type(exc).__name__)
            fresh = None
        with self._cache_lock:
            if fresh is not None:
                self._catalog = fresh
            self._catalog_at = now
            return self._catalog

    def cover(self, album_id):
        """Readable JPEG cover path for a listed album, confined to the provider dir, or None."""
        fn = getattr(self.provider, "cover", None)
        if not callable(fn):
            return None
        try:
            raw = fn(album_id)
            if raw is None:
                return None
            full = os.path.realpath(os.fspath(raw))
        except Exception as exc:
            log.warning("iCloud cover lookup failed: %s", type(exc).__name__)
            return None
        if not isinstance(full, str) or not os.path.isabs(full) \
                or os.path.commonpath([self.root, full]) != self.root:
            log.warning("ignoring iCloud cover outside the provider directory")
            return None
        try:
            if not os.path.isfile(full):
                return None
            with open(full, "rb") as fh:
                if fh.read(len(JPEG_MAGIC)) != JPEG_MAGIC:
                    log.warning("ignoring iCloud cover that is not a JPEG")
                    return None
        except OSError:
            return None
        return full

    def push_selection(self, selected_album_ids, listed=None):
        """Tell the provider which of its albums to sync (empty = download nothing)."""
        if self.status()["state"] == "disconnected":
            self.invalidate()
            return  # nothing to sync; the provider has no account to store a choice for
        if listed is None:
            with self._cache_lock:
                listed = list(self._albums)
            if not listed:
                try:
                    listed = [{"id": provider_album_id(ICLOUD_PREFIX, a.get("id"))}
                              for a in (self.provider.albums() or []) if isinstance(a, dict) and a.get("id")]
                except Exception:
                    listed = []
        known = {a["id"] for a in listed}
        wanted = [a for a in selected_album_ids if self.is_icloud_id(a)]
        chosen = [a for a in wanted if a in known]
        if wanted and not chosen:
            return  # albums not listed yet (resuming/offline): keep the provider's stored choice
        try:
            current = self.provider.selected() if callable(getattr(self.provider, "selected", None)) else None
        except Exception:
            current = None
        if current is None or sorted(current) != sorted(chosen):
            try:
                self.provider.set_selected(chosen)
            except Exception as exc:
                log.warning("iCloud set_selected failed: %s", type(exc).__name__)
        self.invalidate()

    # -- mutations -------------------------------------------------------------
    def _call(self, fn, args, failure, ok_states, name=None):
        """Run a provider mutation; return status or raise ProviderError."""
        try:
            result = fn(*args)
        except ProviderError:
            raise
        except Exception as exc:
            # Never log exception text, and only echo it for the provider's own
            # owner-facing error classes: other exceptions may carry the account
            # name or upstream response details.
            log.warning("iCloud %s failed: %s", name or fn.__name__, type(exc).__name__)
            st = self.status()
            names = {c.__name__ for c in type(exc).__mro__}
            if "StateConflict" in names:
                code = 409
            elif "InvalidInput" in names:
                code = 400
            else:
                code = 502
            msg = str(exc) if "ICloudError" in names and str(exc) else (st.get("message") or failure)
            raise ProviderError(code, msg, st)
        finally:
            self.invalidate()
        st = self.clean_status(result) if isinstance(result, dict) and "state" in result else self.status()
        if st["state"] not in ok_states:
            raise ProviderError(401 if st["state"] in ("error", "reauth_required", "disconnected") else 400,
                                st.get("message") or failure, st)
        return st

    def _matches_account(self, username):
        check = getattr(self.provider, "matches_account", None)
        if not callable(check):
            return False  # can't confirm it's the same account: never risk a switch while connected
        try:
            return check(username) is True
        except Exception as exc:
            log.warning("iCloud account check failed: %s", type(exc).__name__)
            return False

    def login(self, username, password, remember_password=False):
        with self._lock:
            st = self.status()
            if remember_password and not st[CAPABILITY_FIELD]:
                raise ProviderError(409, "This frame can't remember the password. Sign in without it.", st)
            if st["state"] == "connected":
                # The only sign-in accepted while connected is the owner re-entering the
                # connected account's password to opt in to storing it. Anything else (a
                # plain re-login, another account) still needs an explicit disconnect.
                if not remember_password:
                    raise ProviderError(409, "iCloud is already connected. Disconnect first.", st)
                if not self._matches_account(username):
                    raise ProviderError(409, "That isn't the Apple Account connected to this frame. "
                                             "To use a different account, disconnect first.", st)
            args, kwargs = (username, password), ({"remember_password": True} if remember_password else {})
            return self._call(lambda: self.provider.login(*args, **kwargs), (),
                              "iCloud sign-in failed. Check the Apple Account and password.",
                              ("connecting", "needs_code", "connected"), name="login")

    def verify(self, code):
        with self._lock:
            st = self.status()
            if st["state"] != "needs_code":
                raise ProviderError(409, "No verification code is pending. Sign in first.", st)
            return self._call(self.provider.verify, (code,), "That verification code didn't work.",
                              ("connecting", "connected"))

    def disconnect(self):
        with self._lock:
            try:
                return self._call(self.provider.disconnect, (), "The frame couldn't disconnect iCloud.",
                                  ("disconnected",))
            finally:
                self.forget()


def frame_hostname():
    """Host name of this frame, lowercase and with no domain.

    Read at each use, so a new name (frame-name) applies with no restart.
    """
    return socket.gethostname().split(".")[0].lower()


class FrameApp(object):
    """Everything a request handler needs; one instance per server.

    `catalog_path` is the optional fixture baseline (None for none).
    `icloud_provider` is an ICloudProvider-compatible object (None disables
    iCloud); `icloud_root` is the directory its cached files must live in
    (default <state_dir>/icloud). `wifi` is a photoframe.wifi.Wifi (None for a
    frame with no Wi-Fi control). `lan` also serves clients on the frame's own
    network (False: loopback clients only).
    """

    def __init__(self, state_dir, catalog_path=DEFAULT_CATALOG, static_dir=DEFAULT_STATIC, rng=None,
                 icloud_provider=None, icloud_root=None, allowed_hosts=(), immich_provider=None, wifi=None,
                 lan=False):
        self.state_dir = state_dir
        self.wifi = wifi
        self.lan = lan
        self.catalog = Catalog.load(catalog_path) if catalog_path else Catalog.empty()
        self.static_dir = os.path.realpath(static_dir)
        self.rng = rng
        # Fixed address for the QR code. None: the frame's own name (settings_url).
        self.portal_url = None
        if "PHOTO_FRAME_PORTAL_ORIGIN" in os.environ:
            origin = urlsplit(os.environ["PHOTO_FRAME_PORTAL_ORIGIN"])
            if (origin.scheme != "https" or not HOST_RE.fullmatch(origin.netloc) or not origin.hostname
                    or origin.path not in ("", "/") or origin.query or origin.fragment
                    or origin.hostname in LOOPBACK_HOSTS or origin.port == 0):
                raise ValueError("PHOTO_FRAME_PORTAL_ORIGIN requires a device-reachable HTTPS origin")
            self.portal_url = "https://" + origin.netloc + "/settings"
        self.allowed_hosts = frozenset(h.lower() for h in tuple(LOOPBACK_HOSTS) + tuple(allowed_hosts))
        self.icloud_unavailable_reason = None
        self.icloud = None
        self.immich = None
        self._immich_snapshot = None
        self._immich_catalog = Catalog.empty()
        self._catalog_lock = threading.Lock()
        self._selection_lock = threading.RLock()
        self.settings = SettingsStore(state_dir, self.selectable_album_ids,
                                      preserve_prefixes=(ICLOUD_PREFIX + ":", "immich:"))
        self.calendars = Calendars(state_dir, lambda: self.settings.get()['timeZone'])
        self.weather = Weather(state_dir, lambda: self.settings.get()["location"])
        self.immich = immich_provider
        if self.immich:
            self.immich.set_selected(self.settings.get()["selectedAlbums"])
        if icloud_provider is not None:
            root = icloud_root or getattr(icloud_provider, "root", None) or os.path.join(state_dir, "icloud")
            self.icloud = ICloudIntegration(icloud_provider, root, state_dir,
                                            selection=lambda: self.settings.get()["selectedAlbums"])
            self.icloud.push_selection(self.settings.get()["selectedAlbums"])

    # -- albums ----------------------------------------------------------------
    def album_list(self):
        """Listed albums and placeholders for previously selected provider albums."""
        out = [{"id": a.id, "name": a.name} for a in self.catalog.albums]
        for provider, prefix, label in ((self.icloud, ICLOUD_PREFIX, "iCloud"), (self.immich, "immich", "Immich")):
            if provider is None:
                continue
            albums = provider.albums()
            listed = {a["id"] for a in albums}
            out.extend(dict(a, provider=prefix) for a in albums)
            for aid in self.settings.get()["selectedAlbums"]:
                if aid.startswith(prefix + ":") and aid not in listed:
                    out.append({"id": aid, "name": "Unavailable %s album" % label,
                                "provider": prefix, "unavailable": True})
        return out

    def settings_url(self, port):
        """Address that the QR code opens on a phone.

        Without PHOTO_FRAME_PORTAL_ORIGIN, it is this frame's own mDNS name
        and the server port, so each frame on a network gives its own address.
        """
        return self.portal_url or "http://%s.local:%d/settings" % (frame_hostname(), port)

    def selectable_album_ids(self):
        return [a["id"] for a in self.album_list()]

    def current_catalog(self):
        catalogs = [self.catalog]
        if self.icloud:
            catalogs.append(self.icloud.catalog())
        if self.immich:
            with self._catalog_lock:
                snapshot = self.immich.catalog()
                if snapshot is not self._immich_snapshot:
                    self._immich_catalog = Catalog.from_provider(snapshot, self.immich.root, "immich")
                    self._immich_snapshot = snapshot
                catalogs.append(self._immich_catalog)
        return Catalog.merge(*catalogs)

    def update_settings(self, patch):
        if isinstance(patch, dict) and isinstance(patch.get("location"), str):
            zip_code = patch["location"].strip()
            try:
                patch = dict(patch, location=self.weather.geocode(zip_code) if zip_code else None)
            except WeatherError as exc:
                raise ValidationError(str(exc)) from None
        with self._selection_lock:
            before = self.settings.get()["selectedAlbums"]
            data = self.settings.update(patch)
            if "location" in patch:
                self.weather.poke()
            changed = set(before).symmetric_difference(data["selectedAlbums"])
            if self.immich and any(a.startswith("immich:") for a in changed):
                self.immich.set_selected(data["selectedAlbums"])
            if self.icloud and any(self.icloud.is_icloud_id(a) for a in changed):
                self.icloud.push_selection(data["selectedAlbums"])
            return data

    def immich_status(self):
        return self.immich.status() if self.immich else {"state": "unavailable"}

    def immich_action(self, action, body):
        if not self.immich:
            raise ImmichError(503, "Immich is unavailable.")
        if not isinstance(body, dict):
            raise ImmichError(400, "Expected a JSON object.")
        if action == "connect" and set(body) == {"serverUrl", "apiKey"}:
            return self.immich.connect(body["serverUrl"], body["apiKey"])
        if action == "disconnect" and not body:
            with self._selection_lock:
                status = self.immich.disconnect()
                self.settings.drop_albums(lambda aid: aid.startswith("immich:"))
                return status
        raise ImmichError(400, "Invalid Immich connection request.")

    def wifi_status(self):
        return self.wifi.status() if self.wifi else dict(WIFI_UNAVAILABLE)

    def wifi_action(self, action, body):
        if not self.wifi:
            raise WifiError(503, "Wi-Fi is not available on this frame.")
        if not isinstance(body, dict):
            raise WifiError(400, "Expected a JSON object.")
        if action == "scan" and not body:
            return self.wifi.scan()
        if action == "connect" and {"ssid", "security"} <= set(body) <= {"ssid", "security", "password"}:
            return self.wifi.connect(body["ssid"], body["security"], body.get("password"))
        if action == "forget" and set(body) == {"ssid", "security"}:
            return self.wifi.forget(body["ssid"], body["security"])
        raise WifiError(400, "Invalid Wi-Fi request.")

    # -- iCloud ------------------------------------------------------------------
    def icloud_status(self):
        if self.icloud is None:
            return {"state": "unavailable",
                    "message": self.icloud_unavailable_reason or "iCloud isn't enabled on this frame.",
                    CAPABILITY_FIELD: False}
        return self.icloud.status()

    def icloud_action(self, action, body):
        """Run login/verify/disconnect; returns status or raises ProviderError/ValidationError."""
        if self.icloud is None:
            raise ProviderError(503, self.icloud_status()["message"], self.icloud_status())
        if not isinstance(body, dict):
            raise ValidationError("request body must be a JSON object")
        if action == "login":
            if set(body) - {"username", "password", "rememberPassword"}:
                raise ValidationError("only username, password and rememberPassword are accepted")
            username, password = body.get("username"), body.get("password")
            remember = body.get("rememberPassword", False)
            if not isinstance(remember, bool):
                raise ValidationError("rememberPassword must be true or false")
            if not isinstance(username, str) or not username.strip() or len(username) > MAX_USERNAME:
                raise ValidationError("Enter the Apple Account email or phone number.")
            if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD:
                raise ValidationError("Enter the Apple Account password.")
            if any(ord(c) < 32 for c in username):
                raise ValidationError("The Apple Account contains invalid characters.")
            return self.icloud.login(username.strip(), password, remember_password=remember)
        if action == "verify":
            if set(body) - {"code"}:
                raise ValidationError("only code is accepted")
            code = body.get("code")
            code = re.sub(r"[\s-]", "", code) if isinstance(code, str) else None
            if not code or not CODE_RE.match(code):
                raise ValidationError("Enter the 6-digit verification code.")
            return self.icloud.verify(code)
        if action == "disconnect":
            if body:
                raise ValidationError("disconnect takes an empty JSON object")
            try:
                return self.icloud.disconnect()
            finally:
                # Explicit disconnect forgets this account's selections; an
                # expired session (reauth_required) keeps them for the reconnect.
                if self.icloud.status()["state"] == "disconnected":
                    self.settings.drop_albums(self.icloud.is_icloud_id)
        raise ValidationError("unknown action")

    def settings_view(self):
        data = self.settings.get()
        return {
            "albums": self.album_list(),
            "selectedAlbums": data["selectedAlbums"],
            "intervalSeconds": data["intervalSeconds"],
            "showCaptions": data["showCaptions"],
            "menuHoldMs": data["menuHoldMs"],
            "timeZone": data["timeZone"],
            "location": data["location"],
        }

    def boot_view(self):
        """Data the dashboard draws on its first paint, before it makes a request."""
        data = self.settings.get()
        return {
            "settings": {key: data[key] for key in ("selectedAlbums", "timeZone", "location", "menuHoldMs")},
            "events": self.calendars.events(),
            "weather": self.weather.view(),
        }

    def _starters(self, catalog, selected, requested_id=None):
        """Starter photos by id. Empty when enough selected albums have photos."""
        if slides.albums_with_photos(catalog, selected) >= STARTER_ALBUM_LIMIT:
            return {}
        return starter_photos(os.path.join(self.state_dir, "starter-photos"), requested_id)

    def slide_view(self):
        data = self.settings.get()
        kwargs = {"rng": self.rng} if self.rng is not None else {}
        selected = data["selectedAlbums"]
        catalog = self.current_catalog()
        starters = self._starters(catalog, selected)
        if starters:
            catalog = Catalog.merge(catalog, Catalog([Album(STARTER_ALBUM, "", list(starters))], starters))
            selected = selected + [STARTER_ALBUM]
        photos = slides.pick_slide(catalog, selected, **kwargs)
        return {
            "photos": [slides.describe(p, MEDIA_PREFIX) for p in photos],
            "intervalSeconds": data["intervalSeconds"],
            "showCaptions": data["showCaptions"],
        }

    def media_photo(self, photo_id):
        """Photo for /media/<id> if it is currently eligible and readable, else None."""
        if not PHOTO_ID_RE.match(photo_id):
            return None
        selected = self.settings.get()["selectedAlbums"]
        catalog = self.current_catalog()
        if photo_id not in slides.eligible_photo_ids(catalog, selected):
            return self._starters(catalog, selected, photo_id).get(photo_id)
        photo = catalog.photos.get(photo_id)
        return photo if photo is not None and photo.is_readable() else None

    def album_cover(self, album_id):
        """(path, content_type, cache) for an album currently offered to the owner, or None.

        Independent of the selection: any fixture album or listed iCloud album
        (not the "unavailable" placeholders kept for selected albums).
        """
        if not album_id or len(album_id) > MAX_ALBUM_ID or any(ord(c) < 32 or c in "/\\" for c in album_id):
            return None
        album = self.catalog.albums_by_id.get(album_id)
        if album is not None:
            for pid in album.photo_ids:
                photo = self.catalog.photos.get(pid)
                if photo is not None and photo.is_readable():
                    return photo.path, photo.content_type, "private, max-age=300"
            return None
        if self.immich and album_id.startswith("immich:"):
            path = self.immich.cover(album_id)
            return (path, FORMATS[path.suffix[1:]], "no-store") if path else None
        if self.icloud is None or not self.icloud.is_icloud_id(album_id):
            return None
        if album_id not in {a["id"] for a in self.icloud.albums()}:
            return None
        path = self.icloud.cover(album_id)
        # Account images are never kept in browser caches.
        return (path, "image/jpeg", "no-store") if path else None

    def static_file(self, rel):
        """Resolve a URL path below /static/ to a file inside static_dir, or None."""
        parts = rel.split("/")
        if any(p in ("", ".", "..") or p.startswith(".") or "\\" in p or "\x00" in p for p in parts):
            return None
        full = os.path.realpath(os.path.join(self.static_dir, *parts))
        if os.path.commonpath([self.static_dir, full]) != self.static_dir or not os.path.isfile(full):
            return None
        return full


def _cover_route(path):
    """Raw (still percent-encoded) album id from /api/albums/<id>/cover, or None."""
    if not (path.startswith(ALBUMS_PREFIX) and path.endswith(COVER_SUFFIX)):
        return None
    raw = path[len(ALBUMS_PREFIX):-len(COVER_SUFFIX)]
    return raw if raw and "/" not in raw else None


def frame_version():
    """A release can advance either component. Show the newer installed tag."""
    extension = "/usr/lib/extension-release.d/extension-release.photo-frame-app"
    try:
        with open(extension, encoding="utf-8") as stream:
            app = next((line.partition("=")[2].strip().strip('"') for line in stream
                        if line.startswith("SYSEXT_VERSION_ID=")), "")
        system = platform.freedesktop_os_release().get("IMAGE_VERSION", "")
    except OSError:
        return None
    return max(app, system) or None


class Handler(BaseHTTPRequestHandler):
    server_version = "PhotoFrame/0.1"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    # Send each write at once. With the Nagle algorithm, the body waits about 40 ms for the
    # acknowledgement of the headers on a connection that the browser uses again.
    disable_nagle_algorithm = True

    @property
    def app(self):
        return self.server.app

    # -- plumbing ----------------------------------------------------------
    def log_message(self, fmt, *args):
        # Never log query strings or bodies (credentials travel in POST bodies).
        log.info("%s %s", self.address_string(), fmt % args)

    def log_request(self, code="-", size="-"):
        path = urlsplit(self.path).path if isinstance(self.path, str) else "-"
        if not path.startswith("/") or len(path) > 200:
            path = "-"
        self.log_message('"%s %s" %s %s', self.command, path, str(code), str(size))

    def _common_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def _send_bytes(self, status, body, content_type, cache="no-store", extra=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._common_headers()
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_json(self, status, payload, extra=None):
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra=extra)

    def _error(self, status, message, extra=None):
        if self.command not in ("GET", "HEAD"):
            # An unread request body would be parsed as the next request.
            self.close_connection = True
        self._send_json(status, {"error": message}, extra=extra)

    def _send_file(self, path, content_type, cache):
        try:
            fh = open(path, "rb")
        except OSError:
            log.warning("cannot open %s", path)
            return self._error(404, "not found")
        with fh:
            size = os.fstat(fh.fileno()).st_size
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", cache)
            self._common_headers()
            self.end_headers()
            if self.command != "HEAD":
                shutil.copyfileobj(fh, self.wfile)

    # -- access control ------------------------------------------------------
    @staticmethod
    def _ip(text):
        """IP address from socket or Host text, or None. The zone is dropped,
        and an IPv4-mapped IPv6 address becomes its IPv4 address."""
        try:
            ip = ipaddress.ip_address(text.split("%")[0])
        except (ValueError, AttributeError):
            return None
        return getattr(ip, "ipv4_mapped", None) or ip

    def _local_ip(self):
        """Address of the frame that the client connected to."""
        return self._ip(self.connection.getsockname()[0])

    def _peer_is_loopback(self):
        ip = self._ip(self.client_address[0])
        return ip is not None and ip.is_loopback

    def _peer_on_lan(self):
        """True for a client on the frame's own network.

        A client with a public address is refused, because a router sent it
        from the internet. Home networks give public IPv6 addresses, so a
        public IPv6 client is accepted when it is in the same /64 network as
        the frame address that it connected to.
        """
        ip = self._ip(self.client_address[0])
        if ip is None:
            return False
        if ip.is_private or ip.is_link_local:
            return True
        local = self._local_ip()
        return (ip.version == 6 and local is not None and local.version == 6
                and int(ip) >> 64 == int(local) >> 64)

    def _host_allowed(self):
        """Host must be a name of this frame (any port, e.g. a :18080 forward).

        Rejecting other names defeats DNS rebinding: a hostile page whose
        domain resolves to the frame still sends its own name as Host.
        Loopback names are always accepted. With LAN access, the frame's host
        name (alone or with .local) and the IP address that the client
        connected to are also accepted.
        """
        hosts = self.headers.get_all("Host") or []
        if len(hosts) != 1:
            return False
        m = HOST_RE.match(hosts[0].strip())
        if not m:
            return False
        if m.group("port") is not None and not 0 < int(m.group("port")) < 65536:
            return False
        name = (m.group("v6") or m.group("name") or "").lower()
        if name in self.app.allowed_hosts:
            return True
        if not self.app.lan:
            return False
        hostname = frame_hostname()
        if hostname and name in (hostname, hostname + ".local"):
            return True
        ip = self._ip(name)
        return ip is not None and ip == self._local_ip()

    def _gate(self, path):
        """Reason to refuse this request before routing, or None."""
        if not (self._peer_is_loopback() or (self.app.lan and self._peer_on_lan())):
            return 403, "forbidden: the frame only accepts %s connections" % (
                "local network" if self.app.lan else "loopback")
        if not self.path.startswith("/"):
            return 400, "absolute-form request targets are not accepted"
        if not self._host_allowed():
            return 403, "forbidden: Host is not a name of this frame"
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ALLOWED_FETCH_SITES:
            # Resource isolation: another site may navigate to a page but never
            # embed, fetch or post to the frame's API, media or scripts.
            navigate = (self.command in ("GET", "HEAD") and path in PAGES
                        and self.headers.get("Sec-Fetch-Mode") == "navigate"
                        and self.headers.get("Sec-Fetch-Dest", "document") == "document")
            if not navigate:
                return 403, "forbidden: cross-site request"
        return None

    def _dispatch(self, routes):
        path = urlsplit(self.path).path
        try:
            refused = self._gate(path)
            if refused:
                log.warning("refused %s %s from %s: %s", self.command, path[:200] if path.startswith("/") else "-",
                            self.address_string(), refused[1])
                return self._error(*refused)
            for match, handler in routes:
                arg = match(path)
                if arg is not None:
                    return handler(arg)
            if path in ICLOUD_ROUTES + IMMICH_ROUTES + WIFI_ROUTES + UPDATE_ROUTES + ("/api/calendars/add", "/api/calendars/remove"):
                return self._error(405, "method not allowed", extra={"Allow": "POST"})
            if path in PAGES or path in ("/settings-qr.svg", "/api/calendars", "/api/calendar-events", "/api/settings", "/api/slide", "/api/icloud/status", "/api/immich/status",
                                         "/api/update/status", "/api/wifi/status", "/api/weather") \
                    or path.startswith(STATIC_PREFIX) or path.startswith(MEDIA_PREFIX) \
                    or _cover_route(path) is not None:
                allow = "GET, HEAD, PATCH" if path == "/api/settings" else "GET, HEAD"
                return self._error(405, "method not allowed", extra={"Allow": allow})
            return self._error(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            log.exception("unhandled error for %s %s", self.command, path)
            try:
                self._error(500, "internal error")
            except Exception:
                pass

    # -- routes ------------------------------------------------------------
    def do_GET(self):
        exact = lambda p: (lambda path: path if path == p else None)  # noqa: E731
        prefix = lambda p: (lambda path: path[len(p):] if path.startswith(p) else None)  # noqa: E731
        self._dispatch([
            (lambda path: PAGES.get(path), self.get_page),
            (exact("/api/settings"), lambda _: self._send_json(200, self.app.settings_view())),
            (exact("/settings-qr.svg"), self.get_settings_qr),
            (exact("/api/calendars"), lambda _: self._send_json(200, self.app.calendars.listing())),
            (exact("/api/calendar-events"), lambda _: self._send_json(200, self.app.calendars.events())),
            (exact("/api/weather"), lambda _: self._send_json(200, self.app.weather.view())),
            (exact("/api/slide"), lambda _: self._send_json(200, self.app.slide_view())),
            (exact("/api/icloud/status"), lambda _: self._send_json(200, self.app.icloud_status())),
            (exact("/api/immich/status"), lambda _: self._send_json(200, self.app.immich_status())),
            (exact("/api/update/status"), lambda _: self.frame_update("status")),
            (exact("/api/wifi/status"), lambda _: self._send_json(200, self.app.wifi_status())),
            (_cover_route, self.get_cover),
            (prefix(MEDIA_PREFIX), self.get_media),
            (prefix(STATIC_PREFIX), self.get_static),
        ])

    do_HEAD = do_GET

    def do_PATCH(self):
        self._dispatch([(lambda path: path if path == "/api/settings" else None, self.patch_settings)])

    def do_POST(self):
        routes = {"/api/icloud/login": "login", "/api/icloud/verify": "verify",
                  "/api/icloud/disconnect": "disconnect"}
        self._dispatch([(lambda path: routes.get(path), self.post_icloud),
                        (lambda path: path if path in ("/api/calendars/add", "/api/calendars/remove") else None,
                         self.post_calendar),
                        (lambda path: path.split("/")[-1] if path in IMMICH_ROUTES else None, self.post_immich),
                        (lambda path: path.split("/")[-1] if path in UPDATE_ROUTES else None, self.frame_update),
                        (lambda path: path.split("/")[-1] if path in WIFI_ROUTES else None, self.post_wifi)])

    def frame_update(self, action):
        if action != "status":
            ok, body = self._read_json_write("update")
            if not ok:
                return
            if body != {}:
                return self._error(400, "Expected an empty object.")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
                client.settimeout(3)
                client.connect("/run/frame-update.sock")
                client.sendall(action.encode())
                state = client.recv(64).decode() or "unavailable"
        except (OSError, AttributeError):
            state = "unavailable"
        self._send_json(200, {"state": state, "version": frame_version()})

    def post_calendar(self, path):
        ok, body = self._read_json_write("calendar")
        if not ok:
            return
        adding = path.endswith("/add")
        key = "url" if adding else "id"
        if not isinstance(body, dict) or set(body) != {key} or not isinstance(body[key], str):
            return self._error(400, "Invalid calendar request.")
        try:
            if adding:
                self.app.calendars.add(body[key])
            else:
                self.app.calendars.remove(body[key])
        except CalendarError as exc:
            return self._error(400, str(exc))
        self._send_json(200, self.app.calendars.listing())

    def get_settings_qr(self, _):
        import segno
        image = io.BytesIO()
        url = self.app.settings_url(self.server.server_address[1])
        segno.make_qr(url, error="m").save(image, kind="svg", scale=4, dark="#405741")
        self._send_bytes(200, image.getvalue(), "image/svg+xml")

    def post_immich(self, action):
        ok, body = self._read_json_write("Immich")
        if ok:
            try:
                self._send_json(200, self.app.immich_action(action, body))
            except ImmichError as exc:
                self._error(exc.status, str(exc))

    def post_wifi(self, action):
        ok, body = self._read_json_write("Wi-Fi")
        if ok:
            try:
                self._send_json(200, self.app.wifi_action(action, body))
            except WifiError as exc:
                self._error(exc.status, str(exc))
            finally:
                body = None  # drop the reference to the submitted password promptly

    def do_PUT(self):
        self._dispatch([])

    do_DELETE = do_OPTIONS = do_PUT

    def get_page(self, filename):
        full = self.app.static_file(filename)
        if full is None:
            return self._error(404, "page not found")
        if filename != PAGES["/"]:
            return self._send_file(full, "text/html; charset=utf-8", "no-cache")
        try:
            with open(full, "rb") as fh:
                page = fh.read()
        except OSError:
            return self._error(404, "page not found")
        # "<" is escaped so that event titles cannot close the script element.
        boot = json.dumps(self.app.boot_view(), separators=(",", ":")).replace("<", "\\u003c")
        self._send_bytes(200, page.replace(BOOT_TOKEN, boot.encode("utf-8")), "text/html; charset=utf-8", "no-cache")

    def get_static(self, rel):
        full = self.app.static_file(unquote(rel))
        if full is None:
            return self._error(404, "not found")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        self._send_file(full, ctype, "no-cache")

    def get_media(self, photo_id):
        photo = self.app.media_photo(unquote(photo_id))
        if photo is None:
            return self._error(404, "photo not available")
        # Account photos are never kept in browser caches; fixtures may be.
        cache = "private, max-age=300" if photo.source == "fixture" else "no-store"
        self._send_file(photo.path, photo.content_type, cache)

    def get_cover(self, raw_album_id):
        cover = self.app.album_cover(unquote(raw_album_id))
        if cover is None:
            return self._error(404, "cover not available")
        self._send_file(*cover)

    def _cross_site_reason(self):
        """Why this write looks cross-site, or None if it is same-origin."""
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ALLOWED_FETCH_SITES:
            return "cross-site request"
        origin = self.headers.get("Origin")
        if origin is not None:
            host = self.headers.get("Host")
            parsed = urlsplit(origin)
            if not host or parsed.scheme not in ("http", "https") or parsed.netloc.lower() != host.lower():
                return "origin mismatch"
        return None

    def _read_json_write(self, what):
        """Validate a same-origin JSON write and return (ok, body).

        On failure the error response has been sent. The body is never logged.
        """
        reason = self._cross_site_reason()
        if reason:
            log.warning("rejected %s write from %s: %s", what, self.address_string(), reason)
            self._error(403, "forbidden: " + reason)
            return False, None
        if self.headers.get("Transfer-Encoding"):
            self._error(411, "Content-Length required")
            return False, None
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            self._error(415, "Content-Type must be application/json")
            return False, None
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._error(411, "Content-Length required")
            return False, None
        if length < 0 or length > MAX_BODY:
            self._error(413, "request body too large")
            return False, None
        try:
            return True, json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._error(400, "request body must be valid JSON")
            return False, None

    def patch_settings(self, _):
        ok, patch = self._read_json_write("settings")
        if not ok:
            return
        try:
            self.app.update_settings(patch)
        except ValidationError as exc:
            return self._error(400, str(exc))
        self._send_json(200, self.app.settings_view())

    def post_icloud(self, action):
        ok, body = self._read_json_write("iCloud " + action)
        if not ok:
            return
        try:
            status = self.app.icloud_action(action, body)
        except ValidationError as exc:
            return self._error(400, str(exc))
        except ProviderError as exc:
            payload = {"error": exc.message}
            if exc.provider_status is not None:
                payload["status"] = exc.provider_status
            return self._send_json(exc.status, payload)
        finally:
            body = None  # drop our reference to the submitted secrets promptly
        log.info("iCloud %s -> %s", action, status.get("state"))
        self._send_json(200, status)


class FrameServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app):
        self.app = app
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        ThreadingHTTPServer.__init__(self, address, Handler)

    def server_bind(self):
        # An IPv6 socket on "::" also takes IPv4 clients (as IPv4-mapped addresses).
        if self.address_family == socket.AF_INET6:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        ThreadingHTTPServer.server_bind(self)


def _env_flag(name, default):
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() not in ("0", "false", "no", "off", "")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Photo frame local PoC backend")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8080, help="TCP port (default 8080)")
    p.add_argument("--state-dir", default=os.environ.get("PHOTO_FRAME_STATE_DIR", DEFAULT_STATE_DIR),
                   help="directory for persisted settings (default %(default)s)")
    p.add_argument("--no-fixtures", dest="fixtures", action="store_false",
                   default=_env_flag("PHOTO_FRAME_FIXTURES", True),
                   help="omit the bundled fixture albums (env PHOTO_FRAME_FIXTURES=0)")
    p.add_argument("--no-icloud", dest="icloud", action="store_false",
                   default=_env_flag("PHOTO_FRAME_ICLOUD", True),
                   help="disable the iCloud provider (env PHOTO_FRAME_ICLOUD=0)")
    p.add_argument("--allowed-host", action="append", default=[], metavar="NAME",
                   help="extra Host name to accept besides localhost/127.0.0.1/::1 (repeatable)")
    p.add_argument("--lan", action="store_true",
                   help="also serve clients on the local network (no login, no encryption); "
                        "use with --host :: to listen on all interfaces")
    return p.parse_args(argv)


def make_icloud_provider(state_dir):
    """Construct the real provider, or (None, reason) if it can't be loaded."""
    try:
        from photoframe.icloud import ICloudProvider
    except ImportError as exc:
        log.warning("iCloud provider unavailable: %s", type(exc).__name__)
        return None, "iCloud support isn't installed on this frame."
    store = None
    credentials = os.environ.get("CREDENTIALS_DIRECTORY")
    if credentials:
        try:
            from photoframe.password_store import PasswordStore
            with open(os.path.join(credentials, "icloud-password-key"), "rb") as key:
                store = PasswordStore(os.path.join(state_dir, "icloud-password.enc"), key.read(33))
        except (ImportError, OSError, ValueError):
            log.warning("iCloud password storage unavailable")
    try:
        return ICloudProvider(state_dir, password_store=store), None
    except Exception as exc:
        log.warning("iCloud provider failed to start: %s", type(exc).__name__)
        return None, "iCloud support failed to start on this frame."


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    state_dir = os.path.abspath(args.state_dir)
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    provider, reason = make_icloud_provider(state_dir) if args.icloud else (None, None)
    try:
        immich = ImmichProvider(state_dir)
    except (ImmichError, OSError, KeyError, ValueError, TypeError):
        log.warning("Immich provider failed to load its private state")
        immich = None
    app = FrameApp(state_dir, DEFAULT_CATALOG if args.fixtures else None,
                   icloud_provider=provider, allowed_hosts=args.allowed_host,
                   immich_provider=immich, wifi=Wifi(), lan=args.lan)
    app.icloud_unavailable_reason = reason
    try:
        if not args.lan and not ipaddress.ip_address(args.host).is_loopback:
            log.warning("bound to %s, but only loopback clients are served (use --lan)", args.host)
    except ValueError:
        pass
    if args.lan:
        log.warning("local network clients are served with no login and no encryption")
    server = FrameServer((args.host, args.port), app)
    log.info("serving on http://%s:%d (state %s, iCloud %s)", args.host, server.server_address[1],
             app.settings.path, "enabled" if provider is not None else "off")
    try:
        if immich:
            immich.start()
        start = getattr(provider, "start", None)
        if callable(start):
            start()
        threading.Thread(target=app.calendars.run, daemon=True).start()
        threading.Thread(target=app.weather.run, daemon=True).start()
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.calendars.stop.set()
        app.weather.stop.set()
        server.server_close()
        if immich:
            immich.close()
        for name in ("stop", "close"):
            fn = getattr(provider, name, None)
            if callable(fn):
                try:
                    fn()
                except Exception as exc:
                    log.warning("iCloud provider %s failed: %s", name, type(exc).__name__)
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
