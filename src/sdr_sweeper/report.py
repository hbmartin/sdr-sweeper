# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Plain-text summary of what the store has seen so far."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sdr_sweeper import sigid

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Sequence

    from sdr_sweeper.sigid import SigEntry

CANDIDATE_CHARS = 60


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


def _guesses(peak_hz: int, width_hz: int, entries: Sequence[SigEntry]) -> str:
    names = [m.entry.name for m in sigid.candidates(peak_hz, entries, width_hz, 3)]
    text = "; ".join(names)
    return text if len(text) <= CANDIDATE_CHARS else text[: CANDIDATE_CHARS - 1] + "…"


def _signals(
    conn: sqlite3.Connection, top: int, entries: Sequence[SigEntry]
) -> list[str]:
    run = conn.execute(
        "SELECT id, started_at, params FROM runs WHERE kind = 'sweep' AND status = 'ok'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if run is None:
        return ["", "== Spectrum ==", "No completed sweep yet."]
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
    table_rows = [
        (
            _mhz(r["peak_hz"]),
            f"{(r['high_hz'] - r['low_hz']) / 1e3:.0f}",
            f"{r['peak_db']:.1f}",
            f"{r['snr_db']:.1f}",
            r["band"] or "?",
        )
        for r in rows
    ]
    if entries:
        headers.append("sigidwiki candidates")
        table_rows = [
            (*row, _guesses(r["peak_hz"], r["high_hz"] - r["low_hz"], entries))
            for row, r in zip(table_rows, rows, strict=True)
        ]
    out += _table(headers, table_rows)
    if not entries:
        out.append("  (run `sdr-sweeper sigid-update` to add sigidwiki candidates)")
    by_band = conn.execute(
        "SELECT COALESCE(band, '? (unallocated in table)') AS band, COUNT(*) AS n"
        " FROM signals WHERE run_id = ? GROUP BY 1 ORDER BY n DESC",
        (run["id"],),
    ).fetchall()
    out += ["", "== Signals per band =="]
    out += _table(["band", "signals"], [tuple(r) for r in by_band])
    return out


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
    return "\n".join(sections)
