"""Concurrency tests: two processes sharing one SQLite file, and same-process
races between schedule queries, claims and window edits.

A "second process" is simulated by a second ``Database``/``Service`` pair on
the same file: the in-process RLock is not shared, so all synchronization
goes through SQLite itself, exactly like two OS processes.
"""

from __future__ import annotations

import threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.scheduling import compute_segments, format_utc, parse_hhmm
from app.service import Service, parse_utc_instant

UTC = timezone.utc


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def _two_processes(tmp_path):
    """Two independent Service instances on one SQLite file."""
    db_path = str(tmp_path / "shared.db")
    svc_a = Service(Database(db_path))
    svc_a.db.init()
    svc_b = Service(Database(db_path))
    svc_b.db.init()
    return svc_a, svc_b


def _expected_segments(timezone_name: str, day: date, start: str, end: str):
    return [
        {
            "segment_index": i,
            "start_utc": format_utc(s),
            "end_utc": format_utc(e),
        }
        for i, s, e in compute_segments(
            ZoneInfo(timezone_name), day, parse_hhmm(start), parse_hhmm(end)
        )
    ]


# --------------------------------------------------- the reported incident

def test_schedule_query_and_claim_in_two_processes_both_succeed(
    tmp_path, monkeypatch
):
    """The day is not materialized yet; process B claims (and materializes)
    while process A is computing the same day's schedule.  Both must
    succeed — this interleaving used to 500 the query."""
    svc_query, svc_claim = _two_processes(tmp_path)
    site = svc_query.create_site(
        "tokyo", "Tokyo vault", "Asia/Tokyo", "03:00", "04:00"
    )
    site_id = site["id"]
    day = date(2026, 6, 15)  # Tokyo window == 2026-06-14 18:00-19:00Z
    instant = parse_utc_instant("2026-06-14T18:30:00Z")

    claimed: dict = {}
    fired = {"done": False}
    real_compute = Service._compute_day_segments

    def compute_while_other_process_claims(site_row, day_):
        # First computation overall is svc_query's slow path; svc_claim's
        # own computations re-enter here and must pass through.
        if not fired["done"]:
            fired["done"] = True
            claimed["task"] = svc_claim.claim(instant)
        return real_compute(site_row, day_)

    monkeypatch.setattr(
        Service,
        "_compute_day_segments",
        staticmethod(compute_while_other_process_claims),
    )

    schedule = svc_query.day_schedule(site_id, day)  # must not raise

    task = claimed.get("task")
    assert task is not None, "claim must succeed while the query runs"
    assert task["site_code"] == "tokyo"
    assert task["local_date"] == "2026-06-15"

    assert schedule["status"] == "open"
    assert schedule["window_version"] == 1
    assert schedule["window_start"] == "03:00"
    assert schedule["window_end"] == "04:00"
    assert schedule["segments"] == [
        {
            "segment_index": 0,
            "start_utc": "2026-06-14T18:00:00Z",
            "end_utc": "2026-06-14T19:00:00Z",
        }
    ]

    # Exactly one dispatch for the site/day, and re-querying now hits the
    # materialized fast path.
    assert len(svc_query.list_dispatches(site_id, "2026-06-15")) == 1
    again = svc_query.day_schedule(site_id, day)
    assert again == schedule


def test_repeated_cross_process_query_claim_races(tmp_path):
    """Stress the same race with unscripted thread interleavings: for many
    fresh (site, day) pairs, query and claim run at the same time and both
    must succeed."""
    svc_query, svc_claim = _two_processes(tmp_path)
    site = svc_query.create_site(
        "tokyo", "Tokyo vault", "Asia/Tokyo", "03:00", "04:00"
    )
    site_id = site["id"]

    for i in range(15):
        day = date(2026, 6, 1) + timedelta(days=i)
        # Tokyo 03:30 on `day` == 18:30Z on the previous UTC day.
        instant = datetime.combine(day, datetime.min.time(), tzinfo=UTC)
        instant -= timedelta(hours=5, minutes=30)
        results: dict = {}

        def do_query():
            results["schedule"] = svc_query.day_schedule(site_id, day)

        def do_claim():
            results["task"] = svc_claim.claim(instant)

        t1, t2 = threading.Thread(target=do_query), threading.Thread(
            target=do_claim
        )
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert results["task"] is not None, f"day {day}: claim must succeed"
        assert results["task"]["local_date"] == day.isoformat()
        sched = results["schedule"]
        assert sched["status"] == "open", f"day {day}"
        assert sched["segments"] == _expected_segments(
            "Asia/Tokyo", day, "03:00", "04:00"
        )


# ------------------------------------------- once per site per local day

