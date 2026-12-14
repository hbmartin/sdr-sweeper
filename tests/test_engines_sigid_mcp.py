# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Tests for sweep engines, sigidwiki lookups and the MCP server; no radio needed."""

from __future__ import annotations

import asyncio
import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from sdr_sweeper import cli, mcp_server, report, sigid, store, sweep, tools
from sdr_sweeper.models import Bin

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
    conn = store.connect(":memory:")
    result = sweep.capture(conn, sweep.SweepSettings(engine="hackrf_sweep"), tmp_path)
    assert result.status == "failed"
    assert result.note is not None
    assert "unknown sweep engine" in result.note


def test_parse_csv_reads_soapy_power_rows() -> None:
    # soapy_power writes numpy floats with str(): "88000000.0", "-71.234..."
    row = (
        "2026-12-14, 11:20:01, 88000000.0, 89000000.0, 250000.0, 4800,"
        " -71.2345, -70.5, -40.25, -71.0"
    )
    bins = sweep.parse_csv([row])
    assert [b.freq_hz for b in bins] == [88_000_000, 88_250_000, 88_500_000, 88_750_000]
    assert bins[2].power_db == pytest.approx(-40.25)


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


def test_parse_entry_treats_far_apart_pair_as_a_range() -> None:
    pocsag = sigid.parse_entry("POCSAG", POCSAG)
    assert pocsag.freqs_hz == ()
    assert (pocsag.min_hz, pocsag.max_hz) == (25_000_000, 932_000_000)
    assert pocsag.mode == "NFM"
    vario = sigid.parse_entry("Vario", VARIO)
    assert vario.freqs_hz == (462_610_000, 462_725_000)  # close pair: real frequencies


def test_candidates_rank_listed_frequency_then_narrowest_range() -> None:
    found = sigid.candidates(433_900_000, _entries())
    assert [m.entry.name for m in found] == ["Acurite", "ISM 433", "POCSAG"]
    assert found[0].kind == "frequency"
    assert found[0].distance_hz == 20_000
    assert [m.kind for m in found[1:]] == ["range", "range"]


def test_pocsag_endpoint_is_not_an_exact_match() -> None:
    found = sigid.candidates(932_000_000, _entries())
    assert [(m.entry.name, m.kind) for m in found] == [("POCSAG", "range")]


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
    result = mcp_server.read_only_query(db, sql)
    assert "error" in result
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
    assert "error" in mcp_server.read_only_query(tmp_path / "nope.db", "SELECT 1")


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
    }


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
    assert "Acurite; ISM 433; POCSAG" in with_wiki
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
            Frequencies=[700000000],
            Bandwidth=[400000000],
        ),
    )
    assert [m.entry.name for m in sigid.candidates(705_000_000, [nr])] == ["5G NR"]
    assert sigid.candidates(890_000_000, [nr]) == []


def test_identify_counts_all_matches() -> None:
    result = mcp_server.identify_frequency(433.92, _entries(), limit=1)
    assert result["sigidwiki_matches"] == 3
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
