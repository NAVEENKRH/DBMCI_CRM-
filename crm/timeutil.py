"""All storage is UTC. Everything shown to or typed by people is IST."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_utc():
    return datetime.now(timezone.utc)


def now_ist():
    return datetime.now(IST)


def to_ist(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def ist_day_bounds(day=None):
    """UTC start/end of an IST calendar day."""
    day = day or now_ist().date()
    start = datetime.combine(day, time.min, tzinfo=IST)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def parse_ist_input(value):
    """Parse an <input type=datetime-local> value (IST) to UTC."""
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(timezone.utc)


def fmt_input(dt):
    """UTC -> value for <input type=datetime-local>."""
    d = to_ist(dt)
    return d.strftime("%Y-%m-%dT%H:%M") if d else ""


def fmt_time(d):
    s = d.strftime("%I:%M %p").lstrip("0")
    return s.replace(":00 ", " ")


def fmt_when(dt):
    """Friendly IST label: 'Today 4 PM', 'Tomorrow 11:30 AM', '3 Dec 6 PM'."""
    d = to_ist(dt)
    if d is None:
        return ""
    today = now_ist().date()
    if d.date() == today:
        day = "Today"
    elif d.date() == today + timedelta(days=1):
        day = "Tomorrow"
    elif d.date() == today - timedelta(days=1):
        day = "Yesterday"
    else:
        day = d.strftime("%-d %b")
    return f"{day} {fmt_time(d)}"


def fmt_date(dt):
    d = to_ist(dt)
    if d is None:
        return ""
    today = now_ist().date()
    if d.date() == today:
        return "Today"
    if d.date() == today - timedelta(days=1):
        return "Yesterday"
    return d.strftime("%-d %b")


def fmt_stamp(dt):
    d = to_ist(dt)
    return d.strftime("%-d %b %Y, ") + fmt_time(d) if d else ""
