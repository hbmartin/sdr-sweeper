# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Tests for parsing, detection, storage and reporting; no radio needed."""

from __future__ import annotations

import argparse
from contextlib import closing
from typing import TYPE_CHECKING

import pytest

from sdr_sweeper import bands, ism, report, store, sweep
from sdr_sweeper.cli import parse_hz
from sdr_sweeper.models import Bin

if TYPE_CHECKING:
    from pathlib import Path

ACURITE = (
    '{"time" : "2026-12-14 11:20:01", "protocol" : 40, "model" : "Acurite-Tower",'
    ' "id" : 12345, "channel" : "A", "battery_ok" : 1, "temperature_C" : 4.2,'
    ' "humidity" : 61, "mod" : "ASK", "freq" : 433.92, "rssi" : -6.1, "snr" : 22.3,'
    ' "noise" : -28.4}'
)
TPMS = (
    '{"time" : "2026-12-14 11:20:09", "model" : "Schrader", "type" : "TPMS",'
    ' "id" : "1A2B3C", "pressure_kPa" : 231.0, "freq" : 315.01, "rssi" : -14.0}'
)


def test_parse_line_reads_rtl_433_json() -> None:
    event = ism.parse_line(ACURITE, "2026-12-14T19:20:01Z")
    assert event is not None
    assert event.model == "Acurite-Tower"
    assert event.device_id == "12345"
    assert event.channel == "A"
    assert event.freq_mhz == pytest.approx(433.92)
    assert event.rssi == pytest.approx(-6.1)
    assert event.raw == ACURITE


@pytest.mark.parametrize(
    "line",
    ["", "rtl_433 version 25.12", "{not json", '{"no_model": 1}', "[1, 2]"],
)
def test_parse_line_skips_non_events(line: str) -> None:
    assert ism.parse_line(line, "t") is None


def test_ism_command_hops_and_widens_rate_for_915() -> None:
    settings = ism.IsmSettings(
        freqs_hz=(433_920_000, 915_000_000), seconds=120, hop_seconds=30
    )
    cmd = ism.build_command("rtl_433", settings)
    assert cmd[:3] == ["rtl_433", "-F", "json"]
    assert cmd[cmd.index("-H") : cmd.index("-H") + 2] == ["-H", "30"]
    assert cmd[cmd.index("-s") : cmd.index("-s") + 2] == ["-s", "1024000"]
    assert cmd[-2:] == ["-T", "120"]


def test_ism_command_single_frequency_has_no_hop() -> None:
    cmd = ism.build_command("rtl_433", ism.IsmSettings())
    assert "-H" not in cmd
    assert "-s" not in cmd


def test_ism_command_sends_rtl_433_log_to_file(tmp_path: Path) -> None:
    log = tmp_path / "x.log"
    cmd = ism.build_command("rtl_433", ism.IsmSettings(), log)
    assert f"log:{log}" in cmd


def test_parse_csv_maps_bins_and_averages_overlap() -> None:
    rows = [
        (
            "2026-12-14, 11:20:01, 100000000, 101000000, 250000.00, 10,"
            " -40.0, -30.0, -20.0, -nan"
        ),
        "2026-12-14, 11:20:01, 100500000, 101500000, 250000.00, 10, -10.0, -50.0",
        "garbage",
    ]
    bins = sweep.parse_csv(rows)
    by_freq = {b.freq_hz: b.power_db for b in bins}
    assert by_freq[100_000_000] == pytest.approx(-40.0)
    assert by_freq[100_250_000] == pytest.approx(-30.0)
    assert by_freq[100_500_000] == pytest.approx(-15.0)  # (-20 + -10) / 2
    assert by_freq[100_750_000] == pytest.approx(-50.0)  # the nan was skipped
    assert [b.freq_hz for b in bins] == sorted(by_freq)
    assert bins[0].ts.endswith("Z")


def _flat_spectrum_with(peaks: dict[int, float], floor: float = -50.0) -> list[Bin]:
    step = 250_000
    return [
        Bin(ts="t", freq_hz=f, power_db=peaks.get(f, floor))
        for f in range(80_000_000, 120_000_000, step)
    ]


