# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Timed I/Q recordings and validated aircraft broadcast observations."""

from __future__ import annotations

import math
import os
import re
import signal
import subprocess
from collections import Counter
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from sdr_sweeper import store
from sdr_sweeper.tools import (
    CaptureCancelledError,
    CaptureProcess,
    find_tool,
    log_summary,
    missing_note,
)

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable
    from pathlib import Path
    from typing import TextIO

ADSB_HZ = 1_090_000_000
ADSB_FRAME = re.compile(r"\*([0-9a-fA-F]{28});")
MODE_S_POLYNOMIAL = 0x1FFF409
MODE_S_CRC_BITS = 24
RTL_UINT32_MAX = (1 << 32) - 1


@dataclass(frozen=True, slots=True)
class IQSettings:
    """Requested center frequency, sample rate, duration and tuner gain."""

    frequency_hz: int
    seconds: int = 10
    sample_rate: int = 2_400_000
    gain_db: float | None = None

    @property
    def expected_bytes(self) -> int:
        """Two unsigned bytes per complex sample."""
        return 2 * self.seconds * self.sample_rate


def _validate_capture(seconds: int, gain_db: float | None) -> None:
    if seconds <= 0 or (gain_db is not None and not math.isfinite(gain_db)):
        msg = "duration must be positive and gain must be finite"
        raise ValueError(msg)


def _finish(
    conn: sqlite3.Connection,
    run_id: int,
    params: dict[str, Any],
    status: str,
    note: str | None,
) -> None:
    store.update_run_params(conn, run_id, params)
    store.finish_run(conn, run_id, status, note, commit=False)


def capture_iq(
    conn: sqlite3.Connection,
    raw_dir: Path,
    settings: IQSettings,
    *,
    parent_id: int | None = None,
    control: CaptureProcess | None = None,
) -> dict[str, Any]:
    """Capture a bounded .cu8 file, publishing a complete recording on success."""
    _validate_capture(settings.seconds, settings.gain_db)
    if not (
        0 < settings.frequency_hz <= RTL_UINT32_MAX
        and 0 < settings.expected_bytes <= RTL_UINT32_MAX
    ):
        msg = "frequency and sample count must fit rtl_sdr's unsigned 32-bit limits"
        raise ValueError(msg)
    if parent_id is not None:
        store.require_run(conn, parent_id, "survey", "sweep")
    control = control or CaptureProcess()
    params = {**asdict(settings), "sample_format": "cu8", "decoder": "rtl_sdr"}
    run_id = store.start_run(conn, "iq", params, parent_id=parent_id)
    path = raw_dir.resolve() / f"iq-{run_id}.cu8"
    partial = path.with_suffix(".partial.cu8")
    log_path = path.with_suffix(".log")
    status, note = "failed", None
    artifact = None
    try:
        control.check_cancelled()
        executable = find_tool("rtl_sdr")
        if executable is None:
            note = missing_note("rtl_sdr")
        else:
            with control.receiver():
                raw_dir.mkdir(parents=True, exist_ok=True)
                partial.touch(exist_ok=False)
                artifact = partial
                argv = [
                    executable,
                    "-f",
                    str(settings.frequency_hz),
                    "-s",
                    str(settings.sample_rate),
                    "-n",
                    str(settings.seconds * settings.sample_rate),
                ]
                if settings.gain_db is not None:
                    argv += ["-g", str(settings.gain_db)]
                with (
                    log_path.open("x") as log,
                    control.open(
                        [*argv, str(partial)], stdout=log, stderr=log
                    ) as child,
                ):
                    code = child.wait()
                control.check_cancelled()
                size = partial.stat().st_size
                if code == 0 and size == settings.expected_bytes:
                    os.link(partial, path)
                    artifact = path
                    partial.unlink()
                    status = "ok"
                else:
                    note = (
                        f"rtl_sdr exited {code}, captured {size}/"
                        f"{settings.expected_bytes} bytes: {log_summary(log_path)}"
                    )
    except CaptureCancelledError, KeyboardInterrupt:
        status = "interrupted"
    except (OSError, ValueError) as exc:
        note = str(exc)
    if artifact is not None:
        params.update(artifact=str(artifact), bytes=artifact.stat().st_size)
    with conn:
        _finish(conn, run_id, params, status, note)
    return {"run_id": run_id, "status": status, "note": note, **params}


