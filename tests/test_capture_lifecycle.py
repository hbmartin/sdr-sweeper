# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Exercise the shared capture lifecycle with disposable processes."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import anyio
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from sdr_sweeper import cli, followup, ism, mcp_server, store, sweep, tools

if TYPE_CHECKING:
    from collections.abc import Callable

# Captured before the autouse fixture replaces it with a test directory.
REAL_LOCK_DIR: Callable[[], Path] = tools._lock_dir  # noqa: SLF001 - test the default

CSV_ROW = (
    "2026-12-14, 20:00:00, 88000000.0, 88960000.0, 240000.0, 4, -70, -45, -70, -80"
)


@pytest.mark.skipif(
    not hasattr(time, "tzset"), reason="requires POSIX timezone support"
)
def test_sweep_stores_engine_timestamps_in_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def write_csv(program: str, _settings: sweep.SweepSettings, csv: Path) -> list[str]:
        return [
            program,
            "-c",
            (
                "import sys; from pathlib import Path; "
                "Path(sys.argv[1]).write_text(sys.argv[2])"
            ),
            str(csv),
            CSV_ROW,
        ]

    monkeypatch.setattr(sweep, "find_tool", lambda _: sys.executable)
    monkeypatch.setattr(sweep, "build_command", write_csv)
    try:
        with (
            monkeypatch.context() as timezone,
            closing(store.connect(":memory:")) as conn,
        ):
            timezone.setenv("TZ", "PST8")
            time.tzset()
            for engine in sweep.ENGINES:
                result = sweep.capture(
                    conn, sweep.SweepSettings(engine=engine), tmp_path
                )
                assert result.status == "ok"
            timestamps = conn.execute(
                "SELECT DISTINCT run_id, ts FROM sweep_bins ORDER BY run_id"
            ).fetchall()
        assert [row["ts"] for row in timestamps] == [
            "2026-12-14T20:00:00Z",
            "2026-12-15T04:00:00Z",
        ]
    finally:
        time.tzset()


@pytest.mark.parametrize("width", ["1M", "1.2M"])
def test_incompatible_soapy_geometry_stops_before_recording_a_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], width: str
) -> None:
    path = tmp_path / "untouched.db"
    assert sweep.validate_settings(sweep.SweepSettings()) == (240_000, 0.4)
    # 4 bins: soapy crops 0.25 * 4 = 1, rounded up to 2 (one per edge), keeps 2.
    assert sweep.validate_settings(sweep.SweepSettings(bin_hz=600_000)) == (
        600_000,
        0.5,
    )
    assert (
        sweep.validate_settings(
            sweep.SweepSettings(bin_hz=cli.parse_hz(width), engine="rtl_power")
        )
        is None
    )
    with pytest.raises(SystemExit) as error:
        cli.main(["--db", str(path), "sweep", "--bin", width])
    assert error.value.code == 2
    assert "--engine rtl_power" in capsys.readouterr().err
    assert not path.exists()

    server = mcp_server.build_server(path, tmp_path / "raw", tmp_path / "cache")
    with pytest.raises(ToolError, match="rtl_power"):
        asyncio.run(
            server.call_tool("capture_sweep", {"bin_khz": cli.parse_hz(width) / 1e3})
        )
    assert not path.exists()


