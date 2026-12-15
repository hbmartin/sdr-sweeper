# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Exercise one-shot weather captures and the upstream export formats."""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from io import StringIO
from typing import TYPE_CHECKING

import pytest

from sdr_sweeper import cli

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from sdr_sweeper.ism import IsmSettings

database = pytest.importorskip("ambientweather2sqlite.database")
weather = pytest.importorskip("sdr_sweeper.weather")

_DEVICE_ID = 42
_PACKET = {
    "model": "Fineoffset-WH24",
    "id": _DEVICE_ID,
    "mic": "CRC",
    "temperature_C": 10,
    "humidity": 49,
    "wind_dir_deg": 0,
    "wind_avg_m_s": 0,
    "wind_max_m_s": 1.12,
    "uvi": 0,
    "light_lux": 1260,
    "rain_mm": 25.4,
}


def _fake_decoder(
    monkeypatch: pytest.MonkeyPatch,
    output: Sequence[Mapping[str, object]],
    *,
    exit_marker: Path | None = None,
) -> None:
    original_build = weather.ism.build_command

    def build(exe: str, settings: IsmSettings, log_path: Path) -> list[str]:
        argv = original_build(exe, settings, log_path)
        assert argv[argv.index("-f") + 1] == "915000000"
        assert argv[argv.index("-s") + 1] == "1024000"
        assert argv[argv.index("-T") + 1] == "2"
        program = (
            "import sys, time; from pathlib import Path\n"
            "print(sys.argv[1], flush=True)\n"
            "if len(sys.argv) > 2:\n"
            "    time.sleep(3)\n"
            "    Path(sys.argv[2]).touch()\n"
        )
        return [
            exe,
            "-c",
            program,
            "\n".join(json.dumps(packet) for packet in output),
            *([str(exit_marker)] if exit_marker is not None else []),
        ]

    monkeypatch.setattr(weather, "find_tool", lambda _: sys.executable)
    monkeypatch.setattr(weather.ism, "build_command", build)


def _args(db_path: Path) -> list[str]:
    return [
        "weather",
        "--weather-db",
        str(db_path),
        "--device-id",
        str(_DEVICE_ID),
        "--seconds",
        "2",
    ]


def test_weather_writes_one_complete_row_per_invocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = [
        {**_PACKET, "id": 43},
        {**_PACKET, "mic": None},
        {**_PACKET, "wind_avg_m_s": False},
        {key: value for key, value in _PACKET.items() if key != "rain_mm"},
        _PACKET,
        {**_PACKET, "temperature_C": 20},
    ]
    exit_marker = tmp_path / "decoder-exited"
    _fake_decoder(monkeypatch, output, exit_marker=exit_marker)

    db_path = tmp_path / "capture.db"
    assert cli.main(_args(db_path)) == 0
    assert cli.main(_args(db_path)) == 0
    assert not exit_marker.exists()

    exported = StringIO()
    assert database.export_observations(str(db_path), exported, fmt="json") == 2
    rows = json.loads(exported.getvalue())
    assert rows[0]["ts"] < rows[1]["ts"]
    for row in rows:
        observed_at = datetime.fromisoformat(row.pop("ts"))
        assert observed_at.tzinfo is None
        assert row == pytest.approx(
            {
                "outTemp": 50.0,
                "outHumi": 49.0,
                "windir": 0.0,
                "avgwind": 0.0,
                "gustspeed": 2.5053686471,
                "uvi": 0.0,
                "solarrad": 10.0,
                "rain_counter_in": 1.0,
            }
        )

    exported = StringIO()
    assert database.export_observations(str(db_path), exported, fmt="csv") == 2
    csv_rows = list(csv.DictReader(StringIO(exported.getvalue())))
    assert [row["rain_counter_in"] for row in csv_rows] == ["1.0", "1.0"]
    assert ("outTemp", "outTemp", "Outdoor Temperature", "fahrenheit") in (
        database.query_sensor_metadata(str(db_path))
    )


def test_timeout_leaves_database_without_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _fake_decoder(monkeypatch, [{**_PACKET, "id": 43}])
    db_path = tmp_path / "capture.db"
    with pytest.raises(SystemExit) as exc:
        cli.main(_args(db_path))
    assert exc.value.code == 2
    assert "No complete Fineoffset-WH24 packet for sensor 42" in capsys.readouterr().err
    assert database.export_observations(str(db_path), StringIO(), fmt="json") == 0


def test_incompatible_db_is_rejected_before_launching_decoder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db_path = tmp_path / "survey.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("CREATE TABLE observations (run_id INTEGER)")
    monkeypatch.setattr(weather, "find_tool", lambda _: sys.executable)
    monkeypatch.setattr(
        weather.ism, "build_command", lambda *_: pytest.fail("Decoder was launched")
    )
    with pytest.raises(SystemExit) as exc:
        cli.main(_args(db_path))
    assert exc.value.code == 2
    assert "Database migration required" in capsys.readouterr().err
