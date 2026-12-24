"""iCloud Photos client: sign-in, album sync and a local preview cache.

Backed by the maintained upstream ``pyicloud`` library (timlaing/pyicloud,
pinned and hash-locked in app/icloud-requirements.txt; needs Python >= 3.10).
pyicloud performs Apple's own hosted sign-in: SRP password authentication
against idmsa.apple.com, the normal HSA2 two-factor challenge (trusted-device
prompt or SMS code, or legacy two-step), then ``trust_session`` so the saved
session can be resumed later without the password. pyicloud is imported lazily,
so this module still imports on a stdlib-only Python; only a real sign-in needs
the dependency. The module has no dependency on any display/catalog code: it
returns its own plain snapshot objects (see ``catalog()``).

Exported API (everything else is private)
-----------------------------------------
``ICloudProvider(state_dir, **options)``
    Options: ``refresh_interval`` (s, default 900), ``cache_max_bytes``
    (default 1 GiB), ``cover_max_bytes`` (default 16 MiB), ``max_photos`` (default 10000), ``password_store``
    (default None, see below), ``network_retries`` (extra attempts for a
    single request that fails with a network error, default 2) and
    ``retry_base_delay`` (s, default 1, doubled per attempt);
    ``service_factory``, ``album_filter``, ``clock`` and ``autostart`` exist
    for tests. One instance per process; owns ``<state_dir>/icloud/``
    exclusively and runs one daemon worker thread. Every public method returns
    quickly: network work (sign-in, verification, album listing, downloads)
    happens on the worker, so callers never block on Apple. Thread-safe.

    ``status() -> dict``
        ``{"state", "message", "account", "busy", "lastRefresh", "photoCount",
        "selectedAlbums", "passwordStorageAvailable"}``. ``state`` is one of
        ``STATES``: disconnected | connecting | needs_code | connected | error |
        reauth_required. ``message`` is owner-facing text (never contains
        secrets). ``account`` is a masked Apple ID or None. ``lastRefresh`` is
        the ISO time of the last successful refresh or None.
        ``passwordStorageAvailable`` is True when a ``password_store`` was
        supplied (so ``remember_password=True`` is accepted).
    ``login(username, password, remember_password=False) -> status dict``
        Start a sign-in (state -> connecting, then needs_code / connected /
        error). The password is held in memory only for the sign-in. It is
        handed to the password store only when ``remember_password`` is True
        and the sign-in, including any verification code, succeeds; signing in
        with ``remember_password=False`` clears a previously stored password.
        Every password sign-in runs in a fresh, empty session directory, so
        Apple always checks the password (a saved trust token cannot vouch for
        a typo) and a failed attempt never touches the existing session.
        Re-signing in to the connected account (``matches_account``) keeps the
        live session syncing until the new one is verified; if that sign-in
        fails, state becomes ``error`` with the old session still in use.
        Raises ``InvalidInput`` (also when remembering is requested without a
        store).
    ``matches_account(username) -> bool``
        True if ``username`` is the stored account (trimmed, case-insensitive;
        the same rule used to detect an account switch).
    ``verify(code) -> status dict``
        Submit the 6-digit Apple verification code while state is needs_code.
        Codes are never stored. Raises ``InvalidInput`` (malformed code) or
        ``StateConflict`` (no verification pending).
    ``disconnect() -> status dict``
        Sign out (best-effort remote logout) and delete the saved session,
        stored password, album selection, manifest and cached photos.
        Immediate for callers.
    ``albums() -> [{"id", "name"}]``
        Ordinary personal albums and iCloud Shared Albums from the last
        successful listing. Ids look like ``icloud:<32 hex>``.
        Names may repeat; ids do not. Empty until the first refresh finishes.
    ``set_selected(album_ids) -> list``
        Persist the owner's choice (ids from ``albums()``), drop deselected
        albums from the snapshot immediately and schedule a refresh. Returns
        the stored selection. Raises ``InvalidInput`` / ``StateConflict``.
    ``selected() -> list``
        The stored selection.
    ``catalog() -> Snapshot``
        Plain snapshot of the last *usable* manifest: ``albums`` is a list of
        ``SnapshotAlbum(id, name, photo_ids)`` covering every known album;
        only selected albums carry ``photo_ids``. ``photos`` is a dict id ->
        ``SnapshotPhoto(id, path, content_type, width, height, taken_at,
        city, state, country)``
        holding only photos that are members of a selected album and have a
        cached rendition on disk; ``path`` is absolute under ``root``,
        ``width``/``height`` are positive ints (as displayed) and ``taken_at``
        is a timezone-aware datetime. ``city``, ``state`` and ``country`` are
        full names or None. The shape is attribute-compatible with
        importers that read ``id``/``name``/``photo_ids`` and
        ``id``/``path``/``width``/``height``/``taken_at``. Keeps serving the
        last manifest while offline or awaiting re-auth.
    ``eligible_photo_ids() -> set``
        Photo ids currently in the snapshot's selected albums.
    ``media(photo_id) -> SnapshotPhoto | None``
        The cached rendition (``.path``, ``.content_type``) if it is currently
        eligible and readable, else None.
    ``cover(album_id) -> pathlib.Path | None``
        A small local JPEG thumbnail representing an album from the current
        listing (personal or shared, selected or not), or None when there is
        none yet, the album is empty / has nothing displayable, or the id is not
        in the current account's listing. Never blocks on Apple: a missing
        cover is fetched in the background (after each refresh, and on demand
        when asked for), so callers simply ask again later. The cover is the
        album's first item in iCloud's order (its JPEG thumbnail; a video's
        poster frame). Covers are re-checked every few hours, bounded by
        ``cover_max_bytes`` (default 16 MiB, at most 512 KiB each), removed
        when their album leaves the listing, and wiped on account switch or
        disconnect. The file is replaced atomically, so a returned path is
        always a complete JPEG (it can disappear later; open it promptly).
    ``refresh_now()``
        Ask the worker to refresh soon (no-op unless connected).
    ``close()``
        Stop the worker thread (tests / shutdown).
    ``root``
        ``<state_dir>/icloud``; every file the provider writes lives below it.

``STATES``, ``ICLOUD_ID_RE``, ``ICloudError``, ``InvalidInput`` (also a
``ValueError``), ``StateConflict``, ``Snapshot``, ``SnapshotAlbum`` and
``SnapshotPhoto`` are exported too.

Password store (optional, injected by the caller)
-------------------------------------------------
Any object with ``get(account) -> str | None``, ``save(account, password)``
and ``clear()``. The provider never writes passwords itself. It calls
``save`` only after a successful, explicitly requested sign-in; ``clear`` on
opt-out (sign-in without remembering), account change, disconnect, and when
Apple rejects the stored password; ``get`` only on the worker when the saved
session has expired (at restart or mid-sync). Store errors are logged by
exception class only and never block sign-in.

Session expiry: the saved session is tried first. If Apple no longer accepts
it, the stored password (if any) is tried once; if Apple then asks for a code,
a real 2FA challenge is raised (state needs_code). An automatic attempt that
gets a definite answer (rejected, needs a code, or signed in) is not repeated
until a refresh succeeds or the owner signs in by hand, and that guard is
persisted across restarts, so the provider never loops on a bad password or
re-pushes 2FA prompts. A rejected stored password is cleared. Network errors
do not consume the attempt. Cached photos keep being served throughout.

Network errors: each request is retried at most ``network_retries`` times with
exponential backoff (abandoned immediately on disconnect / new sign-in); after
that, background refreshes back off from 60 s up to ``refresh_interval``.

On-disk layout (all owner-only: dirs 0700, files 0600)
-------------------------------------------------------
``icloud/account.json``   Apple ID, selected album ids, session dir name, auto-sign-in
                          guard (never a password or code)
``icloud/session/<d>/``   pyicloud cookie jar + session token of the adopted sign-in (one
                          directory; staging directories exist only during a sign-in)
``icloud/manifest.json``  last usable album listing, memberships, photo metadata
``icloud/cache/``         displayable JPEG/PNG previews, bounded by cache_max_bytes
``icloud/covers.json``    album cover index: album id -> file, fingerprint, last check
``icloud/covers/``        album cover JPEG thumbnails, bounded by cover_max_bytes

Sync semantics: membership is tracked separately from downloaded bytes and the
worker publishes verified additions while fetching, with atomic checkpoints.
A completed refresh reconciles removals; interrupted syncs keep usable photos. Cached files
no longer referenced are deleted after each successful refresh. An empty
selection downloads nothing. Photos that do not fit within the cache budget are
left out (and counted in the status message).

Places: the coordinates of a photo become a city name on the frame itself (see
``places``). Coordinates are never stored, logged or sent.
"""
import base64
import hashlib
import logging
import os
import pathlib
import plistlib
import re
import shutil
import threading
import time
from .places import nearest_city
from .provider_files import (atomic_write as _atomic_write, image_info, private_dir as _private_dir,
                             read_json as _read_json, write_json as _write_json)
