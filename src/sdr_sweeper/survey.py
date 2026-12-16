# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Import recorded sweeps and manage repeated live passes."""

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import shutil
import sqlite3
import tempfile
import time
from contextlib import nullcontext, suppress
from dataclasses import asdict, replace
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sdr_sweeper import store, sweep
from sdr_sweeper.tools import CaptureCancelledError, CaptureProcess, exclusive_file_lock

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

    from sdr_sweeper.models import Signal, SweepWindow


type _PreparedWindow = tuple[int, SweepWindow, list[Signal]]

IMPORT_PARSER_VERSION = 1
IMPORT_BATCH_SECONDS = 1.0
IMPORT_BATCH_WINDOWS = 32
IMPORT_BATCH_ROWS = 16_384
IMPORT_SNAPSHOT_PREFIX = "sweep-import-"


def validate_threshold(threshold_db: float) -> None:
    """Require a finite power margin above the local noise floor."""
    if not math.isfinite(threshold_db) or threshold_db < 0:
        msg = "the threshold must be finite and nonnegative"
        raise ValueError(msg)


def import_sweep(  # noqa: PLR0913 - capture source and replay settings
    conn: sqlite3.Connection,
    source: Path,
    raw_dir: Path,
    *,
    engine: str,
    timezone: str | None = None,
    threshold_db: float = 8.0,
) -> dict[str, Any]:
    """Preserve each pass from a CSV snapshot and reuse identical imports."""
    validate_threshold(threshold_db)
    if engine not in sweep.ENGINES:
        msg = f"unknown sweep engine {engine!r}"
        raise ValueError(msg)
    try:
        zone = ZoneInfo(timezone) if timezone is not None else None
    except ZoneInfoNotFoundError as exc:
        msg = f"unknown time zone {timezone!r}"
        raise ValueError(msg) from exc
    params = {
        "engine": engine,
        "timezone": timezone or ("UTC" if engine == "soapy_power" else "local"),
        "threshold_db": threshold_db,
        "source": str(source.resolve()),
    }
    db_file = conn.execute(
        "SELECT file FROM pragma_database_list WHERE name = 'main'"
    ).fetchone()[0]
    lock = (
        exclusive_file_lock(
            Path(f"{Path(db_file).resolve()}.import.lock"),
            "another CSV import is active for this database. Retry after it finishes.",
        )
        if db_file
        else nullcontext()  # Each private in-memory database has its own connection.
    )
    with lock:
        attempts = conn.execute(
            "SELECT snapshot_path FROM sweep_import_attempts"
        ).fetchall()
        for row in attempts:
            _discard_attempt(
                conn,
                Path(row["snapshot_path"]),
                "interrupted",
                "import process stopped",
            )
        raw_dir.mkdir(parents=True, exist_ok=True)
        # A private directory reserves the name even when several databases
        # use this raw directory. Only an empty directory precedes the journal.
        directory = Path(
            tempfile.mkdtemp(dir=raw_dir.resolve(), prefix=IMPORT_SNAPSHOT_PREFIX)
        )
        staged = directory / f"{directory.name}.csv"
        return _import_snapshot(conn, source, staged, params, zone)


def _import_snapshot(
    conn: sqlite3.Connection,
    source: Path,
    staged: Path,
    params: dict[str, Any],
    zone: ZoneInfo | None,
) -> dict[str, Any]:
    # Journal the name before creating the file so a retry can recover it even
    # if the process stops during the copy, before there is a capture run.
    try:
        with conn:
            conn.execute(
                "INSERT INTO sweep_import_attempts (snapshot_path) VALUES (?)",
                (str(staged),),
            )
    except BaseException:
        with suppress(OSError):
            staged.parent.rmdir()
        raise
    try:
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as snapshot, source.open("rb") as original:
            shutil.copyfileobj(original, snapshot)
        with staged.open("rb") as data:
            params["sha256"] = hashlib.file_digest(data, "sha256").hexdigest()
        # Distinguish default local-time imports when the host time zone changes.
        zone_key = (
            (time.tzname, time.timezone, time.altzone)
            if params["timezone"] == "local"
            else None
        )
        identity = json.dumps(
            [
                IMPORT_PARSER_VERSION,
                params["sha256"],
                params["engine"],
                params["timezone"],
                zone_key,
                params["threshold_db"],
            ]
        )
        if (existing := _existing_import(conn, identity)) is not None:
            _remove_snapshot(conn, staged)
            return existing
        return _save_import(conn, staged, params, identity, zone)
    except BaseException as exc:
        conn.rollback()
        status = "failed" if isinstance(exc, Exception) else "interrupted"
        # A cleanup error leaves the journal available to the next importer.
        with suppress(OSError, sqlite3.Error):
            _discard_attempt(conn, staged, status, str(exc) or None)
        raise


