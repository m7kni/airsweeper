"""Calendar boundaries for views. API links and stored times are still instants."""

from datetime import UTC, date, datetime, time, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from airsweeper.viewer.errors import Problem

Span = tuple[datetime, datetime]
_SECOND = timedelta(seconds=1)


def read_zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, OSError, ZoneInfoNotFoundError) as error:
        raise Problem("bad_zone", "Choose a time zone such as Europe/London.") from error


def _transition(left: datetime, right: datetime, zone: ZoneInfo) -> datetime:
    offset = left.astimezone(zone).utcoffset()
    while right - left > _SECOND:
        mid = left + _SECOND * ((right - left) // _SECOND // 2)
        if mid.astimezone(zone).utcoffset() == offset:
            left = mid
        else:
            right = mid
    return right


def _midnight(day: date, zone: ZoneInfo) -> datetime:
    wall = datetime.combine(day, time())
    first = wall.replace(tzinfo=zone).astimezone(UTC)
    if first.astimezone(zone).replace(tzinfo=None) == wall:
        return first
    other = wall.replace(tzinfo=zone, fold=1).astimezone(UTC)
    return _transition(other, first, zone)  # the clock jumped over midnight


def bounds(day: date, zone: ZoneInfo) -> Span:
    """Two local midnights, never a fixed 24-hour span."""
    return _midnight(day, zone), _midnight(day + timedelta(days=1), zone)


def hours(day: date, zone: ZoneInfo) -> list[datetime]:
    """Edges of consecutive local-hour buckets, including both copies of a repeated hour."""
    start, end = bounds(day, zone)
    found = {start, end}
    for hour in range(24):
        wall = datetime.combine(day, time(hour))
        for fold in (0, 1):
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            if start < instant < end and instant.astimezone(zone).replace(tzinfo=None) == wall:
                found.add(instant)
    edges = sorted(found)
    # A clock change can occur within a wall hour rather than exactly on an
    # edge. Split there too so the visible label's offset applies to the bucket.
    for lo, hi in pairwise(edges):
        right = hi - _SECOND
        if right.astimezone(zone).utcoffset() != lo.astimezone(zone).utcoffset():
            found.add(_transition(lo, right, zone))
    return sorted(found)
