"""Photo catalogs: the fixture baseline plus provider (iCloud) imports.

A catalog lists albums (with their member photo ids) and photo metadata. Image
files are resolved strictly inside the catalog's (or provider's) directory;
request paths never reach the filesystem.

Fixture catalogs are loaded strictly (any error is fatal). Provider catalogs are
imported leniently (bad entries are skipped and counted) and namespaced: album
ids get an "icloud:"-style prefix and photo ids become opaque hashes, so they
never collide with fixture ids and never expose upstream asset ids in URLs.
"""
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone

from .provider_files import image_info

log = logging.getLogger(__name__)

PHOTO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".webp": "image/webp", ".gif": "image/gif"}
PORTRAIT_RATIO = 1.05  # height must exceed width by 5% to count as portrait

US_STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA",
    "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS",
    "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH",
    "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN",
    "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY", "District of Columbia": "DC",
}


class CatalogError(Exception):
    pass


class Photo(object):
    __slots__ = ("id", "path", "content_type", "width", "height", "taken_at",
                 "city", "state", "country", "source")

    def __init__(self, id, path, content_type, width, height, taken_at, city, state, country,
                 source="fixture"):
        self.id = id
        self.path = path
        self.content_type = content_type
        self.width = width
        self.height = height
        self.taken_at = taken_at
        self.city = city
        self.state = state
        self.country = country
        self.source = source  # "fixture" or a provider name such as "icloud"

    @property
    def is_portrait(self):
        return self.height > self.width * PORTRAIT_RATIO

    @property
    def place(self):
        """Caption place, e.g. 'Kyoto, Japan' or 'Portland, OR'; None if unknown."""
        usa = (self.country or "").startswith("United States")
        if self.city:
            region = (US_STATES.get(self.state, self.state) or "USA") if usa else (self.country or self.state)
            return "%s, %s" % (self.city, region) if region else self.city
        if usa:
            return self.state or "USA"
        parts = [p for p in (self.state, self.country) if p]
        return ", ".join(parts) or None

    @property
    def date_label(self):
        """ISO capture date in the photo's own local time, e.g. '2024-04-02'."""
        return self.taken_at.date().isoformat() if self.taken_at else None

    def is_readable(self):
        try:
            return os.path.isfile(self.path) and os.access(self.path, os.R_OK)
        except OSError:
            return False


