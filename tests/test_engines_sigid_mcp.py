# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Tests for sweep engines, sigidwiki lookups and the MCP server; no radio needed."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from sdr_sweeper import cli, mcp_server, report, sigid, store, sweep, tools
from sdr_sweeper.models import Bin

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import TextIO

# --- sweep engines -----------------------------------------------------------


def test_soapy_power_command_crops_detrends_and_writes_rtl_power_csv() -> None:
    settings = sweep.SweepSettings(start_hz=88_000_000, stop_hz=108_000_000)
    cmd = sweep.build_command("soapy_power", settings, Path("out.csv"))

    def value(flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    assert cmd[0] == "soapy_power"
    assert value("-d") == "driver=rtlsdr"
    assert value("-f") == "88000000:108000000"
    assert value("-B") == "250000"
    assert value("-k") == "25"  # percent, from crop=0.25
    assert value("-T") == "10"
    assert value("-u") == "1"
    assert value("-D") == "constant"
    assert value("-F") == "rtl_power"
    assert value("-O") == "out.csv"


def test_rtl_power_engine_still_available() -> None:
    settings = sweep.SweepSettings(engine="rtl_power")
    cmd = sweep.build_command("rtl_power", settings, Path("out.csv"))
    assert cmd[cmd.index("-f") + 1] == "24000000:1700000000:250000"
    assert "-1" in cmd


def test_unknown_engine_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown sweep engine"):
        sweep.build_command("x", sweep.SweepSettings(engine="hackrf_sweep"), Path("o"))
    with closing(store.connect(":memory:")) as conn:
        with pytest.raises(sweep.SweepSettingsError, match="unknown sweep engine"):
            sweep.capture(conn, sweep.SweepSettings(engine="hackrf_sweep"), tmp_path)
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_parse_csv_reads_soapy_power_rows() -> None:
    # soapy_power writes numpy floats with str(): "88000000.0", "-71.234..."
    row = (
        "2026-12-14, 11:20:01, 88000000.0, 89000000.0, 250000.0, 4800,"
        " -71.2345, -70.5, -40.25, -71.0"
    )
    bins = sweep.parse_csv([row], engine="soapy_power")
    assert [b.freq_hz for b in bins] == [88_000_000, 88_250_000, 88_500_000, 88_750_000]
    assert bins[2].power_db == pytest.approx(-40.25)
    assert bins[0].ts == "2026-12-14T11:20:01Z"


def test_find_tool_looks_beyond_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = tmp_path / "soapy_power"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(tools, "EXTRA_DIRS", (tmp_path,))
    assert tools.find_tool("soapy_power") == str(program)
    assert tools.find_tool("rtl_433") is None
    assert "brew install rtl_433" in tools.missing_note("rtl_433")


# --- sigidwiki ---------------------------------------------------------------


def _result(url: str, **printouts: list[Any]) -> dict[str, Any]:
    return {"printouts": printouts, "fullurl": url}


POCSAG = _result(
    "https://www.sigidwiki.com/wiki/POCSAG",
    Frequencies=[932000000, 25000000],
    Frequency_min=[25000000],
    Frequency_max=[932000000],
    Bandwidth=[9000],
    Mode=["NFM"],
    Modulation=["FSK"],
)
VARIO = _result(
    "https://www.sigidwiki.com/wiki/Vario",
    Frequencies=[462610000, 462725000],
    Mode=["NFM"],
    Bandwidth=[6000],
)
ACURITE = _result(
    "https://www.sigidwiki.com/wiki/Acurite",
    Frequencies=[433920000],
    Mode=["AM"],
    Modulation=["OOK"],
)
ISM_BAND = _result(
    "https://www.sigidwiki.com/wiki/ISM_433",
    Frequency_min=[433050000],
    Frequency_max=[434790000],
)


def _entries() -> list[sigid.SigEntry]:
    raw = {"POCSAG": POCSAG, "Vario": VARIO, "Acurite": ACURITE, "ISM 433": ISM_BAND}
    return [sigid.parse_entry(name, r) for name, r in raw.items()]


def test_discrete_radiobeacon_channels_keep_their_rank() -> None:
    beacon = sigid.parse_entry(
        "Distress Radiobeacon (Analog)",
        _result(
            "https://www.sigidwiki.com/wiki/Distress_Radiobeacon_(Analog)",
            Frequencies=[121_500_000, 243_000_000],
            Frequency_min=[121_500_000],
            Frequency_max=[243_000_000],
        ),
    )
    for carrier in (121_500_000, 243_000_000):
        (match,) = sigid.candidates(carrier, [beacon])
        assert (match.kind, match.distance_hz) == ("frequency", 0)
    assert sigid.candidates(170_000_000, [beacon]) == []


def test_candidates_rank_listed_frequency_then_narrowest_range() -> None:
    found = sigid.candidates(433_900_000, _entries())
    assert [m.entry.name for m in found] == ["Acurite", "ISM 433"]
    assert found[0].kind == "frequency"
    assert found[0].distance_hz == 20_000
    assert found[1].kind == "range"


@pytest.mark.parametrize("frequency", [25_000_000, 170_000_000, 932_000_000])
def test_pocsag_catalog_bounds_are_not_candidates(frequency: int) -> None:
    assert sigid.candidates(frequency, _entries()) == []


def test_candidates_outside_every_entry() -> None:
    assert sigid.candidates(2_400_000_000, _entries()) == []


def test_fetch_pages_and_cache_round_trip(tmp_path: Path) -> None:
    pages = [
        {"query": {"results": {"POCSAG": POCSAG}}, "query-continue-offset": 1},
        {"query": {"results": {"Vario": VARIO, "Acurite": ACURITE}}},
    ]
    urls: list[str] = []

    def fake_fetch(url: str) -> dict[str, Any]:
        urls.append(url)
        return pages[len(urls) - 1]

    cache = tmp_path / "sigidwiki.json"
    assert sigid.update(cache, fetch=fake_fetch, pause_s=0) == 3
    assert len(urls) == 2
    assert "offset%3D1" in urls[1]
    loaded = sigid.load(cache)
    assert [e.name for e in loaded] == ["Acurite", "POCSAG", "Vario"]
    assert loaded[2].freqs_hz == (462_610_000, 462_725_000)
    assert "sigidwiki.com" in json.loads(cache.read_text())["source"]


def test_load_without_cache_is_empty(tmp_path: Path) -> None:
    assert sigid.load(tmp_path / "missing.json") == []


@pytest.mark.parametrize(
    "old_payload", ['{"entries": []}', '{"version": 2, "entries": [']
)
def test_cli_survives_legacy_and_corrupt_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], old_payload: str
) -> None:
    cache = tmp_path / "sigidwiki.json"
    cache.write_text(old_payload)
    args = ["--db", str(tmp_path / "survey.db")]
    assert cli.main([*args, "identify", "433.92M"]) == 0
    assert cli.main([*args, "report"]) == 0
    output = capsys.readouterr().out
    assert "433 MHz ISM" in output
    assert "No captures yet" in output
    assert output.count("sigid-update") == 2
    assert (
        sigid.update(
            cache, fetch=lambda _: {"query": {"results": {"Acurite": ACURITE}}}
        )
        == 1
    )
    assert [e.name for e in sigid.load(cache)] == ["Acurite"]


