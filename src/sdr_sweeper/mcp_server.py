# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""MCP server that gives Claude the store: query it, add to it, capture into it.

AetherLink drives the radio live but keeps nothing. This server is the memory:
captures started here land in the SQLite store, and anything found through
AetherLink (aircraft, ships, pagers, ISM devices) can be saved with
``record_observations`` so it joins the same history.
"""

from __future__ import annotations

import math
import sqlite3
import time
from base64 import b64encode
from contextlib import asynccontextmanager, closing
from typing import TYPE_CHECKING, Any

import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from sdr_sweeper import bands, ism, report, sigid, store, sweep
from sdr_sweeper.tools import CaptureProcess

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable
    from pathlib import Path

MAX_ROWS = 1000
QUERY_SECONDS = 10.0
QUERY_CONCURRENCY = 4
# SQLite applies this length limit to values and encoded records.
MAX_VALUE_BYTES = 1 << 20
# Leave room for overhead when a query materializes an imported record.
MAX_IMPORT_RECORD_BYTES = MAX_VALUE_BYTES - 1024
QUERY_MAX_COLUMNS = 100
# Cap per-call argument fan-out (VDBE registers and variadic buffers).
QUERY_MAX_FUNCTION_ARGS = 16
# Bound SQLite compile-time work, nested expression registers, compound
# queries, and LIKE/GLOB pattern sizes on submitted SQL.
QUERY_MAX_SQL_BYTES = 64 << 10
QUERY_MAX_EXPR_DEPTH = 32
QUERY_MAX_COMPOUND_SELECT = 16
QUERY_MAX_LIKE_PATTERN_BYTES = 1024
# Text and blob bytes in one query result; later rows are dropped as truncated.
QUERY_MAX_BYTES = 16 << 20
MAX_ISM_SECONDS = 900
TOP_SIGNALS = 15
QUERY_TABLES = frozenset(
    {
        "runs",
        "ism_events",
        "devices",
        "sweep_bins",
        "signals",
        "observations",
        "sqlite_master",
        "sqlite_schema",
    }
)
# Table-valued JSON functions; the authorizer reports them as table reads.
QUERY_TABLE_FUNCTIONS = frozenset(
    {"json_each", "json_tree", "jsonb_each", "jsonb_tree"}
)
QUERY_FUNCTIONS = frozenset(
    """\
    abs avg char coalesce concat concat_ws count cume_dist date datetime dense_rank
    first_value format glob group_concat hex if ifnull iif instr julianday lag
    last_value lead length like likelihood likely lower ltrim max min nth_value ntile
    nullif percent_rank printf quote rank replace round row_number rtrim sign strftime
    string_agg substr substring sum time timediff total trim typeof unicode unixepoch
    unlikely upper json json_array json_array_length json_error_position json_extract
    json_insert json_object json_patch json_quote
    json_remove json_replace json_set json_type json_valid jsonb
    jsonb_extract jsonb_insert jsonb_patch jsonb_remove jsonb_replace
    jsonb_set -> ->>
    acos acosh asin asinh atan atan2 atanh ceil ceiling cos cosh degrees exp floor
    ln log log2 log10 mod pi pow power radians sin sinh sqrt tan tanh trunc
    random sqlite_version
""".split()  # noqa: SIM905 - keep related SQLite functions together
)

INSTRUCTIONS = """\
sdr-sweeper keeps a long-term SQLite history of what this RTL-SDR has heard.

- schema / query: read-only SELECTs over runs, ism_events, devices (view),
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


def query_authorizer(
    conn: sqlite3.Connection,
) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
    """Authorize survey reads and built-in functions for this read snapshot."""
    relations = conn.execute(
        "SELECT lower(name) FROM main.sqlite_schema WHERE type IN ('table', 'view')"
    )
    table_functions = QUERY_TABLE_FUNCTIONS.difference(row[0] for row in relations)
    allowed_tables = QUERY_TABLES | table_functions
    # SQLite 3.55 added a growth check for text JSON accumulators. JSONB
    # array/object constructors and aggregates can still grow far beyond
    # SQLITE_LIMIT_LENGTH before finalizing, so they stay disabled.
    allowed_functions = QUERY_FUNCTIONS
    if sqlite3.sqlite_version_info >= (3, 55, 0):
        allowed_functions |= {"json_group_array", "json_group_object"}

    def authorize(
        action: int,
        table: str | None,
        column_or_function: str | None,
        database: str | None,
        _source: str | None,
    ) -> int:
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        # COUNT(*) may report an empty column and omit the database name.
        main_read = database == "main" or (
            database is None and column_or_function == ""
        )
        if (
            action == sqlite3.SQLITE_READ
            and main_read
            and table is not None
            and table.lower() in allowed_tables
        ):
            return sqlite3.SQLITE_OK
        if (
            action == sqlite3.SQLITE_FUNCTION
            and column_or_function in allowed_functions
        ):
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    return authorize


