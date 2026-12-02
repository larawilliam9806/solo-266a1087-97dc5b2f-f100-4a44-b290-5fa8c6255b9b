"""Business logic: window materialization, claiming, window edits."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from .db import Database
from .scheduling import (
    compute_segments,
    format_utc,
    get_timezone,
    hhmm,
    local_date_at,
    parse_hhmm,
)

UTC = timezone.utc
WINDOW_FLOOR_MIN = 1  # a window must contain at least one minute


def now_utc() -> datetime:
    return datetime.now(tz=UTC).replace(microsecond=0)


def parse_utc_instant(value: str) -> datetime:
    """Parse an ISO-8601 instant; treat a missing offset as UTC."""
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError) as exc:
        raise ValueError(f"invalid UTC instant: {value!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).replace(microsecond=0)


def validate_window(start_min: int, end_min: int) -> None:
    if not (0 <= start_min < end_min <= 24 * 60):
        raise ValueError(
            "window must satisfy 0 <= start < end <= 24:00 and not cross midnight"
        )
    if end_min - start_min < WINDOW_FLOOR_MIN:
        raise ValueError("window must be at least one minute long")


class Service:
    def __init__(self, db: Database):
        self.db = db

    # ------------------------------------------------------------------ sites

    def create_site(
        self, code: str, name: str, timezone_name: str, start: str, end: str
    ) -> dict:
        tz = get_timezone(timezone_name)  # raises ValueError on unknown zone
        start_min, end_min = parse_hhmm(start), parse_hhmm(end)
        validate_window(start_min, end_min)
        ts = format_utc(now_utc())
        with self.db.lock, self.db.connection() as conn:
            try:
                cur = conn.execute(
                    """
                    INSERT INTO sites
                        (code, name, timezone, start_min, end_min, window_ver,
                         updated_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    """,
                    (code, name, timezone_name, start_min, end_min, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"site code {code!r} already exists") from exc
            site_id = cur.lastrowid
        return self.get_site(site_id)

    def list_sites(self) -> list[dict]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sites ORDER BY code"
            ).fetchall()
        return [_site_dict(row) for row in rows]

    def get_site(self, site_id: int) -> dict:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sites WHERE id = ?", (site_id,)
            ).fetchone()
        if row is None:
            raise KeyError(f"site {site_id} not found")
        return _site_dict(row)

    def update_window(self, site_id: int, start: str, end: str) -> dict:
        """Commit a new minute-granular window.

        Already dispatched tasks are untouched.  Materialized days from the
        current local day onward are invalidated so the next claim (or
        schedule view) regenerates them from the new window; past days keep
        the segments that were in force at the time.
        """
        start_min, end_min = parse_hhmm(start), parse_hhmm(end)
        validate_window(start_min, end_min)
        ts = format_utc(now_utc())
        with self.db.lock, self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM sites WHERE id = ?", (site_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"site {site_id} not found")
            conn.execute(
                """
                UPDATE sites
                   SET start_min = ?, end_min = ?,
                       window_ver = window_ver + 1, updated_at = ?
                 WHERE id = ?
                """,
                (start_min, end_min, ts, site_id),
            )
            today = local_date_at(
                now_utc(), get_timezone(row["timezone"])
            ).isoformat()
            conn.execute(
                "DELETE FROM window_segments WHERE site_id = ? AND local_date >= ?",
                (site_id, today),
            )
            conn.execute(
                "DELETE FROM daily_windows WHERE site_id = ? AND local_date >= ?",
                (site_id, today),
            )
        return self.get_site(site_id)

    # ------------------------------------------------------------- materialize

    def ensure_day(
        self, conn: sqlite3.Connection, site: sqlite3.Row, day: date
    ) -> sqlite3.Row:
        """Make sure (site, day) is materialized for the current window ver."""
        day_str = day.isoformat()
        row = conn.execute(
            "SELECT * FROM daily_windows WHERE site_id = ? AND local_date = ?",
            (site["id"], day_str),
        ).fetchone()
        if row is not None and row["window_ver"] == site["window_ver"]:
            return row

        tz = get_timezone(site["timezone"])
        segments = compute_segments(
            tz, day, site["start_min"], site["end_min"]
        )
        if row is not None:  # stale version: replace
            conn.execute(
                "DELETE FROM window_segments WHERE site_id = ? AND local_date = ?",
                (site["id"], day_str),
            )
            conn.execute(
                "DELETE FROM daily_windows WHERE site_id = ? AND local_date = ?",
                (site["id"], day_str),
            )
        status = "open" if segments else "skipped"
        conn.execute(
            """
            INSERT INTO daily_windows
                (site_id, local_date, window_ver, status)
            VALUES (?, ?, ?, ?)
            """,
            (site["id"], day_str, site["window_ver"], status),
        )
        for seg_index, seg_start, seg_end in segments:
            conn.execute(
                """
                INSERT INTO window_segments
                    (site_id, local_date, seg_index, start_utc, end_utc)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    site["id"],
                    day_str,
                    seg_index,
                    format_utc(seg_start),
                    format_utc(seg_end),
                ),
            )
        return conn.execute(
            "SELECT * FROM daily_windows WHERE site_id = ? AND local_date = ?",
            (site["id"], day_str),
        ).fetchone()

    def ensure_current_days(self, conn: sqlite3.Connection, at: datetime) -> None:
        """Materialize today's local window for every site (set-based claim)."""
        sites = conn.execute("SELECT * FROM sites").fetchall()
        for site in sites:
            tz = get_timezone(site["timezone"])
            day = local_date_at(at, tz)
            self.ensure_day(conn, site, day)

    # ------------------------------------------------------------------ claim

    def claim(self, at: datetime | None = None) -> dict | None:
        """Hand out one task: an in-window site not dispatched on its local day.

        The selection itself is one indexed SQL query over materialized
        segments — no per-site scanning by the caller.  A single
        ``BEGIN IMMEDIATE`` transaction plus the UNIQUE(site_id, local_date)
        index makes concurrent claims safe; losing the race (or finding
        nothing) returns ``None``.
        """
        instant = (at or now_utc()).astimezone(UTC).replace(microsecond=0)
        now_str = format_utc(instant)
        # Manual transaction control (BEGIN IMMEDIATE), so the connection is
        # opened explicitly and closed in finally instead of via the context
        # manager, which would double-manage the transaction.
        with self.db.lock:
            conn = self.db.connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    self.ensure_current_days(conn, instant)
                    row = conn.execute(
                        """
                        SELECT s.id AS site_id, s.code, s.name, s.timezone,
                               s.start_min, s.end_min, ws.local_date,
                               ws.seg_index, ws.start_utc, ws.end_utc
                          FROM window_segments ws
                          JOIN sites s ON s.id = ws.site_id
                         WHERE ws.start_utc <= ? AND ? < ws.end_utc
                           AND NOT EXISTS (
                                 SELECT 1 FROM dispatches d
                                  WHERE d.site_id = ws.site_id
                                    AND d.local_date = ws.local_date
                           )
                         ORDER BY ws.start_utc, ws.site_id, ws.seg_index
                         LIMIT 1
                        """,
                        (now_str, now_str),
                    ).fetchone()
                    if row is None:
                        conn.execute("COMMIT")
                        return None
                    try:
                        conn.execute(
                            """
                            INSERT INTO dispatches
                                (site_id, local_date, dispatched_utc,
                                 start_min, end_min)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                row["site_id"],
                                row["local_date"],
                                now_str,
                                row["start_min"],
                                row["end_min"],
                            ),
                        )
                    except sqlite3.IntegrityError:
                        # Another worker won the race (e.g. separate process).
                        conn.execute("ROLLBACK")
                        return None
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
            finally:
                conn.close()
        return {
            "site_id": row["site_id"],
            "site_code": row["code"],
            "site_name": row["name"],
            "timezone": row["timezone"],
            "local_date": row["local_date"],
            "segment_index": row["seg_index"],
            "window_start": hhmm(row["start_min"]),
            "window_end": hhmm(row["end_min"]),
            "segment_start_utc": row["start_utc"],
            "segment_end_utc": row["end_utc"],
            "dispatched_at_utc": now_str,
        }

    # ------------------------------------------------------------------ views

    def list_dispatches(
        self, site_id: int | None = None, local_date: str | None = None
    ) -> list[dict]:
        clauses, params = [], []
        if site_id is not None:
            clauses.append("d.site_id = ?")
            params.append(site_id)
        if local_date is not None:
            # validate format
            date.fromisoformat(local_date)
            clauses.append("d.local_date = ?")
            params.append(local_date)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT d.*, s.code AS site_code, s.name AS site_name,
                       s.timezone
                  FROM dispatches d
                  JOIN sites s ON s.id = d.site_id
                {where}
                 ORDER BY d.dispatched_utc, d.id
                """,
                params,
            ).fetchall()
        return [
            {
                "dispatch_id": r["id"],
                "site_id": r["site_id"],
                "site_code": r["site_code"],
                "site_name": r["site_name"],
                "timezone": r["timezone"],
                "local_date": r["local_date"],
                "dispatched_at_utc": r["dispatched_utc"],
                "window_start": hhmm(r["start_min"]),
                "window_end": hhmm(r["end_min"]),
            }
            for r in rows
        ]

    def day_schedule(self, site_id: int, day: date) -> dict:
        """Inspect the materialized window for one site/local day (for demos)."""
        with self.db.lock, self.db.connection() as conn:
            site = conn.execute(
                "SELECT * FROM sites WHERE id = ?", (site_id,)
            ).fetchone()
            if site is None:
                raise KeyError(f"site {site_id} not found")
            dw = self.ensure_day(conn, site, day)
            segs = conn.execute(
                """
                SELECT seg_index, start_utc, end_utc
                  FROM window_segments
                 WHERE site_id = ? AND local_date = ?
                 ORDER BY seg_index
                """,
                (site_id, day.isoformat()),
            ).fetchall()
        return {
            "site_id": site["id"],
            "site_code": site["code"],
            "timezone": site["timezone"],
            "local_date": day.isoformat(),
            "window_start": hhmm(site["start_min"]),
            "window_end": hhmm(site["end_min"]),
            "window_version": site["window_ver"],
            "status": dw["status"],
            "segments": [
                {
                    "segment_index": r["seg_index"],
                    "start_utc": r["start_utc"],
                    "end_utc": r["end_utc"],
                }
                for r in segs
            ],
        }


def _site_dict(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "code": row["code"],
        "name": row["name"],
        "timezone": row["timezone"],
        "window_start": hhmm(row["start_min"]),
        "window_end": hhmm(row["end_min"]),
        "window_version": row["window_ver"],
        "updated_at": row["updated_at"],
    }
