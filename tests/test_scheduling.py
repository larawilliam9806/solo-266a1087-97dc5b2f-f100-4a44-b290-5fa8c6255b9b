"""Unit tests for wall-clock -> UTC segment computation."""

from datetime import date
from zoneinfo import ZoneInfo

import pytest

from app.scheduling import compute_segments, parse_hhmm

NY = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def test_normal_day_single_segment():
    # Shanghai has no DST: window 02:00-03:00 local == 18:00-19:00Z prev day.
    segs = compute_segments(SHANGHAI, date(2026, 6, 15), 2 * 60, 3 * 60)
    assert len(segs) == 1
    idx, start, end = segs[0]
    assert idx == 0
    assert start.isoformat() == "2026-06-14T18:00:00+00:00"
    assert end.isoformat() == "2026-06-14T19:00:00+00:00"


def test_fall_back_emits_two_claimable_segments_new_york():
    # 2026-11-01 in New York: clocks go EDT(-04) -> EST(-05) at 02:00 local.
    # Window 01:30-02:30 exists twice.
    segs = compute_segments(NY, date(2026, 11, 1), 90, 150)
    assert len(segs) == 2
    # First occurrence (EDT): 01:30-02:00 local = 05:30Z-06:00Z.
    assert segs[0][1].isoformat() == "2026-11-01T05:30:00+00:00"
    assert segs[0][2].isoformat() == "2026-11-01T06:00:00+00:00"
    # Second occurrence (EST): 01:30-02:30 local = 06:30Z-07:30Z, a single
    # contiguous UTC segment that crosses the transition fold boundary.
    assert segs[1][1].isoformat() == "2026-11-01T06:30:00+00:00"
    assert segs[1][2].isoformat() == "2026-11-01T07:30:00+00:00"
    # Every minute in both folds is present: 30 + 60 minutes.
    total = sum(
        int((e - s).total_seconds() // 60) for _, s, e in segs
    )
    assert total == 90


def test_fall_back_london():
    # 2026-10-25 in London: BST(+01) -> GMT(+00) at 02:00 local.
    # First fold 00:15Z-01:00Z; the second fold merges across the transition
    # into one contiguous 01:15Z-02:15Z segment.
    segs = compute_segments(LONDON, date(2026, 10, 25), 75, 135)
    assert len(segs) == 2
    assert segs[0][1].isoformat() == "2026-10-25T00:15:00+00:00"
    assert segs[0][2].isoformat() == "2026-10-25T01:00:00+00:00"
    assert segs[1][1].isoformat() == "2026-10-25T01:15:00+00:00"
    assert segs[1][2].isoformat() == "2026-10-25T02:15:00+00:00"
    # 45 ambiguous minutes counted twice + 30 single-fold minutes
    # (01:15..01:59 twice, 02:00..02:14 once) = 105 claimable minutes.
    total = sum(
        int((e - s).total_seconds() // 60) for _, s, e in segs
    )
    assert total == 105


def test_spring_forward_fully_skipped_window_has_no_segments():
    # 2026-03-08 in New York: 02:00-03:00 local does not exist. A window
    # 02:10-02:50 is swallowed entirely -> nothing to dispatch, no make-up.
    segs = compute_segments(NY, date(2026, 3, 8), 130, 170)
    assert segs == []


def test_spring_forward_partial_window_keeps_existing_minutes():
    # Before the jump New York is on EST(-5); after it, EDT(-4). Window
    # [01:30, 03:00) keeps only 01:30-01:59 local (the 02:xx hour is the
    # non-existent gap) = 06:30Z-07:00Z, a single 30-minute UTC segment.
    segs = compute_segments(NY, date(2026, 3, 8), 90, 180)
    assert len(segs) == 1
    _, start, end = segs[0]
    assert start.isoformat() == "2026-03-08T06:30:00+00:00"
    assert end.isoformat() == "2026-03-08T07:00:00+00:00"


def test_short_window_fall_back_boundary():
    # A 5-minute window fully inside the repeated hour appears twice.
    segs = compute_segments(NY, date(2026, 11, 1), 60 + 15, 60 + 20)
    assert len(segs) == 2
    # fold 0 (EDT): 01:15 local = 05:15Z; fold 1 (EST): 01:15 local = 06:15Z.
    assert segs[0][1].isoformat() == "2026-11-01T05:15:00+00:00"
    assert segs[0][2].isoformat() == "2026-11-01T05:20:00+00:00"
    assert segs[1][1].isoformat() == "2026-11-01T06:15:00+00:00"
    assert segs[1][2].isoformat() == "2026-11-01T06:20:00+00:00"


def test_parse_hhmm():
    assert parse_hhmm("00:00") == 0
    assert parse_hhmm("23:59") == 1439
    for bad in ("24:00", "12:60", "123", "ab:cd", "", "1:00"):
        with pytest.raises(ValueError):
            parse_hhmm(bad)


def test_invalid_window_arguments():
    with pytest.raises(ValueError):
        compute_segments(NY, date(2026, 6, 1), 120, 120)  # zero length
    with pytest.raises(ValueError):
        compute_segments(NY, date(2026, 6, 1), 120, 60)  # reversed
