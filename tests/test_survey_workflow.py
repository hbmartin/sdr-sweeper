# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Exercise survey replay, live capture orchestration and evidence without a radio."""

from __future__ import annotations

import errno
import hashlib
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from sdr_sweeper import (
    cli,
    followup,
    ism,
    report,
    sigid,
    store,
    survey,
    survey_report,
    sweep,
    tools,
)
from sdr_sweeper.models import Bin, IsmEvent, Signal, SweepWindow

if TYPE_CHECKING:
    from collections.abc import Sequence

VALID_ADSB = "*8D40621D58C382D690C8AC2863A7;"
INVALID_ADSB = "*8D40621D58C382D690C8AC2863A6;"


def _program(directory: Path, name: str, body: str) -> str:
    path = directory / name
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(0o700)
    return str(path)


def _hop(second: int, start: int, *strong_bins: int, pad: bool = True) -> str:
    powers = [-49 if i in strong_bins else -76 for i in range(8)]
    if pad:
        powers.append(powers[-1])
    return (
        f"2026-12-15,12:59:{second:02d},{start},{start + 8000},1000,8,"
        + ",".join(map(str, powers))
        + "\n"
    )


def test_import_preserves_windows_and_excludes_unsampled_frequencies(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = tmp_path / "saved.csv"
    raw.write_text(
        _hop(24, 902_000_000, 2, 6)
        + _hop(24, 929_000_000, 4)
        + _hop(26, 902_000_000)
        + _hop(26, 929_000_000, 4)
        + _hop(28, 902_000_000, 3)
    )
    args = ["--db", str(tmp_path / "survey.db")]
    replay = [*args, "import-sweep", str(raw), "--timezone", "America/Los_Angeles"]
    assert cli.main(replay) == 0
    assert json.loads(capsys.readouterr().out) == {
        "run_id": 1,
        "windows": 3,
        "reused": False,
    }
    assert cli.main(replay) == 0
    assert json.loads(capsys.readouterr().out)["reused"] is True
    assert (
        cli.main(
            [*args, "report", "--run-id", "1", "--all-signals", "--format", "json"]
        )
        == 0
    )
    data = json.loads(capsys.readouterr().out)
    (run,) = data["runs"]
    assert Path(run["params"]["artifact"]).read_bytes() == raw.read_bytes()
    assert [window["hop_count"] for window in data["windows"]] == [2, 2, 1]
    assert [window["bin_count"] for window in data["windows"]] == [16, 16, 8]
    assert [window["complete"] for window in data["windows"]] == [True, True, False]
    assert len(data["windows"][0]["coverage"]) == 2
    results = {row["peak_hz"]: row for row in data["signals"]}
    shifted, nearby, paging = (
        results[hz] for hz in (902_002_500, 902_006_000, 929_004_000)
    )
    assert (shifted["seen"], shifted["sampled"]) == (2, 3)
    assert (nearby["seen"], nearby["sampled"]) == (1, 3)
    assert (paging["seen"], paging["sampled"]) == (2, 2)
    assert shifted["detection_times"] == [
        "2026-12-15T20:59:24Z",
        "2026-12-15T20:59:28Z",
    ]


def test_existing_sweep_survives_schema_upgrade(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(store.SCHEMA)
        conn.executescript("""
            INSERT INTO runs (kind, started_at, params, status)
            VALUES ('sweep', '2026-01-01T00:00:00Z', '{"bin_hz":1000}', 'ok');
            INSERT INTO sweep_bins VALUES (1, '2026-01-01T00:00:00Z', 929010000, -50);
            INSERT INTO signals
            (run_id, low_hz, high_hz, peak_hz, peak_db, floor_db, snr_db)
            VALUES (1, 929010000, 929010000, 929010000, -50, -75, 25);
        """)
    store.prepare(db)
    with closing(store.connect_read_only(db)) as conn:
        data = survey_report.build(conn, 1, None)
    (window,) = data["windows"]
    (signal,) = data["signals"]
    assert window["legacy"]
    assert window["bin_count"] == 1
    assert (signal["seen"], signal["sampled"]) == (1, 1)


def test_soapy_hop_timestamps_drive_detection_times(tmp_path: Path) -> None:
    path = tmp_path / "soapy.csv"
    path.write_text(
        _hop(24, 902_000_000, pad=False)
        + _hop(25, 929_000_000, 4, pad=False)
        + _hop(26, 902_000_000, pad=False)
        + _hop(27, 929_000_000, pad=False)
    )
    with closing(store.connect(":memory:")) as conn:
        result = survey.import_sweep(conn, path, tmp_path / "raw", engine="soapy_power")
        data = survey_report.build(conn, result["run_id"], None)
    first, second = data["windows"]
    assert first["started_at"] == "2026-12-15T12:59:24Z"
    assert first["ended_at"] == "2026-12-15T12:59:25Z"
    assert second["started_at"] == "2026-12-15T12:59:26Z"
    (signal,) = data["signals"]
    assert signal["detection_times"] == ["2026-12-15T12:59:25Z"]
    assert (signal["seen"], signal["sampled"]) == (1, 2)


def test_same_second_soapy_passes_stay_separate(tmp_path: Path) -> None:
    path = tmp_path / "soapy.csv"
    path.write_text(
        "".join(_hop(second, 433_050_000, pad=False) for second in (24, 24, 25, 25))
    )
    with closing(store.connect(":memory:")) as conn:
        result = survey.import_sweep(conn, path, tmp_path / "raw", engine="soapy_power")
        data = survey_report.build(conn, result["run_id"], None)
    assert result["windows"] == 4
    assert [window["hop_count"] for window in data["windows"]] == [1, 1, 1, 1]
    assert all(window["complete"] for window in data["windows"])


def test_replay_uses_current_parser_instead_of_reusing_legacy_windows(
    tmp_path: Path,
) -> None:
    path = tmp_path / "soapy.csv"
    path.write_text(_hop(24, 433_050_000, pad=False) * 2)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    legacy_key = json.dumps([digest, "soapy_power", "UTC", None, 8.0])
    (merged_window,) = sweep.parse_windows(
        path.read_text().splitlines(), engine="soapy_power", repeated=False
    )
    raw = tmp_path / "raw"
    with closing(store.connect(tmp_path / "survey.db")) as conn:
        old = store.start_run(conn, "sweep", {}, import_key=legacy_key)
        store.add_window(conn, old, 1, merged_window, [])
        store.finish_run(conn, old, "ok")
        updated = survey.import_sweep(conn, path, raw, engine="soapy_power")
        reused = survey.import_sweep(conn, path, raw, engine="soapy_power")
        assert updated == {"run_id": 2, "windows": 2, "reused": False}
        assert reused == {**updated, "reused": True}
        assert len(survey_report.build(conn, old, None)["windows"]) == 1
        assert (
            conn.execute("SELECT COUNT(*) FROM sweep_import_attempts").fetchone()[0]
            == 0
        )
    assert len(list(raw.glob("*/*.csv"))) == 1


def test_import_ignores_a_row_cut_off_mid_write(tmp_path: Path) -> None:
    path = tmp_path / "growing.csv"
    path.write_text(
        _hop(24, 902_000_000)
        + _hop(26, 902_000_000)
        + "2026-12-15,12:59:28,902000000,902008000,1000,8,-76,-76,-76,-76,-7"
    )
    with closing(store.connect(":memory:")) as conn:
        result = survey.import_sweep(conn, path, tmp_path / "raw", engine="rtl_power")
        data = survey_report.build(conn, result["run_id"], None)
    assert result["windows"] == 2
    assert data["signals"] == []


def test_import_prepares_windows_outside_write_transactions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "survey.db"
    path = tmp_path / "saved.csv"
    path.write_text(_hop(24, 902_000_000, 2) + _hop(26, 902_000_000, 2))
    detect = sweep.find_signals
    writes: list[int] = []

    def find_signals(
        bins: Sequence[Bin], settings: sweep.DetectSettings, *, bin_hz: float
    ) -> list[Signal]:
        # Another capture writing mid-import must not wait for the import.
        with closing(sqlite3.connect(db, timeout=0)) as other:
            writes.append(store.start_run(other, "ism", {}))
        return detect(bins, settings, bin_hz=bin_hz)

    monkeypatch.setattr(sweep, "find_signals", find_signals)
    with closing(store.connect(db)) as conn:
        result = survey.import_sweep(conn, path, tmp_path / "raw", engine="rtl_power")
    assert result == {"run_id": 1, "windows": 2, "reused": False}
    assert writes == [2, 3]


def test_large_import_window_is_written_in_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "saved.csv"
    path.write_text(_hop(24, 902_000_000, 2))
    db = tmp_path / "survey.db"
    add_bins = store.add_bins
    sizes = []

    def write_chunk(
        conn: sqlite3.Connection,
        run_id: int,
        bins: Sequence[Bin],
        *,
        window_id: int | None = None,
        commit: bool = True,
    ) -> None:
        add_bins(conn, run_id, bins, window_id=window_id, commit=commit)
        sizes.append(len(bins))
        with closing(sqlite3.connect(db, timeout=0)) as other:
            store.start_run(other, "ism", {})

    monkeypatch.setattr(survey, "IMPORT_BATCH_ROWS", 3)
    monkeypatch.setattr(store, "add_bins", write_chunk)
    with closing(store.connect(db)) as conn:
        result = survey.import_sweep(conn, path, tmp_path / "raw", engine="rtl_power")
        data = survey_report.build(conn, result["run_id"], None)
        (window,) = data["windows"]
        assert window["bin_count"] == 8
        assert data["total_signals"] == 1
        assert conn.execute("SELECT COUNT(*) FROM sweep_bins").fetchone()[0] == 8
    assert sizes == [3, 3, 2]


_PAUSED_IMPORT = """\
import sys
from pathlib import Path
from sdr_sweeper import cli, survey

ready, *args = sys.argv[1:]
write_batch = survey._write_batch
survey.IMPORT_BATCH_WINDOWS = 1

def pause_after_commit(*args):
    write_batch(*args)
    Path(ready).touch()
    sys.stdin.read()

survey._write_batch = pause_after_commit
cli.main(args)
"""


def test_import_recovers_after_process_exits_and_serializes_other_imports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "saved.csv"
    source.write_text(_hop(24, 902_000_000, 2) + _hop(26, 902_000_000, 2))
    competing_source = tmp_path / "other.csv"
    competing_source.write_text(_hop(28, 929_000_000))
    db, raw, ready = (tmp_path / name for name in ("survey.db", "raw", "ready"))
    options = ["--db", str(db), "--raw-dir", str(raw), "import-sweep"]
    with subprocess.Popen(  # noqa: S603 - local test worker
        [sys.executable, "-c", _PAUSED_IMPORT, str(ready), *options, str(source)],
        stdin=subprocess.PIPE,
    ) as child:
        try:
            deadline = time.monotonic() + 10
            while (
                not ready.exists()
                and child.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.01)
            assert ready.exists()
            with pytest.raises(SystemExit) as busy:
                cli.main([*options, str(competing_source)])
            assert busy.value.code == 2
            assert "another CSV import is active" in capsys.readouterr().err
            with closing(store.connect(db)) as conn:
                conn.execute("PRAGMA busy_timeout = 0")
                assert (
                    conn.execute("SELECT COUNT(*) FROM sweep_bins").fetchone()[0] == 8
                )
                with pytest.raises(ValueError, match="sweep import run 1 is pending"):
                    store.record_observations(
                        conn, "external", "pager", [{}], capture_run_id=1
                    )
                assert store.start_run(conn, "ism", {}) == 2
            (abandoned,) = raw.glob("*/*.csv")
        finally:
            child.kill()
            child.wait(timeout=5)

    assert cli.main([*options, str(source)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "run_id": 3,
        "windows": 2,
        "reused": False,
    }
    assert not abandoned.parent.exists()
    assert len(list(raw.glob("*/*.csv"))) == 1
    with closing(store.connect_read_only(db)) as conn:
        assert conn.execute("SELECT status FROM runs WHERE id = 1").fetchone()[0] == (
            "interrupted"
        )
        for table in ("sweep_windows", "sweep_bins", "signals"):
            count = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE run_id = 1"  # noqa: S608 - fixed table names
            ).fetchone()[0]
            assert count == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM sweep_import_attempts").fetchone()[0]
            == 0
        )


def test_import_recovers_a_snapshot_interrupted_before_run_creation(
    tmp_path: Path,
) -> None:
    raw = tmp_path / "old-raw"
    staging = raw / "sweep-import-stopped"
    staging.mkdir(parents=True)
    partial = staging / f"{staging.name}.csv"
    partial.write_text("partial data")
    unrelated = staging / "notes.txt"
    unrelated.write_text("keep")
    source = tmp_path / "saved.csv"
    source.write_text(_hop(24, 902_000_000))
    with closing(store.connect(tmp_path / "survey.db")) as conn:
        with conn:
            conn.execute(
                "INSERT INTO sweep_import_attempts (snapshot_path) VALUES (?)",
                (str(partial),),
            )
        result = survey.import_sweep(
            conn, source, tmp_path / "new-raw", engine="rtl_power"
        )
        assert result == {"run_id": 1, "windows": 1, "reused": False}
        assert (
            conn.execute("SELECT COUNT(*) FROM sweep_import_attempts").fetchone()[0]
            == 0
        )
    assert not partial.exists()
    assert unrelated.read_text() == "keep"


def test_failed_import_leaves_a_record_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "saved.csv"
    path.write_text(_hop(24, 902_000_000, 2) + _hop(26, 902_000_000, 2))
    raw = tmp_path / "raw"
    detect = sweep.find_signals
    calls = 0

    def fail_second(
        bins: Sequence[Bin], settings: sweep.DetectSettings, *, bin_hz: float
    ) -> list[Signal]:
        nonlocal calls
        calls += 1
        if calls == 2:
            msg = "disk full"
            raise OSError(msg)
        return detect(bins, settings, bin_hz=bin_hz)

    with closing(store.connect(tmp_path / "survey.db")) as conn:
        with monkeypatch.context() as patch:
            patch.setattr(survey, "IMPORT_BATCH_SECONDS", 0)
            patch.setattr(sweep, "find_signals", fail_second)
            with pytest.raises(OSError, match="disk full"):
                survey.import_sweep(conn, path, raw, engine="rtl_power")
        assert [
            tuple(row)
            for row in conn.execute("SELECT id, status, note, import_key FROM runs")
        ] == [(1, "failed", "disk full", None)]
        for table in ("sweep_windows", "sweep_bins", "signals"):
            assert not conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608
        assert list(raw.iterdir()) == []
        retry = survey.import_sweep(conn, path, raw, engine="rtl_power")
    assert retry == {"run_id": 2, "windows": 2, "reused": False}


def test_databases_sharing_a_raw_dir_both_import(tmp_path: Path) -> None:
    path = tmp_path / "saved.csv"
    path.write_text(_hop(24, 902_000_000, 2))
    raw = tmp_path / "raw"
    artifacts = []
    for name in ("first.db", "second.db"):
        with closing(store.connect(tmp_path / name)) as conn:
            result = survey.import_sweep(conn, path, raw, engine="rtl_power")
            assert result["run_id"] == 1
            (run,) = survey_report.build(conn, 1, None)["runs"]
            artifacts.append(Path(run["params"]["artifact"]))
    assert artifacts[0] != artifacts[1]
    assert all(item.read_bytes() == path.read_bytes() for item in artifacts)
    assert sorted(raw.glob("*/*.csv")) == sorted(artifacts)


@pytest.mark.parametrize("second_status", ["ok", "failed", "interrupted"])
def test_live_survey_keeps_completed_children(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    second_status: str,
) -> None:
    executable = _program(
        tmp_path,
        "rtl_power",
        """\
import sys
from pathlib import Path
start = int(sys.argv[sys.argv.index('-f') + 1].split(':')[0])
path = Path(sys.argv[-1])
path.write_text(f'2026-12-15,12:59:24,{start},{start + 8000},1000,8,'
                '-76,-76,-49,-76,-76,-76,-76,-76,-76\\n')
""",
    )
    control = tools.CaptureProcess()
    attempts = 0

    def find_tool(_name: str) -> str | None:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            if second_status == "interrupted":
                control.cancel()
            if second_status == "failed":
                return None
        return executable

    monkeypatch.setattr(sweep, "find_tool", find_tool)
    settings = sweep.SweepSettings(902_000_000, 906_000_000, 1000, engine="rtl_power")
    with closing(store.connect(":memory:")) as conn:
        result = survey.capture(
            conn, [settings], tmp_path, verify=True, control=control
        )
        data = survey_report.build(conn, result["run_id"], None)
    assert result["status"] == second_status
    assert {run["parent_id"] for run in data["runs"][1:]} == {result["run_id"]}
    assert len(data["windows"]) == (3 if second_status == "ok" else 1)
    if second_status == "ok":
        ordinary, verified = data["signals"]
        assert (ordinary["seen"], ordinary["sampled"]) == (2, 2)
        assert ordinary["verification_outside_coverage"]
        assert (verified["verification_seen"], verified["verification_sampled"]) == (
            1,
            1,
        )
        params = data["runs"][-1]["params"]
        assert (params["start_hz"], params["gain"]) == (903_000_000, 20)


@pytest.mark.parametrize("samples", [8, 4])
def test_iq_records_artifact_length_and_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    samples: int,
) -> None:
    executable = _program(
        tmp_path,
        "rtl_sdr",
        "import sys\nfrom pathlib import Path\n"
        f"Path(sys.argv[-1]).write_bytes(bytes({samples}))\n",
    )
    monkeypatch.setattr(followup, "find_tool", lambda _name: executable)
    with closing(store.connect(":memory:")) as conn:
        parent = store.start_run(conn, "sweep", {})
        result = followup.capture_iq(
            conn,
            tmp_path,
            followup.IQSettings(929_612_500, 1, 4),
            parent_id=parent,
        )
        _, run = survey_report.build(conn, parent, None)["runs"]
    assert run["status"] == result["status"] == ("ok" if samples == 8 else "failed")
    assert run["params"]["sample_format"] == "cu8"
    assert run["params"]["bytes"] == samples
    artifact = Path(run["params"]["artifact"])
    assert artifact.read_bytes() == bytes(samples)
    assert artifact.name == ("iq-2.cu8" if samples == 8 else "iq-2.partial.cu8")


