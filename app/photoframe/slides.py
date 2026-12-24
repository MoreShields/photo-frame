"""Slide selection: weighted random draw over selected album entries plus
portrait pairing."""
import random
from datetime import timedelta

PAIR_WINDOWS = (timedelta(days=3), timedelta(days=14))
MIN_PAIR_GAP = timedelta(minutes=10)


def eligible_entries(catalog, selected_album_ids):
    """One (album_id, Photo) entry per selected-album membership.

    A photo in two selected albums yields two entries, so it has two chances
    to be drawn. Unreadable files are skipped.
    """
    entries = []
    for aid in selected_album_ids:
        album = catalog.albums_by_id.get(aid)
        if album is None:
            continue
        for pid in album.photo_ids:
            photo = catalog.photos[pid]
            if photo.is_readable():
                entries.append((aid, photo))
    return entries


def albums_with_photos(catalog, selected_album_ids):
    """Number of selected albums with at least one readable photo."""
    albums = (catalog.albums_by_id.get(aid) for aid in selected_album_ids)
    return sum(any(catalog.photos[pid].is_readable() for pid in album.photo_ids)
               for album in albums if album is not None)


def eligible_photo_ids(catalog, selected_album_ids):
    ids = set()
    for aid in selected_album_ids:
        album = catalog.albums_by_id.get(aid)
        if album is not None:
            ids.update(album.photo_ids)
    return ids


def _tier(a, b):
    if a.city and a.city == b.city and a.country == b.country:
        return 2
    if a.country and a.country == b.country:
        return 1
    return 0


def find_partner(photo, candidates):
    """Best portrait partner for `photo` from `candidates`, or None.

    Look within 3 days, then 14. Within a window prefer same city, then same
    country, then nearest capture time. Partners must be distinct photos taken
    at least 10 minutes apart. A photo with no capture time has no partner.
    """
    if photo.taken_at is None:
        return None
    pool = []
    for c in candidates:
        if c.id == photo.id or not c.is_portrait or c.taken_at is None:
            continue
        gap = abs(c.taken_at - photo.taken_at)
        if gap >= MIN_PAIR_GAP:
            pool.append((gap, c))
    for window in PAIR_WINDOWS:
        in_window = [(gap, c) for gap, c in pool if gap <= window]
        if in_window:
            in_window.sort(key=lambda item: (-_tier(photo, item[1]), item[0], item[1].id))
            return in_window[0][1]
    return None


def pick_slide(catalog, selected_album_ids, rng=random):
    """Return the list of Photos for the next slide (empty if none)."""
    entries = eligible_entries(catalog, selected_album_ids)
    if not entries:
        return []
    _, photo = rng.choice(entries)
    if not photo.is_portrait:
        return [photo]
    seen, candidates = set(), []
    for _, p in entries:
        if p.id not in seen:
            seen.add(p.id)
            candidates.append(p)
    partner = find_partner(photo, candidates)
    if partner is None:
        return [photo]
    return sorted([photo, partner], key=lambda p: p.taken_at)  # older on the left


def describe(photo, url_prefix="/media/"):
    return {"url": url_prefix + photo.id, "place": photo.place, "date": photo.date_label}
