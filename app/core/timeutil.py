# app/core/timeutil.py
# FaceTrack: one clock for the whole app, in office local time (Asia/Kuala_Lumpur).
#
# Storage format: ISO 8601 text WITH the UTC offset, e.g. "2026-11-13T09:00:00+08:00".
# Malaysia has no daylight saving, so the offset is always +08:00 and stored
# values still sort and compare correctly as text (the attendance CHECK
# "clock_out > clock_in" relies on this). The attendance `date` column is the
# local calendar day ("YYYY-MM-DD") in this time zone.
#
# Always call timeutil.now() (module attribute) so tests can freeze the clock.
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.config import settings

TZ = ZoneInfo(settings.timezone)


def now() -> datetime:
    """Current office-local time, timezone-aware, whole seconds."""
    return datetime.now(TZ).replace(microsecond=0)


def today() -> date:
    return now().date()


def iso(dt: datetime) -> str:
    """Format for storage: office-local time with offset, whole seconds."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ).replace(microsecond=0).isoformat()


def parse(value: str) -> datetime:
    """Read a stored timestamp. Naive values are treated as office-local time."""
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt.astimezone(TZ)


def combine(day: date, hhmm: str) -> datetime:
    """Build an office-local datetime from a date and "HH:MM" text."""
    t = datetime.strptime(hhmm.strip(), "%H:%M").time()
    return datetime.combine(day, t, tzinfo=TZ)


def format_duration(minutes: int | None) -> str | None:
    """9h 05m style. None when there is no duration (DR13)."""
    if minutes is None:
        return None
    return f"{minutes // 60}h {minutes % 60:02d}m"


def minutes_between(start: datetime, end: datetime) -> int:
    return int((end - start) // timedelta(minutes=1))