# Mirrors osmocom rtl_sdr.c: a count that reaches exactly zero means "no limit".
BUGGY_RTL_SDR = """\
import sys, time
from pathlib import Path
args = sys.argv[1:]
Path(args[-1]).with_suffix(".argv").write_text(" ".join(args))
left = 2 * int(args[args.index("-n") + 1])
block = 262144
with open(args[-1], "ab") as out:
    while True:
        if 0 < left < block:
            out.write(bytes(left))
            break
        out.write(bytes(block))
        out.flush()
        if left > 0:
            left -= block
        if left == 0:
            time.sleep(0.01)
"""


def test_iq_requests_an_extra_sample_when_rtl_sdr_would_not_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _program(tmp_path, "rtl_sdr", BUGGY_RTL_SDR)
    monkeypatch.setattr(followup, "find_tool", lambda _name: executable)
    monkeypatch.setattr(followup, "IQ_STOP_MARGIN_S", 5)
    with closing(store.connect(":memory:")) as conn:
        result = followup.capture_iq(
            conn, tmp_path / "raw", followup.IQSettings(929_612_500, 1, 131_072)
        )
    assert (result["status"], result["note"]) == ("ok", None)
    assert result["bytes"] == 262_144
    argv = (tmp_path / "raw" / "iq-1.partial.argv").read_text().split()
    assert argv[argv.index("-n") + 1] == "131073"
    assert Path(result["artifact"]).name == "iq-1.cu8"