def test_identify_limit_must_be_positive(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["identify", "433.92M", "--limit", "0"])
    assert error.value.code == 2
    assert "positive integer" in capsys.readouterr().err
    with pytest.raises(ToolError, match="positive"):
        mcp_server.identify_frequency(433.92, _entries(), limit=0)


@pytest.mark.parametrize("bad_page_index", [0, 1])
def test_api_error_preserves_previous_cache(
    tmp_path: Path, bad_page_index: int
) -> None:
    cache = tmp_path / "sigidwiki.json"
    initial = {"query": {"results": {"Acurite": ACURITE}}}
    sigid.update(cache, fetch=lambda _: initial)
    saved = cache.read_bytes()
    pages = iter(
        [
            *(
                [{"query": {"results": {"Vario": VARIO}}, "query-continue-offset": 1}]
                * bad_page_index
            ),
            {"error": {"code": "temporary", "info": "Try again later"}},
        ]
    )
    with pytest.raises(sigid.RefreshError, match="API error"):
        sigid.update(cache, fetch=lambda _: next(pages), pause_s=0)
    assert cache.read_bytes() == saved


@pytest.mark.parametrize(
    ("offset", "error"), [(0, "did not advance"), (1, "page limit")]
)
def test_incomplete_pagination_is_rejected(
    monkeypatch: pytest.MonkeyPatch, offset: int, error: str
) -> None:
    monkeypatch.setattr(sigid, "MAX_PAGES", 1)
    page = {"query": {"results": {"Acurite": ACURITE}}, "query-continue-offset": offset}
    with pytest.raises(sigid.RefreshError, match=error):
        sigid.fetch_entries(fetch=lambda _: page, pause_s=0)