def summarize_adsb(lines: Iterable[str]) -> dict[str, Any]:
    """Count 112-bit DF17/18 frames whose Mode S checksum passes."""
    counts: Counter[int] = Counter()
    addresses: set[int] = set()
    for line in lines:
        match = ADSB_FRAME.fullmatch(line.strip())
        if match is None:
            continue
        frame = int(match[1], 16)
        if frame >> 107 not in (17, 18):
            continue
        remainder = frame
        while remainder.bit_length() > MODE_S_CRC_BITS:
            remainder ^= MODE_S_POLYNOMIAL << (
                remainder.bit_length() - MODE_S_CRC_BITS - 1
            )
        if remainder == 0:
            counts[(frame >> 75) & 31] += 1
            addresses.add((frame >> 80) & 0xFFFFFF)
    return {
        "valid_frames": counts.total(),
        "distinct_addresses": len(addresses),
        "type_counts": dict(sorted(counts.items())),
    }


def _run_adsb(
    argv: list[str],
    output: TextIO,
    log: TextIO,
    seconds: int,
    control: CaptureProcess,
) -> int:
    timed_out = False
    with control.open(argv, stdout=output, stderr=log) as child:
        try:
            child.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
    control.check_cancelled()
    code = child.returncode
    if code == 0 or (timed_out and code == -signal.SIGTERM):
        return 0
    return -1 if code is None else code


def capture_adsb(  # noqa: PLR0913 - explicit capture settings
    conn: sqlite3.Connection,
    raw_dir: Path,
    *,
    seconds: int = 45,
    gain_db: float | None = None,
    parent_id: int | None = None,
    control: CaptureProcess | None = None,
) -> dict[str, Any]:
    """Run rtl_adsb at 1090 MHz and store only checksum-validated counts."""
    _validate_capture(seconds, gain_db)
    if parent_id is not None:
        store.require_run(conn, parent_id, "survey", "sweep")
    control = control or CaptureProcess()
    params: dict[str, Any] = {
        "seconds": seconds,
        "gain_db": gain_db,
        "frequency_hz": ADSB_HZ,
        "decoder": "rtl_adsb",
    }
    run_id = store.start_run(conn, "adsb", params, parent_id=parent_id)
    log_path = raw_dir / f"adsb-{run_id}.log"
    path = log_path.with_suffix(".hex")
    status, note = "failed", None
    findings: dict[str, Any] = {}
    try:
        control.check_cancelled()
        executable = find_tool("rtl_adsb")
        if executable is None:
            note = missing_note("rtl_adsb")
        else:
            argv = [executable]
            if gain_db is not None:
                argv += ["-g", str(gain_db)]
            with control.receiver():
                raw_dir.mkdir(parents=True, exist_ok=True)
                with path.open("x") as output:
                    params["artifact"] = str(path.resolve())
                    with log_path.open("x") as log:
                        code = _run_adsb([*argv, "-"], output, log, seconds, control)
            if code == 0:
                with path.open(encoding="ascii", errors="replace") as source:
                    findings = summarize_adsb(source)
                status = "ok"
            else:
                note = f"rtl_adsb exited {code}: {log_summary(log_path)}"
    except CaptureCancelledError, KeyboardInterrupt:
        status = "interrupted"
    except (OSError, ValueError) as exc:
        note = str(exc)
    with conn:
        if findings:
            record = {
                **findings,
                "frequency_hz": ADSB_HZ,
                "protocol": "ADS-B",
                "evidence": "checksum-valid frame"
                if findings["valid_frames"]
                else "capture",
                "summary": f"{findings['valid_frames']} valid frames,"
                f" {findings['distinct_addresses']} distinct addresses",
            }
            store.add_observations(
                conn, run_id, "rtl_adsb", "adsb", [(None, record)], commit=False
            )
        _finish(conn, run_id, params, status, note)
    return {"run_id": run_id, "status": status, "note": note, **params, **findings}