def test_iq_stops_rtl_sdr_that_runs_past_its_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = _program(tmp_path, "rtl_sdr", "import time\ntime.sleep(60)\n")
    monkeypatch.setattr(followup, "find_tool", lambda _name: executable)
    monkeypatch.setattr(followup, "IQ_STOP_MARGIN_S", 0)
    started = time.monotonic()
    with closing(store.connect(":memory:")) as conn:
        result = followup.capture_iq(
            conn, tmp_path, followup.IQSettings(929_612_500, 1, 4)
        )
    assert time.monotonic() - started < 10
    assert result["status"] == "failed"
    assert result["note"] == "rtl_sdr did not stop after 1 s"
    assert Path(result["artifact"]).name == "iq-1.partial.cu8"


@pytest.mark.parametrize(
    ("link_errno", "winerror", "status"),
    [
        (errno.ENOTSUP, None, "ok"),
        (errno.EINVAL, 1, "ok"),
        (errno.EEXIST, None, "failed"),
        (errno.EINVAL, None, "failed"),
    ],
)
def test_iq_publication_preserves_existing_recordings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    link_errno: int,
    winerror: int | None,
    status: str,
) -> None:
    existing = tmp_path / "iq-1.cu8"
    existing.write_bytes(b"original")
    executable = _program(
        tmp_path,
        "rtl_sdr",
        "import sys\nfrom pathlib import Path\n"
        "Path(sys.argv[-1]).write_bytes(bytes(8))\n",
    )
    monkeypatch.setattr(followup, "find_tool", lambda _name: executable)

    def no_links(*_args: object) -> None:
        error = OSError(link_errno, "hard link error")
        vars(error)["winerror"] = winerror
        raise error

    monkeypatch.setattr(followup.os, "link", no_links)
    with closing(store.connect(":memory:")) as conn:
        result = followup.capture_iq(
            conn, tmp_path, followup.IQSettings(929_612_500, 1, 4)
        )
        stored = json.loads(conn.execute("SELECT params FROM runs").fetchone()[0])
    assert result["status"] == status
    artifact = Path(result["artifact"])
    assert stored["artifact"] == str(artifact)
    assert stored["bytes"] == 8
    assert existing.read_bytes() == b"original"
    assert artifact.read_bytes() == bytes(8)
    partial = tmp_path.resolve() / "iq-1.partial.cu8"
    if status == "ok":
        assert artifact.parent.parent == existing.resolve().parent
        assert artifact.name == existing.name
        assert not partial.exists()
    else:
        assert artifact == partial


