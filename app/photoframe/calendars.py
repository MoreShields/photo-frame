"""Private read-only calendar subscriptions, refreshed independently of the display."""
import http.client
import ipaddress
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import urljoin, urlsplit, urlunsplit

from .provider_files import read_json, write_json


class CalendarError(ValueError):
    pass


def feed_url(value):
    if not isinstance(value, str) or len(value) > 4096 or not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise CalendarError("Enter a calendar subscription link.")
    try:
        u = urlsplit(value)
        if (u.scheme not in ("https", "webcal") or not u.hostname or u.username is not None
                or "\\" in value or u.fragment or u.port not in (None, 443)):
            raise ValueError
    except ValueError:
        raise CalendarError("Use an https:// or webcal:// subscription link.") from None
    return urlunsplit(("https", u.netloc, u.path or "/", u.query, ""))


def download(url):
    # Connect to the validated address, retaining the original hostname for TLS.
    for _ in range(4):
        u = urlsplit(feed_url(url))
        addresses = socket.getaddrinfo(u.hostname, 443, type=socket.SOCK_STREAM)
        ips = [ipaddress.ip_address(row[4][0]) for row in addresses]
        if not ips or any(not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None) for ip in ips):
            raise CalendarError("Use a publicly reachable calendar feed.")
        conn = http.client.HTTPSConnection(u.hostname, timeout=8)
        conn._create_connection = lambda addr, timeout, source: socket.create_connection((str(ips[0]), 443), timeout, source)
        try:
            conn.request("GET", urlunsplit(("", "", u.path, u.query, "")), headers={"Accept": "text/calendar"})
            resp = conn.getresponse()
            if resp.status in (301, 302, 303, 307, 308) and resp.getheader("Location"):
                url = urljoin(url, resp.getheader("Location"))
                continue
            if resp.status != 200:
                raise CalendarError("The provider could not open this calendar. Check the sharing link.")
            data = resp.read((4 << 20) + 1)
            if len(data) > 4 << 20:
                raise CalendarError("This calendar feed exceeds 4 MiB.")
            return data
        finally:
            conn.close()
    raise CalendarError("The calendar link redirects too many times.")


def load_feed(url, zone):
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    request = json.dumps({"url": url, "zone": zone}).encode()
    try:
        result = subprocess.run([sys.executable, "-m", "photoframe.calendar_parser"], input=request, cwd=app_dir,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25, check=True)
        feed = json.loads(result.stdout)
        if "error" in feed:
            raise CalendarError(feed["error"])
        return feed
    except (OSError, http.client.HTTPException, subprocess.SubprocessError, UnicodeError):
        raise CalendarError("Couldn’t read the calendar. Check the subscription link and try again.") from None


class Calendars:
    def __init__(self, state_dir, timezone, loader=load_feed):
        self.path = os.path.join(state_dir, "calendars.json")
        self.feeds = (read_json(self.path) or {}).get("feeds", [])
        self.timezone = timezone
        self.loader = loader
        self.lock = threading.Lock()
        self.stop = threading.Event()

    def listing(self):
        with self.lock:
            return [dict(id=f["id"], name=f["name"]) for f in self.feeds]

    def events(self):
        colors = ("#4f8ef7", "#e86a92", "#f2a541", "#4cc38a")
        with self.lock:
            return [dict(event, color=colors[i % len(colors)]) for i, f in enumerate(self.feeds) for event in f["events"]]

    def save(self, feeds):
        write_json(self.path, {"feeds": feeds})
        self.feeds = feeds

    def add(self, url):
        url = feed_url(url.strip() if isinstance(url, str) else url)
        zone = self.timezone()
        feed = self.loader(url, zone)
        with self.lock:
            if any(f["url"] == url for f in self.feeds):
                raise CalendarError("This calendar is already connected.")
            if len(self.feeds) >= 16:
                raise CalendarError("Remove a calendar before adding another.")
            self.save(self.feeds + [dict(feed, id=uuid.uuid4().hex, url=url, zone=zone,
                                         name=feed["name"] or urlsplit(url).hostname, updated=time.time())])

    def remove(self, feed_id):
        with self.lock:
            self.save([f for f in self.feeds if f["id"] != feed_id])

    def refresh(self):
        zone = self.timezone()
        with self.lock:
            pending = [f for f in self.feeds if f["zone"] != zone or time.time() - f["updated"] >= 900]
        for old in pending:
            if self.stop.is_set():
                return
            try:
                fresh = self.loader(old["url"], zone)
            except CalendarError:
                continue
            with self.lock:
                if old in self.feeds:
                    updated = dict(old, events=fresh["events"], name=fresh["name"] or old["name"],
                                   zone=zone, updated=time.time())
                    self.save([updated if f is old else f for f in self.feeds])

    def run(self):
        while not self.stop.is_set():
            self.refresh()
            self.stop.wait(60)