def _starter_captions(directory):
    """Optional captions.json maps exact starter filenames to local capture times and places."""
    path = os.path.join(directory, "captions.json")
    if os.path.islink(path) or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as stream:
            captions = json.loads(stream.read(1024 * 1024))
        return captions if isinstance(captions, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def starter_photos(directory, requested_id=None):
    """Small, unlisted rotation. Re-scan on demand so provisioning needs no restart."""
    photos = {}
    if os.path.islink(directory):
        return photos
    captions = _starter_captions(directory)
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.startswith(".") or not entry.name.lower().endswith((".jpg", ".jpeg", ".png")):
                    continue
                pid = provider_photo_id("starter", entry.name)
                if requested_id is not None and pid != requested_id:
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    with open(entry.path, "rb") as stream:
                        info = image_info(stream.read(256 * 1024))
                except OSError:
                    continue
                if info:
                    mime, _, width, height = info
                    caption = captions.get(entry.name)
                    if not isinstance(caption, dict):
                        caption = {}
                    photos[pid] = Photo(pid, entry.path, mime, width, height,
                                        _lenient_time(caption.get("takenAt")),
                                        _opt_str(caption.get("city")), _opt_str(caption.get("state")),
                                        _opt_str(caption.get("country")), source="starter")
    except OSError:
        pass  # An unprovisioned frame has no starter directory.
    return photos


class Album(object):
    __slots__ = ("id", "name", "photo_ids")

    def __init__(self, id, name, photo_ids):
        self.id = id
        self.name = name
        self.photo_ids = photo_ids


def _parse_time(value, photo_id):
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise CatalogError("photo %r has invalid takenAt %r" % (photo_id, value))
    if t.tzinfo is None:
        raise CatalogError("photo %r takenAt must include a UTC offset" % photo_id)
    return t


def _opt_str(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _within(root, path):
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:  # different drives / mix of absolute and relative
        return False


def provider_photo_id(prefix, raw_id):
    """Opaque, stable, URL-safe photo id for an upstream asset id."""
    digest = hashlib.sha256(("%s\x00%s" % (prefix, raw_id)).encode("utf-8")).hexdigest()
    return "%s-%s" % (prefix, digest[:40])


def provider_album_id(prefix, raw_id):
    raw_id = str(raw_id)
    return raw_id if raw_id.startswith(prefix + ":") else "%s:%s" % (prefix, raw_id)


def _get(obj, *names):
    """Read the first present attribute/key of a dict-or-object entry."""
    for name in names:
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        elif hasattr(obj, name):
            return getattr(obj, name)
    return None


def _lenient_time(value):
    if isinstance(value, datetime):
        t = value
    else:
        try:
            t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t


def _pos_int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class Catalog(object):
    def __init__(self, albums, photos):
        self.albums = albums                      # ordered list of Album
        self.albums_by_id = {a.id: a for a in albums}
        self.photos = photos                      # dict id -> Photo

    @classmethod
    def empty(cls):
        return cls([], {})

    @classmethod
    def merge(cls, *catalogs):
        albums, photos = [], {}
        for cat in catalogs:
            if cat is None:
                continue
            taken = {a.id for a in albums}
            albums.extend(a for a in cat.albums if a.id not in taken)
            for pid, p in cat.photos.items():
                photos.setdefault(pid, p)
        return cls(albums, photos)

    @classmethod
    def from_provider(cls, source, root, prefix="icloud"):
        """Import a provider catalog, confining every file to `root`.

        `source` is a fixture-format dict ({albums: [{id, name, photoIds}],
        photos: [{id, file|path, width, height, takenAt, city, state, country}],
        optional root}) or a Catalog-like object with `albums` (list) and
        `photos` (dict or list). Relative files resolve against the document's
        root (itself inside `root`) or `root`. Invalid entries are skipped.
        """
        root = os.path.realpath(root)
        base = root
        if isinstance(source, dict):
            raw_albums, raw_photos = source.get("albums") or [], source.get("photos") or []
            doc_root = source.get("root")
            if isinstance(doc_root, str) and doc_root:
                candidate = os.path.realpath(os.path.join(root, doc_root))
                if _within(root, candidate):
                    base = candidate
                else:
                    log.warning("%s catalog root is outside its state directory; ignoring catalog", prefix)
                    return cls.empty()
        else:
            raw_albums = list(getattr(source, "albums", None) or [])
            raw_photos = getattr(source, "photos", None) or []
        if isinstance(raw_photos, dict):
            raw_photos = list(raw_photos.values())

        photos, id_map, skipped = {}, {}, 0
        for raw in raw_photos:
            rid = _get(raw, "id")
            rel = _get(raw, "file", "path")
            taken = _lenient_time(_get(raw, "takenAt", "taken_at"))
            if not isinstance(rid, str) or not rid or not isinstance(rel, str) or not rel or taken is None:
                skipped += 1
                continue
            full = os.path.realpath(os.path.join(base, rel))
            ctype = IMAGE_TYPES.get(os.path.splitext(full)[1].lower())
            if not _within(root, full) or ctype is None:
                skipped += 1
                continue
            pid = provider_photo_id(prefix, rid)
            if pid in photos:
                continue
            width, height = _pos_int(_get(raw, "width")), _pos_int(_get(raw, "height"))
            if width is None or height is None:
                width = height = 1  # unknown shape: treat as landscape, never paired
            id_map[rid] = pid
            photos[pid] = Photo(pid, full, ctype, width, height, taken,
                                _opt_str(_get(raw, "city")), _opt_str(_get(raw, "state")),
                                _opt_str(_get(raw, "country")), source=prefix)

        albums, seen = [], set()
        for raw in raw_albums:
            rid, name = _get(raw, "id"), _get(raw, "name")
            if not isinstance(rid, str) or not rid:
                continue
            aid = provider_album_id(prefix, rid)
            if aid in seen:
                continue
            seen.add(aid)
            members = []
            for member in _get(raw, "photoIds", "photo_ids") or []:
                pid = id_map.get(member)
                if pid is None and isinstance(member, str) and member in photos:
                    pid = member  # already-namespaced id
                if pid is not None and pid not in members:
                    members.append(pid)
            albums.append(Album(aid, name if isinstance(name, str) and name else aid, members))
        if skipped:
            log.warning("skipped %d %s catalog entries that were invalid or outside the cache", skipped, prefix)
        return cls(albums, photos)

    @classmethod
    def load(cls, path):
        root = os.path.realpath(os.path.dirname(os.path.abspath(path)))
        try:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError) as exc:
            raise CatalogError("cannot read catalog %s: %s" % (path, exc))

        photos = {}
        for raw in doc.get("photos", []):
            pid = raw.get("id")
            if not isinstance(pid, str) or not PHOTO_ID_RE.match(pid):
                raise CatalogError("invalid photo id %r" % (pid,))
            if pid in photos:
                raise CatalogError("duplicate photo id %r" % pid)
            rel = raw.get("file")
            if not isinstance(rel, str) or os.path.isabs(rel):
                raise CatalogError("photo %r needs a relative file path" % pid)
            full = os.path.realpath(os.path.join(root, rel))
            if os.path.commonpath([root, full]) != root:
                raise CatalogError("photo %r file escapes the catalog directory" % pid)
            ctype = IMAGE_TYPES.get(os.path.splitext(full)[1].lower())
            if ctype is None:
                raise CatalogError("photo %r has unsupported file type" % pid)
            width, height = raw.get("width"), raw.get("height")
            if not (isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0):
                raise CatalogError("photo %r needs positive integer width/height" % pid)
            photos[pid] = Photo(pid, full, ctype, width, height,
                                _parse_time(raw.get("takenAt"), pid),
                                _opt_str(raw.get("city")), _opt_str(raw.get("state")),
                                _opt_str(raw.get("country")))

        albums, seen = [], set()
        for raw in doc.get("albums", []):
            aid, name = raw.get("id"), raw.get("name")
            if not isinstance(aid, str) or not aid or aid in seen:
                raise CatalogError("invalid or duplicate album id %r" % (aid,))
            if not isinstance(name, str):
                raise CatalogError("album %r needs a name" % aid)
            seen.add(aid)
            members = []
            for pid in raw.get("photoIds", []):
                if pid not in photos:
                    raise CatalogError("album %r references unknown photo %r" % (aid, pid))
                if pid not in members:
                    members.append(pid)
            albums.append(Album(aid, name, members))

        catalog = cls(albums, photos)
        for p in photos.values():
            if not p.is_readable():
                log.warning("fixture photo %s is missing or unreadable: %s", p.id, p.path)
        return catalog
