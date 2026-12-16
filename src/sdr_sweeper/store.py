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

    from sdr_sweeper.models import Bin, IsmEvent, Signal, SweepWindow

DEFAULT_DB = Path("data/sdr.db")
BUSY_TIMEOUT_S = 30.0
MAX_IMPORT_RECORD_BYTES = (1 << 20) - 1024
# Indexes added by _migrate; a database holding all of them is up to date.
_MIGRATION_INDEXES = frozenset(
    {"runs_import_key", "sweep_bins_window_freq", "ism_events_run", "observations_run"}
)
_READ_SCHEMA_OBJECTS = {
    "runs",
    "ism_events",
    "devices",
    "sweep_bins",
    "signals",
    "observations",
    "sweep_windows",
}
_SCHEMA_OBJECTS = {
    *_READ_SCHEMA_OBJECTS,
    "observations_key",
    "sweep_import_attempts",
    *_MIGRATION_INDEXES,
}
_READ_SCHEMA_COLUMNS = {
    "runs": {"parent_id"},
    "sweep_bins": {"window_id"},
    "signals": {"window_id"},
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id          INTEGER PRIMARY KEY,
    kind        TEXT NOT NULL,                    -- ism|sweep|survey|iq|adsb|import
    started_at  TEXT NOT NULL,                    -- ISO 8601 UTC
    ended_at    TEXT,
    params      TEXT NOT NULL,                    -- JSON of the capture settings
    status      TEXT NOT NULL DEFAULT 'running',  -- running|ok|failed|interrupted
    note        TEXT
);

CREATE TABLE IF NOT EXISTS sweep_windows (
    id          INTEGER PRIMARY KEY,
    run_id      INTEGER NOT NULL REFERENCES runs(id),
    ordinal     INTEGER NOT NULL,
    started_at  TEXT NOT NULL,
    ended_at    TEXT NOT NULL,
    bin_hz      REAL NOT NULL,
    hop_count   INTEGER NOT NULL,
    bin_count   INTEGER NOT NULL,
    coverage    TEXT NOT NULL,
    complete    INTEGER NOT NULL DEFAULT 1,
    UNIQUE (run_id, ordinal)
);

CREATE TABLE IF NOT EXISTS sweep_import_attempts (
    snapshot_path TEXT PRIMARY KEY NOT NULL,
    run_id        INTEGER UNIQUE REFERENCES runs(id)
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
    readable = False
    if path.exists():
        with closing(connect_read_only(path)) as conn:
            present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
            readable = present >= _READ_SCHEMA_OBJECTS and all(
                required
                <= {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for table, required in _READ_SCHEMA_COLUMNS.items()
            )
            if readable and present >= _SCHEMA_OBJECTS:
                return
    try:
        with closing(connect(path)):
            pass
    except sqlite3.OperationalError as exc:
        # An extended SQLite result includes the primary code in its low byte.
        error_code = getattr(exc, "sqlite_errorcode", 0)
        if not readable or error_code & 0xFF != sqlite3.SQLITE_READONLY:
            raise


def connect(path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    """Open (creating if needed) the database at ``path`` and apply the schema."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # Wait out another writer's short transaction instead of failing at once.
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add window and parent links without rewriting legacy captures."""
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
    if present.issuperset(_MIGRATION_INDEXES):
        return
    columns = (
        ("runs", "parent_id", "INTEGER REFERENCES runs(id)"),
        ("runs", "import_key", "TEXT"),
        ("sweep_bins", "window_id", "INTEGER REFERENCES sweep_windows(id)"),
        ("signals", "window_id", "INTEGER REFERENCES sweep_windows(id)"),
    )
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for table, name, definition in columns:
            names = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if name not in names:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
        conn.execute("CREATE INDEX IF NOT EXISTS runs_parent ON runs(parent_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS signals_window ON signals(window_id)")
        # Reports look up each signal's peak bin within its window.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS sweep_bins_window_freq"
            " ON sweep_bins(window_id, freq_hz)"
        )
        conn.execute("DROP INDEX IF EXISTS sweep_bins_window")
        # Run reports read the decoded packets and observations of a scope.
        conn.execute("CREATE INDEX IF NOT EXISTS ism_events_run ON ism_events(run_id)")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS observations_run ON observations(run_id)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS runs_import_key ON runs(import_key)"
        )


def start_run(  # noqa: PLR0913 - public run fields
    conn: sqlite3.Connection,
    kind: str,
    params: dict[str, Any],
    *,
    parent_id: int | None = None,
    import_key: str | None = None,
    commit: bool = True,
) -> int:
    """Record the start of a capture and return its run id."""
    cur = conn.execute(
        "INSERT INTO runs (kind, started_at, params, parent_id, import_key)"
        " VALUES (?, ?, ?, ?, ?)",
        (kind, utc_now(), json.dumps(params, sort_keys=True), parent_id, import_key),
    )
    if commit:
        conn.commit()
    if cur.lastrowid is None:  # pragma: no cover - sqlite always sets it on INSERT
        msg = "SQLite did not return a row id for the new run"
        raise RuntimeError(msg)
    return cur.lastrowid


def update_run_params(
    conn: sqlite3.Connection, run_id: int, params: dict[str, Any]
) -> None:
    """Update capture metadata within the caller's transaction."""
    conn.execute(
        "UPDATE runs SET params = ? WHERE id = ?", (json.dumps(params), run_id)
    )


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
    conn: sqlite3.Connection,
    run_id: int,
    bins: Iterable[Bin],
    *,
    window_id: int | None = None,
    commit: bool = True,
) -> None:
    """Store the bins of one sweep."""
    conn.executemany(
        "INSERT INTO sweep_bins (run_id, ts, freq_hz, power_db, window_id)"
        " VALUES (?, ?, ?, ?, ?)",
        ((run_id, b.ts, b.freq_hz, b.power_db, window_id) for b in bins),
    )
    if commit:
        conn.commit()