def test_cache_publication_preserves_old_data_until_replace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "sigidwiki.json"
    sigid.update(cache, fetch=lambda _: {"query": {"results": {"Acurite": ACURITE}}})
    saved = cache.read_bytes()

    def dump_with_concurrent_read(payload: dict[str, Any], output: TextIO) -> None:
        encoded = json.dumps(payload)
        output.write(encoded[:10])
        output.flush()
        assert [e.name for e in sigid.load(cache)] == ["Acurite"]
        output.write(encoded[10:])

    def fail_to_publish(pending: Path, destination: Path) -> Path:
        assert destination == cache
        assert pending.parent == cache.parent
        assert [e.name for e in sigid.load(destination)] == ["Acurite"]
        assert [e.name for e in sigid.load(pending)] == ["Vario"]
        msg = "simulated failed replacement"
        raise OSError(msg)

    monkeypatch.setattr(sigid.json, "dump", dump_with_concurrent_read)
    monkeypatch.setattr(Path, "replace", fail_to_publish)
    with pytest.raises(OSError, match="failed replacement"):
        sigid.update(cache, fetch=lambda _: {"query": {"results": {"Vario": VARIO}}})
    assert cache.read_bytes() == saved
    assert list(tmp_path.iterdir()) == [cache]


# --- MCP server ---------------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "sdr.db"
    with closing(store.connect(path)) as conn:
        run = store.start_run(conn, "sweep", {})
        store.finish_run(conn, run, "ok")
    return path


def test_query_reads_rows(db: Path) -> None:
    result = mcp_server.read_only_query(db, "SELECT id, kind, status FROM runs")
    assert result["columns"] == ["id", "kind", "status"]
    assert result["rows"] == [[1, "sweep", "ok"]]
    assert result["truncated"] is False


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM runs",
        "INSERT INTO runs (kind, started_at, params) VALUES ('x', 'y', '{}')",
        "DROP TABLE runs",
        "SELECT 1; DELETE FROM runs",
    ],
)
def test_query_cannot_modify(db: Path, sql: str) -> None:
    with pytest.raises(ToolError):
        mcp_server.read_only_query(db, sql)
    left = mcp_server.read_only_query(db, "SELECT COUNT(*) FROM runs")
    assert left["rows"] == [[1]]


def test_query_truncates_and_reports_missing_db(db: Path, tmp_path: Path) -> None:
    result = mcp_server.read_only_query(
        db,
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM n LIMIT 50)"
        " SELECT x FROM n",
        max_rows=10,
    )
    assert len(result["rows"]) == 10
    assert result["truncated"] is True
    with pytest.raises(ToolError, match="no database"):
        mcp_server.read_only_query(tmp_path / "nope.db", "SELECT 1")


def test_query_reports_deadline(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_server, "QUERY_SECONDS", 0)
    with pytest.raises(ToolError, match="interrupted"):
        mcp_server.read_only_query(
            db,
            "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL"
            " SELECT x+1 FROM n WHERE x<10000) SELECT SUM(x) FROM n",
        )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT length(printf('%.*c', 4097, 'x'))",
        # The independent recursion limit keeps the fixture small if the cap fails.
        (
            "WITH RECURSIVE r(s, step) AS (VALUES('abc', 0) UNION ALL"
            " SELECT s || s, step + 1 FROM r WHERE step < 11)"
            " SELECT max(length(s)) FROM r"
        ),
        (
            "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n"
            " WHERE i < 5) SELECT length(group_concat(printf('%.*c', 1024, i)))"
            " FROM n"
        ),
        (
            "SELECT length(printf('%s%s%s%s%s',"
            " printf('%.*c', 1024, 'a'), printf('%.*c', 1024, 'b'),"
            " printf('%.*c', 1024, 'c'), printf('%.*c', 1024, 'd'),"
            " printf('%.*c', 1024, 'e')))"
        ),
    ],
)
def test_query_caps_value_size(
    db: Path, sql: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "MAX_VALUE_BYTES", 4096)
    with pytest.raises(ToolError, match="limited to 4096 bytes"):
        mcp_server.read_only_query(db, sql)


def test_query_builds_values_just_under_the_cap(db: Path) -> None:
    cap = mcp_server.MAX_VALUE_BYTES
    built = mcp_server.read_only_query(db, f"SELECT printf('%.*c', {cap - 1}, 'x')")
    assert len(built["rows"][0][0]) == cap - 1


def test_import_near_record_limit_can_be_sorted_and_deduplicated(db: Path) -> None:
    item = {"key": "sample", "value": "x" * (store.MAX_IMPORT_RECORD_BYTES - 128)}
    mcp_server.save_observations(db, "s", "k", [item], key_field="key")

    ordered = mcp_server.read_only_query(db, "SELECT * FROM observations ORDER BY ts")
    (row,) = ordered["rows"]
    assert json.loads(row[-1]) == item
    distinct = mcp_server.read_only_query(
        db, "SELECT DISTINCT kind, data FROM observations"
    )
    assert distinct["rows"] == [["k", row[-1]]]


