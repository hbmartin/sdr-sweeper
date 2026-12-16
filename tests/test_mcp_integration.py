# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Verify protocol responses and store lifecycle through MCP."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
from contextlib import closing
from threading import Event
from typing import TYPE_CHECKING, Any

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import TextContent

from sdr_sweeper import mcp_server, store

if TYPE_CHECKING:
    from pathlib import Path


def test_stdio_upgrades_legacy_survey_before_first_query(tmp_path: Path) -> None:
    db = tmp_path / "legacy.db"
    with closing(store.connect(db)) as conn, conn:
        conn.execute("DROP TABLE observations")
        run = store.start_run(conn, "sweep", {})
        store.finish_run(conn, run, "ok")

    async def exercise() -> None:
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sdr_sweeper.cli", "--db", str(db), "mcp"],
        )
        with anyio.fail_after(10):
            async with (
                stdio_client(launch) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                observations = await session.call_tool(
                    "query", {"sql": "SELECT COUNT(*) FROM observations"}
                )
                assert not observations.isError
                assert observations.structuredContent is not None
                assert observations.structuredContent["rows"] == [[0]]
                tools = {tool.name for tool in (await session.list_tools()).tools}
                assert tools == {
                    "schema",
                    "query",
                    "report",
                    "record_observations",
                    "identify",
                    "update_sigidwiki",
                    "capture_ism",
                    "capture_sweep",
                    "capture_survey",
                    "capture_iq",
                    "capture_adsb",
                }
                blob = await session.call_tool(
                    "query", {"sql": "SELECT X'80FF' AS sample"}
                )
                assert not blob.isError
                assert blob.structuredContent == {
                    "columns": ["sample"],
                    "rows": [[{"type": "blob", "base64": "gP8="}]],
                    "truncated": False,
                }
                invalid = await session.call_tool(
                    "query", {"sql": "SELECT missing FROM runs"}
                )
                assert invalid.isError
                saved = await session.call_tool(
                    "record_observations",
                    {
                        "source": "survey",
                        "kind": "aircraft",
                        "key_field": "icao",
                        "capture_run_id": 1,
                        "items": [{"icao": "A1B2C3"}],
                    },
                )
                assert not saved.isError
                assert saved.structuredContent == {"run_id": 2, "saved": 1}
                result = await session.call_tool(
                    "query", {"sql": "SELECT data FROM observations"}
                )
                assert not result.isError
                assert result.structuredContent is not None
                assert json.loads(result.structuredContent["rows"][0][0]) == {
                    "icao": "A1B2C3"
                }
                scoped = await session.call_tool(
                    "report", {"run_id": 1, "all_signals": True, "format": "json"}
                )
                assert not scoped.isError
                (content,) = scoped.content
                assert isinstance(content, TextContent)
                data = json.loads(content.text)
                assert data["windows"][0]["legacy"]
                assert data["observations"][0]["capture_run_id"] == 1

    asyncio.run(exercise())


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 0)() == 0, reason="requires POSIX file permissions"
)
def test_stdio_can_read_an_archive_without_the_latest_indexes(tmp_path: Path) -> None:
    db = tmp_path / "archive.db"
    with closing(store.connect(db)) as conn:
        conn.executescript("""
            DROP TABLE sweep_import_attempts;
            DROP INDEX sweep_bins_window_freq;
            DROP INDEX ism_events_run;
            DROP INDEX observations_run;
            CREATE INDEX sweep_bins_window ON sweep_bins(window_id);
        """)
        run = store.start_run(conn, "sweep", {})
        store.finish_run(conn, run, "ok")
    db.chmod(0o400)

    async def exercise() -> None:
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sdr_sweeper.cli", "--db", str(db), "mcp"],
        )
        with anyio.fail_after(10):
            async with (
                stdio_client(launch) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                schema = await session.call_tool("schema", {})
                assert not schema.isError
                query = await session.call_tool("query", {"sql": "SELECT id FROM runs"})
                assert not query.isError
                assert query.structuredContent is not None
                assert query.structuredContent["rows"] == [[run]]
                report = await session.call_tool(
                    "report", {"run_id": run, "format": "json"}
                )
                assert not report.isError
                (content,) = report.content
                assert isinstance(content, TextContent)
                assert json.loads(content.text)["run_id"] == run

    try:
        asyncio.run(exercise())
    finally:
        db.chmod(0o600)


def test_stdio_query_encodes_nonfinite_numbers(tmp_path: Path) -> None:
    db = tmp_path / "survey.db"

    def reject_constant(token: str) -> None:
        pytest.fail(f"Non-JSON numeric constant in query response: {token}")

    async def exercise() -> None:
        launch = StdioServerParameters(
            command=sys.executable,
            args=["-m", "sdr_sweeper.cli", "--db", str(db), "mcp"],
        )
        with anyio.fail_after(10):
            async with (
                stdio_client(launch) as (reader, writer),
                ClientSession(reader, writer) as session,
            ):
                await session.initialize()
                result = await session.call_tool(
                    "query", {"sql": "SELECT 1e999, -1e999, 1.25, NULL"}
                )
                assert not result.isError
                assert result.structuredContent is not None
                assert result.structuredContent["rows"] == [
                    [
                        {"type": "float", "value": "Infinity"},
                        {"type": "float", "value": "-Infinity"},
                        1.25,
                        None,
                    ]
                ]
                (fallback,) = result.content
                assert isinstance(fallback, TextContent)
                assert (
                    json.loads(fallback.text, parse_constant=reject_constant)
                    == result.structuredContent
                )

    asyncio.run(exercise())


def test_observation_import_rollback_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "survey.db"

    def fail_finalization(*_args: object, **_kwargs: object) -> None:
        msg = "simulated finalization failure"
        raise sqlite3.OperationalError(msg)

    items = [{"icao": "A1B2C3"}]
    with monkeypatch.context() as fault:
        fault.setattr(store, "finish_run", fail_finalization)
        with pytest.raises(sqlite3.OperationalError, match="finalization failure"):
            mcp_server.save_observations(
                db, "survey", "aircraft", items, key_field="icao"
            )
    with closing(store.connect_read_only(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0
    assert mcp_server.save_observations(
        db, "survey", "aircraft", items, key_field="icao"
    ) == {
        "run_id": 1,
        "saved": 1,
    }


def test_mcp_query_yields_while_waiting_on_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_only_query = mcp_server.read_only_query
    started, release = Event(), Event()

    def slow_query(db: Path, sql: str, max_rows: int) -> dict[str, Any]:
        started.set()
        if not release.wait(timeout=2):
            msg = "the event loop did not progress"
            raise TimeoutError(msg)
        return read_only_query(db, sql, max_rows)

    monkeypatch.setattr(mcp_server, "read_only_query", slow_query)
    db = tmp_path / "survey.db"
    store.prepare(db)
    server = mcp_server.build_server(db, tmp_path / "raw", tmp_path / "cache")

    async def exercise() -> None:
        task = asyncio.create_task(
            server.call_tool("query", {"sql": "SELECT COUNT(*) FROM runs"})
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert not task.done()
            assert await server.list_tools()
        finally:
            release.set()
            await task

    asyncio.run(exercise())
