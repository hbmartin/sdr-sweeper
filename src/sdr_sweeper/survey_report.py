# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Build an evidence report from the windows and follow-ups of a capture."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from statistics import median
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence


_RUNS_IN_SCOPE = """
WITH RECURSIVE scope(id) AS (
    SELECT ?
    UNION ALL
    SELECT runs.id FROM runs JOIN scope ON runs.parent_id = scope.id
)
"""


@dataclass(slots=True)
class _Cluster:
    anchor: sqlite3.Row
    detections: dict[int, sqlite3.Row] = field(default_factory=dict)


def _legacy_window(
    conn: sqlite3.Connection, run: sqlite3.Row, signals: Sequence[sqlite3.Row]
) -> dict[str, Any]:
    params = json.loads(run["params"])
    bounds = conn.execute(
        "SELECT MIN(freq_hz), MAX(freq_hz), MIN(ts), MAX(ts), COUNT(*)"
        " FROM sweep_bins WHERE run_id = ?",
        (run["id"],),
    ).fetchone()
    if bounds[4]:
        coverage = [[bounds[0], bounds[1]]]
    else:
        coverage = [[row["low_hz"], row["high_hz"]] for row in signals]
    return {
        "id": None,
        "run_id": run["id"],
        "ordinal": 1,
        "hop_count": None,
        "started_at": bounds[2] or run["started_at"],
        "ended_at": bounds[3] or run["ended_at"],
        "bin_hz": params.get("bin_hz", 0),
        "bin_count": bounds[4],
        "coverage": coverage,
        "complete": True,
        "verification": params.get("verification", False),
        "legacy": True,
    }


def _windows(
    conn: sqlite3.Connection, runs: Sequence[sqlite3.Row]
) -> tuple[dict[int, dict[str, Any]], list[tuple[int, sqlite3.Row]]]:
    windows: dict[int, dict[str, Any]] = {}
    detections: list[tuple[int, sqlite3.Row]] = []
    for run in runs:
        if run["kind"] != "sweep" or run["status"] != "ok":
            continue
        rows = conn.execute(
            "SELECT * FROM sweep_windows WHERE run_id = ? ORDER BY ordinal",
            (run["id"],),
        ).fetchall()
        signals = conn.execute(
            """
            SELECT s.window_id, s.low_hz, s.high_hz, s.peak_hz, s.snr_db, s.band,
                (SELECT MIN(b.ts) FROM sweep_bins b WHERE b.run_id = s.run_id
                 AND b.freq_hz = s.peak_hz AND b.window_id IS s.window_id)
                 AS detected_at
            FROM signals s WHERE s.run_id = ?
            """,
            (run["id"],),
        ).fetchall()
        legacy_signals = [row for row in signals if row["window_id"] is None]
        if not rows or legacy_signals:
            windows[-run["id"]] = _legacy_window(conn, run, legacy_signals)
        verification = json.loads(run["params"]).get("verification", False)
        for row in rows:
            windows[row["id"]] = {
                **dict(row),
                "coverage": json.loads(row["coverage"]),
                "complete": bool(row["complete"]),
                "verification": verification,
                "legacy": False,
            }
        detections.extend((row["window_id"] or -run["id"], row) for row in signals)
    return windows, detections


def _clusters(
    windows: dict[int, dict[str, Any]], detections: list[tuple[int, sqlite3.Row]]
) -> list[_Cluster]:
    detections.sort(key=lambda hit: (-hit[1]["snr_db"], hit[1]["peak_hz"], hit[0]))
    # Match against the strongest detection so borderline hits cannot expand
    # a cluster until it reaches another carrier.
    clusters: list[_Cluster] = []
    for window_id, detection in detections:
        choices = []
        for cluster in clusters:
            anchor = cluster.anchor
            anchor_id = next(iter(cluster.detections))
            margin = max(windows[window_id]["bin_hz"], windows[anchor_id]["bin_hz"])
            if max(detection["low_hz"], anchor["low_hz"]) <= (
                min(detection["high_hz"], anchor["high_hz"]) + margin
            ):
                choices.append(cluster)
        choices.sort(
            key=lambda cluster: abs(cluster.anchor["peak_hz"] - detection["peak_hz"])
        )
        # A window holds at most one detection per cluster. A second carrier
        # from the same window belongs to the next match or a cluster of its own.
        target = next(
            (cluster for cluster in choices if window_id not in cluster.detections),
            None,
        )
        if target is None:
            clusters.append(_Cluster(detection, {window_id: detection}))
        else:
            target.detections[window_id] = detection
    return clusters