def test_followup_report_links_adsb_weather_and_external_evidence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    adsb = _program(
        tmp_path,
        "rtl_adsb",
        f"""\
import time
print({VALID_ADSB!r}, {INVALID_ADSB!r}, sep='\\n', flush=True)
time.sleep(10)
""",
    )
    weather = _program(
        tmp_path,
        "rtl_433",
        """\
import json
print(json.dumps({'model': 'Weather sensor', 'id': 12, 'freq': 433.92,
                  'temperature_C': 11}))
""",
    )
    monkeypatch.setattr(followup, "find_tool", lambda _name: adsb)
    monkeypatch.setattr(ism, "find_tool", lambda _name: weather)
    db = tmp_path / "survey.db"
    with closing(store.connect(db)) as conn:
        parent = store.start_run(conn, "survey", {})
        aircraft = followup.capture_adsb(conn, tmp_path, seconds=1, parent_id=parent)
        assert (
            aircraft["status"],
            aircraft["valid_frames"],
            aircraft["distinct_addresses"],
        ) == ("ok", 1, 1)
        assert aircraft["type_counts"] == {11: 1}
        sensor = ism.capture(conn, ism.IsmSettings(), tmp_path, parent_id=parent)
        assert (sensor.status, sensor.events) == ("ok", 1)
        iq_run = store.start_run(conn, "iq", {}, parent_id=parent)
    payload = [
        {"protocol": "FLEX", "evidence": "symbol timing", "reference": "frame log"}
    ]
    path = tmp_path / "observations.json"
    path.write_text(json.dumps(payload))
    args = ["--db", str(db)]
    assert (
        cli.main(
            [
                *args,
                "record-observations",
                str(path),
                "--source",
                "external",
                "--kind",
                "pager",
                "--capture-run-id",
                str(iq_run),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert cli.main([*args, "report", "--run-id", str(parent), "--format", "json"]) == 0
    findings = {
        item["source"]: item
        for item in json.loads(capsys.readouterr().out)["observations"]
    }
    assert findings["rtl_adsb"]["capture_run_id"] == aircraft["run_id"]
    assert findings["rtl_adsb"]["data"]["valid_frames"] == 1
    assert findings["rtl_433"]["data"]["temperature_C"] == 11
    assert findings["external"]["capture_run_id"] == iq_run
    assert findings["external"]["data"] == payload[0]


def test_report_finds_each_peak_bin_by_window_and_frequency() -> None:
    with closing(store.connect(":memory:")) as conn:
        plan = " ".join(
            row["detail"]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT MIN(b.ts) FROM sweep_bins b"
                " WHERE b.run_id = 1 AND b.freq_hz = 2 AND b.window_id IS 3"
            )
        )
    assert "sweep_bins_window_freq (window_id=? AND freq_hz=?)" in plan


def test_migrated_survey_gains_the_report_indexes(tmp_path: Path) -> None:
    db = tmp_path / "survey.db"
    with closing(sqlite3.connect(db)) as conn:
        conn.executescript(store.SCHEMA)
        conn.executescript("""
            ALTER TABLE runs ADD COLUMN parent_id INTEGER REFERENCES runs(id);
            ALTER TABLE runs ADD COLUMN import_key TEXT;
            ALTER TABLE sweep_bins ADD COLUMN window_id INTEGER;
            ALTER TABLE signals ADD COLUMN window_id INTEGER;
            CREATE INDEX sweep_bins_window ON sweep_bins(window_id);
            CREATE UNIQUE INDEX runs_import_key ON runs(import_key);
        """)
    store.prepare(db)
    with closing(store.connect_read_only(db)) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema")}
    assert {"sweep_bins_window_freq", "ism_events_run", "observations_run"} <= names
    assert "sweep_bins_window" not in names


def test_second_carrier_in_a_window_starts_its_own_cluster() -> None:
    def window(ts: str, *signals: Signal) -> SweepWindow:
        bins = tuple(Bin(ts, item.peak_hz, item.peak_db) for item in signals)
        return SweepWindow(ts, ts, 2500, 1, ((929_000_000, 930_000_000),), bins)

    wide = Signal(929_600_000, 929_700_000, 929_650_000, -45, -75, None)
    left = Signal(929_610_000, 929_615_000, 929_612_500, -50, -75, None)
    right = Signal(929_685_000, 929_690_000, 929_687_500, -52, -75, None)
    with closing(store.connect(":memory:")) as conn:
        run = store.start_run(conn, "sweep", {})
        with conn:
            store.add_window(conn, run, 1, window("2026-12-15T00:00:00Z", wide), [wide])
            store.add_window(
                conn, run, 2, window("2026-12-15T00:00:10Z", left, right), [left, right]
            )
        store.finish_run(conn, run, "ok")
        data = survey_report.build(conn, run, None)
    assert data["total_signals"] == 2
    lone = data["signals"][1]
    assert lone["peak_hz"] == 929_687_500
    assert (lone["seen"], lone["sampled"]) == (1, 2)


def test_survey_report_lists_sigidwiki_candidates_and_bands(tmp_path: Path) -> None:
    path = tmp_path / "saved.csv"
    path.write_text(_hop(24, 929_000_000, 4) + _hop(26, 929_000_000, 4))
    paging = sigid.SigEntry(
        "Paging",
        "https://example.test/paging",
        (929_004_000,),
        None,
        None,
        None,
        "",
        "",
        "",
        "",
    )
    with closing(store.connect(":memory:")) as conn:
        survey.import_sweep(conn, path, tmp_path / "raw", engine="rtl_power")
        text = report.render(conn, entries=[paging])
    assert "sigidwiki candidates" in text
    assert "== Sigidwiki candidate references ==" in text
    assert "[1] 929.004000 MHz" in text
    assert "  Paging (" in text
    assert "== Signals per band ==" in text


def test_run_report_caps_linked_observations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "survey.db"
    with closing(store.connect(db)) as conn:
        parent = store.start_run(conn, "survey", {})
        listener = store.start_run(conn, "ism", {}, parent_id=parent)
        for second in range(50):
            store.add_ism_event(
                conn,
                listener,
                IsmEvent(
                    f"2026-12-15T00:00:{second:02d}Z",
                    "Weather sensor",
                    "12",
                    None,
                    433.92,
                    None,
                    None,
                    "{}",
                ),
            )
        store.record_observations(
            conn, "external", "pager", [{"protocol": "FLEX"}], capture_run_id=parent
        )
        capped = survey_report.build(conn, parent, 5)
        everything = survey_report.build(conn, parent, None)
    assert capped["total_observations"] == everything["total_observations"] == 51
    assert [item["source"] for item in capped["observations"]] == [
        "external",
        *["rtl_433"] * 4,
    ]
    assert len(everything["observations"]) == 51
    assert "  46 more not shown (use --all-signals)" in report.render_capture(capped)
    assert "more not shown" not in report.render_capture(everything)
    assert (
        cli.main(["--db", str(db), "report", "--run-id", str(parent), "--top", "0"])
        == 0
    )
    assert "51 more not shown (use --all-signals)" in capsys.readouterr().out


@pytest.mark.parametrize("limit", [None, 5])
def test_run_report_uses_one_snapshot_while_packets_arrive(
    tmp_path: Path, limit: int | None
) -> None:
    db = tmp_path / "survey.db"
    event = IsmEvent(
        "2026-12-15T00:00:00Z", "Weather", "1", None, 433.92, None, None, "{}"
    )
    with (
        closing(store.connect(db)) as writer,
        closing(store.connect_read_only(db)) as reader,
    ):
        parent = store.start_run(writer, "survey", {})
        listener = store.start_run(writer, "ism", {}, parent_id=parent)
        store.add_ism_event(writer, listener, event)

        def add_packet(statement: str) -> None:
            if "SELECT run_id, ts, model, device_id" in statement:
                store.add_ism_event(writer, listener, event)

        reader.set_trace_callback(add_packet)
        data = survey_report.build(reader, parent, limit)
        assert writer.execute("SELECT COUNT(*) FROM ism_events").fetchone()[0] == 2
    assert data["total_observations"] == len(data["observations"]) == 1
    assert "more not shown" not in report.render_capture(data)
