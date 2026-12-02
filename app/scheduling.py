"""Local wall-clock window -> UTC segment computation.

All backup windows are intra-day (do not cross local midnight) and have minute
granularity.  The tricky part is DST:

* spring-forward: wall-clock minutes inside the skipped gap do not exist and
  must not be claimable.  If the whole window lands in the gap the day has
  zero segments (no make-up dispatch);
* fall-back: wall-clock minutes in the repeated hour exist twice (fold 0 and
  fold 1).  Both occurrences must be claimable, so they are emitted as two
  separate UTC segments.

The implementation walks every wall-clock minute of the window and keeps a
minute only when it round-trips through UTC.  Ambiguous minutes produce one
instant per fold.  The resulting minute intervals are merged on the UTC axis
(adjacent intervals join even across a fold boundary) into half-open UTC
segments ``[start_utc, end_utc)``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc


def parse_hhmm(value: str) -> int:
    """Parse ``HH:MM`` into minutes since local midnight."""
    if not isinstance(value, str) or len(value) != 5 or value[2] != ":":
        raise ValueError(f"invalid wall-clock time: {value!r}, expected HH:MM")
    hour_str, minute_str = value.split(":")
    if not (hour_str.isdigit() and minute_str.isdigit()):
        raise ValueError(f"invalid wall-clock time: {value!r}, expected HH:MM")
    hour, minute = int(hour_str), int(minute_str)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"invalid wall-clock time: {value!r}")
    return hour * 60 + minute


def hhmm(minutes: int) -> str:
    hour, minute = divmod(minutes, 60)
    return f"{hour:02d}:{minute:02d}"


def get_timezone(name: str) -> ZoneInfo:
    try:
        tz = ZoneInfo(name)
    except Exception as exc:  # ZoneInfoNotFoundError and friends
        raise ValueError(f"unknown IANA timezone: {name!r}") from exc
    return tz


def local_date_at(now_utc: datetime, tz: ZoneInfo) -> date:
    """The local calendar date an aware UTC instant belongs to."""
    if now_utc.tzinfo is None:
        raise ValueError("now_utc must be timezone-aware")
    return now_utc.astimezone(tz).date()


def compute_segments(
    tz: ZoneInfo, day: date, start_min: int, end_min: int
) -> list[tuple[int, datetime, datetime]]:
    """Return ``[(seg_index, start_utc, end_utc), ...]`` for a local window.

    ``start_min``/``end_min`` are minutes since local midnight and define the
    half-open window ``[start, end)`` with ``start < end`` (no midnight
    crossing).  A normal day yields one segment, a fall-back day yields two,
    and a day whose whole window is skipped by spring-forward yields an empty
    list.
    """
    if not (0 <= start_min < end_min <= 24 * 60):
        raise ValueError("window must satisfy 0 <= start < end <= 24:00")

    # Valid minute intervals [utc, utc+1m) from both folds.  We then merge
    # adjacent intervals on the UTC axis regardless of fold: after a fall-back
    # the second occurrence is one contiguous UTC period even though its fold
    # changes at the transition instant, while a spring-forward gap naturally
    # stays unmerged.
    minute_intervals: list[tuple[datetime, datetime]] = []

    for wall_minute in range(start_min, end_min):
        hour, minute = divmod(wall_minute, 60)
        naive = datetime(day.year, day.month, day.day, hour, minute)

        for fold in (0, 1):
            local_dt = naive.replace(tzinfo=tz, fold=fold)
            utc_dt = local_dt.astimezone(UTC)
            back = utc_dt.astimezone(tz)
            # Round-trip check: the UTC instant must map back to exactly this
            # wall-clock minute with the same fold.  Gap minutes fail for both
            # folds; ambiguous minutes pass once per fold; ordinary minutes
            # pass with fold 0 only.
            if back.replace(tzinfo=None) == naive and back.fold == fold:
                minute_intervals.append((utc_dt, utc_dt + timedelta(minutes=1)))

    minute_intervals.sort()
    merged: list[list[datetime]] = []
    for seg_start, seg_end in minute_intervals:
        if merged and merged[-1][1] == seg_start:
            merged[-1][1] = seg_end
        else:
            merged.append([seg_start, seg_end])

    return [
        (index, seg[0], seg[1])
        for index, seg in enumerate(merged)
    ]


def format_utc(dt: datetime) -> str:
    """Fixed-width UTC ISO-8601 string, so lexicographic order is chronological."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
