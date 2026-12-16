# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Plain-text summary of what the store has seen so far."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sdr_sweeper import sigid, survey_report

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence
    from typing import Any

    from sdr_sweeper.sigid import SigEntry


def _table(headers: Sequence[str], rows: Sequence[Sequence[object]]) -> list[str]:
    cells = [[("" if v is None else str(v)) for v in row] for row in rows]
    widths = [max([len(h)] + [len(r[i]) for r in cells]) for i, h in enumerate(headers)]

    def fmt(values: Sequence[str]) -> str:
        return "  ".join(
            v.ljust(w) for v, w in zip(values, widths, strict=True)
        ).rstrip()

    return [fmt(headers), fmt(["-" * w for w in widths])] + [fmt(r) for r in cells]


def _mhz(hz: float) -> str:
    return f"{hz / 1e6:.3f}"


def _candidates(
    signals: Sequence[tuple[float, float]], entries: Sequence[SigEntry]
) -> tuple[list[str], list[str]]:
    """Return a reference cell per (peak, width) signal and the reference lines."""
    cells: list[str] = []
    references: list[str] = []
    for index, (peak_hz, width_hz) in enumerate(signals, 1):
        matches = sigid.candidates(peak_hz, entries, width_hz, 3)
        if not matches:
            cells.append("")
            continue
        reference = f"[{index}]"
        cells.append(reference)
        references.append(f"{reference} {peak_hz / 1e6:.6f} MHz")
        references.extend(
            f"  {m.entry.name} ({sigid.match_detail(m)}) {m.entry.url}" for m in matches
        )
    return cells, references


def _band_counts(rows: Sequence[tuple[str | None, int]]) -> list[str]:
    table = [(band or "? (unallocated in table)", count) for band, count in rows]
    return ["", "== Signals per band ==", *_table(["band", "signals"], table)]


def _verification(item: dict[str, Any]) -> str:
    if item["verification_sampled"]:
        return f"{item['verification_seen']}/{item['verification_sampled']}"
    return "outside coverage" if item["verification_outside_coverage"] else ""


def _activity_lines(
    signals: Sequence[dict[str, Any]], entries: Sequence[SigEntry]
) -> tuple[list[str], list[str]]:
    """Return the per-signal activity table and any sigidwiki references."""
    if not signals:
        return [], []
    headers = [
        "peak MHz",
        "detected span MHz",
        "seen/sampled",
        "verification",
        "above floor",
        "first detected (UTC)",
        "last detected (UTC)",
        "likely band (US)",
    ]
    rows: list[tuple[object, ...]] = [
        (
            f"{item['peak_hz'] / 1e6:.6f}",
            f"{item['low_hz'] / 1e6:.6f}-{item['high_hz'] / 1e6:.6f}",
            f"{item['seen']}/{item['sampled']}",
            _verification(item),
            f"{item['above_floor_db']:.1f}",
            item["first_seen"],
            item["last_seen"],
            item["band"] or "?",
        )
        for item in signals
    ]
    references: list[str] = []
    if entries:
        cells, references = _candidates(
            [(item["peak_hz"], item["high_hz"] - item["low_hz"]) for item in signals],
            entries,
        )
        headers.append("sigidwiki candidates")
        rows = [(*row, cell) for row, cell in zip(rows, cells, strict=True)]
    return _table(headers, rows), references


def _observation_lines(data: dict[str, Any]) -> list[str]:
    if not data["total_observations"]:
        return []
    lines = ["", "== Linked observations =="]
    for item in data["observations"]:
        payload = item["data"]
        frequency = payload.get("frequency_hz")
        frequency_text = (
            f"{frequency / 1e6:g} MHz" if isinstance(frequency, (int, float)) else None
        )
        fields = (
            frequency_text,
            *(payload.get(key) for key in ("protocol", "evidence", "reference")),
        )
        detail = " · ".join(str(value) for value in fields if value)
        lines.append(
            f"  {item['source']} {item['kind']} {item['key'] or ''}"
            f" (capture {item['capture_run_id'] or item['run_id']})  {detail}"
        )
        if summary := payload.get("summary"):
            lines.append(f"    {summary}")
    if hidden := data["total_observations"] - len(data["observations"]):
        lines.append(f"  {hidden} more not shown (use --all-signals)")
    return lines


def render_capture(data: dict[str, Any], entries: Sequence[SigEntry] = ()) -> str:
    """Render per-window activity and any linked decoder observations.

    ``entries`` (from ``sigid.load``) adds candidate identifications per signal.
    """
    windows = data["windows"]
    incomplete = sum(not window["complete"] for window in windows)
    lines = [
        f"Run {data['run_id']} ({data['kind']}, {data['status']})",
        (
            f"{len(windows)} sweep windows ({incomplete} incomplete),"
            f" {data['total_signals']} signals"
        ),
    ]
    if data["note"]:
        lines.append(data["note"])
    activity, references = _activity_lines(data["signals"], entries)
    lines += activity
    for run in data["runs"]:
        artifact = run["params"].get("artifact")
        if artifact:
            lines.append(f"  Run {run['id']} recording  {artifact}")
    if references:
        lines += ["", "== Sigidwiki candidate references ==", *references]
    if data["signals_per_band"]:
        lines += _band_counts(
            [(row["band"], row["signals"]) for row in data["signals_per_band"]]
        )
    lines += _observation_lines(data)
    return "\n".join(lines)


