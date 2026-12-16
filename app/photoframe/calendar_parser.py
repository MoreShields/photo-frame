"""Expand a bounded window in a separate process (calendar recurrence can be expensive)."""
import json
import sys
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

# Five weeks for the dashboard and one more: after a week starts, the fifth week has events before the next refresh.
FEED_DAYS = 42


def parse(data, zone, today):
    from icalendar import Calendar
    import recurring_ical_events

    cal = Calendar.from_ical(data)
    if cal.name != "VCALENDAR":
        raise ValueError("expected a calendar")
    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    begin = datetime.combine(sunday, time.min, zone)
    events = []
    for event in recurring_ical_events.of(cal).between(begin, begin + timedelta(days=FEED_DAYS)):
        if str(event.get("STATUS", "")).upper() == "CANCELLED":
            continue
        start = event.decoded("DTSTART")
        end = event.decoded("DTEND") if "DTEND" in event else start + event.decoded("DURATION", timedelta())
        if isinstance(start, datetime):
            def local(value):
                return value.astimezone(zone) if value.tzinfo else value.replace(tzinfo=zone)
            day = local(start).date()
            last = local(end - timedelta(microseconds=1)).date()
            hhmm = local(start).strftime("%H:%M")
        else:
            day, last, hhmm = start, end - timedelta(days=1), None
        events.append(dict(date=day.isoformat(), span=max(1, (last - day).days + 1), time=hhmm,
                           title=str(event.get("SUMMARY") or "Busy")[:300]))
    return dict(name=str(cal.get("X-WR-CALNAME") or cal.get("NAME") or "")[:120], events=events[:5000])


if __name__ == "__main__":
    import resource
    resource.setrlimit(resource.RLIMIT_CPU, (6, 6))
    if sys.platform == "linux":
        resource.setrlimit(resource.RLIMIT_AS, (384 << 20, 384 << 20))
    from .calendars import CalendarError, download
    request = json.load(sys.stdin)
    zone = ZoneInfo(request["zone"])
    try:
        result = parse(download(request["url"]), zone, datetime.now(zone).date())
    except CalendarError as exc:
        result = {"error": str(exc)}
    json.dump(result, sys.stdout)