from collections import deque
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

STATES = ("disconnected", "connecting", "needs_code", "connected", "error", "reauth_required")
ID_PREFIX = "icloud:"
ICLOUD_ID_RE = re.compile(r"^icloud:[0-9a-f]{32}$")
_FILE_RE = re.compile(r"^[0-9a-f]{32}\.(jpg|png)$")
_COVER_FILE_RE = re.compile(r"^[0-9a-f]{32}\.jpg$")
_CODE_RE = re.compile(r"^[0-9]{6}$")
_SESSION_RE = re.compile(r"^(?:s-)?[0-9a-f]{16}$")

ACCOUNT_FILE = "account.json"
MANIFEST_FILE = "manifest.json"
COVERS_FILE = "covers.json"
COVERS_DIR = "covers"
SCHEMA_VERSION = 1

DEFAULT_REFRESH_INTERVAL = 15 * 60        # seconds between successful refreshes
MIN_RETRY_DELAY = 60                      # first background retry after a transient failure
DEFAULT_NETWORK_RETRIES = 2               # extra attempts per request on a network error
DEFAULT_RETRY_BASE_DELAY = 1.0            # seconds; doubled per in-request retry
DEFAULT_CACHE_MAX_BYTES = 1024 ** 3       # 1 GiB of previews
DEFAULT_MAX_PHOTOS = 10000                # per refresh, across selected albums
MAX_FILE_BYTES = 30 * 1024 * 1024         # skip any single rendition above this
DEFAULT_COVER_MAX_BYTES = 16 * 1024 ** 2  # all album covers together
MAX_COVER_BYTES = 512 * 1024              # one album cover
COVER_RECHECK = 6 * 3600                  # seconds before an existing cover is re-checked
COVER_RETRY = 30 * 60                     # seconds before an empty/failed album is retried
COVER_CANDIDATES = 3                      # leading album items tried for a cover
# Renditions tried for a cover, by item type: always a JPEG, smallest first.
COVER_VERSIONS = {"image": ("thumb", "medium"), "movie": ("thumb_image", "medium_image")}
CODE_TTL = 10 * 60                        # pending 2FA challenge lifetime
MAX_CODE_ATTEMPTS = 5
HTTP_TIMEOUT = (15, 60)                   # connect/read seconds for pyicloud's session
PREVIEW_VERSIONS = ("medium", "thumb", "original")
PLACE_KEYS = ("city", "state", "country")
MAX_USERNAME_LEN = 254
MAX_PASSWORD_LEN = 1024

MSG_EXPIRED = "Your iCloud sign-in has expired. Sign in again to resume syncing."
MSG_STORED_REJECTED = "Apple no longer accepts the saved password. Sign in again to resume syncing."
MSG_OFFLINE = "Can't reach iCloud right now; showing saved photos."


class ICloudError(Exception):
    """Base class for errors raised to callers of ICloudProvider."""


class InvalidInput(ICloudError, ValueError):
    """The caller passed a malformed value (HTTP 400)."""


class StateConflict(ICloudError):
    """The request is not valid in the current state (HTTP 409)."""


class _Abort(Exception):
    """The job was superseded (disconnect / new login); drop its results."""


class SecurityKeyOnly(Exception):
    """The account offers only FIDO security-key verification."""


class NoTrustedDevice(Exception):
    """Two-step verification found no device to send a code to."""


# -- pyicloud wiring -------------------------------------------------------

def _install_timeouts(session):
    """Give pyicloud's requests.Session a default timeout.

    pyicloud's auth requests default to timeout=None, which could pin the
    worker forever on a stalled connection. Mounting an adapter is the public
    requests API for this.
    """
    try:
        from requests.adapters import HTTPAdapter
    except ImportError:  # pragma: no cover - requests ships with pyicloud
        return

    class _TimeoutAdapter(HTTPAdapter):
        def send(self, request, **kwargs):
            if kwargs.get("timeout") is None:
                kwargs["timeout"] = HTTP_TIMEOUT
            return HTTPAdapter.send(self, request, **kwargs)

    adapter = _TimeoutAdapter()
    session.mount("https://", adapter)
    session.mount("http://", adapter)


def default_service_factory(apple_id, password, cookie_directory):
    """Build an unauthenticated ``pyicloud.PyiCloudService``.

    ``authenticate=False`` means nothing is sent and the keyring is never
    consulted; the provider calls ``authenticate()`` itself. ``password`` is
    None when resuming a saved session.
    """
    try:
        from pyicloud import PyiCloudService
    except ImportError:
        raise ICloudError("pyicloud is not installed (see app/icloud-requirements.txt)")
    api = PyiCloudService(apple_id, password, cookie_directory=cookie_directory,
                          authenticate=False, with_family=False, refresh_interval=None)
    _install_timeouts(api.session)
    return api


def _class_names(exc):
    return {c.__name__ for c in type(exc).__mro__}


# Classification of library/network errors. Done by exception class *name* so
# it works without importing pyicloud (and so tests can use lookalikes).
_AUTH = {"PyiCloudFailedLoginException", "PyiCloud2FARequiredException",
         "PyiCloud2SARequiredException", "PyiCloudAuthRequiredException",
         "PyiCloudNoStoredPasswordAvailableException", "PhotosAuthError", "TokenException"}
_NETWORK = {"PyiCloudConnectionException", "PyiCloudServiceUnavailable", "ConnectionError",
            "Timeout", "ConnectTimeout", "ReadTimeout", "SSLError", "ChunkedEncodingError"}
_FATAL_MESSAGES = (
    ("PyiCloudAccountLockedException",
     "Apple reports this Apple Account is locked or cannot sign in. Check the Apple ID, "
     "or unlock it at iforgot.apple.com, then sign in again."),
    ("PyiCloudAcceptTermsException",
     "Apple needs you to accept updated iCloud terms. Sign in at icloud.com once, then try again."),
    ("PhotosZoneNotFoundError",
     "iCloud Photos is not turned on for this Apple Account."),
    ("PyiCloudServiceNotActivatedException",
     "iCloud Photos is not available for this Apple Account."),
    ("PyiCloudPCSTimeoutException",
     "iCloud did not allow web access to Photos. If Advanced Data Protection is on, enable "
     "\"Access iCloud Data on the Web\" on your iPhone, then sign in again."),
    ("PyiCloudSecurityKeyException",
     "This Apple Account requires a security key, which this sign-in cannot use."),
    ("SecurityKeyOnly",
     "This Apple Account requires a security key, which this sign-in cannot use."),
    ("PyiCloudNoTrustedNumberAvailable",
     "Apple found no trusted phone number for this account."),
    ("NoTrustedDevice",
     "Apple found no trusted device or phone number for this account."),
)


