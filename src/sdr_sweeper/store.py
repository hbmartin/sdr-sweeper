# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""SQLite store for everything sdr-sweeper captures.

One file holds every run, every decoded packet and every sweep, so history can
be queried later with plain SQL (``sqlite3 data/sdr.db``) by a person or by
Claude.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sdr_sweeper.models import Bin, IsmEvent, Signal

DEFAULT_DB = Path("data/sdr.db")
_SCHEMA_OBJECTS = {
    "runs",
    "ism_events",
    "devices",
    "sweep_bins",
    "signals",
    "observations",
    "observations_key",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,                    -- 'ism' | 'sweep' | 'import'
    started_at  TEXT NOT NULL,                    -- ISO 8601 UTC
    ended_at    TEXT,
    params      TEXT NOT NULL,                    -- JSON of the capture settings
    status      TEXT NOT NULL DEFAULT 'running',  -- running|ok|failed|interrupted
    note        TEXT
);

CREATE TABLE IF NOT EXISTS ism_events (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER NOT NULL REFERENCES runs(id),
    ts         TEXT NOT NULL,
    model      TEXT NOT NULL,
    device_id  TEXT,
    channel    TEXT,
    freq_mhz   REAL,
    rssi       REAL,
    snr        REAL,
    raw        TEXT NOT NULL                      -- full rtl_433 JSON line
);
CREATE INDEX IF NOT EXISTS ism_events_device ON ism_events(model, device_id);

CREATE TABLE IF NOT EXISTS sweep_bins (
    run_id    INTEGER NOT NULL REFERENCES runs(id),
    ts        TEXT NOT NULL,
    freq_hz   INTEGER NOT NULL,
    power_db  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sweep_bins_run ON sweep_bins(run_id, freq_hz);

CREATE TABLE IF NOT EXISTS signals (
    id        INTEGER PRIMARY KEY,
    run_id    INTEGER NOT NULL REFERENCES runs(id),
    low_hz    INTEGER NOT NULL,
    high_hz   INTEGER NOT NULL,
    peak_hz   INTEGER NOT NULL,
    peak_db   REAL NOT NULL,
    floor_db  REAL NOT NULL,
    snr_db    REAL NOT NULL,
    band      TEXT
);
CREATE INDEX IF NOT EXISTS signals_run ON signals(run_id);

-- Findings saved from other tools, e.g. AetherLink aircraft, ships or pagers.
CREATE TABLE IF NOT EXISTS observations (
    id      INTEGER PRIMARY KEY,
    run_id  INTEGER NOT NULL REFERENCES runs(id),
    ts      TEXT NOT NULL,
    source  TEXT NOT NULL,                       -- e.g. 'aetherlink'
    kind    TEXT NOT NULL,                       -- e.g. 'aircraft', 'vessel'
    key     TEXT,                                -- stable identity: ICAO, MMSI...
    data    TEXT NOT NULL                        -- the item as JSON
);
CREATE INDEX IF NOT EXISTS observations_key ON observations(kind, key);

-- One row per physical device rtl_433 has heard, across all runs.
CREATE VIEW IF NOT EXISTS devices AS
SELECT model,
       device_id,
       channel,
       COUNT(*)            AS packets,
       MIN(ts)             AS first_seen,
       MAX(ts)             AS last_seen,
       ROUND(AVG(rssi), 1) AS avg_rssi,
       ROUND(AVG(freq_mhz), 3) AS freq_mhz
FROM ism_events
GROUP BY model, device_id, channel;
"""


def utc_now() -> str:
    """Return the current time as an ISO 8601 UTC string."""
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect_read_only(path: Path) -> sqlite3.Connection:
    """Open an existing survey without applying schema changes."""
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def prepare(path: Path) -> None:
    """Initialize or upgrade a survey when its schema needs writing."""
    if path.exists():
        with closing(connect_read_only(path)) as conn:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
        if present >= _SCHEMA_OBJECTS:
            return
    with closing(connect(path)):
        pass


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    """Open (creating if needed) the database at ``path`` and apply the schema."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
    except BaseException:
        conn.close()
        raise
    return conn


def start_run(
    conn: sqlite3.Connection, kind: str, params: dict[str, Any], *, commit: bool = True
) -> int:
    """Record the start of a capture and return its run id."""
    cur = conn.execute(
        "INSERT INTO runs (kind, started_at, params) VALUES (?, ?, ?)",
        (kind, utc_now(), json.dumps(params, sort_keys=True)),
    )
    if commit:
        conn.commit()
    if cur.lastrowid is None:  # pragma: no cover - sqlite always sets it on INSERT
        msg = "SQLite did not return a row id for the new run"
        raise RuntimeError(msg)
    return cur.lastrowid


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    note: str | None = None,
    *,
    commit: bool = True,
) -> None:
    """Mark a run as finished with ``status`` and an optional note."""
    conn.execute(
        "UPDATE runs SET ended_at = ?, status = ?, note = ? WHERE id = ?",
        (utc_now(), status, note, run_id),
    )
    if commit:
        conn.commit()


def add_ism_event(conn: sqlite3.Connection, run_id: int, event: IsmEvent) -> None:
    """Store one decoded rtl_433 packet."""
    conn.execute(
        "INSERT INTO ism_events"
        " (run_id, ts, model, device_id, channel, freq_mhz, rssi, snr, raw)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            event.ts,
            event.model,
            event.device_id,
            event.channel,
            event.freq_mhz,
            event.rssi,
            event.snr,
            event.raw,
        ),
    )
    conn.commit()


def add_bins(
    conn: sqlite3.Connection, run_id: int, bins: Iterable[Bin], *, commit: bool = True
) -> None:
    """Store the bins of one sweep."""
    conn.executemany(
        "INSERT INTO sweep_bins (run_id, ts, freq_hz, power_db) VALUES (?, ?, ?, ?)",
        ((run_id, b.ts, b.freq_hz, b.power_db) for b in bins),
    )
    if commit:
        conn.commit()


def add_signals(
    conn: sqlite3.Connection,
    run_id: int,
    signals: Iterable[Signal],
    *,
    commit: bool = True,
) -> None:
    """Store the signals detected in one sweep."""
    conn.executemany(
        "INSERT INTO signals"
        " (run_id, low_hz, high_hz, peak_hz, peak_db, floor_db, snr_db, band)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            (
                run_id,
                s.low_hz,
                s.high_hz,
                s.peak_hz,
                round(s.peak_db, 2),
                round(s.floor_db, 2),
                round(s.snr_db, 2),
                s.band,
            )
            for s in signals
        ),
    )
    if commit:
        conn.commit()


def add_observations(  # noqa: PLR0913 - the row fields and transaction option
    conn: sqlite3.Connection,
    run_id: int,
    source: str,
    kind: str,
    items: Iterable[tuple[str | None, dict[str, Any]]],
    *,
    commit: bool = True,
) -> int:
    """Store ``(key, data)`` items found by another tool; return how many."""
    ts = utc_now()
    rows = [
        (run_id, ts, source, kind, key, json.dumps(data, sort_keys=True))
        for key, data in items
    ]
    conn.executemany(
        "INSERT INTO observations (run_id, ts, source, kind, key, data)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    if commit:
        conn.commit()
    return len(rows)