def test_capture_failures_are_terminal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_file = tmp_path / "file"
    raw_file.touch()
    missing_program = str(tmp_path / "missing-program")
    monkeypatch.setattr(sweep, "find_tool", lambda _: missing_program)
    monkeypatch.setattr(ism, "find_tool", lambda _: missing_program)
    with closing(store.connect(":memory:")) as conn:
        assert sweep.capture(conn, sweep.SweepSettings(), raw_file).status == "failed"
        assert (
            ism.capture(conn, ism.IsmSettings(seconds=1), tmp_path).status == "failed"
        )
        runs = conn.execute(
            "SELECT status, ended_at, note FROM runs ORDER BY id"
        ).fetchall()
    assert [row["status"] for row in runs] == ["failed", "failed"]
    assert all(row["ended_at"] and row["note"] for row in runs)


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX child signals")
def test_mcp_cancellation_reaps_receiver_and_keeps_ism_packets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "survey.db"
    pid_file = tmp_path / "radio.pid"
    program = (
        "import os, signal, sys, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "Path(sys.argv[1]).write_text(str(os.getpid())); "
        'print(\'{"model": "Test sensor", "id": 1}\', flush=True); '
        "time.sleep(30)"
    )
    monkeypatch.setattr(ism, "find_tool", lambda _: sys.executable)
    monkeypatch.setattr(
        ism, "build_command", lambda *_: [sys.executable, "-c", program, str(pid_file)]
    )
    monkeypatch.setattr(sweep, "find_tool", lambda _: None)
    store.prepare(db)
    server = mcp_server.build_server(db, tmp_path / "raw", tmp_path / "cache")

    async def listen(*, task_status: anyio.abc.TaskStatus[anyio.CancelScope]) -> None:
        with anyio.CancelScope() as scope:
            task_status.started(scope)
            await server.call_tool("capture_ism", {})

    def packet_count() -> int:
        with closing(store.connect_read_only(db)) as conn:
            return conn.execute("SELECT COUNT(*) FROM ism_events").fetchone()[0]

    async def exercise() -> None:
        with anyio.fail_after(10):
            async with anyio.create_task_group() as tasks:
                scope = await tasks.start(listen)
                while not await anyio.to_thread.run_sync(packet_count):  # noqa: ASYNC110 - wait for an external DB commit
                    await anyio.sleep(0.01)
                with pytest.raises(ToolError, match="receiver is busy"):
                    await server.call_tool("capture_sweep", {})
                scope.cancel()
            await server.call_tool("capture_sweep", {})

    asyncio.run(exercise())
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert packet_count() == 1
    with closing(store.connect_read_only(db)) as conn:
        assert [
            tuple(row)
            for row in conn.execute(
                "SELECT kind, status, ended_at IS NOT NULL FROM runs ORDER BY id"
            )
        ] == [("ism", "interrupted", 1), ("sweep", "failed", 1)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX account database")
def test_receiver_lock_path_ignores_tmpdir_and_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pwd  # noqa: PLC0415 - POSIX only

    monkeypatch.setenv("TMPDIR", "/var/folders/elsewhere")
    monkeypatch.setenv("HOME", "/nonexistent")
    from_shell = REAL_LOCK_DIR()
    monkeypatch.delenv("TMPDIR")
    monkeypatch.delenv("HOME")
    assert REAL_LOCK_DIR() == from_shell
    assert from_shell == Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache/sdr-sweeper"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX account database")
def test_capture_fails_cleanly_without_a_posix_account_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pwd  # noqa: PLC0415 - POSIX only

    def missing_account(uid: int) -> None:
        raise KeyError(uid)

    monkeypatch.setattr(pwd, "getpwuid", missing_account)
    monkeypatch.setattr(tools, "_lock_dir", REAL_LOCK_DIR)
    monkeypatch.setattr(followup, "find_tool", lambda _name: sys.executable)
    with closing(store.connect(":memory:")) as conn:
        result = followup.capture_iq(
            conn, tmp_path, followup.IQSettings(929_612_500, 1, 4)
        )
        run = conn.execute("SELECT status, ended_at FROM runs").fetchone()
    assert result["status"] == run["status"] == "failed"
    assert run["ended_at"] is not None
    assert "no account record for UID" in result["note"]


def test_windows_receiver_path_uses_known_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_data = tmp_path / "Local"
    monkeypatch.setattr(tools, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(tools, "_windows_local_app_data", lambda: app_data)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "other"))
    with_env = REAL_LOCK_DIR()
    monkeypatch.delenv("LOCALAPPDATA")
    assert with_env == REAL_LOCK_DIR() == app_data / "sdr-sweeper"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.parametrize("unsafe", ["writable", "symlink"])
def test_receiver_refuses_lock_directory_others_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unsafe: str
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    lock_dir = shared
    if unsafe == "symlink":
        shared.chmod(0o700)
        lock_dir = tmp_path / "link"
        lock_dir.symlink_to(shared)
    monkeypatch.setattr(tools, "_lock_dir", lambda: lock_dir)
    with (
        pytest.raises(OSError, match="unsafe receiver lock directory"),
        tools.CaptureProcess().receiver(),
    ):
        pass


def test_second_capture_process_finds_the_receiver_busy() -> None:
    with tools.CaptureProcess().receiver():
        with (
            pytest.raises(OSError, match="receiver is busy"),
            tools.CaptureProcess().receiver(),
        ):
            pass
        if sys.platform != "win32":
            assert oct(tools.receiver_lock_path().stat().st_mode & 0o777) == "0o600"
    with tools.CaptureProcess().receiver():
        pass