def test_two_processes_competing_claims_dispatch_once(tmp_path):
    svc_a, svc_b = _two_processes(tmp_path)
    svc_a.create_site("tokyo", "Tokyo vault", "Asia/Tokyo", "03:00", "04:00")
    instant = parse_utc_instant("2026-06-14T18:30:00Z")

    n_threads = 12
    barrier = threading.Barrier(n_threads)
    results: list = []
    lock = threading.Lock()

    def worker(svc):
        barrier.wait()
        task = svc.claim(instant)
        with lock:
            results.append(task)

    threads = [
        threading.Thread(target=worker, args=(svc_a if i % 2 == 0 else svc_b,))
        for i in range(n_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0]["site_code"] == "tokyo"
    assert winners[0]["local_date"] == "2026-06-15"
    dispatches = svc_a.list_dispatches(local_date="2026-06-15")
    assert len(dispatch_rows := dispatches) == 1
    assert dispatch_rows[0]["site_code"] == "tokyo"


# --------------------------------- window edit during first computation

def test_window_update_submitted_during_first_computation(client, monkeypatch):
    """While the first-ever schedule computation for a site is in flight, a
    window edit from the same process must go through; whichever version the
    in-flight query returns, its fields must belong to one version, and the
    next query must show the new window."""
    created = client.post(
        "/sites",
        json={
            "code": "lon-race",
            "name": "London race vault",
            "timezone": "Europe/London",
            "window_start": "10:00",
            "window_end": "11:00",
        },
    )
    assert created.status_code == 201
    site_id = created.json()["id"]
    day = date(2026, 6, 20)  # London is at BST (+01)

    real_compute = Service._compute_day_segments
    computing = threading.Event()
    proceed = threading.Event()

    def pausing_compute(site_row, day_):
        if site_row["id"] == site_id:
            computing.set()
            assert proceed.wait(timeout=10)
        return real_compute(site_row, day_)

    monkeypatch.setattr(
        Service, "_compute_day_segments", staticmethod(pausing_compute)
    )

    result: dict = {}

    def get_schedule():
        resp = client.get(
            f"/sites/{site_id}/schedule",
            params={"local_date": day.isoformat()},
        )
        result["status_code"] = resp.status_code
        result["body"] = resp.json()

    t = threading.Thread(target=get_schedule)
    t.start()
    assert computing.wait(timeout=10), "query must reach the computation"

    # Same-process window edit while the first computation is in flight.
    patch = client.patch(
        f"/sites/{site_id}/window",
        json={"window_start": "22:00", "window_end": "23:00"},
    )
    assert patch.status_code == 200
    assert patch.json()["window_version"] == 2
    proceed.set()
    t.join(timeout=10)

    assert result["status_code"] == 200
    body = result["body"]
    # Interleaved: either version is acceptable, but window, version, status
    # and UTC segments must describe one and the same version.
    assert body["segments"] == _expected_segments(
        body["timezone"], day, body["window_start"], body["window_end"]
    )
    assert body["status"] == "open"
    if body["window_version"] == 1:
        assert (body["window_start"], body["window_end"]) == ("10:00", "11:00")
    else:
        assert body["window_version"] == 2
        assert (body["window_start"], body["window_end"]) == ("22:00", "23:00")
        assert body["segments"] == [
            {
                "segment_index": 0,
                "start_utc": "2026-06-20T21:00:00Z",
                "end_utc": "2026-06-20T22:00:00Z",
            }
        ]

    # After the edit, querying the same day shows the new version.
    again = client.get(
        f"/sites/{site_id}/schedule", params={"local_date": day.isoformat()}
    ).json()
    assert again["window_version"] == 2
    assert again["window_start"] == "22:00"
    assert again["segments"] == [
        {
            "segment_index": 0,
            "start_utc": "2026-06-20T21:00:00Z",
            "end_utc": "2026-06-20T22:00:00Z",
        }
    ]


def test_schedule_reads_stay_consistent_during_window_churn(client):
    """Hammer window edits from one thread while another reads the schedule:
    every response must be internally consistent (segments recomputed from
    the reported window match the reported segments), and once the churn
    stops the latest window is what a fresh query returns."""
    created = client.post(
        "/sites",
        json={
            "code": "lon-churn",
            "name": "London churn vault",
            "timezone": "Europe/London",
            "window_start": "10:00",
            "window_end": "11:00",
        },
    )
    site_id = created.json()["id"]
    # A future day (relative to real time) so edits invalidate it.
    day = date.today() + timedelta(days=30)
    windows = [("10:00", "11:00"), ("12:30", "13:45")]
    n_edits = 12

    stop = threading.Event()
    errors: list = []

    def edit_loop():
        for i in range(n_edits):
            start, end = windows[i % 2]
            resp = client.patch(
                f"/sites/{site_id}/window",
                json={"window_start": start, "window_end": end},
            )
            if resp.status_code != 200:
                errors.append(f"edit {i}: {resp.status_code}")
                break
        stop.set()

    def read_loop():
        while not stop.is_set():
            resp = client.get(
                f"/sites/{site_id}/schedule",
                params={"local_date": day.isoformat()},
            )
            if resp.status_code != 200:
                errors.append(f"read: {resp.status_code} {resp.text}")
                return
            body = resp.json()
            expected = _expected_segments(
                body["timezone"], day, body["window_start"], body["window_end"]
            )
            if body["segments"] != expected:
                errors.append(
                    "inconsistent response: "
                    f"body={body} expected={expected}"
                )
                return
            if (body["status"] == "open") != bool(body["segments"]):
                errors.append(f"status/segments mismatch: {body}")
                return

    editor = threading.Thread(target=edit_loop)
    reader = threading.Thread(target=read_loop)
    editor.start()
    reader.start()
    editor.join()
    reader.join()

    assert errors == []

    final = client.get(
        f"/sites/{site_id}/schedule", params={"local_date": day.isoformat()}
    ).json()
    last_start, last_end = windows[(n_edits - 1) % 2]
    assert (final["window_start"], final["window_end"]) == (last_start, last_end)
    assert final["window_version"] == 1 + n_edits
    assert final["segments"] == _expected_segments(
        "Europe/London", day, last_start, last_end
    )
