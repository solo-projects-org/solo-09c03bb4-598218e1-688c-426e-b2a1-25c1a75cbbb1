"""SQLite helpers and schema for the mileage-overlap review tool."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS segments (
    segment_no   TEXT PRIMARY KEY,
    road_section TEXT NOT NULL,
    lane         TEXT NOT NULL,
    start_m      TEXT NOT NULL,
    end_m        TEXT NOT NULL,
    revision     INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pairs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_uid     TEXT NOT NULL UNIQUE,
    a_no         TEXT NOT NULL REFERENCES segments(segment_no),
    b_no         TEXT NOT NULL REFERENCES segments(segment_no),
    state        TEXT NOT NULL CHECK (state IN ('pending', 'confirmed')),
    overlap_m    TEXT NOT NULL,
    token        TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    confirmed_at TEXT,
    UNIQUE (a_no, b_no),
    CHECK (a_no < b_no)
);

CREATE INDEX IF NOT EXISTS idx_pairs_a ON pairs(a_no);
CREATE INDEX IF NOT EXISTS idx_pairs_b ON pairs(b_no);
CREATE INDEX IF NOT EXISTS idx_pairs_state ON pairs(state);

-- Append-only audit trail. Pair rows are removed and recreated when an
-- involved segment is corrected, so the decision history lives here.
CREATE TABLE IF NOT EXISTS decisions (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    pair_uid   TEXT NOT NULL,
    a_no       TEXT NOT NULL,
    b_no       TEXT NOT NULL,
    pair_token TEXT NOT NULL,
    action     TEXT NOT NULL CHECK (action IN ('confirm', 'revoke', 'void')),
    reason     TEXT,
    at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_decisions_pair ON decisions(pair_uid);

CREATE TABLE IF NOT EXISTS batches (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at       TEXT NOT NULL,
    filename         TEXT,
    total            INTEGER NOT NULL,
    inserted         INTEGER NOT NULL,
    corrected        INTEGER NOT NULL,
    unchanged        INTEGER NOT NULL,
    pairs_created    INTEGER NOT NULL,
    pairs_removed    INTEGER NOT NULL,
    decisions_voided INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS batch_items (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id   INTEGER NOT NULL REFERENCES batches(id),
    line_no    INTEGER,
    segment_no TEXT NOT NULL,
    status     TEXT NOT NULL,
    detail     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items(batch_id);
"""


def now_iso() -> str:
    """UTC timestamp with a trailing Z, stable for display and audit."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path: str | Path) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    last_error: sqlite3.OperationalError | None = None
    for _attempt in range(5):
        conn = connect(path)
        try:
            # WAL lets readers (download/health/index) proceed while a batch is
            # being written.  Writers are serialised with BEGIN IMMEDIATE.
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            return
        except sqlite3.OperationalError as exc:  # concurrent first start
            last_error = exc
        finally:
            conn.close()
    assert last_error is not None
    raise last_error


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Exclusive write transaction: the whole batch commits or rolls back."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
