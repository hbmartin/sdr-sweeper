# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Decode ISM-band devices with rtl_433 and log every packet to the store.

rtl_433 knows a few hundred device protocols (weather stations, tire-pressure
sensors, door sensors, remotes, utility meters). This module runs it for a fixed
time, reads its JSON output line by line and stores each decoded packet.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING

from sdr_sweeper import store
from sdr_sweeper.models import IsmEvent
from sdr_sweeper.tools import (
    CaptureCancelledError,
    CaptureProcess,
    find_tool,
    log_summary,
    missing_note,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

# FSK devices up at 868/915 MHz need more bandwidth than rtl_433's 250 kHz default.
WIDE_RATE_ABOVE_HZ = 800_000_000
WIDE_SAMPLE_RATE = 1_024_000


@dataclass(frozen=True, slots=True)
class IsmSettings:
    """What to listen to and for how long."""

    freqs_hz: tuple[int, ...] = (433_920_000,)
    seconds: int = 300
    hop_seconds: int = 60
    gain: float | None = None  # None = rtl_433's automatic gain
    sample_rate: int | None = None  # None = choose from the frequencies


@dataclass(slots=True)
class IsmResult:
    """Outcome of one rtl_433 capture."""

    run_id: int
    status: str
    events: int = 0
    devices: set[tuple[str, str | None]] = field(default_factory=set)
    note: str | None = None


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _opt_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def parse_line(line: str, received_at: str) -> IsmEvent | None:
    """Turn one line of ``rtl_433 -F json`` output into an event, or None."""
    text = line.strip()
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or "model" not in data:
        return None
    return IsmEvent(
        ts=received_at,
        model=str(data["model"]),
        device_id=_opt_str(data.get("id")),
        channel=_opt_str(data.get("channel")),
        freq_mhz=_opt_float(data.get("freq")),
        rssi=_opt_float(data.get("rssi")),
        snr=_opt_float(data.get("snr")),
        raw=text,
    )


def build_command(
    rtl_433: str, settings: IsmSettings, log_file: Path | None = None
) -> list[str]:
    """Build the rtl_433 argument list for ``settings``.

    rtl_433 hides its own errors when told to print JSON, so ``log_file`` gets
    them (for example "No supported devices found").
    """
    cmd = [rtl_433, "-F", "json", "-M", "level", "-M", "protocol"]
    if log_file is not None:
        cmd += ["-F", f"log:{log_file}"]
    for freq in settings.freqs_hz:
        cmd += ["-f", str(freq)]
    if len(settings.freqs_hz) > 1:
        cmd += ["-H", str(settings.hop_seconds)]
    rate = settings.sample_rate
    if rate is None and max(settings.freqs_hz) >= WIDE_RATE_ABOVE_HZ:
        rate = WIDE_SAMPLE_RATE
    if rate is not None:
        cmd += ["-s", str(rate)]
    if settings.gain is not None:
        cmd += ["-g", f"{settings.gain:g}"]
    cmd += ["-T", str(settings.seconds)]
    return cmd


def capture(  # noqa: PLR0913 - capture settings, event sink and run linkage
    conn: sqlite3.Connection,
    settings: IsmSettings,
    raw_dir: Path,
    on_event: Callable[[IsmEvent], None] | None = None,
    *,
    control: CaptureProcess | None = None,
    parent_id: int | None = None,
) -> IsmResult:
    """Run rtl_433 for ``settings.seconds`` and store every decoded packet."""
    control = control if control is not None else CaptureProcess()
    if parent_id is not None:
        store.require_run(conn, parent_id, "survey", "sweep")
    run_id = store.start_run(conn, "ism", asdict(settings), parent_id=parent_id)
    result = IsmResult(run_id=run_id, status="ok")
    try:
        control.check_cancelled()
        rtl_433 = find_tool("rtl_433")
        if rtl_433 is None:
            result.status, result.note = "failed", missing_note("rtl_433")
        else:
            _listen(
                conn,
                settings,
                raw_dir,
                rtl_433,
                result,
                on_event=on_event,
                control=control,
            )
    except CaptureCancelledError, KeyboardInterrupt:
        conn.rollback()
        result.status = "interrupted"
    except (OSError, ValueError, sqlite3.Error) as exc:
        conn.rollback()
        result.status, result.note = "failed", f"rtl_433 capture failed: {exc}"
    store.finish_run(conn, run_id, result.status, result.note)
    return result


def _listen(  # noqa: PLR0913 - capture state and event sink
    conn: sqlite3.Connection,
    settings: IsmSettings,
    raw_dir: Path,
    rtl_433: str,
    result: IsmResult,
    *,
    on_event: Callable[[IsmEvent], None] | None,
    control: CaptureProcess,
) -> None:
    raw_dir.mkdir(parents=True, exist_ok=True)
    log_path = raw_dir / f"ism-{result.run_id}.log"
    rtl_log_path = raw_dir / f"ism-{result.run_id}.rtl_433.log"
    cmd = build_command(rtl_433, settings, rtl_log_path)
    with (
        log_path.open("w") as log,
        control.open(cmd, stdout=subprocess.PIPE, stderr=log) as proc,
    ):
        if proc.stdout is not None:
            for line in proc.stdout:
                control.check_cancelled()
                event = parse_line(line, store.utc_now())
                if event is None:
                    continue
                store.add_ism_event(conn, result.run_id, event)
                result.events += 1
                result.devices.add((event.model, event.device_id))
                if on_event is not None:
                    on_event(event)
        returncode = proc.wait()

    control.check_cancelled()
    if returncode != 0:
        result.status = "failed"
        detail = log_summary(rtl_log_path, log_path)
        result.note = f"rtl_433 exited {returncode}: {detail}"