def classify(exc):
    """Return (kind, message) for an exception: kind is one of
    'fatal', 'auth', 'rate', 'network'. Messages are owner-facing and never
    echo the exception text (which can contain the Apple ID)."""
    if isinstance(exc, ICloudError):
        return "fatal", str(exc)
    names = _class_names(exc)
    for name, message in _FATAL_MESSAGES:
        if name in names:
            return "fatal", message
    if "PhotosRateLimited" in names:
        return "rate", "iCloud asked to slow down; showing saved photos."
    if names & _AUTH:
        return "auth", MSG_EXPIRED
    if names & _NETWORK or isinstance(exc, (OSError, TimeoutError)):
        return "network", MSG_OFFLINE
    if "PyiCloudAPIResponseException" in names or "PhotosApiError" in names:
        code = getattr(exc, "code", None)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if code in (401, 403, 421, 450) or status in (401, 403, 421, 450):
            return "auth", MSG_EXPIRED
        return "network", "iCloud returned an error; showing saved photos and retrying."
    return "fatal", "Unexpected error while talking to iCloud. Try signing in again."


def _is_ordinary_album(album):
    """True for a user-created album: not smart, folder, or shared stream."""
    from pyicloud.services.photos import PhotoAlbum
    # Exact type: SmartPhotoAlbum and PhotoAlbumFolder subclass PhotoAlbum.
    return type(album) is PhotoAlbum


def _record_field(record, name):
    """Best-effort raw field read from a CloudKit record (typed or dict)."""
    try:
        from pyicloud.services.photos.mappers import record_field_value
        return record_field_value(record, name)
    except Exception:
        if isinstance(record, dict):
            field = record.get("fields", {}).get(name)
            return field.get("value") if isinstance(field, dict) else None
        return None


# -- small helpers ---------------------------------------------------------

def _hid(kind, raw):
    return hashlib.sha256(("%s:%s" % (kind, raw)).encode("utf-8")).hexdigest()[:32]


def album_id_for(record_id, shared=False):
    return ID_PREFIX + _hid("shared-album" if shared else "album", record_id)


def photo_id_for(asset_id, shared=False):
    return ID_PREFIX + _hid("shared-asset" if shared else "asset", asset_id)


def _norm_account(apple_id):
    return apple_id.strip().lower()


def _account_dir_name(apple_id):
    """Legacy per-account session directory name (before staged sign-ins)."""
    return _hid("account", _norm_account(apple_id))[:16]


def mask_account(apple_id):
    if not apple_id:
        return None
    user, at, domain = apple_id.partition("@")
    shown = user[:1] + "•" * 3 if user else "•" * 3
    return shown + at + domain if at else shown


def _now_iso(clock):
    return datetime.fromtimestamp(clock(), timezone.utc).isoformat(timespec="seconds")


def _taken_at(asset):
    """Capture time in the photo's own UTC offset when iCloud records one."""
    try:
        t = asset.asset_date
    except Exception:
        t = None
    if not isinstance(t, datetime):
        t = datetime.fromtimestamp(0, timezone.utc)
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    offset = _record_field(getattr(asset, "asset_record", None), "timeZoneOffset")
    if isinstance(offset, (int, float)) and not isinstance(offset, bool) and abs(offset) <= 18 * 3600:
        t = t.astimezone(timezone(timedelta(seconds=int(offset))))
    return t


def _coordinates(record):
    """(latitude, longitude) values of a CloudKit asset record; not validated."""
    raw = _record_field(record, "locationEnc")
    if raw:
        # Typed records hold the plist bytes; raw records hold them as base64 text.
        location = plistlib.loads(base64.b64decode(raw) if isinstance(raw, str) else raw)
        return location.get("lat"), location.get("lon")
    return _record_field(record, "locationLatitude"), _record_field(record, "locationLongitude")


def _place(asset):
    """Manifest place fields for the asset; all None if the place is unknown."""
    try:
        place = nearest_city(*_coordinates(asset.asset_record))
    except Exception:
        place = None  # A location that cannot be read must not stop the photo.
    return dict(zip(PLACE_KEYS, place or (None, None, None)))


def _empty_manifest():
    return {"albums": [], "members": {}, "photos": {}, "refreshedAt": None, "skipped": 0}


def _clean_manifest(doc):
    """Validate a manifest loaded from disk; drop anything malformed."""
    out = _empty_manifest()
    if not isinstance(doc, dict):
        return out
    seen = set()
    for a in doc.get("albums") or []:
        if isinstance(a, dict) and isinstance(a.get("id"), str) and ICLOUD_ID_RE.match(a["id"]) \
                and isinstance(a.get("name"), str) and a["id"] not in seen:
            seen.add(a["id"])
            out["albums"].append({"id": a["id"], "name": a["name"]})
    photos = doc.get("photos") if isinstance(doc.get("photos"), dict) else {}
    for pid, m in photos.items():
        if not (isinstance(pid, str) and ICLOUD_ID_RE.match(pid) and isinstance(m, dict)):
            continue
        if not (isinstance(m.get("file"), str) and _FILE_RE.match(m["file"])
                and m.get("type") in ("image/jpeg", "image/png")
                and isinstance(m.get("width"), int) and isinstance(m.get("height"), int)
                and m["width"] > 0 and m["height"] > 0 and isinstance(m.get("takenAt"), str)):
            continue
        try:
            t = datetime.fromisoformat(m["takenAt"])
        except ValueError:
            continue
        if t.tzinfo is None:
            continue
        out["photos"][pid] = {k: m.get(k) for k in ("file", "type", "width", "height", "takenAt",
                                                     "bytes", "fp") + PLACE_KEYS}
    members = doc.get("members") if isinstance(doc.get("members"), dict) else {}
    for aid, ids in members.items():
        if aid in seen and isinstance(ids, list):
            out["members"][aid] = [p for p in dict.fromkeys(ids) if p in out["photos"]]
    if isinstance(doc.get("refreshedAt"), str):
        out["refreshedAt"] = doc["refreshedAt"]
    if isinstance(doc.get("skipped"), int):
        out["skipped"] = doc["skipped"]
    return out


def _clean_covers(doc, known_ids=None):
    """Validate a cover index loaded from disk; drop anything malformed."""
    out = {}
    covers = doc.get("covers") if isinstance(doc, dict) else None
    if not isinstance(covers, dict):
        return out
    for aid, c in covers.items():
        if not (isinstance(aid, str) and ICLOUD_ID_RE.match(aid) and isinstance(c, dict)):
            continue
        if known_ids is not None and aid not in known_ids:
            continue
        name, size, checked = c.get("file"), c.get("bytes"), c.get("checked")
        if name is not None and not (isinstance(name, str) and _COVER_FILE_RE.match(name)
                                     and name == aid[len(ID_PREFIX):] + ".jpg"):
            continue
        if not isinstance(checked, (int, float)) or isinstance(checked, bool):
            continue
        out[aid] = {"file": name, "bytes": size if isinstance(size, int) and size >= 0 else 0,
                    "fp": c.get("fp") if isinstance(c.get("fp"), str) else "",
                    "tag": c.get("tag") if isinstance(c.get("tag"), str) else "",
                    "checked": float(checked)}
    return out


def _album_tag(album):
    """A change token for the album when pyicloud exposes one, else ''.

    Shared streams carry ``albumctag`` (changes when content changes);
    personal albums carry the CloudKit record change tag.
    """
    for attr in ("record_change_tag", "_album_ctag"):
        try:
            value = getattr(album, attr, None)
        except Exception:
            value = None
        if isinstance(value, str) and value:
            return value
    return ""


# -- snapshot types --------------------------------------------------------

class SnapshotPhoto(object):
    """One cached rendition. ``path`` is absolute; ``taken_at`` is tz-aware."""
    __slots__ = ("id", "path", "content_type", "width", "height", "taken_at") + PLACE_KEYS

    def __init__(self, id, path, content_type, width, height, taken_at, city, state, country):
        self.id = id
        self.path = path
        self.content_type = content_type
        self.width = width
        self.height = height
        self.taken_at = taken_at
        self.city = city
        self.state = state
        self.country = country

    def is_readable(self):
        try:
            return os.path.isfile(self.path) and os.access(self.path, os.R_OK)
        except OSError:
            return False


