# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Import recorded sweeps and manage repeated live passes."""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import shutil
import sqlite3
import tempfile
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sdr_sweeper import store, sweep
from sdr_sweeper.tools import CaptureCancelledError, CaptureProcess

if TYPE_CHECKING:
    from collections.abc import Sequence


def validate_threshold(threshold_db: float) -> None:
    """Require a finite power margin above the local noise floor."""
    if not math.isfinite(threshold_db) or threshold_db < 0:
        msg = "the threshold must be finite and nonnegative"
        raise ValueError(msg)


# Longest the import holds the write lock at a time. Each commit rewrites the
# index pages it touched, so much shorter batches slow large imports, while
# any SQLite client waits at least 5 s for a lock by default.
IMPORT_BATCH_SECONDS = 1.0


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
    raw_dir.mkdir(parents=True, exist_ok=True)
    staged: Path | None = None
    try:
        # The snapshot becomes the artifact. Its exclusive, random name cannot
        # collide with another database's files in a shared raw directory.
        with (
            source.open("rb") as original,
            tempfile.NamedTemporaryFile(
                dir=raw_dir, prefix="sweep-import-", suffix=".csv", delete=False
            ) as snapshot,
        ):
            staged = Path(snapshot.name).resolve()
            shutil.copyfileobj(original, snapshot)
        with staged.open("rb") as data:
            digest = hashlib.file_digest(data, "sha256").hexdigest()
        params = {
            "engine": engine,
            "timezone": timezone or ("UTC" if engine == "soapy_power" else "local"),
            "threshold_db": threshold_db,
            "source": str(source.resolve()),
            "sha256": digest,
        }
        # Distinguish default local-time imports when the host time zone changes.
        zone_key = (
            (time.tzname, time.timezone, time.altzone)
            if params["timezone"] == "local"
            else None
        )
        identity = json.dumps(
            [digest, engine, params["timezone"], zone_key, threshold_db]
        )
        result = _save_import(conn, staged, params, identity, zone)
    except BaseException:
        if staged is not None:
            staged.unlink(missing_ok=True)
        raise
    if result["reused"]:
        staged.unlink(missing_ok=True)
    return result


def _existing_import(conn: sqlite3.Connection, identity: str) -> dict[str, Any] | None:
    current = conn.execute(
        "SELECT id FROM runs WHERE import_key = ?", (identity,)
    ).fetchone()
    if current is None:
        return None
    count = conn.execute(
        "SELECT COUNT(*) FROM sweep_windows WHERE run_id = ?", (current["id"],)
    ).fetchone()[0]
    return {"run_id": current["id"], "windows": count, "reused": True}


def _discard_windows(conn: sqlite3.Connection, run_id: int) -> None:
    for table in ("sweep_bins", "signals", "sweep_windows"):
        conn.execute(f"DELETE FROM {table} WHERE run_id = ?", (run_id,))  # noqa: S608 - fixed table names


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
    deadline = time.monotonic() + IMPORT_BATCH_SECONDS
    with staged.open(encoding="utf-8-sig") as csv_file:
        for window in sweep.parse_windows(
            sweep.complete_lines(csv_file), engine=params["engine"], zone=zone
        ):
            count += 1
            bins += len(window.bins)
            signals = sweep.find_signals(window.bins, detect, bin_hz=window.bin_hz)
            store.add_window(conn, run_id, count, window, signals)
            if time.monotonic() >= deadline:
                conn.commit()
                deadline = time.monotonic() + IMPORT_BATCH_SECONDS
    conn.commit()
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
    if (existing := _existing_import(conn, identity)) is not None:
        return existing
    run_id = store.start_run(conn, "sweep", params)
    try:
        count = _store_windows(conn, run_id, staged, params, zone)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            # An identical import may have finished while this one was parsing.
            if (existing := _existing_import(conn, identity)) is not None:
                _discard_windows(conn, run_id)
                conn.execute("DELETE FROM runs WHERE id = ?", (run_id,))
                return existing
            conn.execute(
                "UPDATE sweep_windows SET complete = 0 WHERE run_id = ?"
                " AND (bin_count = 0 OR hop_count <"
                " (SELECT MAX(hop_count) FROM sweep_windows WHERE run_id = ?))",
                (run_id, run_id),
            )
            params["artifact"] = str(staged)
            store.update_run_params(conn, run_id, params)
            conn.execute(
                "UPDATE runs SET import_key = ? WHERE id = ?", (identity, run_id)
            )
            store.finish_run(conn, run_id, "ok", commit=False)
    except BaseException as exc:
        conn.rollback()
        status = "failed" if isinstance(exc, Exception) else "interrupted"
        # Keep the failed run in the history but not its partial measurements.
        with contextlib.suppress(sqlite3.Error), conn:
            _discard_windows(conn, run_id)
            store.finish_run(conn, run_id, status, str(exc) or None, commit=False)
        raise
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
