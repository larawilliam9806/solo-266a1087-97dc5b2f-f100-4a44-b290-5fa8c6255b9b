"""End-to-end API tests against an in-process SQLite database."""

from __future__ import annotations

import threading
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def utc(y, mo, d, h, mi=0):
    return f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:00Z"


# --------------------------------------------------------------------- basics

def test_health_and_seed_sites(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"

    codes = {s["code"] for s in client.get("/sites").json()}
    assert {"ny-fallback", "eu-fallback", "sh-fixed", "ny-skip"} <= codes


def test_create_site_validation(client):
    ok = client.post(
        "/sites",
        json={
            "code": "tokyo",
            "name": "Tokyo vault",
            "timezone": "Asia/Tokyo",
            "window_start": "03:00",
            "window_end": "04:00",
        },
    )
    assert ok.status_code == 201

    bad_tz = client.post(
        "/sites",
        json={
            "code": "mars",
            "name": "Mars vault",
            "timezone": "Mars/Olympus",
            "window_start": "03:00",
            "window_end": "04:00",
        },
    )
    assert bad_tz.status_code == 400

    midnight_cross = client.post(
        "/sites",
        json={
            "code": "bad",
            "name": "Bad window",
            "timezone": "UTC",
            "window_start": "23:00",
            "window_end": "01:00",
        },
    )
    assert midnight_cross.status_code == 400


def test_normal_daily_claim_once_and_lookup(client):
    # Shanghai window 02:00-03:00 local on 2026-06-15 == 18:00-19:00Z on 06-14.
    r1 = client.post(f"/claims?at={utc(2026, 6, 14, 18, 30)}")
    assert r1.status_code == 200
    task = r1.json()
    assert task["site_code"] == "sh-fixed"
    assert task["local_date"] == "2026-06-15"

    # Same local day, second claim finds nothing for that site; once every
    # other seed site is outside its window the API returns 409.
    r2 = client.post(f"/claims?at={utc(2026, 6, 14, 18, 45)}")
    assert r2.status_code == 409

    # Outside the window: no task either.
    r3 = client.post(f"/claims?at={utc(2026, 6, 14, 20, 0)}")
    assert r3.status_code == 409

    # Dispatched tasks remain retrievable by site + local day.
    found = client.get(
        "/dispatches",
        params={"local_date": "2026-06-15"},
    ).json()
    assert [d["site_code"] for d in found] == ["sh-fixed"]
    assert found[0]["window_start"] == "02:00"


# ------------------------------------------------------------- DST fall-back

def test_fall_back_both_repeated_periods_claimable_but_once_per_day(client):
    site_id = next(
        s["id"] for s in client.get("/sites").json()
        if s["code"] == "ny-fallback"
    )
    schedule = client.get(
        f"/sites/{site_id}/schedule",
        params={"local_date": "2026-11-01"},
    ).json()
    assert schedule["status"] == "open"
    assert len(schedule["segments"]) == 2

    # First occurrence (EDT fold), 01:45 local = 05:45Z.
    r1 = client.post(f"/claims?at={utc(2026, 11, 1, 5, 45)}")
    assert r1.status_code == 200
    assert r1.json()["site_code"] == "ny-fallback"
    assert r1.json()["segment_index"] == 0

    # Second occurrence (EST fold), 01:45 local = 06:45Z: still one
    # dispatch per local day, so the site is not handed out again, and no
    # other seed site is in its window at that instant.
    r2 = client.post(f"/claims?at={utc(2026, 11, 1, 6, 45)}")
    assert r2.status_code == 409

    # A fresh site whose first fold is still open claims at 05:47Z ...
    client.post(
        "/sites",
        json={
            "code": "ny-second-fold",
            "name": "NY second fold vault",
            "timezone": "America/New_York",
            "window_start": "01:30",
            "window_end": "02:30",
        },
    )
    r3 = client.post(f"/claims?at={utc(2026, 11, 1, 5, 47)}")
    assert r3.status_code == 200
    assert r3.json()["site_code"] == "ny-second-fold"
    # ... and is blocked in the second fold as well.
    r4 = client.post(f"/claims?at={utc(2026, 11, 1, 6, 47)}")
    assert r4.status_code == 409


def test_fall_back_second_segment_is_a_real_window(client):
    # Pre-claim the seeded site in the first fold, so it cannot mask the
    # second-fold claim of the new site.
    client.post(f"/claims?at={utc(2026, 11, 1, 5, 45)}")
    client.post(
        "/sites",
        json={
            "code": "only-second",
            "name": "Only second fold",
            "timezone": "America/New_York",
            "window_start": "01:30",
            "window_end": "02:30",
        },
    )
    # 06:45Z == 01:45 EST, inside the repeated (second fold) window.
    r = client.post(f"/claims?at={utc(2026, 11, 1, 6, 45)}")
    assert r.status_code == 200
    task = r.json()
    assert task["site_code"] == "only-second"
    assert task["segment_index"] == 1
    assert task["local_date"] == "2026-11-01"


# ---------------------------------------------------------- DST spring forward

def test_spring_forward_fully_skipped_day_is_not_dispatched(client):
    site_id = next(
        s["id"] for s in client.get("/sites").json()
        if s["code"] == "ny-skip"
    )
    # Every minute of 02:10-02:50 local is in the non-existent gap. Probe
    # UTC instants when no other seed site is inside its window either.
    for h, m in ((10, 0), (12, 0), (14, 0), (16, 0)):
        r = client.post(f"/claims?at={utc(2026, 3, 8, h, m)}")
        assert r.status_code == 409

    schedule = client.get(
        f"/sites/{site_id}/schedule",
        params={"local_date": "2026-03-08"},
    ).json()
    assert schedule["status"] == "skipped"
    assert schedule["segments"] == []

    # No make-up dispatch later in the day.
    assert client.get("/dispatches", params={"site_id": site_id}).json() == []


# ----------------------------------------------------------- window edit flow

def test_window_change_applies_to_new_claims_keeps_old_dispatch(client):
    # Use Shanghai (no DST) on local day 2026-06-15.
    site = next(s for s in client.get("/sites").json() if s["code"] == "sh-fixed")
    site_id = site["id"]

    # Old window 02:00-03:00 local = 18:00-19:00Z on 2026-06-14.
    r1 = client.post(f"/claims?at={utc(2026, 6, 14, 18, 15)}")
    assert r1.status_code == 200
    assert r1.json()["window_start"] == "02:00"

    # Operator shrinks/moves the window to 04:00-05:00 local (20:00-21:00Z).
    patch = client.patch(
        f"/sites/{site_id}/window",
        json={"window_start": "04:00", "window_end": "05:00"},
    )
    assert patch.status_code == 200
    assert patch.json()["window_version"] == 2

    # Old window time is now dead; site already dispatched today anyway.
    assert client.post(f"/claims?at={utc(2026, 6, 14, 18, 20)}").status_code == 409

    # Old task still retrievable by site + local day, snapshot unchanged.
    old = client.get(
        "/dispatches",
        params={"site_id": site_id, "local_date": "2026-06-15"},
    ).json()
    assert len(old) == 1
    assert old[0]["window_start"] == "02:00"
    assert old[0]["window_end"] == "03:00"

    # Next local day uses the new window: 04:00-05:00 local = 20:00-21:00Z.
    inside = client.post(f"/claims?at={utc(2026, 6, 15, 20, 30)}")
    assert inside.status_code == 200
    assert inside.json()["window_start"] == "04:00"
    assert inside.json()["local_date"] == "2026-06-16"

    outside = client.post(f"/claims?at={utc(2026, 6, 15, 18, 30)}")
    assert outside.status_code == 409


def test_window_change_same_day_regenerates_segments(client):
    # London, a normal (non-transition) local day 2026-06-20.
    site = next(s for s in client.get("/sites").json() if s["code"] == "eu-fallback")
    site_id = site["id"]

    # Move window to 22:00-23:00 local (BST +01) = 21:00-22:00Z.
    client.patch(
        f"/sites/{site_id}/window",
        json={"window_start": "22:00", "window_end": "23:00"},
    )
    sched = client.get(
        f"/sites/{site_id}/schedule",
        params={"local_date": "2026-06-20"},
    ).json()
    assert sched["segments"] == [
        {
            "segment_index": 0,
            "start_utc": "2026-06-20T21:00:00Z",
            "end_utc": "2026-06-20T22:00:00Z",
        }
    ]
    r = client.post(f"/claims?at={utc(2026, 6, 20, 21, 30)}")
    assert r.status_code == 200
    assert r.json()["site_code"] == "eu-fallback"
    assert r.json()["local_date"] == "2026-06-20"


def test_invalid_window_edit_rejected(client):
    site = client.get("/sites").json()[0]
    r = client.patch(
        f"/sites/{site['id']}/window",
        json={"window_start": "12:00", "window_end": "11:00"},
    )
    assert r.status_code == 400


# ------------------------------------------------------------- concurrency

def test_concurrent_claims_hand_out_each_site_at_most_once(client):
    # Fall-back day 2026-11-01 in New York. Two waves of 10 threads:
    #   wave 1 at 05:45Z (first fold):  only ny-fallback is in its window;
    #   wave 2 at 07:20Z (second fold): only ny-skip (02:10-02:50 EST).
    # ny-fallback must stay blocked in wave 2 even though its second fold
    # is also inside its window.
    n_threads = 10

    def wave(at: str) -> list[int]:
        results: list[int] = []
        barrier = threading.Barrier(n_threads)

        def worker():
            barrier.wait()
            results.append(client.post(f"/claims?at={at}").status_code)

        threads = [threading.Thread(target=worker) for _ in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        return results

    first = wave(utc(2026, 11, 1, 5, 45))
    assert first.count(200) == 1
    assert first.count(409) == n_threads - 1

    second = wave(utc(2026, 11, 1, 7, 20))
    assert second.count(200) == 1
    assert second.count(409) == n_threads - 1

    dispatches = client.get(
        "/dispatches", params={"local_date": "2026-11-01"}
    ).json()
    codes = sorted(d["site_code"] for d in dispatches)
    assert codes == ["ny-fallback", "ny-skip"]
    assert len(codes) == len(set(codes))  # no site twice on the same day


# ------------------------------------------------------------- restart model

def test_state_survives_app_restart(tmp_path):
    db_path = str(tmp_path / "persist.db")
    app1 = create_app(db_path=db_path)
    with TestClient(app1) as c1:
        r = c1.post(f"/claims?at={utc(2026, 6, 14, 18, 30)}")
        assert r.status_code == 200

    # Simulate process restart: new app/database handle on the same file.
    app2 = create_app(db_path=db_path)
    with TestClient(app2) as c2:
        # Seed sites must not be re-created ...
        sites = c2.get("/sites").json()
        assert len(sites) == 4
        # ... and the unique-per-day rule still holds after restart.
        again = c2.post(f"/claims?at={utc(2026, 6, 14, 18, 45)}")
        assert again.status_code == 409
        found = c2.get(
            "/dispatches", params={"local_date": "2026-06-15"}
        ).json()
        assert len(found) == 1
        assert found[0]["site_code"] == "sh-fixed"


def test_bad_utc_override_rejected(client):
    r = client.post("/claims?at=not-a-timestamp")
    assert r.status_code == 400