def test_query_caps_result_columns(db: Path) -> None:
    columns = ", ".join(str(n) for n in range(mcp_server.QUERY_MAX_COLUMNS + 1))
    with pytest.raises(ToolError, match="too many columns"):
        mcp_server.read_only_query(db, f"SELECT {columns}")


def _call(function: str, argument: str, count: int) -> str:
    return f"{function}({', '.join([argument] * count)})"


@pytest.mark.parametrize(
    ("function", "extra"),
    [
        ("coalesce", 1),
        ("concat", 1),
        ("json_array", 1),
        ("json_object", 2),
        ("printf", 1),
    ],
)
def test_query_caps_function_arguments(db: Path, function: str, extra: int) -> None:
    cap = mcp_server.QUERY_MAX_FUNCTION_ARGS
    sql = f"SELECT {_call(function, "'x'", cap + extra)}"
    with pytest.raises(
        ToolError, match=f"at most {cap} arguments per function call.*Nest or split"
    ):
        mcp_server.read_only_query(db, sql)


def test_query_allows_function_arguments_up_to_cap(db: Path) -> None:
    cap = mcp_server.QUERY_MAX_FUNCTION_ARGS
    flat = mcp_server.read_only_query(db, f"SELECT {_call('coalesce', "'x'", cap)}")
    assert flat["rows"] == [["x"]]
    inner = _call("coalesce", "'x'", cap)
    nested = mcp_server.read_only_query(
        db, f"SELECT coalesce({', '.join(['NULL'] * (cap - 1))}, {inner})"
    )
    assert nested["rows"] == [["x"]]


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT abs(1, 2)",
        "SELECT * FROM json_each('[]', '$', 'x')",
    ],
    ids=["fixed-arity", "table-valued"],
)
def test_query_keeps_unrelated_arity_errors_unmodified(db: Path, sql: str) -> None:
    with pytest.raises(ToolError) as exc_info:
        mcp_server.read_only_query(db, sql)
    assert "arguments per function call" not in str(exc_info.value)


@pytest.mark.parametrize(
    "schema_sql",
    [
        (
            "CREATE VIEW auxiliary_view AS SELECT "
            f"{_call('coalesce', '1', mcp_server.QUERY_MAX_FUNCTION_ARGS + 1)}"
        ),
        (
            "CREATE INDEX auxiliary_index ON runs ("
            f"{_call('coalesce', 'id', mcp_server.QUERY_MAX_FUNCTION_ARGS + 1)})"
        ),
        (
            "CREATE TABLE auxiliary_wide ("
            + ", ".join(f"c{n} INT" for n in range(mcp_server.QUERY_MAX_COLUMNS + 1))
            + ")"
        ),
        (
            "CREATE VIEW auxiliary_compound AS "
            + " UNION ALL ".join(
                ["SELECT 1"] * (mcp_server.QUERY_MAX_COMPOUND_SELECT + 1)
            )
        ),
        (
            "CREATE VIEW auxiliary_deep AS SELECT "
            + "abs(" * (mcp_server.QUERY_MAX_EXPR_DEPTH + 1)
            + "1"
            + ")" * (mcp_server.QUERY_MAX_EXPR_DEPTH + 1)
        ),
    ],
    ids=[
        "wide-view",
        "wide-expression-index",
        "wide-table",
        "compound-view",
        "deep-expression-view",
    ],
)
def test_query_accepts_existing_schema_exceeding_caller_limits(
    db: Path, schema_sql: str
) -> None:
    with closing(store.connect(db)) as conn:
        conn.execute(schema_sql)
        conn.commit()

    result = mcp_server.read_only_query(db, "SELECT kind FROM runs")
    assert result["rows"] == [["sweep"]]

    cap = mcp_server.QUERY_MAX_FUNCTION_ARGS
    with pytest.raises(ToolError, match=f"at most {cap} arguments per function call"):
        mcp_server.read_only_query(db, f"SELECT {_call('coalesce', "'x'", cap + 1)}")


def test_query_reads_allowed_view_with_wider_function_call(db: Path) -> None:
    cap = mcp_server.QUERY_MAX_FUNCTION_ARGS
    with closing(store.connect(db)) as conn:
        conn.execute("DROP VIEW devices")
        conn.execute(
            f"CREATE VIEW devices AS SELECT {_call('coalesce', "'ok'", cap + 1)} AS v"
        )
        conn.commit()

    result = mcp_server.read_only_query(db, "SELECT v FROM devices")
    assert result["rows"] == [["ok"]]


