# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Capture one complete outdoor observation from a Fine Offset WH24."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

from ambientweather2sqlite import database
from ambientweather2sqlite.exceptions import Aw2SqliteError

from sdr_sweeper import ism
from sdr_sweeper.tools import CaptureProcess, find_tool, log_summary, missing_note

if TYPE_CHECKING:
    from typing import TextIO

    from ambientweather2sqlite.models import Observation

MODEL = "Fineoffset-WH24"
FREQUENCY_HZ = 915_000_000
MPS_TO_MPH = 2.2369362920544
MM_PER_INCH = 25.4
# The WH24 decoder documents 126 lux per W/m² as an estimate.
LUX_PER_WATT_M2 = 126
MAX_DEVICE_ID = (1 << 8) - 1
MAX_SENSOR_VALUE = (1 << 24) - 1  # The widest field is the light reading.
_FIELD_BOUNDS = {
    "outTemp": (-40, 60),
    "outHumi": (0, 100),
    "windir": (0, 359),
    "uvi": (0, 13),
}

_FIELDS = (
    ("temperature_C", "outTemp", "Outdoor Temperature", "fahrenheit"),
    ("humidity", "outHumi", "Outdoor Humidity", "percent"),
    ("wind_dir_deg", "windir", "Wind Direction", "angular_degree"),
    ("wind_avg_m_s", "avgwind", "Wind Speed", "mph"),
    ("wind_max_m_s", "gustspeed", "Wind Gust", "mph"),
    ("uvi", "uvi", "UV Index", None),
    ("light_lux", "solarrad", "Estimated Solar Radiation", "watt / meter ** 2"),
    ("rain_mm", "rain_counter_in", "Cumulative RF Rain Counter", "inch"),
)


def _observation(line: str, timestamp: str, device_id: int) -> Observation | None:
    try:
        packet = json.loads(line)
    except ValueError:
        return None
    if (
        not isinstance(packet, dict)
        or packet.get("model") != MODEL
        or packet.get("mic") != "CRC"
        or type(packet.get("id")) is not int
        or packet["id"] != device_id
    ):
        return None

    values: dict[str, float] = {}
    for source, column, _, _ in _FIELDS:
        value = packet.get(source)
        low, high = _FIELD_BOUNDS.get(column, (0, MAX_SENSOR_VALUE))
        if type(value) not in (float, int) or not low <= value <= high:
            return None
        values[column] = float(value)

    values["outTemp"] = round(values["outTemp"] * 9 / 5 + 32, 1)
    values["avgwind"] *= MPS_TO_MPH
    values["gustspeed"] *= MPS_TO_MPH
    values["solarrad"] /= LUX_PER_WATT_M2
    values["rain_counter_in"] /= MM_PER_INCH
    return {"ts": timestamp, **values}


def _timestamp_exists(db: Path, timestamp: str) -> bool:
    with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
        return (
            conn.execute(
                "SELECT 1 FROM observations WHERE ts = ?", (timestamp,)
            ).fetchone()
            is not None
        )


def _listen(
    command: list[str],
    db: Path,
    device_id: int,
    logs: Path,
    control: CaptureProcess,
) -> str:
    log_path = logs / "receiver.log"
    rtl_log = logs / "rtl_433.log"
    with (
        log_path.open("w") as stderr,
        control.open(command, stdout=subprocess.PIPE, stderr=stderr) as proc,
    ):
        for line in cast("TextIO", proc.stdout):
            timestamp = datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" ")
            row = _observation(line, timestamp, device_id)
            if row is None or _timestamp_exists(db, timestamp):
                continue
            database.persist_sensor_metadata(
                str(db),
                {column: label for _, column, label, _ in _FIELDS},
                {column: unit for _, column, _, unit in _FIELDS if unit is not None},
            )
            database.insert_observation(str(db), row)
            return timestamp
        exit_code = proc.wait()

    if exit_code != 0:
        msg = f"rtl_433 exited {exit_code}: {log_summary(rtl_log, log_path)}"
    else:
        msg = f"No complete {MODEL} packet for sensor {device_id} at 915 MHz"
    raise OSError(msg)


def capture(db: Path, device_id: int, *, seconds: int) -> str:
    """Write one observation and return its stored UTC timestamp."""
    if not 0 <= device_id <= MAX_DEVICE_ID:
        msg = f"Device ID must be between 0 and {MAX_DEVICE_ID}"
        raise ValueError(msg)
    if seconds <= 0:
        msg = "Capture time must be positive"
        raise ValueError(msg)
    rtl_433 = find_tool("rtl_433")
    if rtl_433 is None:
        raise OSError(missing_note("rtl_433"))

    control = CaptureProcess()
    db = db.resolve()
    settings = ism.IsmSettings(freqs_hz=(FREQUENCY_HZ,), seconds=seconds)
    with control.receiver(), TemporaryDirectory(prefix="sdr-sweeper-weather-") as logs:
        db.parent.mkdir(parents=True, exist_ok=True)
        try:
            database.create_database_if_not_exists(str(db))
            command = ism.build_command(rtl_433, settings, Path(logs) / "rtl_433.log")
            return _listen(command, db, device_id, Path(logs), control)
        except Aw2SqliteError as exc:
            msg = f"Cannot write weather database {db}: {exc}"
            raise ValueError(msg) from exc