def _json_cell(value: object) -> object:
    if isinstance(value, bytes):
        return {"type": "blob", "base64": b64encode(value).decode("ascii")}
    if isinstance(value, float) and not math.isfinite(value):
        label = {"inf": "Infinity", "-inf": "-Infinity", "nan": "NaN"}[str(value)]
        return {"type": "float", "value": label}
    return value


def _fetch_rows(cursor: sqlite3.Cursor, limit: int) -> tuple[list[Any], bool]:
    """Read up to ``limit`` rows whose text and blobs fit in ``QUERY_MAX_BYTES``."""
    rows: list[Any] = []
    used = 0
    for row in cursor:
        if len(rows) == limit:
            return rows, True
        size = sum(
            len(cell.encode("utf-8")) if isinstance(cell, str) else len(cell)
            for cell in row
            if isinstance(cell, str | bytes)
        )
        if used + size > QUERY_MAX_BYTES:
            if not rows:
                msg = (
                    f"one result row holds over {QUERY_MAX_BYTES} bytes of text or"
                    " blobs. Select fewer columns or return smaller values."
                )
                raise ToolError(msg)
            return rows, True
        used += size
        rows.append(row)
    return rows, False


def _apply_query_limits(conn: sqlite3.Connection) -> None:
    """Apply per-connection SQLite resource limits to caller SQL."""
    conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_VALUE_BYTES)
    conn.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, QUERY_MAX_COLUMNS)
    conn.setlimit(sqlite3.SQLITE_LIMIT_FUNCTION_ARG, QUERY_MAX_FUNCTION_ARGS)
    conn.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, QUERY_MAX_SQL_BYTES)
    conn.setlimit(sqlite3.SQLITE_LIMIT_EXPR_DEPTH, QUERY_MAX_EXPR_DEPTH)
    conn.setlimit(sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, QUERY_MAX_COMPOUND_SELECT)
    conn.setlimit(
        sqlite3.SQLITE_LIMIT_LIKE_PATTERN_LENGTH, QUERY_MAX_LIKE_PATTERN_BYTES
    )
    conn.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)


def _query_error_message(exc: sqlite3.Error) -> str:
    """Format a SQLite query error with actionable limit guidance."""
    msg = f"{type(exc).__name__}: {exc}"
    code = getattr(exc, "sqlite_errorcode", None)
    text = str(exc)
    hint: str | None = None
    if text in {"query string is too large", "statement too long"}:
        hint = (
            f"MCP queries allow at most {QUERY_MAX_SQL_BYTES} bytes of SQL."
            " Shorten the statement or split it into smaller queries."
        )
    elif code == sqlite3.SQLITE_TOOBIG:
        hint = (
            f"SQLite values and encoded records are limited to {MAX_VALUE_BYTES}"
            " bytes. Select fewer columns, omit oversized stored fields, or"
            " reduce the size of computed values."
        )
    elif code == sqlite3.SQLITE_ERROR:
        if text.startswith("too many arguments on function"):
            hint = (
                f"MCP queries allow at most {QUERY_MAX_FUNCTION_ARGS} arguments"
                " per function call. Nest or split the call, use || for"
                " concatenation, or combine JSON objects with json_patch."
            )
        elif text.startswith("Expression tree is too large"):
            hint = (
                f"MCP queries limit expression nesting depth to"
                f" {QUERY_MAX_EXPR_DEPTH}. Simplify or split deeply nested"
                " expressions."
            )
        elif text == "too many terms in compound SELECT":
            hint = (
                f"MCP queries allow at most {QUERY_MAX_COMPOUND_SELECT} compound"  # noqa: S608 - error hint, not SQL
                " SELECT terms. Split the query or replace repeated UNION"
                " branches with VALUES or IN."
            )
        elif text == "LIKE or GLOB pattern too complex":
            hint = (
                f"MCP queries limit LIKE and GLOB patterns to"
                f" {QUERY_MAX_LIKE_PATTERN_BYTES} bytes. Use a shorter pattern."
            )
    return f"{msg}. {hint}" if hint else msg