def test_query_accepts_existing_view_ddl_over_value_limit(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    padding = " " * 4096
    with closing(store.connect(db)) as conn:
        conn.execute(f"CREATE VIEW auxiliary_large AS SELECT 1{padding}")
        conn.commit()

    monkeypatch.setattr(mcp_server, "MAX_VALUE_BYTES", 4096)
    result = mcp_server.read_only_query(db, "SELECT kind FROM runs")
    assert result["rows"] == [["sweep"]]


def test_query_holds_schema_snapshot_across_concurrent_ddl(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = mcp_server.QUERY_MAX_FUNCTION_ARGS
    real_authorizer = mcp_server.query_authorizer

    def authorizer_with_concurrent_ddl(
        conn: sqlite3.Connection,
    ) -> Callable[[int, str | None, str | None, str | None, str | None], int]:
        authorize = real_authorizer(conn)
        with closing(store.connect(db)) as writer:
            writer.execute(
                "CREATE VIEW concurrent_wide_view AS SELECT "
                f"{_call('coalesce', '1', cap + 1)}"
            )
            writer.commit()
        return authorize

    monkeypatch.setattr(mcp_server, "query_authorizer", authorizer_with_concurrent_ddl)
    result = mcp_server.read_only_query(db, "SELECT kind FROM runs")
    assert result["rows"] == [["sweep"]]


def test_query_caps_sql_length(db: Path) -> None:
    cap = mcp_server.QUERY_MAX_SQL_BYTES
    sql = "SELECT 1" + " " * cap
    with pytest.raises(ToolError, match=f"at most {cap} bytes of SQL") as exc_info:
        mcp_server.read_only_query(db, sql)
    assert "SQLite values and encoded records" not in str(exc_info.value)


def test_query_caps_expression_depth(db: Path) -> None:
    cap = mcp_server.QUERY_MAX_EXPR_DEPTH
    ok_depth = cap - 1
    ok_sql = "SELECT " + "abs(" * ok_depth + "1" + ")" * ok_depth
    assert mcp_server.read_only_query(db, ok_sql)["rows"] == [[1]]

    too_deep_sql = "SELECT " + "abs(" * (cap + 1) + "1" + ")" * (cap + 1)
    with pytest.raises(ToolError, match=f"expression nesting depth to {cap}"):
        mcp_server.read_only_query(db, too_deep_sql)


def test_query_caps_compound_select(db: Path) -> None:
    cap = mcp_server.QUERY_MAX_COMPOUND_SELECT
    ok_sql = " UNION ALL ".join(["SELECT 1"] * cap)
    assert len(mcp_server.read_only_query(db, ok_sql)["rows"]) == cap

    too_many_sql = " UNION ALL ".join(["SELECT 1"] * (cap + 1))
    with pytest.raises(ToolError, match=f"at most {cap} compound SELECT terms"):
        mcp_server.read_only_query(db, too_many_sql)


@pytest.mark.parametrize("operator", ["LIKE", "GLOB"])
def test_query_caps_like_pattern_length(db: Path, operator: str) -> None:
    cap = mcp_server.QUERY_MAX_LIKE_PATTERN_BYTES
    ok_pattern = "a" * cap
    ok_sql = f"SELECT 'a' {operator} '{ok_pattern}'"
    assert mcp_server.read_only_query(db, ok_sql)["rows"] == [[0]]
    too_long_pattern = "a" * (cap + 1)
    with pytest.raises(ToolError, match=f"LIKE and GLOB patterns to {cap} bytes"):
        mcp_server.read_only_query(db, f"SELECT 'a' {operator} '{too_long_pattern}'")


@pytest.mark.parametrize(
    ("budget", "row_count", "truncated"), [(4, 1, True), (8, 2, False)]
)
def test_query_counts_utf8_text_and_blob_bytes(
    db: Path,
    monkeypatch: pytest.MonkeyPatch,
    budget: int,
    row_count: int,
    *,
    truncated: bool,
) -> None:
    monkeypatch.setattr(mcp_server, "QUERY_MAX_BYTES", budget)
    result = mcp_server.read_only_query(
        db, "SELECT 'é', X'0001' UNION ALL SELECT '界', X'02'"
    )
    rows = [
        ["é", {"type": "blob", "base64": "AAE="}],
        ["界", {"type": "blob", "base64": "Ag=="}],
    ]
    assert result["rows"] == rows[:row_count]
    assert result["truncated"] is truncated


def test_query_rejects_first_row_over_byte_budget(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "QUERY_MAX_BYTES", 4)
    with pytest.raises(ToolError, match="one result row holds over 4 bytes"):
        mcp_server.read_only_query(db, "SELECT '🙂', X'01'")


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"items": [{"value": "x" * 4096}]}, id="observation-data"),
        pytest.param(
            {"items": [{"icao": "A"}, {"icao": "B" * 2048}], "key_field": "icao"},
            id="combined-observation-and-key-after-valid-item",
        ),
        pytest.param(
            {"source": "s" * 2048, "note": "n" * 2048}, id="combined-run-and-note"
        ),
        pytest.param({"source": "s" * 4096}, id="import-metadata"),
    ],
)
def test_save_observations_rolls_back_oversized_records(
    db: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any]
) -> None:
    monkeypatch.setattr(store, "MAX_IMPORT_RECORD_BYTES", 4096)
    args: dict[str, Any] = {
        "source": "aetherlink",
        "kind": "aircraft",
        "items": [{"icao": "A"}],
    }
    args |= kwargs
    with pytest.raises(ToolError, match="encoded import record exceeds the 4096-byte"):
        mcp_server.save_observations(db, **args)
    with closing(store.connect_read_only(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0


@pytest.mark.parametrize(
    "action", [sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_UPDATE]
)
def test_query_authorizer_denies_non_query_operations(action: int) -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        authorize = mcp_server.query_authorizer(conn)
    assert authorize(action, None, None, "main", None) == sqlite3.SQLITE_DENY


@pytest.mark.parametrize(
    ("version", "text_aggregate_decision"),
    [((3, 54, 0), sqlite3.SQLITE_DENY), ((3, 55, 0), sqlite3.SQLITE_OK)],
)
def test_query_authorizer_gates_json_aggregates(
    monkeypatch: pytest.MonkeyPatch,
    version: tuple[int, int, int],
    text_aggregate_decision: int,
) -> None:
    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    with closing(sqlite3.connect(":memory:")) as conn:
        authorize = mcp_server.query_authorizer(conn)
    for name in ("json_group_array", "json_group_object"):
        assert authorize(sqlite3.SQLITE_FUNCTION, None, name, None, None) == (
            text_aggregate_decision
        )
    for name in (
        "jsonb_array",
        "jsonb_object",
        "jsonb_group_array",
        "jsonb_group_object",
    ):
        assert authorize(sqlite3.SQLITE_FUNCTION, None, name, None, None) == (
            sqlite3.SQLITE_DENY
        )


@pytest.mark.parametrize(
    "sql", ["SELECT jsonb_array(1)", "SELECT jsonb_object('a', 1)"]
)
def test_query_disables_jsonb_constructors(db: Path, sql: str) -> None:
    with pytest.raises(ToolError, match="not authorized"):
        mcp_server.read_only_query(db, sql)


def test_query_authorizer_allows_only_survey_reads() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        authorize = mcp_server.query_authorizer(conn)
    assert (
        authorize(sqlite3.SQLITE_READ, "runs", "id", "main", None) == sqlite3.SQLITE_OK
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "sqlite_schema", "name", "main", None)
        == sqlite3.SQLITE_OK
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "unknown", "id", "main", None)
        == sqlite3.SQLITE_DENY
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "runs", "id", "temp", None)
        == sqlite3.SQLITE_DENY
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "json_each", "key", "main", None)
        == sqlite3.SQLITE_OK
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "pragma_table_info", "name", "main", None)
        == sqlite3.SQLITE_DENY
    )


