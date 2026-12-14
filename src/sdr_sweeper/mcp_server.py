# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""MCP server that gives Claude the store: query it, add to it, capture into it.

AetherLink drives the radio live but keeps nothing. This server is the memory:
captures started here land in the SQLite store, and anything found through
AetherLink (aircraft, ships, pagers, ISM devices) can be saved with
``record_observations`` so it joins the same history.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any

import anyio.to_thread
from mcp.server.fastmcp import FastMCP

from sdr_sweeper import bands, ism, report, sigid, store, sweep

if TYPE_CHECKING:
    from pathlib import Path

MAX_ROWS = 1000
QUERY_SECONDS = 10.0
MAX_ISM_SECONDS = 900
TOP_SIGNALS = 15

INSTRUCTIONS = """\
sdr-sweeper keeps a long-term SQLite history of what this RTL-SDR has heard.

- schema / query: read-only SQL over runs, ism_events, devices (view),
  sweep_bins, signals and observations. Times are ISO 8601 UTC.
- report: text summary of everything so far.
- capture_ism / capture_sweep: run rtl_433 or a wideband sweep and store the
  results. Only one program can use the dongle: stop AetherLink decoders and
  call aetherlink sdr_disconnect first, or the capture fails with the device busy.
- record_observations: save findings from AetherLink (or anything else) so they
  join the history, e.g. source="aetherlink", kind="aircraft", key_field="icao".
- identify: likely US band plus candidate signals from the Signal
  Identification Wiki (run update_sigidwiki once to download its data).
Band labels and wiki candidates are hints, not identifications.
"""


def read_only_query(db: Path, sql: str, max_rows: int = 200) -> dict[str, Any]:
    """Run one SQL statement against ``db`` without any way to modify it."""
    if not db.exists():
        return {"error": f"no database at {db} yet; run a capture first"}
    limit = max(1, min(max_rows, MAX_ROWS))
    deadline = time.monotonic() + QUERY_SECONDS
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only = ON")
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        try:
            cursor = conn.execute(sql)
            columns = [d[0] for d in cursor.description or ()]
            rows = cursor.fetchmany(limit + 1)
        except sqlite3.Error as exc:
            return {"error": f"{type(exc).__name__}: {exc}"}
    return {
        "columns": columns,
        "rows": [list(r) for r in rows[:limit]],
        "truncated": len(rows) > limit,
    }


def schema_text(db: Path) -> str:
    """Return the store's tables and views as SQL."""
    with closing(store.connect(db)) as conn:
        rows = conn.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL"
            " AND name NOT LIKE 'sqlite_%' ORDER BY type DESC, name"
        ).fetchall()
    return ";\n\n".join(r[0] for r in rows) + ";"