class SnapshotAlbum(object):
    __slots__ = ("id", "name", "photo_ids")

    def __init__(self, id, name, photo_ids):
        self.id = id
        self.name = name
        self.photo_ids = photo_ids


class Snapshot(object):
    """Immutable view of the last usable manifest (see module docstring)."""

    def __init__(self, albums, photos):
        self.albums = albums                       # ordered list of SnapshotAlbum
        self.albums_by_id = {a.id: a for a in albums}
        self.photos = photos                       # dict id -> SnapshotPhoto


# -- provider --------------------------------------------------------------

# What to do with the password store once a sign-in succeeds.
_SAVE, _CLEAR, _KEEP = "save", "clear", "keep"


class ICloudProvider(object):
    def __init__(self, state_dir, service_factory=None, refresh_interval=DEFAULT_REFRESH_INTERVAL,
                 cache_max_bytes=DEFAULT_CACHE_MAX_BYTES, max_photos=DEFAULT_MAX_PHOTOS,
                 cover_max_bytes=DEFAULT_COVER_MAX_BYTES,
                 clock=time.time, album_filter=None, autostart=True, password_store=None,
                 network_retries=DEFAULT_NETWORK_RETRIES, retry_base_delay=DEFAULT_RETRY_BASE_DELAY):
        self.root = os.path.join(os.path.abspath(state_dir), "icloud")
        self.session_root = os.path.join(self.root, "session")
        self.cache_dir = os.path.join(self.root, "cache")
        self.account_path = os.path.join(self.root, ACCOUNT_FILE)
        self.manifest_path = os.path.join(self.root, MANIFEST_FILE)
        self.covers_dir = os.path.join(self.root, COVERS_DIR)
        self.covers_path = os.path.join(self.root, COVERS_FILE)
        for d in (os.path.abspath(state_dir), self.root, self.session_root, self.cache_dir,
                  self.covers_dir):
            _private_dir(d)

        self._factory = service_factory or default_service_factory
        self._album_filter = album_filter or _is_ordinary_album
        self._interval = refresh_interval
        self._cache_max = cache_max_bytes
        self._cover_max = cover_max_bytes
        self._max_photos = max_photos
        self._clock = clock
        self._store = password_store
        self._net_retries = max(0, int(network_retries))
        self._retry_base = max(0.0, float(retry_base_delay))

        self._cond = threading.Condition(threading.RLock())
        self._jobs = deque()
        self._gen = 0
        self._busy = None
        self._stop = False
        self._api = None
        self._pending = None          # in-progress 2FA: {api, dir, kind, device, user, expires, tries, policy, password}
        self._next_refresh = None     # clock time of next scheduled refresh, or None
        self._retry_delay = MIN_RETRY_DELAY
        self._snapshot = None
        self._listed = None           # (api, {album id: (album, shared)}) from the last listing
        self._covers_queued = False
        self._covers_paused_until = 0.0  # on-demand passes wait after a network/auth failure

        account = _read_json(self.account_path) or {}
        self._apple_id = account.get("appleId") if isinstance(account.get("appleId"), str) else None
        sel = account.get("selectedAlbums")
        self._selected = [s for s in sel if isinstance(s, str) and ICLOUD_ID_RE.match(s)] \
            if isinstance(sel, list) else []
        # True once an automatic stored-password sign-in got a definite answer;
        # blocks further automatic attempts until a refresh succeeds or the
        # owner signs in by hand. Persisted so restarts cannot loop either.
        self._auto_used = account.get("autoSignInUsed") is True
        sess = account.get("sessionDir")
        self._session_name = sess if isinstance(sess, str) and _SESSION_RE.match(sess) else None
        self._manifest = _clean_manifest(_read_json(self.manifest_path)) if self._apple_id \
            else _empty_manifest()
        self._covers = _clean_covers(_read_json(self.covers_path),
                                     {a["id"] for a in self._manifest["albums"]}) \
            if self._apple_id else {}

        if self._apple_id:
            self._state, self._message = "connecting", "Reconnecting to iCloud…"
            self._jobs.append(("resume", self._gen))
        else:
            self._state, self._message = "disconnected", "Not signed in to iCloud."

        self._thread = threading.Thread(target=self._run, name="icloud-provider", daemon=True)
        if autostart:
            self._thread.start()

    # -- public API --------------------------------------------------------
    def status(self):
        with self._cond:
            selected = set(self._selected)
            count = len({p for aid, ids in self._manifest["members"].items() if aid in selected
                         for p in ids})
            return {
                "state": self._state,
                "message": self._message,
                "account": mask_account(self._apple_id or (self._pending or {}).get("user")),
                "busy": self._busy is not None,
                "lastRefresh": self._manifest["refreshedAt"],
                "photoCount": count,
                "selectedAlbums": list(self._selected),
                "passwordStorageAvailable": self._store is not None,
            }

    def login(self, username, password, remember_password=False):
        if not isinstance(username, str) or not username.strip() or len(username) > MAX_USERNAME_LEN \
                or any(ord(c) < 33 or ord(c) == 127 for c in username.strip()):
            raise InvalidInput("Enter your Apple ID email or phone number.")
        if not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_LEN:
            raise InvalidInput("Enter your Apple Account password.")
        if not isinstance(remember_password, bool):
            raise InvalidInput("remember_password must be true or false.")
        if remember_password and self._store is None:
            raise InvalidInput("Saving the password isn't available here.")
        with self._cond:
            # Re-signing in to the connected account (e.g. to opt in to saving
            # the password) keeps the live session until the new one is
            # verified; any other sign-in releases it.
            keep = self._api if self._api is not None and self._same_account(username) else None
            old = self._supersede()
            if keep is not None:
                self._api = keep
            elif old is not None:
                self._jobs.append(("release", self._gen, old, None))
            self._state, self._message = "connecting", "Signing in to Apple…"
            self._jobs.append(("login", self._gen, username.strip(), password,
                               _SAVE if remember_password else _CLEAR))
            self._cond.notify_all()
        return self.status()

    def has_account(self):
        """A completed sign-in survives network loss and reauthentication."""
        with self._cond:
            return bool(self._apple_id)

    def matches_account(self, username):
        """True if ``username`` names the stored account (trimmed, case-insensitive,
        the same rule the provider uses to detect an account switch)."""
        with self._cond:
            return self._same_account(username)

    def verify(self, code):
        code = re.sub(r"[\s-]", "", code) if isinstance(code, str) else ""
        if not _CODE_RE.match(code):
            raise InvalidInput("Enter the 6-digit verification code.")
        with self._cond:
            if self._state != "needs_code" or self._pending is None:
                raise StateConflict("No verification code is expected right now.")
            self._state, self._message = "connecting", "Checking the code…"
            self._jobs.append(("verify", self._gen, code))
            self._cond.notify_all()
        return self.status()

    def disconnect(self):
        with self._cond:
            old_api = self._supersede()
            self._apple_id = None
            self._selected = []
            self._auto_used = False
            self._session_name = None
            self._manifest = _empty_manifest()
            self._covers = {}
            self._snapshot = None
            self._next_refresh = None
            self._state, self._message = "disconnected", "Signed out. Cached iCloud photos were removed."
            self._jobs.append(("disconnect", self._gen, old_api))
            self._cond.notify_all()
        return self.status()

    def albums(self):
        with self._cond:
            return [dict(a) for a in self._manifest["albums"]]

    def selected(self):
        with self._cond:
            return list(self._selected)

    def set_selected(self, album_ids):
        if not isinstance(album_ids, (list, tuple)) or not all(isinstance(a, str) for a in album_ids):
            raise InvalidInput("selectedAlbums must be a list of album ids")
        with self._cond:
            if not self._apple_id:
                raise StateConflict("Sign in to iCloud before choosing albums.")
            known = [a["id"] for a in self._manifest["albums"]]
            unknown = sorted(set(album_ids) - set(known))
            if unknown:
                raise InvalidInput("unknown album ids: %s" % ", ".join(unknown))
            chosen = set(album_ids)
            self._selected = [a for a in known if a in chosen]
            self._snapshot = None
            self._save_account()
            if self._state == "connected":
                self._schedule(0)
            return list(self._selected)

    def catalog(self):
        with self._cond:
            if self._snapshot is None:
                self._snapshot = self._build_snapshot()
            return self._snapshot

    def eligible_photo_ids(self):
        snap = self.catalog()
        return {pid for a in snap.albums for pid in a.photo_ids}

    def media(self, photo_id):
        if not isinstance(photo_id, str) or not ICLOUD_ID_RE.match(photo_id):
            return None
        photo = self.catalog().photos.get(photo_id)
        return photo if photo is not None and photo.is_readable() else None

    def cover(self, album_id):
        if not isinstance(album_id, str) or not ICLOUD_ID_RE.match(album_id):
            return None
        with self._cond:
            if not self._apple_id or album_id not in {a["id"] for a in self._manifest["albums"]}:
                return None
            entry = self._covers.get(album_id)
            if entry is None or (entry["file"] is None
                                 and self._clock() - entry["checked"] >= COVER_RETRY):
                self._want_covers()
            if entry is None or entry["file"] is None:
                return None
            path = pathlib.Path(self.covers_dir, entry["file"])
        try:
            if path.is_file():
                return path
        except OSError:
            pass
        with self._cond:
            if self._covers.get(album_id) is entry:
                self._covers.pop(album_id)  # the file vanished: fetch it again
                self._want_covers()
        return None

    def refresh_now(self):
        with self._cond:
            if self._state == "connected":
                self._schedule(0)

    def close(self):
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        if self._thread.is_alive():
            self._thread.join(timeout=5)

    # -- state helpers (call with lock held) -------------------------------
    def _supersede(self):
        """Invalidate queued/in-flight work; return the live api (if any)."""
        self._gen += 1
        kept = [j for j in self._jobs if j[0] in ("disconnect", "release")]
        self._jobs.clear()
        self._jobs.extend(kept)
        old = self._api
        self._api = None
        if self._pending is not None:
            self._jobs.append(("release", self._gen, self._pending["api"], self._pending["dir"]))
        self._pending = None
        self._next_refresh = None
        self._listed = None
        self._covers_queued = False
        return old

    def _want_covers(self):
        """Queue one background cover pass if the live listing allows it (lock held)."""
        if self._covers_queued or self._listed is None or self._listed[0] is not self._api \
                or self._api is None or self._state != "connected" \
                or self._clock() < self._covers_paused_until:
            return
        self._covers_queued = True
        self._jobs.append(("covers", self._gen))
        self._cond.notify_all()

    def _schedule(self, delay):
        self._next_refresh = self._clock() + delay
        self._cond.notify_all()

    def _current(self, gen):
        with self._cond:
            if gen != self._gen or self._stop:
                raise _Abort()

    def _set(self, gen, state, message):
        with self._cond:
            if gen != self._gen:
                raise _Abort()
            self._state, self._message = state, message

    def _same_account(self, username):
        return bool(self._apple_id) and isinstance(username, str) and bool(username.strip()) \
            and _norm_account(username) == _norm_account(self._apple_id)

    def _save_account(self):
        _write_json(self.account_path, {"version": SCHEMA_VERSION, "appleId": self._apple_id,
                                        "selectedAlbums": self._selected,
                                        "autoSignInUsed": self._auto_used,
                                        "sessionDir": self._session_name})

    def _set_auto_used(self, value):
        """Record the automatic-sign-in guard (lock held, account known)."""
        if self._auto_used != value and self._apple_id:
            self._auto_used = value
            self._save_account()

    def _can_auto_sign_in(self):
        return self._store is not None and not self._auto_used and bool(self._apple_id)

    def _session_dir(self, apple_id):
        """Cookie directory of the adopted session (legacy: per-account hash)."""
        path = os.path.join(self.session_root, self._session_name or _account_dir_name(apple_id))
        _private_dir(path)
        return path

    def _new_staging_dir(self):
        """Fresh, empty cookie directory for one password sign-in.

        pyicloud's authenticate(force_refresh=True) still tries a saved trust
        token before SRP, so signing in inside an existing session directory
        could "succeed" with a mistyped password. A brand-new directory forces
        Apple to check the password (and usually to ask for a code), and leaves
        the existing session untouched if the sign-in fails.
        """
        name = "s-" + os.urandom(8).hex()
        path = os.path.join(self.session_root, name)
        _private_dir(path)
        return path

    @staticmethod
    def _remove_dir(path):
        if path:
            shutil.rmtree(path, ignore_errors=True)

    def _drop_pending(self):
        """Discard the pending challenge (lock held)."""
        pending, self._pending = self._pending, None
        if pending:
            self._close_api(pending["api"])
            self._remove_dir(pending["dir"])
        return pending

    def _sign_in_failed(self, message):
        """State after a failed sign-in/verification (lock held)."""
        if self._api is not None:
            # Same-account re-sign-in: the previous session is still live.
            self._state = "error"
            self._message = message + " The existing iCloud connection was kept."
            self._schedule(self._interval)
        else:
            self._state, self._message = "error", message

    def _build_snapshot(self):
        m, selected = self._manifest, set(self._selected)
        photos, albums = {}, []
        for a in m["albums"]:
            ids = []
            if a["id"] in selected:
                for pid in m["members"].get(a["id"], []):
                    meta = m["photos"].get(pid)
                    if meta is None:
                        continue
                    if pid not in photos:
                        photos[pid] = SnapshotPhoto(pid, os.path.join(self.cache_dir, meta["file"]),
                                                    meta["type"], meta["width"], meta["height"],
                                                    datetime.fromisoformat(meta["takenAt"]),
                                                    *(meta[k] for k in PLACE_KEYS))
                    ids.append(pid)
            albums.append(SnapshotAlbum(a["id"], a["name"], ids))
        return Snapshot(albums, photos)

    # -- password store (worker thread only; errors never escape) ----------
    def _store_call(self, what, *args):
        if self._store is None:
            return None
        try:
            return getattr(self._store, what)(*args)
        except Exception as exc:
            log.warning("password store %s failed (%s)", what, type(exc).__name__)
            return None

    def _stored_password(self, apple_id):
        password = self._store_call("get", apple_id)
        if isinstance(password, str) and password and len(password) <= MAX_PASSWORD_LEN:
            return password
        return None

    # -- worker ------------------------------------------------------------
    def _run(self):
        while True:
            with self._cond:
                job = None
                while job is None:
                    if self._stop:
                        return
                    now = self._clock()
                    if self._pending is not None and now >= self._pending["expires"]:
                        self._expire_pending()
                    if self._jobs:
                        job = self._jobs.popleft()
                        break
                    if self._next_refresh is not None and now >= self._next_refresh \
                            and self._state in ("connected", "error") and self._api is not None:
                        self._next_refresh = None
                        job = ("refresh", self._gen)
                        break
                    if self._next_refresh is not None and self._state == "connecting" \
                            and self._api is None and self._pending is None and self._apple_id \
                            and now >= self._next_refresh:
                        self._next_refresh = None
                        job = ("resume", self._gen)
                        break
                    deadlines = [t for t in (self._next_refresh,
                                             self._pending and self._pending["expires"]) if t]
                    timeout = max(0.05, min(deadlines) - now) if deadlines else None
                    self._cond.wait(timeout if timeout is None else min(timeout, 60))
                self._busy = job[0]
            try:
                getattr(self, "_do_" + job[0])(*job[1:])
            except _Abort:
                pass
            except Exception as exc:  # never let the worker die
                log.warning("iCloud %s failed (%s)", job[0], type(exc).__name__)
                try:
                    self._handle_failure(job[1], job[0], exc)
                except _Abort:
                    pass
            finally:
                job = None  # drop any password held in the job tuple
                with self._cond:
                    self._busy = None
                    self._cond.notify_all()

    def _retrying(self, gen, fn, *args, **kwargs):
        """Call fn, retrying network errors at most ``network_retries`` times.

        Backoff waits are abandoned as soon as the job is superseded.
        """
        attempt = 0
        while True:
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                if attempt >= self._net_retries or classify(exc)[0] != "network":
                    raise
                log.info("iCloud request failed (%s); retrying", type(exc).__name__)
            end = time.monotonic() + self._retry_base * (2 ** attempt)
            attempt += 1
            with self._cond:
                while gen == self._gen and not self._stop:
                    left = end - time.monotonic()
                    if left <= 0:
                        break
                    self._cond.wait(left)
            self._current(gen)

    def _expire_pending(self):
        self._drop_pending()
        message = "The verification code expired. Sign in again."
        if self._api is not None:
            self._sign_in_failed(message)
            return
        self._state = "reauth_required" if self._apple_id else "disconnected"
        self._message = message

    @staticmethod
    def _close_api(api):
        try:
            api.session.close()
        except Exception:
            pass

    def _handle_failure(self, gen, job, exc):
        kind, message = classify(exc)
        with self._cond:
            if gen != self._gen:
                return
            if job in ("login", "verify"):
                self._drop_pending()
                if kind == "auth" and job == "login":
                    message = "Apple did not accept that Apple ID or password."
                elif kind == "auth":
                    message = "Apple did not accept the verification. Sign in again."
                elif kind in ("network", "rate"):
                    message = "Couldn't reach Apple to sign in. Check the internet connection and try again."
                self._sign_in_failed(message)
            elif kind == "auth":
                # The session expired mid-sync. Keep serving the manifest and
                # try the stored password once (if allowed), else ask the owner.
                self._api = None
                if job == "refresh" and self._can_auto_sign_in():
                    self._state, self._message = "connecting", "Reconnecting to iCloud…"
                    self._jobs.append(("reauth", self._gen))
                    self._cond.notify_all()
                else:
                    self._state, self._message = "reauth_required", message
            elif kind in ("network", "rate"):
                delay = self._retry_delay
                retry_after = getattr(exc, "retry_after", None)
                if isinstance(retry_after, (int, float)) and retry_after > delay:
                    delay = retry_after
                self._retry_delay = min(self._retry_delay * 2, max(self._interval, MIN_RETRY_DELAY))
                if job in ("resume", "reauth"):
                    self._api = None
                    self._state = "connecting"  # the worker re-runs "resume" when due
                self._message = message + " Retrying automatically."
                self._schedule(delay)
            else:
                self._state, self._message = "error", message
                if self._api is not None:
                    self._schedule(self._interval)

    # -- jobs (worker thread only) -----------------------------------------
    def _do_login(self, gen, username, password, policy):
        self._sign_in(gen, username, password, policy)

    def _sign_in(self, gen, username, password, policy):
        """Password sign-in; ends connected, awaiting a code, or raising."""
        staging = self._new_staging_dir()
        try:
            api = self._factory(username, password, staging)
        except BaseException:
            self._remove_dir(staging)
            raise
        try:
            self._retrying(gen, api.authenticate, force_refresh=True)
            self._current(gen)
            if api.requires_2fa:
                if api.security_key_names:
                    raise SecurityKeyOnly()
                try:
                    api.request_2fa_code()
                except Exception as exc:
                    if classify(exc)[0] in ("network", "rate"):
                        raise
                    # Apple usually pushes a code on sign-in anyway; let the
                    # owner enter it rather than failing the whole login.
                    log.info("iCloud 2FA code request failed (%s)", type(exc).__name__)
                method = getattr(api, "two_factor_delivery_method", "unknown")
                if method == "sms":
                    message = api.two_factor_delivery_notice or "Enter the 6-digit code Apple sent by text message."
                else:
                    message = "Enter the 6-digit code shown on your trusted Apple device."
                self._await_code(gen, api, staging, "2fa", None, username, message, policy, password)
            elif api.requires_2sa:
                devices = api.trusted_devices or []
                if not devices or not api.send_verification_code(devices[0]):
                    raise NoTrustedDevice()
                self._await_code(gen, api, staging, "2sa", devices[0], username,
                                 "Enter the 6-digit code Apple sent to your trusted device.", policy, password)
            else:
                self._finish_connect(gen, api, staging, username, policy, password)
        except BaseException:
            with self._cond:
                if (self._pending is None or self._pending["api"] is not api) \
                        and self._api is not api:
                    self._close_api(api)
                    self._remove_dir(staging)
            raise

    def _await_code(self, gen, api, staging, kind, device, username, message, policy, password):
        with self._cond:
            if gen != self._gen:
                raise _Abort()
            self._pending = {"api": api, "dir": staging, "kind": kind, "device": device, "user": username,
                             "expires": self._clock() + CODE_TTL, "tries": 0, "policy": policy,
                             # kept in memory only until the code is accepted, and only to save it
                             "password": password if policy == _SAVE else None}
            self._state, self._message = "needs_code", message
            self._cond.notify_all()

    def _do_verify(self, gen, code):
        with self._cond:
            pending = self._pending
        if pending is None:
            raise _Abort()
        api = pending["api"]
        if pending["kind"] == "2fa":
            ok = self._retrying(gen, api.validate_2fa_code, code)
        else:
            ok = self._retrying(gen, api.validate_verification_code, pending["device"], code)
        self._current(gen)
        if not ok:
            with self._cond:
                if gen != self._gen:
                    raise _Abort()
                pending["tries"] += 1
                if pending["tries"] >= MAX_CODE_ATTEMPTS:
                    self._drop_pending()
                    self._sign_in_failed("Too many incorrect codes. Sign in again.")
                else:
                    self._state, self._message = "needs_code", \
                        "Apple did not accept that code. Check it and try again."
            return
        if not api.is_trusted_session:
            self._retrying(gen, api.trust_session)
        with self._cond:
            if gen != self._gen:
                raise _Abort()
            self._pending = None  # its api/dir now belong to _finish_connect
        try:
            self._finish_connect(gen, api, pending["dir"], pending["user"], pending["policy"],
                                 pending["password"])
        except BaseException:
            with self._cond:
                if self._api is not api:
                    self._close_api(api)
                    self._remove_dir(pending["dir"])
            raise

    def _finish_connect(self, gen, api, session_dir, username, policy, password):
        """Adopt a verified sign-in living in ``session_dir``.

        Re-open it from disk without the password, which proves it is
        resumable and drops the password from memory; record it as the
        account's session; then apply the password-store policy.
        """
        resumable = False
        try:
            fresh = self._factory(username, None, session_dir)
            fresh.authenticate()
            if not (fresh.requires_2fa or fresh.requires_2sa):
                self._close_api(api)
                api, resumable = fresh, True
            else:
                self._close_api(fresh)
        except Exception as exc:
            log.info("iCloud session re-open check failed (%s)", type(exc).__name__)
        with self._cond:
            if gen != self._gen:
                self._close_api(api)
                self._remove_dir(session_dir)
                raise _Abort()
            switched = self._apple_id is not None and not self._same_account(username)
            fresh_account = switched or self._apple_id is None
            if fresh_account:
                self._selected = []
                self._manifest = _empty_manifest()
                self._covers = {}
                self._snapshot = None
            previous = self._api
            self._apple_id = username
            self._api = api
            self._session_name = os.path.basename(session_dir)
            self._retry_delay = MIN_RETRY_DELAY
            if policy != _KEEP:
                self._auto_used = False  # the owner signed in by hand
            self._save_account()
            self._state = "connected"
            self._message = "Connected to iCloud. Loading albums…" if resumable else \
                "Connected, but Apple did not trust this session; you may need to sign in again after a restart."
            self._schedule(0)
        if previous is not None and previous is not api:
            self._close_api(previous)
        # Store mutations happen only on this (serial) worker, so a disconnect
        # or new sign-in queued after this point always applies after it.
        if switched or policy == _CLEAR:
            self._store_call("clear")
        if policy == _SAVE and password:
            self._store_call("save", username, password)
        password = None
        keep = self._session_name
        for name in os.listdir(self.session_root):
            if name != keep:
                self._remove_dir(os.path.join(self.session_root, name))
        if fresh_account:
            # Covers of an earlier account (or a stale state dir) never carry over.
            self._purge_covers(set())
            try:
                os.unlink(self.covers_path)
            except OSError:
                pass
        if switched:
            self._purge_cache(set())
            try:
                os.unlink(self.manifest_path)
            except OSError:
                pass

    def _do_resume(self, gen):
        with self._cond:
            apple_id = self._apple_id
        if not apple_id:
            return
        api = self._factory(apple_id, None, self._session_dir(apple_id))
        try:
            self._retrying(gen, api.authenticate)
        except Exception as exc:
            self._close_api(api)
            if classify(exc)[0] != "auth":  # includes "No password set": the saved session is gone
                raise
            api = None
        if api is not None and (api.requires_2fa or api.requires_2sa):
            self._close_api(api)
            api = None
        if api is None:
            self._reauth(gen, apple_id)
            return
        with self._cond:
            if gen != self._gen:
                self._close_api(api)
                raise _Abort()
            self._api = api
            self._retry_delay = MIN_RETRY_DELAY
            self._state, self._message = "connected", "Connected to iCloud."
            self._schedule(0)

    def _do_reauth(self, gen):
        with self._cond:
            apple_id = self._apple_id
        if apple_id:
            self._reauth(gen, apple_id)

    def _reauth(self, gen, apple_id):
        """The saved session is gone: try the stored password once, else ask."""
        with self._cond:
            if gen != self._gen:
                raise _Abort()
            allowed = self._can_auto_sign_in()
        password = self._stored_password(apple_id) if allowed else None
        if password is None:
            self._set(gen, "reauth_required", MSG_EXPIRED)
            return
        self._set(gen, "connecting", "Reconnecting to iCloud with the saved password…")
        try:
            self._sign_in(gen, apple_id, password, _KEEP)
        except Exception as exc:
            kind = classify(exc)[0]
            if kind in ("network", "rate"):
                raise  # not a verdict on the password; retried later
            with self._cond:
                if gen != self._gen:
                    raise _Abort()
                self._set_auto_used(True)
            if kind == "auth":
                # Apple rejected the stored password: forget it so it is never
                # tried again, and keep serving the cached photos.
                self._store_call("clear")
                self._set(gen, "reauth_required", MSG_STORED_REJECTED)
                return
            raise
        finally:
            password = None
        # Signed in, or a real 2FA challenge is now pending: either way, don't
        # try again automatically until a refresh succeeds.
        with self._cond:
            if gen != self._gen:
                raise _Abort()
            self._set_auto_used(True)

    def _do_disconnect(self, gen, old_api):
        if old_api is not None:
            try:
                old_api.logout()
            except Exception as exc:
                log.info("iCloud remote logout not confirmed (%s)", type(exc).__name__)
            self._close_api(old_api)
        # Runs before any login queued after the disconnect (jobs are serial).
        self._store_call("clear")
        shutil.rmtree(self.session_root, ignore_errors=True)
        _private_dir(self.session_root)
        for path in (self.manifest_path, self.account_path, self.covers_path):
            try:
                os.unlink(path)
            except OSError:
                pass
        self._purge_cache(set())
        self._purge_covers(set())

    def _do_release(self, gen, old_api, session_dir):
        self._close_api(old_api)
        self._remove_dir(session_dir)

    @staticmethod
    def _leading_assets(album):
        # Fetch small pages first. A few leading items may be movies.
        for index in range(4):
            try:
                asset = album.photo(index)
            except (StopIteration, IndexError, KeyError):
                break
            yield asset

    def _selected_assets(self, selected, by_id, old):
        albums = [(aid, by_id[aid][0]) for aid in selected if aid in by_id]
        for bootstrap in (True, False):
            streams = deque()
            for aid, album in albums:
                if bootstrap and old["members"].get(aid):
                    continue
                stream = self._leading_assets(album) if bootstrap else iter(album.photos)
                streams.append((aid, stream))
            while streams:
                aid, stream = streams.popleft()
                try:
                    asset = next(stream)
                except StopIteration:
                    continue
                yield aid, asset
                streams.append((aid, stream))

    def _do_refresh(self, gen):
        with self._cond:
            api = self._api
            old = self._manifest
            selected = list(self._selected)
        if api is None:
            return
        libraries = self._retrying(gen, lambda: api.photos.libraries)
        listing, by_id = [], {}
        for source in ("root", "shared"):
            if source not in libraries:
                continue
            shared = source == "shared"
            for album in self._retrying(gen, libraries[source].refresh_albums):
                if not shared and not self._album_filter(album):
                    continue
                aid = album_id_for(album.id, shared)
                if aid in by_id:
                    continue
                try:
                    name = album.fullname
                except Exception:
                    name = album.name
                by_id[aid] = (album, shared)
                listing.append({"id": aid, "name": name})
        self._current(gen)

        # Interleave albums so even a large first album cannot consume the whole
        # cache before other selected albums contribute to playback.
        members = {aid: {} for aid in selected if aid in by_id}
        log.info("iCloud sync: %d selected albums available", len(members))
        photos = {}
        published = {aid: set(ids) for aid, ids in old["members"].items()}
        additions = used = skipped = 0
        for aid, asset in self._selected_assets(selected, by_id, old):
            with self._cond:
                self._current(gen)
                if selected != self._selected:
                    return  # set_selected scheduled the new rotation
            pid = photo_id_for(asset.id, by_id[aid][1])
            if pid in members[aid]:
                continue
            if pid not in photos:
                if len(photos) >= self._max_photos:
                    skipped += 1
                    continue
                try:
                    if asset.item_type != "image":
                        continue
                    meta = self._ensure_cached(gen, asset, pid, old["photos"].get(pid), self._cache_max - used)
                except _Abort:
                    raise
                except Exception as exc:
                    if classify(exc)[0] in ("auth", "network", "rate"):
                        raise
                    log.info("skipping one iCloud photo (%s)", type(exc).__name__)
                    continue
                if meta is None:
                    skipped += 1
                    continue
                photos[pid] = meta
                used += meta["bytes"]
            members[aid][pid] = None

            # Publish additions immediately. Keep existing memberships until a
            # completed listing can authoritatively reconcile removals.
            known = published.setdefault(aid, set())
            if pid not in known:
                with self._cond:
                    self._current(gen)
                    if selected != self._selected:
                        return
                    self._manifest["photos"][pid] = photos[pid]
                    self._manifest["members"].setdefault(aid, []).append(pid)
                    self._snapshot = None
                    additions += 1
                    if not known or additions % 32 == 0:
                        _write_json(self.manifest_path, dict(self._manifest, version=SCHEMA_VERSION))
                    known.add(pid)

        members = {aid: list(ids) for aid, ids in members.items()}
        manifest = {"albums": listing, "members": members, "photos": photos,
                    "refreshedAt": _now_iso(self._clock), "skipped": skipped}
        with self._cond:
            if gen != self._gen:
                raise _Abort()
            if selected != self._selected:
                return
            _write_json(self.manifest_path, dict(manifest, version=SCHEMA_VERSION))
            self._manifest = manifest
            self._snapshot = None
            self._retry_delay = MIN_RETRY_DELAY
            self._set_auto_used(False)  # the session works again: re-arm one automatic attempt
            self._state = "connected"
            count = len(photos)
            if not selected:
                self._message = "Connected. Choose albums to show."
            else:
                self._message = "Connected. %d photo%s ready." % (count, "" if count == 1 else "s")
                if skipped:
                    self._message += " %d not stored (limit reached or not displayable)." % skipped
            self._schedule(self._interval)
            self._purge_cache({m["file"] for m in photos.values()})
            self._listed = (api, by_id)
            listed_ids = [a["id"] for a in listing]
            self._covers = {aid: c for aid, c in self._covers.items() if aid in by_id}
            self._save_covers()
            self._purge_covers({c["file"] for c in self._covers.values() if c["file"]})
        log.info("iCloud refresh: %d albums listed, %d selected, %d photos cached",
                 len(listing), len(selected), len(photos))
        self._cover_pass(gen, api, by_id, listed_ids)

    # -- album covers (worker thread only) ---------------------------------
    def _do_covers(self, gen):
        with self._cond:
            self._covers_queued = False
            listed = self._listed
            if listed is None or listed[0] is not self._api or self._api is None:
                return
            order = [a["id"] for a in self._manifest["albums"] if a["id"] in listed[1]]
        self._cover_pass(gen, listed[0], listed[1], order)

    def _cover_due(self, entry, tag, now):
        if entry is None:
            return True
        if tag and entry["tag"] and tag != entry["tag"]:
            return True
        return now - entry["checked"] >= (COVER_RECHECK if entry["file"] else COVER_RETRY)

    def _cover_pass(self, gen, api, by_id, order):
        """Fetch missing or stale covers for listed albums, in listing order.

        Per-album failures are recorded and retried later; a network, auth or
        rate-limit error ends the pass quietly (the next refresh deals with
        it). The pass stops early when a refresh becomes due, so covers never
        delay syncing a new selection (each refresh ends with a cover pass).
        Cover problems never change the provider's state.
        """
        fetched = 0
        try:
            for aid in order:
                self._current(gen)
                album, _shared = by_id[aid]
                tag = _album_tag(album)
                with self._cond:
                    now = self._clock()
                    if self._next_refresh is not None and self._next_refresh <= now:
                        break  # a refresh is due (e.g. new selection): it runs first, then resumes covers
                    entry = self._covers.get(aid)
                    if not self._cover_due(entry, tag, now):
                        continue
                    used = sum(c["bytes"] for k, c in self._covers.items() if k != aid and c["file"])
                try:
                    result = self._fetch_cover(gen, album, aid, entry, self._cover_max - used)
                except _Abort:
                    raise
                except Exception as exc:
                    kind = classify(exc)[0]
                    log.info("iCloud album cover not fetched (%s)", type(exc).__name__)
                    if kind in ("network", "auth", "rate"):
                        with self._cond:
                            self._covers_paused_until = self._clock() + MIN_RETRY_DELAY
                        break
                    # Keep a cover we already have; otherwise retry this album later.
                    result = {k: entry[k] for k in ("file", "bytes", "fp")} \
                        if entry and entry["file"] else {"file": None, "bytes": 0, "fp": ""}
                with self._cond:
                    if gen != self._gen or self._api is not api:
                        raise _Abort()
                    self._covers[aid] = dict(result, tag=tag, checked=self._clock())
                    fetched += 1
        except _Abort:
            return
        finally:
            with self._cond:
                if fetched and gen == self._gen:
                    self._save_covers()
        if fetched:
            log.info("iCloud album covers: %d checked", fetched)

    def _fetch_cover(self, gen, album, aid, entry, budget):
        """Return {"file", "bytes", "fp"} for album's cover (file None if none)."""
        name = aid[len(ID_PREFIX):] + ".jpg"
        path = os.path.join(self.covers_dir, name)
        for index in range(COVER_CANDIDATES):
            try:
                asset = self._retrying(gen, album.photo, index)
            except (StopIteration, IndexError, KeyError):
                break  # fewer items than candidates (or an empty album)
            self._current(gen)
            try:
                kind = asset.item_type
                resources = asset.resources or {}
            except Exception as exc:
                log.info("skipping one iCloud cover candidate (%s)", type(exc).__name__)
                continue
            for version in COVER_VERSIONS.get(kind, ()):
                res = resources.get(version)
                if res is None or not getattr(res, "url", None):
                    continue
                declared = getattr(res, "size", None)
                if isinstance(declared, int) and (declared > MAX_COVER_BYTES or declared > budget):
                    continue
                fp = "%s:%s:%s" % (_hid("cover-asset", asset.id), version,
                                   getattr(res, "checksum", None) or "")
                if entry and entry["file"] == name and entry["fp"] == fp:
                    try:
                        size = os.path.getsize(path)
                    except OSError:
                        size = None
                    if size is not None and size <= budget:
                        return {"file": name, "bytes": size, "fp": fp}
                data = self._retrying(gen, asset.download, version)
                if not data or len(data) > MAX_COVER_BYTES or len(data) > budget:
                    continue
                info = image_info(data)
                if info is None or info[0] != "image/jpeg":
                    continue
                self._current(gen)
                _atomic_write(path, data)
                return {"file": name, "bytes": len(data), "fp": fp}
        if entry and entry["file"]:
            try:
                os.unlink(path)
            except OSError:
                pass
        return {"file": None, "bytes": 0, "fp": ""}

    def _save_covers(self):
        """Persist the cover index (lock held)."""
        try:
            _write_json(self.covers_path, {"version": SCHEMA_VERSION, "covers": self._covers})
        except OSError as exc:
            log.warning("could not save the iCloud cover index (%s)", type(exc).__name__)

    def _purge_covers(self, keep):
        try:
            names = os.listdir(self.covers_dir)
        except OSError:
            return
        for name in names:
            if name not in keep:
                try:
                    os.unlink(os.path.join(self.covers_dir, name))
                except OSError:
                    pass

    def _ensure_cached(self, gen, asset, pid, old, budget):
        """Return manifest metadata for a cached, displayable rendition of asset."""
        resources = asset.resources or {}
        res, version = None, None
        for v in PREVIEW_VERSIONS:
            r = resources.get(v)
            if r is None or not getattr(r, "url", None):
                continue
            if v == "original" and getattr(r, "type", None) not in ("public.jpeg", "public.png"):
                continue
            res, version = r, v
            break
        if res is None:
            return None
        fp = "%s:%s:%s" % (version, getattr(res, "checksum", None) or "", getattr(res, "size", None) or "")
        taken, place = _taken_at(asset).isoformat(), _place(asset)
        if old and old.get("fp") == fp:
            path = os.path.join(self.cache_dir, old["file"])
            try:
                size = os.path.getsize(path)
            except OSError:
                size = None
            if size is not None:
                if size > budget:
                    return None
                return dict(old, takenAt=taken, bytes=size, **place)
        declared = getattr(res, "size", None)
        if isinstance(declared, int) and (declared > MAX_FILE_BYTES or declared > budget):
            return None
        data = self._retrying(gen, asset.download, version)
        if not data or len(data) > MAX_FILE_BYTES or len(data) > budget:
            return None
        info = image_info(data)
        if info is None:
            return None
        ctype, ext, width, height = info
        name = "%s.%s" % (pid[len(ID_PREFIX):], ext)
        _atomic_write(os.path.join(self.cache_dir, name), data)
        return dict(place, file=name, type=ctype, width=width, height=height,
                    takenAt=taken, bytes=len(data), fp=fp)

    def _purge_cache(self, keep):
        try:
            names = os.listdir(self.cache_dir)
        except OSError:
            return
        for name in names:
            if name not in keep:
                try:
                    os.unlink(os.path.join(self.cache_dir, name))
                except OSError:
                    pass