def test_query_authorizer_excludes_shadowed_json_table_functions() -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("CREATE TABLE Json_Each (value TEXT)")
        conn.execute("CREATE VIEW JSONB_TREE AS SELECT 1 AS value")
        authorize = mcp_server.query_authorizer(conn)
    assert (
        authorize(sqlite3.SQLITE_READ, "Json_Each", "value", "main", None)
        == sqlite3.SQLITE_DENY
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "JSONB_TREE", "", None, None)
        == sqlite3.SQLITE_DENY
    )
    assert (
        authorize(sqlite3.SQLITE_READ, "json_tree", "value", "main", None)
        == sqlite3.SQLITE_OK
    )


def _require_sqlite_query(sql: str) -> None:
    with closing(sqlite3.connect(":memory:")) as conn:
        try:
            conn.execute(sql).fetchone()
        except sqlite3.OperationalError as exc:
            if str(exc).startswith(("no such function:", "no such table:")):
                pytest.skip(
                    f"SQLite {sqlite3.sqlite_version} capability unavailable: {exc}"
                )
            raise


def test_query_allows_random_and_sqlite_version(db: Path) -> None:
    mcp_server.save_observations(
        db, "aetherlink", "aircraft", [{"icao": "A1B2C3", "altitude_ft": 35000}]
    )
    shuffled = mcp_server.read_only_query(
        db, "SELECT id, sqlite_version() FROM runs ORDER BY random()"
    )
    assert sorted(shuffled["rows"]) == [
        [1, sqlite3.sqlite_version],
        [2, sqlite3.sqlite_version],
    ]