def _existing_import(conn: sqlite3.Connection, identity: str) -> dict[str, Any] | None:
    current = conn.execute(
        "SELECT id FROM runs WHERE import_key = ? AND status = 'ok'", (identity,)
    ).fetchone()
    if current is None:
        return None
    count = conn.execute(
        "SELECT COUNT(*) FROM sweep_windows WHERE run_id = ?", (current["id"],)
    ).fetchone()[0]
    return {"run_id": current["id"], "windows": count, "reused": True}


def _remove_snapshot(conn: sqlite3.Connection, staged: Path) -> None:
    if (
        not staged.is_absolute()
        or not staged.stem.startswith(IMPORT_SNAPSHOT_PREFIX)
        or staged.name != f"{staged.parent.name}.csv"
        or staged.parent.is_symlink()
    ):
        msg = f"invalid snapshot path in sweep import journal: {staged}"
        raise ValueError(msg)
    staged.unlink(missing_ok=True)
    try:
        staged.parent.rmdir()
    except OSError as exc:
        if exc.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
            raise
    with conn:
        conn.execute(
            "DELETE FROM sweep_import_attempts WHERE snapshot_path = ?", (str(staged),)
        )


def _discard_attempt(
    conn: sqlite3.Connection, staged: Path, status: str, note: str | None
) -> None:
    attempt = conn.execute(
        "SELECT a.run_id, r.status FROM sweep_import_attempts a"
        " LEFT JOIN runs r ON r.id = a.run_id WHERE a.snapshot_path = ?",
        (str(staged),),
    ).fetchone()
    if attempt is None:
        return  # The snapshot may already belong to a completed run.
    if attempt["run_id"] is not None:
        if attempt["status"] == "running":
            store.finish_run(conn, attempt["run_id"], status, note)
        _discard_windows(conn, attempt["run_id"])
    _remove_snapshot(conn, staged)


def _discard_windows(conn: sqlite3.Connection, run_id: int) -> None:
    for table in ("sweep_bins", "signals", "sweep_windows"):
        while True:
            with conn:
                deleted = conn.execute(
                    f"DELETE FROM {table} WHERE rowid IN"  # noqa: S608 - fixed table names
                    f" (SELECT rowid FROM {table} WHERE run_id = ? LIMIT ?)",
                    (run_id, IMPORT_BATCH_ROWS),
                ).rowcount
            if deleted < IMPORT_BATCH_ROWS:
                break


def _window_batches(
    windows: Iterable[SweepWindow], detect: sweep.DetectSettings
) -> Iterator[list[_PreparedWindow]]:
    """Prepare bounded batches without holding a SQLite write transaction."""
    pending: list[_PreparedWindow] = []
    rows = 0
    deadline = time.monotonic() + IMPORT_BATCH_SECONDS
    for ordinal, window in enumerate(windows, 1):
        signals = sweep.find_signals(window.bins, detect, bin_hz=window.bin_hz)
        window_rows = len(window.bins) + len(signals)
        if pending and rows + window_rows > IMPORT_BATCH_ROWS:
            yield pending
            pending, rows = [], 0
            deadline = time.monotonic() + IMPORT_BATCH_SECONDS
        pending.append((ordinal, window, signals))
        rows += window_rows
        if (
            rows >= IMPORT_BATCH_ROWS
            or len(pending) >= IMPORT_BATCH_WINDOWS
            or time.monotonic() >= deadline
        ):
            yield pending
            pending, rows = [], 0
            deadline = time.monotonic() + IMPORT_BATCH_SECONDS
    if pending:
        yield pending


def _write_batch(
    conn: sqlite3.Connection, run_id: int, batch: list[_PreparedWindow]
) -> None:
    ordinal, window, signals = batch[0]
    if len(window.bins) + len(signals) <= IMPORT_BATCH_ROWS:
        with conn:
            for ordinal, window, signals in batch:
                store.add_window(conn, run_id, ordinal, window, signals)
        return
    # An oversized window is the only one in its batch. Its running import
    # remains ineligible for reports and links while we write the measurements.
    with conn:
        window_id = store.add_window_metadata(conn, run_id, ordinal, window)
    for bins in batched(window.bins, IMPORT_BATCH_ROWS, strict=False):
        store.add_bins(conn, run_id, bins, window_id=window_id)
    for chunk in batched(signals, IMPORT_BATCH_ROWS, strict=False):
        store.add_signals(conn, run_id, chunk, window_id=window_id)


