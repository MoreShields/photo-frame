"""Persisted frame settings (JSON file in the state directory)."""
import json
import logging
import os
import tempfile
import threading

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python < 3.9
    ZoneInfo = None

log = logging.getLogger(__name__)

SETTINGS_FILE = "settings.json"
SCHEMA_VERSION = 1
MIN_INTERVAL, MAX_INTERVAL = 10, 300
MIN_MENU_HOLD, MAX_MENU_HOLD = 50, 600  # milliseconds
MAX_LOCATION_LEN = 120
MAX_TZ_LEN = 64

DEFAULTS = {
    "selectedAlbums": [],
    "intervalSeconds": 30,
    "showCaptions": True,
    "menuHoldMs": 160,
    "timeZone": "UTC",
    "location": None,
}
# The time zone follows the location, so the owner does not edit it.
EDITABLE = tuple(k for k in DEFAULTS if k != "timeZone")


class ValidationError(ValueError):
    pass


def _valid_time_zone(name):
    if not isinstance(name, str) or not name or len(name) > MAX_TZ_LEN:
        return False
    if ZoneInfo is None:
        return True
    try:
        ZoneInfo(name)
        return True
    except Exception:  # ZoneInfoNotFoundError, ValueError for malformed keys
        return False


def _clean_location(value):
    """Resolved household location: {name, zip, latitude, longitude, timeZone, countryCode} or None."""
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"name", "zip", "latitude", "longitude", "timeZone",
                                                     "countryCode"}:
        raise ValidationError("location must be a resolved place")
    zip_code = value["zip"]
    if not isinstance(zip_code, str) or len(zip_code) != 5 or not zip_code.isdigit() or not zip_code.isascii():
        raise ValidationError("location ZIP code is not valid")
    name, lat, lon = value["name"], value["latitude"], value["longitude"]
    if not isinstance(name, str) or not name or len(name) > MAX_LOCATION_LEN \
            or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValidationError("location name is not valid")
    for coord, limit in ((lat, 90), (lon, 180)):
        if isinstance(coord, bool) or not isinstance(coord, (int, float)) or not -limit <= coord <= limit:
            raise ValidationError("location coordinates are not valid")
    if not _valid_time_zone(value["timeZone"]):
        raise ValidationError("location time zone is not valid")
    code = value["countryCode"]
    if not isinstance(code, str) or not (code == "" or (len(code) == 2 and code.isalpha() and code.isascii())):
        raise ValidationError("location country code is not valid")
    return {"name": name, "zip": zip_code, "latitude": float(lat), "longitude": float(lon),
            "timeZone": value["timeZone"], "countryCode": code.upper()}