def test_query_allows_math_functions(db: Path) -> None:
    _require_sqlite_query("SELECT floor(1.5)")
    math_rows = mcp_server.read_only_query(
        db, "SELECT floor(1.5), pow(10, 2), log10(100), sqrt(4)"
    )["rows"]
    assert math_rows[0] == pytest.approx([1.0, 100.0, 2.0, 2.0])


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 38, 0),
    reason="JSON operators require SQLite 3.38",
)
def test_query_allows_json_scalar_extraction(db: Path) -> None:
    _require_sqlite_query("SELECT '{}' ->> 'key'")
    mcp_server.save_observations(db, "survey", "aircraft", [{"icao": "A1B2C3"}])
    result = mcp_server.read_only_query(db, "SELECT data ->> 'icao' FROM observations")
    assert result["rows"] == [["A1B2C3"]]


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 41, 0),
    reason="The query authorizer requires SQLite 3.41 for JSON table functions",
)
def test_query_allows_text_json_table_functions(db: Path) -> None:
    _require_sqlite_query("SELECT 1 FROM json_each('[]'), json_tree('[]')")
    mcp_server.save_observations(
        db, "aetherlink", "aircraft", [{"icao": "A1B2C3", "altitude_ft": 35000}]
    )
    keys = mcp_server.read_only_query(
        db,
        "SELECT j.key FROM observations, json_each(observations.data) AS j"
        " ORDER BY j.key",
    )
    assert keys["rows"] == [["altitude_ft"], ["icao"]]
    tree = mcp_server.read_only_query(
        db,
        """SELECT fullkey, atom FROM json_tree('{"radio":{"count":2}}')
        WHERE type = 'integer'""",
    )
    assert tree["rows"] == [["$.radio.count", 2]]


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 51, 0),
    reason="JSONB table functions require SQLite 3.51",
)
def test_query_allows_jsonb_table_functions(db: Path) -> None:
    _require_sqlite_query("SELECT 1 FROM jsonb_each('[]'), jsonb_tree('[]')")
    binary = mcp_server.read_only_query(db, "SELECT value FROM jsonb_each('[{}]')")[
        "rows"
    ][0][0]
    assert binary["type"] == "blob"
    assert binary["base64"]
    tree = mcp_server.read_only_query(db, "SELECT count(*) FROM jsonb_tree('[[1]]')")
    assert tree["rows"] == [[3]]


def test_saved_observations_show_up_in_report(db: Path) -> None:
    aircraft = [
        {"icao": "A1B2C3", "callsign": "UAL123", "altitude_ft": 35000},
        {"icao": "A1B2C3", "callsign": "UAL123", "altitude_ft": 34000},
        {"icao": "ABCDEF", "callsign": None},
    ]
    saved = mcp_server.save_observations(
        db, "aetherlink", "aircraft", aircraft, key_field="icao"
    )
    assert saved == {"run_id": 2, "saved": 3}
    keys = mcp_server.read_only_query(
        db, "SELECT key, COUNT(*) FROM observations GROUP BY key ORDER BY key"
    )
    assert keys["rows"] == [["A1B2C3", 2], ["ABCDEF", 1]]
    with closing(store.connect(db)) as conn:
        text = report.render(conn)
    assert "Observations saved from other tools" in text
    assert "aetherlink" in text


def test_identify_frequency_combines_band_and_wiki() -> None:
    result = mcp_server.identify_frequency(433.92, _entries())
    assert result["band"] == "433 MHz ISM (sensors, remotes)"
    assert result["sigidwiki_cached"] is True
    assert result["sigidwiki"][0]["name"] == "Acurite"
    assert result["sigidwiki"][0]["url"].startswith("https://www.sigidwiki.com/")