def _runs(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT kind, status, COUNT(*) AS n,"
        " MIN(started_at) AS first, MAX(started_at) AS last"
        " FROM runs GROUP BY kind, status ORDER BY kind, status"
    ).fetchall()
    if not rows:
        return ["No captures yet. Try: sdr-sweeper ism  or  sdr-sweeper sweep"]
    out = ["== Captures =="]
    out += _table(
        ["kind", "status", "runs", "first (UTC)", "last (UTC)"],
        [tuple(r) for r in rows],
    )
    failed = conn.execute(
        "SELECT id, kind, note FROM runs WHERE status = 'failed'"
        " ORDER BY id DESC LIMIT 3"
    ).fetchall()
    out += [f"  run {r['id']} ({r['kind']}) failed: {r['note']}" for r in failed]
    return out


def _devices(conn: sqlite3.Connection, top: int) -> list[str]:
    rows = conn.execute(
        "SELECT model, device_id, channel, packets,"
        " first_seen, last_seen, avg_rssi, freq_mhz"
        " FROM devices ORDER BY packets DESC LIMIT ?",
        (top,),
    ).fetchall()
    total = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
    out = ["", f"== Devices decoded by rtl_433 ({total}) =="]
    if not rows:
        return [*out, "None yet."]
    headers = ["model", "id", "ch", "packets", "first seen", "last seen", "rssi", "MHz"]
    return out + _table(headers, [tuple(r) for r in rows])


def _signals(
    conn: sqlite3.Connection, top: int, entries: Sequence[SigEntry]
) -> list[str]:
    run = conn.execute(
        "SELECT id, started_at FROM runs WHERE kind = 'sweep' AND status = 'ok'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if run is None:
        return ["", "== Spectrum ==", "No completed sweep yet."]
    scope = conn.execute(
        "SELECT parent_id, (SELECT COUNT(*) FROM sweep_windows WHERE run_id = runs.id)"
        " AS windows FROM runs WHERE id = ?",
        (run["id"],),
    ).fetchone()
    if scope["parent_id"] is not None or scope["windows"] > 1:
        return [
            "",
            render_capture(
                survey_report.build(conn, scope["parent_id"] or run["id"], top),
                entries,
            ),
        ]
    count = conn.execute(
        "SELECT COUNT(*) FROM signals WHERE run_id = ?", (run["id"],)
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT peak_hz, low_hz, high_hz, peak_db, snr_db, band FROM signals"
        " WHERE run_id = ? ORDER BY snr_db DESC LIMIT ?",
        (run["id"], top),
    ).fetchall()
    out = [
        "",
        (
            f"== Strongest of {count} signals in sweep {run['id']}"
            f" ({run['started_at']}) =="
        ),
    ]
    headers = ["peak MHz", "width kHz", "dB", "above floor", "likely band (US)"]
    table_rows: list[tuple[object, ...]] = [
        (
            _mhz(r["peak_hz"]),
            f"{(r['high_hz'] - r['low_hz']) / 1e3:.0f}",
            f"{r['peak_db']:.1f}",
            f"{r['snr_db']:.1f}",
            r["band"] or "?",
        )
        for r in rows
    ]
    references: list[str] = []
    if entries:
        cells, references = _candidates(
            [(r["peak_hz"], r["high_hz"] - r["low_hz"]) for r in rows], entries
        )
        headers.append("sigidwiki candidates")
        table_rows = [(*row, cell) for row, cell in zip(table_rows, cells, strict=True)]
    out += _table(headers, table_rows)
    if references:
        out += ["", "== Sigidwiki candidate references ==", *references]
    by_band = conn.execute(
        "SELECT band, COUNT(*) AS n FROM signals WHERE run_id = ?"
        " GROUP BY band ORDER BY n DESC",
        (run["id"],),
    ).fetchall()
    return out + _band_counts([tuple(r) for r in by_band])


def _observations(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT source, kind, COUNT(*) AS items, COUNT(DISTINCT key) AS distinct_keys,"
        " MIN(ts) AS first, MAX(ts) AS last"
        " FROM observations GROUP BY source, kind ORDER BY source, kind"
    ).fetchall()
    if not rows:
        return []
    out = ["", "== Observations saved from other tools =="]
    headers = ["source", "kind", "items", "distinct", "first (UTC)", "last (UTC)"]
    return out + _table(headers, [tuple(r) for r in rows])


def render(
    conn: sqlite3.Connection,
    top: int = 25,
    entries: Sequence[SigEntry] = (),
    *,
    cache_hint: str = sigid.CLI_REFRESH_HINT,
) -> str:
    """Summarize captures, decoded devices, observations and the latest sweep.

    ``entries`` (from ``sigid.load``) adds candidate identifications per signal.
    """
    sections = (
        _runs(conn)
        + _devices(conn, top)
        + _observations(conn)
        + _signals(conn, top, entries)
    )
    if not entries:
        sections.extend(("", cache_hint))
    return "\n".join(sections)