def _store_windows(
    conn: sqlite3.Connection,
    run_id: int,
    staged: Path,
    params: dict[str, Any],
    zone: ZoneInfo | None,
) -> int:
    """Write each pass, committing often so other captures can still write."""
    detect = sweep.DetectSettings(threshold_db=params["threshold_db"])
    count = bins = 0
    with staged.open(encoding="utf-8-sig") as csv_file:
        windows = sweep.parse_windows(
            sweep.complete_lines(csv_file), engine=params["engine"], zone=zone
        )
        for batch in _window_batches(windows, detect):
            _write_batch(conn, run_id, batch)
            count += len(batch)
            bins += sum(len(window.bins) for _, window, _ in batch)
    if bins == 0:
        msg = "the sweep CSV contains no usable power bins"
        raise ValueError(msg)
    return count


def _save_import(
    conn: sqlite3.Connection,
    staged: Path,
    params: dict[str, Any],
    identity: str,
    zone: ZoneInfo | None,
) -> dict[str, Any]:
    with conn:
        run_id = store.start_run(conn, "sweep", params, commit=False)
        conn.execute(
            "UPDATE sweep_import_attempts SET run_id = ? WHERE snapshot_path = ?",
            (run_id, str(staged)),
        )
    count = _store_windows(conn, run_id, staged, params, zone)
    with conn:
        conn.execute(
            "UPDATE sweep_windows SET complete = 0 WHERE run_id = ?"
            " AND (bin_count = 0 OR hop_count <"
            " (SELECT MAX(hop_count) FROM sweep_windows WHERE run_id = ?))",
            (run_id, run_id),
        )
        params["artifact"] = str(staged)
        store.update_run_params(conn, run_id, params)
        conn.execute("UPDATE runs SET import_key = ? WHERE id = ?", (identity, run_id))
        store.finish_run(conn, run_id, "ok", commit=False)
        conn.execute(
            "DELETE FROM sweep_import_attempts WHERE snapshot_path = ?", (str(staged),)
        )
    return {"run_id": run_id, "windows": count, "reused": False}


def verification_settings(settings: sweep.SweepSettings) -> sweep.SweepSettings:
    """Move the tuning grid inside the original range at a lower gain."""
    shift = min(1_000_000, (settings.stop_hz - settings.start_hz) // 4)
    return replace(
        settings,
        start_hz=settings.start_hz + shift,
        gain=settings.gain - min(10, max(0, settings.gain)),
    )


def capture(  # noqa: PLR0913 - capture settings, destination and cancellation
    conn: sqlite3.Connection,
    ranges: Sequence[sweep.SweepSettings],
    raw_dir: Path,
    *,
    passes: int = 2,
    verify: bool = False,
    threshold_db: float = 8.0,
    control: CaptureProcess | None = None,
) -> dict[str, Any]:
    """Run passes under a shared receiver reservation and keep completed children."""
    if not ranges or passes <= 0:
        msg = "a survey needs at least one range and a positive pass count"
        raise ValueError(msg)
    validate_threshold(threshold_db)
    for settings in ranges:
        sweep.validate_settings(settings)
        if verify:
            sweep.validate_settings(verification_settings(settings))
    run_id = store.start_run(
        conn,
        "survey",
        {
            "ranges": [asdict(item) for item in ranges],
            "passes": passes,
            "verify": verify,
            "threshold_db": threshold_db,
        },
    )
    children: list[int] = []
    status = "ok"
    note = None
    control = control or CaptureProcess()
    detect = sweep.DetectSettings(threshold_db=threshold_db)
    try:
        with control.receiver():
            for settings in ranges:
                jobs = [(settings, False)] * passes
                if verify:
                    jobs.append((verification_settings(settings), True))
                for job, verification in jobs:
                    control.check_cancelled()
                    result = sweep.capture(
                        conn,
                        job,
                        raw_dir,
                        detect,
                        control=control,
                        parent_id=run_id,
                        verification=verification,
                    )
                    children.append(result.run_id)
                    if result.status != "ok":
                        store.finish_run(conn, run_id, result.status, result.note)
                        return {
                            "run_id": run_id,
                            "status": result.status,
                            "passes": children,
                            "note": result.note,
                        }
    except CaptureCancelledError, KeyboardInterrupt:
        status = "interrupted"
    except (OSError, ValueError, sqlite3.Error) as exc:
        conn.rollback()
        status, note = "failed", str(exc)
    store.finish_run(conn, run_id, status, note)
    return {"run_id": run_id, "status": status, "passes": children, "note": note}