def test_server_exposes_expected_tools(db: Path, tmp_path: Path) -> None:
    server = mcp_server.build_server(db, tmp_path / "raw", tmp_path / "sig.json")
    names = {t.name for t in asyncio.run(server.list_tools())}
    assert names == {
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


def test_server_limits_concurrent_queries(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mcp_server, "QUERY_CONCURRENCY", 2)
    guard = threading.Lock()
    active = 0
    peak = 0

    def slow_query(_db: Path, _sql: str, _max_rows: int = 200) -> dict[str, Any]:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with guard:
            active -= 1
        return {"columns": ["1"], "rows": [[1]], "truncated": False}

    monkeypatch.setattr(mcp_server, "read_only_query", slow_query)
    server = mcp_server.build_server(db, tmp_path / "raw", tmp_path / "sig.json")

    async def run_batch() -> None:
        await asyncio.gather(
            *(server.call_tool("query", {"sql": "SELECT 1"}) for _ in range(5))
        )

    asyncio.run(run_batch())
    assert peak == 2


def test_schema_lists_every_table(db: Path) -> None:
    text = mcp_server.schema_text(db)
    for name in ("runs", "ism_events", "sweep_bins", "signals", "observations"):
        assert f"CREATE TABLE {name}" in text
    assert "CREATE VIEW devices" in text


# --- report and CLI with sigidwiki ---------------------------------------------


def test_report_adds_sigidwiki_candidates(db: Path) -> None:
    with closing(store.connect(db)) as conn:
        run = store.start_run(conn, "sweep", {})
        bins = [
            Bin(ts="t", freq_hz=f, power_db=-20.0 if f == 434_000_000 else -50.0)
            for f in range(420_000_000, 450_000_000, 250_000)
        ]
        store.add_signals(conn, run, sweep.find_signals(bins))
        store.finish_run(conn, run, "ok")
        with_wiki = report.render(conn, entries=_entries())
        without = report.render(conn)
    assert "sigidwiki candidates" in with_wiki
    assert "[1] 434.000000 MHz" in with_wiki
    assert (
        "Acurite (80 kHz from a listed frequency) https://www.sigidwiki.com/wiki/Acurite"
        in with_wiki
    )
    assert (
        "ISM 433 (inside its 1.74 MHz range) https://www.sigidwiki.com/wiki/ISM_433"
        in with_wiki
    )
    assert "sdr-sweeper sigid-update" in without


def test_cli_identify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "sdr.db"
    assert cli.main(["--db", str(db), "identify", "433.92M"]) == 0
    first = capsys.readouterr().out
    assert "433 MHz ISM" in first
    assert "sigid-update" in first

    sigid.update(
        tmp_path / "sigidwiki.json",
        fetch=lambda _url: {"query": {"results": {"Acurite": ACURITE}}},
        pause_s=0,
    )
    assert cli.main(["--db", str(db), "identify", "433.92M"]) == 0
    second = capsys.readouterr().out
    assert "Acurite (0 kHz from a listed frequency) [AM, OOK]" in second
    assert "https://www.sigidwiki.com/wiki/Acurite" in second


def test_wide_bandwidth_does_not_match_far_away() -> None:
    nr = sigid.parse_entry(
        "5G NR",
        _result(
            "https://www.sigidwiki.com/wiki/5G",
            Frequencies=[
                600_000_000,
                700_000_000,
                850_000_000,
                900_000_000,
                2_500_000_000,
                3_600_000_000,
                3_700_000_000,
                28_000_000_000,
                39_000_000_000,
                50_000_000_000,
            ],
            Frequency_min=[600_000_000],
            Frequency_max=[50_000_000_000],
            Bandwidth=[400000000],
        ),
    )
    assert [m.entry.name for m in sigid.candidates(705_000_000, [nr])] == ["5G NR"]
    assert sigid.candidates(1_090_000_000, [nr]) == []


def test_aprs_frequency_summary_does_not_fill_gaps() -> None:
    aprs = sigid.parse_entry(
        "Automatic Packet Reporting System (APRS)",
        _result(
            "https://www.sigidwiki.com/wiki/APRS",
            Frequencies=[144_390_000, 144_575_000, 145_825_000, 432_500_000],
            Frequency_min=[144_390_000],
            Frequency_max=[432_500_000],
        ),
    )
    assert sigid.candidates(144_390_000, [aprs])[0].kind == "frequency"
    assert sigid.candidates(300_000_000, [aprs]) == []


def test_identify_counts_all_matches() -> None:
    result = mcp_server.identify_frequency(433.92, _entries(), limit=1)
    assert result["sigidwiki_matches"] == 2
    assert len(result["sigidwiki"]) == 1


def test_log_summary_prefers_error_lines(tmp_path: Path) -> None:
    usage = tmp_path / "soapy.log"
    usage.write_text(
        "usage: soapy_power [-h] [-f Hz|Hz:Hz]\n"
        "                   [-D {none,constant}]\n"
        "soapy_power: error: No devices found!\n"
    )
    assert tools.log_summary(usage) == "soapy_power: error: No devices found!"
    plain = tmp_path / "plain.log"
    plain.write_text("a\nb\nc\nd\n")
    assert tools.log_summary(tmp_path / "missing.log", plain) == "b | c | d"
    assert tools.log_summary(tmp_path / "missing.log") == ""


def test_raw_dir_follows_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path] = []

    def fake_capture(
        _conn: object, _settings: object, raw_dir: Path, _detect: object
    ) -> sweep.SweepResult:
        seen.append(raw_dir)
        return sweep.SweepResult(run_id=1, status="ok")

    monkeypatch.setattr(sweep, "capture", fake_capture)
    assert cli.main(["--db", str(tmp_path / "x" / "sdr.db"), "sweep"]) == 0
    assert seen == [tmp_path / "x" / "raw"]