def test_find_signals_groups_adjacent_bins_and_labels_band() -> None:
    bins = _flat_spectrum_with(
        {
            98_000_000: -20.0,
            98_250_000: -25.0,
            98_750_000: -30.0,  # one quiet bin between: still the same signal
            110_000_000: -45.0,  # only 5 dB up: below the 8 dB threshold
        }
    )
    signals = sweep.find_signals(bins)
    assert len(signals) == 1
    (sig,) = signals
    assert sig.peak_hz == 98_000_000
    assert sig.low_hz == 98_000_000
    assert sig.high_hz == 98_750_000
    assert sig.snr_db == pytest.approx(30.0)
    assert sig.band == "FM broadcast"


def test_find_signals_handles_empty_input() -> None:
    assert sweep.find_signals([]) == []


@pytest.mark.parametrize(
    ("hz", "expected"),
    [
        (1_090_000_000, "ADS-B / Mode S aircraft (1090)"),  # narrower than DME
        (433_920_000, "433 MHz ISM (sensors, remotes)"),  # narrower than 70 cm
        (162_400_000, "NOAA Weather Radio"),
        (915_000_000, "902-928 MHz ISM (LoRa, smart meters, sensors)"),
        (20_000_000, None),
    ],
)
def test_band_label_prefers_narrowest(hz: int, expected: str | None) -> None:
    assert bands.label(hz) == expected


@pytest.mark.parametrize(
    ("text", "hz"),
    [
        ("433.92M", 433_920_000),
        ("250k", 250_000),
        ("1.7G", 1_700_000_000),
        ("915MHz", 915_000_000),
    ],
)
def test_parse_hz(text: str, hz: int) -> None:
    assert parse_hz(text) == hz


def test_parse_hz_rejects_junk() -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_hz("loud")


def test_store_and_report_round_trip(tmp_path: Path) -> None:
    with closing(store.connect(tmp_path / "sdr.db")) as conn:
        run = store.start_run(conn, "ism", {"seconds": 1})
        for line, ts in (
            (ACURITE, "2026-12-14T19:20:01Z"),
            (ACURITE, "2026-12-14T19:21:01Z"),
            (TPMS, "2026-12-14T19:20:09Z"),
        ):
            event = ism.parse_line(line, ts)
            assert event is not None
            store.add_ism_event(conn, run, event)
        store.finish_run(conn, run, "ok")

        sweep_run = store.start_run(conn, "sweep", {})
        bins = _flat_spectrum_with({98_000_000: -20.0})
        store.add_bins(conn, sweep_run, bins)
        store.add_signals(conn, sweep_run, sweep.find_signals(bins))
        store.finish_run(conn, sweep_run, "ok")

        devices = conn.execute(
            "SELECT model, packets FROM devices ORDER BY packets DESC"
        ).fetchall()
        assert [tuple(d) for d in devices] == [("Acurite-Tower", 2), ("Schrader", 1)]

        text = report.render(conn)
        assert "Acurite-Tower" in text
        assert "Schrader" in text
        assert "98.000" in text
        assert "FM broadcast" in text


def test_report_on_empty_store() -> None:
    with closing(store.connect(":memory:")) as conn:
        assert "No captures yet" in report.render(conn)


def test_capture_fails_cleanly_without_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sdr_sweeper.ism.find_tool", lambda _name: None)
    monkeypatch.setattr("sdr_sweeper.sweep.find_tool", lambda _name: None)
    with closing(store.connect(":memory:")) as conn:
        ism_result = ism.capture(conn, ism.IsmSettings(seconds=1), tmp_path)
        sweep_result = sweep.capture(conn, sweep.SweepSettings(), tmp_path)
        assert ism_result.status == "failed"
        assert sweep_result.status == "failed"
        assert sweep_result.note is not None
        assert "soapy_power not found" in sweep_result.note
        statuses = [r[0] for r in conn.execute("SELECT status FROM runs ORDER BY id")]
        assert statuses == ["failed", "failed"]
