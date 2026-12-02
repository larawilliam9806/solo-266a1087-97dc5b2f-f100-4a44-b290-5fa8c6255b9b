"""SQLite persistence (WAL) and schema management."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sites (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    timezone      TEXT NOT NULL,
    start_min     INTEGER NOT NULL CHECK (start_min >= 0 AND start_min < 1440),
    end_min       INTEGER NOT NULL CHECK (end_min > start_min AND end_min <= 1440),
    window_ver    INTEGER NOT NULL DEFAULT 1,
    updated_at    TEXT NOT NULL
);

-- One row per (site, local day): whether the window exists on that day and
-- which window version the materialized segments were generated from.
-- A day whose whole window is swallowed by a spring-forward gap keeps a row
-- with status 'skipped' and no segments, so we never recompute it.
CREATE TABLE IF NOT EXISTS daily_windows (
    site_id        INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    local_date     TEXT NOT NULL,
    window_ver     INTEGER NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('open', 'skipped')),
    PRIMARY KEY (site_id, local_date)
);

-- Materialized UTC segments for one local day.  A normal day has one row, a
-- fall-back day has two (both repeated periods are claimable).
CREATE TABLE IF NOT EXISTS window_segments (
    site_id        INTEGER NOT NULL REFERENCES sites(id) ON DELETE CASCADE,
    local_date     TEXT NOT NULL,
    seg_index      INTEGER NOT NULL,
    start_utc      TEXT NOT NULL,
    end_utc        TEXT NOT NULL,
    PRIMARY KEY (site_id, local_date, seg_index)
);

-- Exactly one dispatch per site per local day.  This unique index is the
-- hard guarantee under concurrent claims and process restarts.
CREATE TABLE IF NOT EXISTS dispatches (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    site_id        INTEGER NOT NULL REFERENCES sites(id),
    local_date     TEXT NOT NULL,
    dispatched_utc TEXT NOT NULL,
    -- Snapshot of the window in force when the task was dispatched, so old
    -- tasks stay explainable after a later window edit.
    start_min      INTEGER NOT NULL,
    end_min        INTEGER NOT NULL,
    UNIQUE (site_id, local_date)
);

CREATE INDEX IF NOT EXISTS idx_segments_open
    ON window_segments(start_utc, end_utc);
CREATE INDEX IF NOT EXISTS idx_dispatches_lookup
    ON dispatches(site_id, local_date);
"""


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        # Serializes write transactions inside this process; the unique index
        # plus BEGIN IMMEDIATE remain the cross-process/cross-thread safety net.
        self._lock = threading.RLock()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def connection(self):
        """Yield a connection, committing on success / rolling back on error,
        and always closing it (the bare sqlite3 context manager does not)."""
        conn = self.connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.connection() as conn:
            conn.executescript(SCHEMA)

    @property
    def lock(self) -> threading.RLock:
        return self._lock
