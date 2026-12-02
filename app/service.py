"""Business logic: window materialization, claiming, window edits.

Transaction discipline (two processes share one SQLite/WAL file):

* Reads that must be consistent across statements run inside
  ``Database.snapshot()`` (one explicit read transaction — Python's sqlite3
  would otherwise autocommit each SELECT into its own snapshot).  WAL
  readers never block and never fail.
* Anything that writes runs inside ``Database.immediate()`` (BEGIN
  IMMEDIATE): the write lock is taken up front, so a transaction can never
  fail a read->write upgrade (SQLITE_BUSY_SNAPSHOT) because another process
  committed in the meantime.  This is what makes a schedule query racing a
  claim succeed instead of 500ing.
* Slow, pure computation (walking wall-clock minutes into UTC segments) is
  done OUTSIDE any lock or transaction, then committed in a short immediate
  transaction that re-validates the window version it computed from.  A
  window edit in the same (or another) process is therefore never blocked
  by a first-time schedule computation.
"""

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
        with self.db.immediate() as conn:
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
        with self.db.immediate() as conn:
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

    @staticmethod
    def _compute_day_segments(
        site: sqlite3.Row, day: date
    ) -> list[tuple[int, str, str]]:
        """Pure computation (no lock, no transaction): formatted UTC segments
        for one local day under the window version carried by ``site``."""
        tz = get_timezone(site["timezone"])
        return [
            (seg_index, format_utc(seg_start), format_utc(seg_end))
            for seg_index, seg_start, seg_end in compute_segments(
                tz, day, site["start_min"], site["end_min"]
            )
        ]

    @staticmethod
    def _store_day(
        conn: sqlite3.Connection,
        site_id: int,
        day_str: str,
        window_ver: int,
        segments: list[tuple[int, str, str]],
    ) -> None:
        """Replace the materialization of one (site, day).

        Must be called inside a write transaction; the caller guarantees
        ``window_ver``/``segments`` match the site's current version.
        """
        conn.execute(
            "DELETE FROM window_segments WHERE site_id = ? AND local_date = ?",
            (site_id, day_str),
        )
        conn.execute(
            "DELETE FROM daily_windows WHERE site_id = ? AND local_date = ?",
            (site_id, day_str),
        )
        conn.execute(
            """
            INSERT INTO daily_windows
                (site_id, local_date, window_ver, status)
            VALUES (?, ?, ?, ?)
            """,
            (site_id, day_str, window_ver, "open" if segments else "skipped"),
        )
        conn.executemany(
            """
            INSERT INTO window_segments
                (site_id, local_date, seg_index, start_utc, end_utc)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (site_id, day_str, seg_index, seg_start, seg_end)
                for seg_index, seg_start, seg_end in segments
            ],
        )

    def _ensure_day_locked(
        self,
        conn: sqlite3.Connection,
        site: sqlite3.Row,
        day: date,
        precomputed: list[tuple[int, str, str]] | None = None,
    ) -> None:
        """Inside a write transaction: make sure (site, day) is materialized
        for the site's current window version.

        ``precomputed`` segments (computed outside the transaction for this
        exact version) are used when supplied; otherwise they are computed
        now — the write lock keeps the version stable while we do.
        """
        day_str = day.isoformat()
        row = conn.execute(
            "SELECT window_ver FROM daily_windows"
            " WHERE site_id = ? AND local_date = ?",
            (site["id"], day_str),
        ).fetchone()
        if row is not None and row["window_ver"] == site["window_ver"]:
            return
        segments = (
            precomputed
            if precomputed is not None
            else self._compute_day_segments(site, day)
        )
        self._store_day(conn, site["id"], day_str, site["window_ver"], segments)

    # ------------------------------------------------------------------ claim

    def claim(self, at: datetime | None = None) -> dict | None:
        """Hand out one task: an in-window site not dispatched on its local day.

        The selection itself is one indexed SQL query over materialized
        segments — no per-site scanning by the caller.  Materialization and
        the dispatch insert share one ``BEGIN IMMEDIATE`` transaction, and
        the UNIQUE(site_id, local_date) index is the hard backstop, so
        concurrent claims (threads or processes) hand a site out at most
        once per local day; finding nothing returns ``None``.
        """
        instant = (at or now_utc()).astimezone(UTC).replace(microsecond=0)
        now_str = format_utc(instant)

        # Phase 1 (read-only): precompute segments for days that look stale,
        # outside any lock/transaction so a window edit or another process's
        # write is never blocked by the minute-walking math.
        plans: dict[int, tuple[str, int, list[tuple[int, str, str]]]] = {}
        with self.db.connection() as conn:
            for site in conn.execute("SELECT * FROM sites").fetchall():
                day = local_date_at(instant, get_timezone(site["timezone"]))
                day_str = day.isoformat()
                row = conn.execute(
                    "SELECT window_ver FROM daily_windows"
                    " WHERE site_id = ? AND local_date = ?",
                    (site["id"], day_str),
                ).fetchone()
                if row is None or row["window_ver"] != site["window_ver"]:
                    plans[site["id"]] = (
                        day_str,
                        site["window_ver"],
                        self._compute_day_segments(site, day),
                    )

        # Phase 2: one immediate transaction — materialize (re-validating
        # that each precomputed plan still matches the site's version), pick
        # the claimable segment, insert the dispatch atomically.
        with self.db.immediate() as conn:
            for site in conn.execute("SELECT * FROM sites").fetchall():
                day = local_date_at(instant, get_timezone(site["timezone"]))
                day_str = day.isoformat()
                plan = plans.get(site["id"])
                precomputed = (
                    plan[2]
                    if plan is not None
                    and plan[0] == day_str
                    and plan[1] == site["window_ver"]
                    else None
                )
                self._ensure_day_locked(conn, site, day, precomputed)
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
                # Defensive backstop only: BEGIN IMMEDIATE plus the in-process
                # lock already serialize writers, so the UNIQUE index should
                # never actually fire.  If it ever does, the loser simply
                # finds nothing to hand out.
                return None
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
        """Inspect the materialized window for one site/local day (for demos).

        Fast path is a single read snapshot (no writes, so it cannot hit the
        WAL read->write upgrade race that used to 500 when another process
        claimed concurrently).  The slow path computes segments with no lock
        held — a window edit in the same process goes through while we
        crunch — then commits in a short immediate transaction that
        re-validates the window version, so the response always shows one
        coherent version: window, version, status and UTC segments agree.
        """
        day_str = day.isoformat()

        # Fast path: already materialized for the current window version.
        # One explicit read transaction, so site, daily_windows and segments
        # come from a single WAL snapshot (plain SELECTs would autocommit
        # into separate snapshots and could mix versions).
        with self.db.snapshot() as conn:
            site = conn.execute(
                "SELECT * FROM sites WHERE id = ?", (site_id,)
            ).fetchone()
            if site is None:
                raise KeyError(f"site {site_id} not found")
            dw = conn.execute(
                "SELECT * FROM daily_windows"
                " WHERE site_id = ? AND local_date = ?",
                (site_id, day_str),
            ).fetchone()
            if dw is not None and dw["window_ver"] == site["window_ver"]:
                segs = conn.execute(
                    """
                    SELECT seg_index, start_utc, end_utc
                      FROM window_segments
                     WHERE site_id = ? AND local_date = ?
                     ORDER BY seg_index
                    """,
                    (site_id, day_str),
                ).fetchall()
                return _day_schedule_dict(site, dw, segs)

        # Slow path: first materialization (or a stale version).  Compute
        # outside any lock/transaction; a concurrent claim or window edit
        # commits freely while we walk the minutes.
        segments = self._compute_day_segments(site, day)
        computed_ver = site["window_ver"]

        with self.db.immediate() as conn:
            # Re-read inside the write transaction: the window may have been
            # edited (or the day materialized) while we computed.
            site = conn.execute(
                "SELECT * FROM sites WHERE id = ?", (site_id,)
            ).fetchone()
            if site is None:
                raise KeyError(f"site {site_id} not found")
            if site["window_ver"] != computed_ver:
                # Window changed under us: recompute for the version we now
                # hold (the write lock keeps it stable for this transaction).
                segments = self._compute_day_segments(site, day)
            dw = conn.execute(
                "SELECT * FROM daily_windows"
                " WHERE site_id = ? AND local_date = ?",
                (site_id, day_str),
            ).fetchone()
            if dw is None or dw["window_ver"] != site["window_ver"]:
                self._store_day(
                    conn, site_id, day_str, site["window_ver"], segments
                )
                dw = conn.execute(
                    "SELECT * FROM daily_windows"
                    " WHERE site_id = ? AND local_date = ?",
                    (site_id, day_str),
                ).fetchone()
            segs = conn.execute(
                """
                SELECT seg_index, start_utc, end_utc
                  FROM window_segments
                 WHERE site_id = ? AND local_date = ?
                 ORDER BY seg_index
                """,
                (site_id, day_str),
            ).fetchall()
            return _day_schedule_dict(site, dw, segs)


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


def _day_schedule_dict(
    site: sqlite3.Row, dw: sqlite3.Row, segs: list[sqlite3.Row]
) -> dict:
    """Build the schedule response from rows read in ONE transaction, so
    window, version, day status and UTC segments always belong to the same
    window version (``dw.window_ver == site.window_ver`` by construction)."""
    return {
        "site_id": site["id"],
        "site_code": site["code"],
        "timezone": site["timezone"],
        "local_date": dw["local_date"],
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
