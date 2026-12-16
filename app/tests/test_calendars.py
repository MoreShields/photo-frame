import json
import os
from datetime import date
from unittest.mock import patch
from zoneinfo import ZoneInfo

from helpers import TempDirTestCase
from photoframe.calendar_parser import parse
from photoframe.calendars import CalendarError, Calendars, download, feed_url

SAMPLE = b"""BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Frame Tests//EN
X-WR-CALNAME:Household
BEGIN:VEVENT
UID:fixture
DTSTAMP:20260101T000000Z
DTSTART:20260106T180000Z
DTEND:20260106T190000Z
RRULE:FREQ=WEEKLY;COUNT=3
EXDATE:20260113T180000Z
SUMMARY:Lunch
END:VEVENT
END:VCALENDAR
"""


class CalendarTests(TempDirTestCase):
    def test_recurrence_exclusion_and_household_timezone(self):
        feed = parse(SAMPLE, ZoneInfo("America/Los_Angeles"), date(2026, 1, 4))
        self.assertEqual(feed["name"], "Household")
        self.assertEqual([(e["date"], e["time"]) for e in feed["events"]],
                         [("2026-01-06", "10:00"), ("2026-01-20", "10:00")])

    def test_feed_covers_six_weeks_from_sunday(self):
        daily = SAMPLE.replace(b"RRULE:FREQ=WEEKLY;COUNT=3\nEXDATE:20260113T180000Z", b"RRULE:FREQ=DAILY")
        days = [e["date"] for e in parse(daily, ZoneInfo("UTC"), date(2026, 1, 7))["events"]]
        self.assertEqual((days[0], days[-1]), ("2026-01-06", "2026-02-14"))

    def test_subscription_refresh_and_removal(self):
        url = "https://example.com/private-token"
        store = Calendars(self.tmp, lambda: "UTC", lambda u, z: {"name": "Home", "events": []})
        store.add(url.replace("https:", "webcal:"))
        with self.assertRaises(CalendarError):
            store.add(url)
        self.assertNotIn("private-token", json.dumps(store.listing()))
        self.assertEqual(os.stat(store.path).st_mode & 0o777, 0o600)
        store = Calendars(self.tmp, lambda: "Europe/Berlin", lambda u, z: {"name": "Home", "events": [{"title":"New"}]})
        store.refresh()
        self.assertEqual(store.events()[0]["title"], "New")
        store.remove(store.listing()[0]["id"])
        self.assertEqual(store.events(), [])
        self.assertNotIn(url, open_text(store.path))

    def test_feed_transport(self):
        self.assertEqual(feed_url("webcal://calendar.test/x"), "https://calendar.test/x")
        for invalid in ("file:///bad", "http://bad", "https://me:pass@example.com/", "https://example.com:777/"):
            with self.assertRaises(CalendarError):
                feed_url(invalid)
        with patch("socket.getaddrinfo", return_value=[(None, None, None, "", ("127.0.0.1", 443))]):
            with self.assertRaises(CalendarError):
                download("https://calendar.test/no")


def open_text(path):
    with open(path, encoding="utf-8") as stream:
        return stream.read()