def _clean_interval(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value:
        raise ValidationError("intervalSeconds must be a number")
    if not MIN_INTERVAL <= value <= MAX_INTERVAL:
        raise ValidationError("intervalSeconds must be between %d and %d" % (MIN_INTERVAL, MAX_INTERVAL))
    return int(value) if float(value).is_integer() else float(value)


def _clean_menu_hold(value):
    """Press time, in milliseconds, before the dashboard opens the radial menu."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValidationError("menuHoldMs must be a whole number")
    if not MIN_MENU_HOLD <= value <= MAX_MENU_HOLD:
        raise ValidationError("menuHoldMs must be between %d and %d" % (MIN_MENU_HOLD, MAX_MENU_HOLD))
    return value


class SettingsStore(object):
    """Thread-safe settings persisted atomically to <state_dir>/settings.json.

    `known_album_ids` is a list, or a callable returning the albums that can be
    selected right now (fixture albums plus albums the connected provider has
    authorized). Stored selections whose id starts with one of
    `preserve_prefixes` survive even while that provider's albums are
    temporarily unavailable (offline, session expired, before first refresh),
    so a reconnect resumes the owner's choices.
    """

    def __init__(self, state_dir, known_album_ids, preserve_prefixes=()):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, SETTINGS_FILE)
        self._known_source = known_album_ids if callable(known_album_ids) else list(known_album_ids)
        self._preserve = tuple(preserve_prefixes)
        self._lock = threading.Lock()
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self._data = self._load()

    # -- persistence -------------------------------------------------------
    def _load(self):
        data = dict(DEFAULTS)
        try:
            with open(self.path, encoding="utf-8") as fh:
                stored = json.load(fh)
        except FileNotFoundError:
            return data
        except (OSError, ValueError) as exc:
            log.warning("ignoring unreadable settings file %s: %s", self.path, exc)
            return data
        if not isinstance(stored, dict):
            log.warning("ignoring malformed settings file %s", self.path)
            return data
        # Apply each stored field independently so one bad value does not
        # discard the rest of the owner's configuration.
        # Preserve the nearest supported timing for frames using the former 5–3600s range.
        interval = stored.get("intervalSeconds")
        if isinstance(interval, (int, float)) and 5 <= interval <= 3600:
            stored["intervalSeconds"] = max(MIN_INTERVAL, min(interval, MAX_INTERVAL))
        for key in DEFAULTS:
            if key not in stored:
                continue
            try:
                data.update(self._validate({key: stored[key]}, drop_unknown_albums=True))
            except ValidationError as exc:
                log.warning("ignoring stored %s: %s", key, exc)
        return data

    def _save(self, data):
        doc = dict(data, version=SCHEMA_VERSION)
        fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=self.state_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(doc, fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        try:  # make the rename durable across power loss
            dfd = os.open(self.state_dir, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass

    # -- validation --------------------------------------------------------
    def _known(self):
        src = self._known_source
        return list(src() if callable(src) else src)

    def _validate(self, patch, drop_unknown_albums=False):
        out = {}
        for key, value in patch.items():
            if key == "selectedAlbums":
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValidationError("selectedAlbums must be a list of album ids")
                known = self._known()
                known_set = set(known)
                unknown = [v for v in value if v not in known_set]
                if unknown and not drop_unknown_albums:
                    raise ValidationError("unknown album ids: %s" % ", ".join(sorted(set(unknown))))
                chosen = set(value)
                ordered = [a for a in known if a in chosen]  # catalog order, deduped
                if drop_unknown_albums:  # loading: keep provider ids not listed yet
                    for v in value:
                        if v not in known_set and v.startswith(self._preserve) and v not in ordered:
                            ordered.append(v)
                out[key] = ordered
            elif key == "intervalSeconds":
                out[key] = _clean_interval(value)
            elif key == "showCaptions":
                if not isinstance(value, bool):
                    raise ValidationError("showCaptions must be true or false")
                out[key] = value
            elif key == "menuHoldMs":
                out[key] = _clean_menu_hold(value)
            elif key == "timeZone":
                if not _valid_time_zone(value):
                    raise ValidationError("timeZone must be an IANA time zone such as America/Chicago")
                out[key] = value
            elif key == "location":
                out[key] = _clean_location(value)
                if out[key]:
                    out["timeZone"] = out[key]["timeZone"]
            else:
                raise ValidationError("unknown field: %s" % key)
        return out

    # -- public API --------------------------------------------------------
    def get(self):
        with self._lock:
            return json.loads(json.dumps(self._data))

    def drop_albums(self, predicate):
        """Remove selected album ids matching `predicate`; returns the new settings."""
        with self._lock:
            kept = [a for a in self._data["selectedAlbums"] if not predicate(a)]
            if kept != self._data["selectedAlbums"]:
                new = dict(self._data, selectedAlbums=kept)
                self._save(new)
                self._data = new
            return json.loads(json.dumps(self._data))

    def update(self, patch):
        """Validate and apply a partial update; returns the new settings."""
        if not isinstance(patch, dict):
            raise ValidationError("request body must be a JSON object")
        readonly = [k for k in patch if k not in EDITABLE]
        if readonly:
            raise ValidationError("fields are not editable: %s" % ", ".join(sorted(readonly)))
        clean = self._validate(patch)
        with self._lock:
            new = dict(self._data)
            new.update(clean)
            if clean:
                self._save(new)
                self._data = new
            return json.loads(json.dumps(self._data))