def _activity(cluster: _Cluster, windows: dict[int, dict[str, Any]]) -> dict[str, Any]:
    anchor = cluster.anchor
    peak_hz = round(median(row["peak_hz"] for row in cluster.detections.values()))
    eligible = [
        key
        for key, window in windows.items()
        if key in cluster.detections
        or any(low <= peak_hz <= high for low, high in window["coverage"])
    ]
    times = sorted(
        row["detected_at"] or windows[key]["started_at"]
        for key, row in cluster.detections.items()
    )
    verification_sampled = sum(windows[key]["verification"] for key in eligible)
    return {
        "peak_hz": peak_hz,
        "low_hz": min(row["low_hz"] for row in cluster.detections.values()),
        "high_hz": max(row["high_hz"] for row in cluster.detections.values()),
        "above_floor_db": anchor["snr_db"],
        "band": anchor["band"],
        "seen": len(times),
        "sampled": len(eligible),
        "verification_seen": sum(
            windows[key]["verification"] for key in cluster.detections
        ),
        "verification_sampled": verification_sampled,
        "verification_outside_coverage": not verification_sampled
        and any(window["verification"] for window in windows.values()),
        "first_seen": times[0],
        "last_seen": times[-1],
        "detection_times": times,
    }


def _observations(
    conn: sqlite3.Connection, run_id: int, limit: int | None
) -> tuple[list[dict[str, Any]], int]:
    """Return up to ``limit`` linked findings, saved ones first, and the total."""
    cap = -1 if limit is None else limit  # SQLite reads LIMIT -1 as no limit
    rows = conn.execute(
        f"""
        {_RUNS_IN_SCOPE}
        SELECT o.run_id, o.ts, o.source, o.kind, o.key, o.data,
            CASE WHEN r.kind = 'import' THEN r.parent_id ELSE r.id END AS capture_run_id
        FROM observations o JOIN runs r ON r.id = o.run_id
        WHERE o.run_id IN (SELECT id FROM scope)
        ORDER BY o.id LIMIT ?
        """,  # noqa: S608 - fixed query
        (run_id, cap),
    )
    observations = [{**dict(row), "data": json.loads(row["data"])} for row in rows]
    weather = conn.execute(
        f"""{_RUNS_IN_SCOPE}
        SELECT run_id, ts, model, device_id, freq_mhz, raw FROM ism_events
        WHERE run_id IN (SELECT id FROM scope) ORDER BY id LIMIT ?
        """,  # noqa: S608 - fixed query
        (run_id, -1 if limit is None else max(0, limit - len(observations))),
    )
    for row in weather:
        data = json.loads(row["raw"])
        if row["freq_mhz"] is not None:
            data["frequency_hz"] = round(row["freq_mhz"] * 1e6)
        observations.append(
            {
                "run_id": row["run_id"],
                "capture_run_id": row["run_id"],
                "ts": row["ts"],
                "source": "rtl_433",
                "kind": "ism_device",
                "key": row["device_id"],
                "data": {**data, "summary": row["model"], "evidence": "decoded packet"},
            }
        )
    if limit is None:
        return observations, len(observations)
    total = conn.execute(
        f"""{_RUNS_IN_SCOPE}
        SELECT (SELECT COUNT(*) FROM observations
                WHERE run_id IN (SELECT id FROM scope))
             + (SELECT COUNT(*) FROM ism_events
                WHERE run_id IN (SELECT id FROM scope))
        """,  # noqa: S608 - fixed query
        (run_id,),
    ).fetchone()[0]
    return observations, total


def latest_run(conn: sqlite3.Connection) -> int:
    """Return the latest survey or independent spectrum capture."""
    row = conn.execute(
        "SELECT id FROM runs WHERE kind = 'survey' OR"
        " (kind = 'sweep' AND status = 'ok' AND parent_id IS NULL)"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        msg = "no completed sweep or survey yet"
        raise ValueError(msg)
    return row["id"]


def build(conn: sqlite3.Connection, run_id: int, top: int | None) -> dict[str, Any]:
    """Summarize the requested run and all of its linked passes and findings."""
    conn.execute("SAVEPOINT survey_report")
    try:
        return _build(conn, run_id, top)
    finally:
        conn.execute("RELEASE survey_report")


def _build(conn: sqlite3.Connection, run_id: int, top: int | None) -> dict[str, Any]:
    runs = conn.execute(
        f"{_RUNS_IN_SCOPE}"  # noqa: S608 - fixed query
        " SELECT * FROM runs WHERE id IN (SELECT id FROM scope) ORDER BY id",
        (run_id,),
    ).fetchall()
    if not runs:
        msg = f"no capture run with id {run_id}"
        raise ValueError(msg)
    windows, detections = _windows(conn, runs)
    groups = _clusters(windows, detections)
    limit = top if top is None or top >= 0 else None
    observations, total_observations = _observations(conn, run_id, limit)
    bands = Counter(cluster.anchor["band"] for cluster in groups)
    return {
        "run_id": run_id,
        "kind": runs[0]["kind"],
        "status": runs[0]["status"],
        "note": runs[0]["note"],
        "runs": [{**dict(row), "params": json.loads(row["params"])} for row in runs],
        "windows": list(windows.values()),
        "total_signals": len(groups),
        "signals": [_activity(cluster, windows) for cluster in groups[:limit]],
        "signals_per_band": [
            {"band": band, "signals": count} for band, count in bands.most_common()
        ],
        "observations": observations,
        "total_observations": total_observations,
    }