def save_observations(  # noqa: PLR0913 - mirrors the MCP tool's arguments
    db: Path,
    source: str,
    kind: str,
    items: list[dict[str, Any]],
    *,
    key_field: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Store items found by another tool as one 'import' run."""

    def key_of(item: dict[str, Any]) -> str | None:
        if key_field is None or item.get(key_field) is None:
            return None
        return str(item[key_field])

    params = {"source": source, "kind": kind, "items": len(items), "key": key_field}
    with closing(store.connect(db)) as conn:
        run_id = store.start_run(conn, "import", params)
        saved = store.add_observations(
            conn, run_id, source, kind, ((key_of(i), i) for i in items)
        )
        store.finish_run(conn, run_id, "ok", note)
    return {"run_id": run_id, "saved": saved}


def identify_frequency(
    freq_mhz: float,
    entries: list[sigid.SigEntry],
    width_khz: float = 0,
    limit: int = 5,
) -> dict[str, Any]:
    """Likely band and sigidwiki candidates for a frequency."""
    hz = freq_mhz * 1e6
    every = sigid.candidates(hz, entries, width_khz * 1e3, limit=None)
    return {
        "freq_mhz": freq_mhz,
        "band": bands.label(hz),
        "sigidwiki_cached": bool(entries),
        "sigidwiki_matches": len(every),
        "sigidwiki": [sigid.describe(m) for m in every[:limit]],
    }


def run_ism(  # noqa: PLR0913 - mirrors the MCP tool's arguments
    db: Path,
    raw_dir: Path,
    *,
    freqs_mhz: list[float],
    seconds: int,
    hop_seconds: int,
    gain_db: float | None,
) -> dict[str, Any]:
    """Blocking rtl_433 capture, for a worker thread."""
    settings = ism.IsmSettings(
        freqs_hz=tuple(round(f * 1e6) for f in freqs_mhz),
        seconds=max(1, min(seconds, MAX_ISM_SECONDS)),
        hop_seconds=hop_seconds,
        gain=gain_db,
    )
    with closing(store.connect(db)) as conn:
        result = ism.capture(conn, settings, raw_dir)
    return {
        "run_id": result.run_id,
        "status": result.status,
        "packets": result.events,
        "devices": sorted(f"{model} id={dev}" for model, dev in result.devices),
        "note": result.note,
    }


def run_sweep(
    db: Path,
    raw_dir: Path,
    settings: sweep.SweepSettings,
    threshold_db: float,
) -> dict[str, Any]:
    """Blocking sweep, for a worker thread."""
    detect = sweep.DetectSettings(threshold_db=threshold_db)
    with closing(store.connect(db)) as conn:
        result = sweep.capture(conn, settings, raw_dir, detect)
    strongest = sorted(result.signals, key=lambda s: s.snr_db, reverse=True)
    return {
        "run_id": result.run_id,
        "status": result.status,
        "bins": result.bins,
        "signals": len(result.signals),
        "strongest": [
            {
                "peak_mhz": round(s.peak_hz / 1e6, 4),
                "width_khz": round(s.width_hz / 1e3),
                "above_floor_db": round(s.snr_db, 1),
                "band": s.band,
            }
            for s in strongest[:TOP_SIGNALS]
        ],
        "note": result.note,
    }


def build_server(db: Path, raw_dir: Path, sigid_cache: Path) -> FastMCP:
    """Create the MCP server bound to one store."""
    server = FastMCP("sdr-sweeper", instructions=INSTRUCTIONS)

    @server.tool()
    def schema() -> str:
        """Return the SQL schema of the store (tables, indexes and views)."""
        return schema_text(db)

    @server.tool()
    def query(sql: str, max_rows: int = 200) -> dict[str, Any]:
        """Run one read-only SQL statement over the store and return its rows."""
        return read_only_query(db, sql, max_rows)

    @server.tool(name="report")
    def report_tool(top: int = 25) -> str:
        """Summarize captures, decoded devices, observations and the latest sweep."""
        with closing(store.connect(db)) as conn:
            return report.render(conn, top, sigid.load(sigid_cache))

    @server.tool()
    def record_observations(
        source: str,
        kind: str,
        items: list[dict[str, Any]],
        key_field: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Save findings from another tool (e.g. AetherLink) into the store.

        source: where they came from, e.g. "aetherlink".
        kind: what they are, e.g. "aircraft", "vessel", "pager", "ism_device".
        items: the findings, one JSON object each, stored as given.
        key_field: the field that identifies the same thing over time,
            e.g. "icao" for aircraft or "mmsi" for ships.
        """
        return save_observations(
            db, source, kind, items, key_field=key_field, note=note
        )

    @server.tool()
    def identify(
        freq_mhz: float, width_khz: float = 0, limit: int = 5
    ) -> dict[str, Any]:
        """Likely US band and Signal Identification Wiki candidates for a frequency."""
        return identify_frequency(freq_mhz, sigid.load(sigid_cache), width_khz, limit)

    @server.tool()
    async def update_sigidwiki() -> dict[str, Any]:
        """Download the Signal Identification Wiki's signal list to the local cache."""
        count = await anyio.to_thread.run_sync(lambda: sigid.update(sigid_cache))
        return {"signals": count, "cache": str(sigid_cache)}

    @server.tool()
    async def capture_ism(
        freqs_mhz: list[float] | None = None,
        seconds: int = 120,
        hop_seconds: int = 60,
        gain_db: float | None = None,
    ) -> dict[str, Any]:
        """Listen with rtl_433 and store every decoded packet.

        freqs_mhz: one or more frequencies; several means hopping
            (US devices: 315, 345, 433.92, 915). Default 433.92.
        seconds: how long to listen, at most 900.
        """
        freqs = freqs_mhz or [433.92]
        return await anyio.to_thread.run_sync(
            lambda: run_ism(
                db,
                raw_dir,
                freqs_mhz=freqs,
                seconds=seconds,
                hop_seconds=hop_seconds,
                gain_db=gain_db,
            )
        )

    @server.tool()
    async def capture_sweep(  # noqa: PLR0913 - one argument per sweep setting
        *,
        start_mhz: float = 24.0,
        stop_mhz: float = 1700.0,
        bin_khz: float = 250.0,
        gain_db: float = 30.0,
        seconds: int = 10,
        engine: str = "soapy_power",
        threshold_db: float = 8.0,
    ) -> dict[str, Any]:
        """Sweep a frequency range once, store every bin and the detected signals.

        engine: "soapy_power" (default) or "rtl_power".
        threshold_db: how far above the local noise floor counts as a signal.
        """
        settings = sweep.SweepSettings(
            start_hz=round(start_mhz * 1e6),
            stop_hz=round(stop_mhz * 1e6),
            bin_hz=round(bin_khz * 1e3),
            gain=gain_db,
            interval_s=seconds,
            engine=engine,
        )
        return await anyio.to_thread.run_sync(
            lambda: run_sweep(db, raw_dir, settings, threshold_db)
        )

    return server