def add_signals(
    conn: sqlite3.Connection,
    run_id: int,
    signals: Iterable[Signal],
    *,
    window_id: int | None = None,
    commit: bool = True,
) -> None:
    """Store the signals detected in one sweep."""
    conn.executemany(
        "INSERT INTO signals"
        " (run_id, low_hz, high_hz, peak_hz, peak_db, floor_db, snr_db, band,"
        " window_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                window_id,
            )
            for s in signals
        ),
    )
    if commit:
        conn.commit()


def add_window_metadata(
    conn: sqlite3.Connection, run_id: int, ordinal: int, window: SweepWindow
) -> int:
    """Store window metadata in the caller's transaction and return its ID."""
    cursor = conn.execute(
        "INSERT INTO sweep_windows"
        " (run_id, ordinal, started_at, ended_at, bin_hz, hop_count, bin_count,"
        " coverage)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            ordinal,
            window.started_at,
            window.ended_at,
            window.bin_hz,
            window.hop_count,
            len(window.bins),
            json.dumps(window.coverage),
        ),
    )
    window_id = cursor.lastrowid
    if window_id is None:  # pragma: no cover - SQLite assigns the row id
        msg = "SQLite did not return a sweep window id"
        raise RuntimeError(msg)
    return window_id


def add_window(
    conn: sqlite3.Connection,
    run_id: int,
    ordinal: int,
    window: SweepWindow,
    signals: Iterable[Signal],
) -> None:
    """Store a window and its measurements inside the caller's transaction."""
    window_id = add_window_metadata(conn, run_id, ordinal, window)
    add_bins(conn, run_id, window.bins, window_id=window_id, commit=False)
    add_signals(conn, run_id, signals, window_id=window_id, commit=False)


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


def require_run(conn: sqlite3.Connection, run_id: int, *kinds: str) -> None:
    """Check that a requested parent exists and has the expected role."""
    row = conn.execute(
        "SELECT kind, EXISTS (SELECT 1 FROM sweep_import_attempts"
        " WHERE run_id = runs.id) AS importing FROM runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if row is None or (kinds and row["kind"] not in kinds):
        msg = f"no {' or '.join(kinds) or 'capture'} run with id {run_id}"
        raise ValueError(msg)
    if row["importing"]:
        msg = f"sweep import run {run_id} is pending. Link findings after it finishes."
        raise ValueError(msg)


def record_observations(  # noqa: PLR0913 - public observation fields
    conn: sqlite3.Connection,
    source: str,
    kind: str,
    items: list[dict[str, Any]],
    *,
    key_field: str | None = None,
    note: str | None = None,
    capture_run_id: int | None = None,
) -> dict[str, int]:
    """Import a batch as a new run, optionally linked to its original capture."""
    if capture_run_id is not None:
        require_run(conn, capture_run_id)
    params = {"source": source, "kind": kind, "items": len(items), "key": key_field}
    keyed = (
        (
            str(item[key_field])
            if key_field and item.get(key_field) is not None
            else None,
            item,
        )
        for item in items
    )
    previous_limit = conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_IMPORT_RECORD_BYTES)
    try:
        with conn:
            run_id = start_run(
                conn, "import", params, parent_id=capture_run_id, commit=False
            )
            saved = add_observations(conn, run_id, source, kind, keyed, commit=False)
            finish_run(conn, run_id, "ok", note, commit=False)
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_TOOBIG:
            raise
        limit = conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
        msg = (
            f"An encoded import record exceeds the {limit}-byte SQLite limit."
            " Shorten the observation, its metadata, or the run note."
        )
        raise ValueError(msg) from exc
    finally:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, previous_limit)
    return {"run_id": run_id, "saved": saved}