def read_only_query(db: Path, sql: str, max_rows: int = 200) -> dict[str, Any]:
    """Run one SQL statement against ``db`` without any way to modify it."""
    if not db.exists():
        msg = f"no database at {db} yet; run a capture first"
        raise ToolError(msg)
    limit = max(1, min(max_rows, MAX_ROWS))
    deadline = time.monotonic() + QUERY_SECONDS
    try:
        with closing(store.connect_read_only(db)) as conn:
            conn.execute("PRAGMA query_only = ON")
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
            # Start the read snapshot and load the stored schema via
            # query_authorizer(conn)'s sqlite_schema read before limiting caller SQL.
            conn.execute("BEGIN DEFERRED")
            authorize = query_authorizer(conn)
            _apply_query_limits(conn)
            conn.set_authorizer(authorize)
            cursor = conn.execute(sql)
            if cursor.description is None:
                msg = "query expects one SELECT statement"
                raise ToolError(msg)
            columns = [d[0] for d in cursor.description]
            rows, truncated = _fetch_rows(cursor, limit)
    except sqlite3.Error as exc:
        raise ToolError(_query_error_message(exc)) from exc
    return {
        "columns": columns,
        "rows": [[_json_cell(cell) for cell in row] for row in rows],
        "truncated": truncated,
    }


def schema_text(db: Path) -> str:
    """Return the store's tables and views as SQL."""
    with closing(store.connect_read_only(db)) as conn:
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
    keyed = ((key_of(item), item) for item in items)
    with closing(store.connect(db)) as conn:
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, MAX_IMPORT_RECORD_BYTES)
        try:
            with conn:
                run_id = store.start_run(conn, "import", params, commit=False)
                saved = store.add_observations(
                    conn, run_id, source, kind, keyed, commit=False
                )
                store.finish_run(conn, run_id, "ok", note, commit=False)
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_TOOBIG:
                raise
            limit = conn.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)
            msg = (
                f"An encoded import record exceeds the {limit}-byte SQLite limit."
                " Shorten the observation, its metadata, or the run note."
            )
            raise ToolError(msg) from exc
    return {"run_id": run_id, "saved": saved}


def identify_frequency(
    freq_mhz: float,
    entries: list[sigid.SigEntry],
    width_khz: float = 0,
    limit: int = 5,
) -> dict[str, Any]:
    """Likely band and sigidwiki candidates for a frequency."""
    if limit <= 0:
        msg = "candidate limit must be positive"
        raise ToolError(msg)
    hz = freq_mhz * 1e6
    every = sigid.candidates(hz, entries, width_khz * 1e3, limit=None)
    result = {
        "freq_mhz": freq_mhz,
        "band": bands.label(hz),
        "sigidwiki_cached": bool(entries),
        "sigidwiki_matches": len(every),
        "sigidwiki": [sigid.describe(m) for m in every[:limit]],
    }
    if not entries:
        result["sigidwiki_hint"] = sigid.MCP_REFRESH_HINT
    return result


def run_ism(  # noqa: PLR0913 - mirrors the MCP tool's arguments
    db: Path,
    raw_dir: Path,
    *,
    freqs_mhz: list[float],
    seconds: int,
    hop_seconds: int,
    gain_db: float | None,
    control: CaptureProcess,
) -> dict[str, Any]:
    """Blocking rtl_433 capture, for a worker thread."""
    settings = ism.IsmSettings(
        freqs_hz=tuple(round(f * 1e6) for f in freqs_mhz),
        seconds=max(1, min(seconds, MAX_ISM_SECONDS)),
        hop_seconds=hop_seconds,
        gain=gain_db,
    )
    with closing(store.connect(db)) as conn:
        result = ism.capture(conn, settings, raw_dir, control=control)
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
    control: CaptureProcess,
) -> dict[str, Any]:
    """Blocking sweep, for a worker thread."""
    detect = sweep.DetectSettings(threshold_db=threshold_db)
    with closing(store.connect(db)) as conn:
        result = sweep.capture(conn, settings, raw_dir, detect, control=control)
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


async def _run_capture(
    lock: anyio.Lock, work: Callable[[CaptureProcess], dict[str, Any]]
) -> dict[str, Any]:
    """Hold the receiver through the child's exit and the final store write."""
    try:
        lock.acquire_nowait()
    except anyio.WouldBlock as exc:
        msg = "the receiver is busy with another sdr-sweeper capture"
        raise ToolError(msg) from exc
    try:
        control = CaptureProcess()
        done = anyio.Event()
        result: dict[str, Any] = {}
        failure: Exception | None = None

        async def worker() -> None:
            nonlocal result, failure
            with anyio.CancelScope(shield=True):
                try:
                    result = await anyio.to_thread.run_sync(work, control)
                except Exception as exc:  # noqa: BLE001 - propagate outside the task group
                    failure = exc
                finally:
                    done.set()

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(worker)
            try:
                await done.wait()
            except anyio.get_cancelled_exc_class():
                with anyio.CancelScope(shield=True):
                    # Let cleanup run even when the default worker pool is full.
                    await anyio.to_thread.run_sync(
                        control.cancel, limiter=anyio.CapacityLimiter(1)
                    )
                raise
        if failure is not None:
            raise failure
        return result
    finally:
        lock.release()


def build_server(db: Path, raw_dir: Path, sigid_cache: Path) -> FastMCP:  # noqa: C901 - tool declarations
    """Create the MCP server bound to one store."""

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncGenerator[None]:
        await anyio.to_thread.run_sync(store.prepare, db)
        yield

    server = FastMCP("sdr-sweeper", instructions=INSTRUCTIONS, lifespan=lifespan)
    receiver = anyio.Lock()
    query_limiter = anyio.CapacityLimiter(QUERY_CONCURRENCY)

    @server.tool()
    async def schema() -> str:
        """Return the SQL schema of the store (tables, indexes and views)."""
        return await anyio.to_thread.run_sync(schema_text, db)

    @server.tool()
    async def query(sql: str, max_rows: int = 200) -> dict[str, Any]:
        """Run one read-only SELECT over the store.

        Results have up to 100 columns and 1000 rows. Text and blobs share a
        16 MiB budget before JSON encoding. Omitting a row sets truncated=true.
        A first row over the budget raises an error. SQLite limits individual
        values and encoded records to 1 MiB. Submitted SQL is capped at 64 KiB,
        16 arguments per function call, expression depth 32, 16 compound SELECT
        terms, and 1024-byte LIKE/GLOB patterns, with a 10-second deadline.
        Text JSON aggregates require SQLite 3.55 or newer. JSONB array/object
        constructors and aggregates are disabled.
        """
        return await anyio.to_thread.run_sync(
            read_only_query, db, sql, max_rows, limiter=query_limiter
        )

    @server.tool(name="report")
    async def report_tool(top: int = 25) -> str:
        """Summarize captures, decoded devices, observations and the latest sweep."""

        def render() -> str:
            with closing(store.connect_read_only(db)) as conn:
                return report.render(
                    conn,
                    top,
                    sigid.load(sigid_cache),
                    cache_hint=sigid.MCP_REFRESH_HINT,
                )

        return await anyio.to_thread.run_sync(render)

    @server.tool()
    async def record_observations(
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

        Each encoded observation or run record must fit in 1,047,552 bytes,
        including metadata and any run note. An oversized record rejects the batch.
        """
        return await anyio.to_thread.run_sync(
            lambda: save_observations(
                db, source, kind, items, key_field=key_field, note=note
            )
        )

    @server.tool()
    async def identify(
        freq_mhz: float, width_khz: float = 0, limit: int = 5
    ) -> dict[str, Any]:
        """Likely US band and Signal Identification Wiki candidates for a frequency."""
        return await anyio.to_thread.run_sync(
            lambda: identify_frequency(
                freq_mhz, sigid.load(sigid_cache), width_khz, limit
            )
        )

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
        return await _run_capture(
            receiver,
            lambda control: run_ism(
                db,
                raw_dir,
                freqs_mhz=freqs,
                seconds=seconds,
                hop_seconds=hop_seconds,
                gain_db=gain_db,
                control=control,
            ),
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
        sweep.validate_settings(settings)
        return await _run_capture(
            receiver,
            lambda control: run_sweep(db, raw_dir, settings, threshold_db, control),
        )

    return server
