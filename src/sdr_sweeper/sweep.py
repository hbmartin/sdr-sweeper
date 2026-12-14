# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Sweep a wide frequency range and pick out the signals.

The dongle only sees ~2.4 MHz at a time, so the sweep engine retunes hop by hop
and averages the power in each bin. After one pass, every bin is compared
against the local noise floor (a low percentile of its neighbors), and runs of
bins that stand well above it become signals, each tagged with its likely band.

Two engines write the same rtl_power CSV format:

- ``soapy_power`` (default): Welch averaging with a Hann window, crop of the
  rolled-off hop edges, and constant detrend to cancel the DC spike at each
  hop's center, which would otherwise look like a signal every few MHz.
- ``rtl_power``: ships with librtlsdr. Some guides report that the osmocom
  build mishandles cropping, so check its output for banding at hop edges.
"""

from __future__ import annotations

import bisect
import math
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sdr_sweeper import bands, store
from sdr_sweeper.models import Bin, Signal
from sdr_sweeper.tools import find_tool, log_summary, missing_note

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable
    from pathlib import Path

CSV_FIXED_FIELDS = 6  # date, time, Hz low, Hz high, Hz step, samples
ENGINES = ("soapy_power", "rtl_power")


@dataclass(frozen=True, slots=True)
class SweepSettings:
    """Range, resolution and receiver settings for one sweep."""

    start_hz: int = 24_000_000
    stop_hz: int = 1_700_000_000
    bin_hz: int = 250_000
    gain: float = 30.0
    interval_s: int = 10  # total integration time for the whole pass
    crop: float = 0.25  # fraction of each hop's rolled-off edges to discard
    engine: str = "soapy_power"
    sample_rate: int = 2_400_000  # soapy_power only; 2.4 MS/s is stable on RTL-SDR


@dataclass(frozen=True, slots=True)
class DetectSettings:
    """How signals are told apart from the noise floor."""

    window_hz: float = 10_000_000  # neighborhood used to estimate the floor
    floor_percentile: float = 0.2  # low percentile, so busy bands don't lift it
    threshold_db: float = 8.0  # how far above the floor counts as a signal
    max_gap_bins: int = 1  # quiet bins allowed inside one signal


@dataclass(slots=True)
class SweepResult:
    """Outcome of one sweep."""

    run_id: int
    status: str
    bins: int = 0
    signals: tuple[Signal, ...] = ()
    note: str | None = None


def _local_to_utc(date: str, time: str) -> str:
    stamp = datetime.fromisoformat(f"{date}T{time}").astimezone(UTC)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_csv(lines: Iterable[str]) -> list[Bin]:
    """Parse rtl_power CSV rows into bins, averaging bins that hops overlap."""
    acc: dict[int, list[float]] = {}
    stamp: dict[int, str] = {}
    for line in lines:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) <= CSV_FIXED_FIELDS:
            continue
        try:
            ts = _local_to_utc(parts[0], parts[1])
            low, step = float(parts[2]), float(parts[4])
        except ValueError:
            continue
        for i, cell in enumerate(parts[CSV_FIXED_FIELDS:]):
            try:
                power = float(cell)
            except ValueError:
                continue
            if not math.isfinite(power):
                continue
            freq = round(low + i * step)
            acc.setdefault(freq, []).append(power)
            stamp.setdefault(freq, ts)
    return [
        Bin(ts=stamp[f], freq_hz=f, power_db=sum(v) / len(v))
        for f, v in sorted(acc.items())
    ]


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


def noise_floor(bins: list[Bin], detect: DetectSettings) -> list[float]:
    """Estimate the noise floor under each bin from its neighborhood."""
    freqs = [b.freq_hz for b in bins]
    half = detect.window_hz / 2
    # Computing the floor at every bin is wasteful for fine sweeps; sample it
    # every few bins and hold the value in between.
    span = bisect.bisect_right(freqs, freqs[0] + detect.window_hz) if freqs else 0
    stride = max(1, span // 8)
    floors: list[float] = []
    current = 0.0
    for i, freq in enumerate(freqs):
        if i % stride == 0:
            lo = bisect.bisect_left(freqs, freq - half)
            hi = bisect.bisect_right(freqs, freq + half)
            window = [b.power_db for b in bins[lo:hi]]
            current = _percentile(window, detect.floor_percentile)
        floors.append(current)
    return floors


def _to_signal(group: list[tuple[Bin, float]]) -> Signal:
    peak, peak_floor = max(group, key=lambda bf: bf[0].power_db - bf[1])
    return Signal(
        low_hz=group[0][0].freq_hz,
        high_hz=group[-1][0].freq_hz,
        peak_hz=peak.freq_hz,
        peak_db=peak.power_db,
        floor_db=peak_floor,
        band=bands.label(peak.freq_hz),
    )


def find_signals(bins: list[Bin], detect: DetectSettings | None = None) -> list[Signal]:
    """Group bins that stand above the local floor into signals."""
    detect = detect or DetectSettings()
    if not bins:
        return []
    floors = noise_floor(bins, detect)
    signals: list[Signal] = []
    group: list[tuple[Bin, float]] = []
    gap = 0
    for b, floor in zip(bins, floors, strict=True):
        if b.power_db - floor >= detect.threshold_db:
            group.append((b, floor))
            gap = 0
        elif group:
            gap += 1
            if gap > detect.max_gap_bins:
                signals.append(_to_signal(group))
                group, gap = [], 0
    if group:
        signals.append(_to_signal(group))
    return signals


def build_command(program: str, settings: SweepSettings, out_csv: Path) -> list[str]:
    """Build the argument list for one pass with ``settings.engine``."""
    if settings.engine == "soapy_power":
        return [
            program,
            "-d",
            "driver=rtlsdr",
            "-f",
            f"{settings.start_hz}:{settings.stop_hz}",
            "-B",
            str(settings.bin_hz),
            "-r",
            str(settings.sample_rate),
            "-g",
            f"{settings.gain:g}",
            "-k",
            f"{settings.crop * 100:g}",
            "-T",
            str(settings.interval_s),
            "-u",
            "1",
            "-D",
            "constant",
            "-F",
            "rtl_power",
            "-O",
            str(out_csv),
        ]
    if settings.engine != "rtl_power":
        msg = f"unknown sweep engine {settings.engine!r}; choose from {ENGINES}"
        raise ValueError(msg)
    return [
        program,
        "-f",
        f"{settings.start_hz}:{settings.stop_hz}:{settings.bin_hz}",
        "-g",
        f"{settings.gain:g}",
        "-i",
        str(settings.interval_s),
        "-c",
        f"{settings.crop:g}",
        "-1",
        str(out_csv),
    ]


def capture(
    conn: sqlite3.Connection,
    settings: SweepSettings,
    raw_dir: Path,
    detect: DetectSettings | None = None,
) -> SweepResult:
    """Run one pass, then store its bins and detected signals."""
    program = find_tool(settings.engine) if settings.engine in ENGINES else None
    run_id = store.start_run(conn, "sweep", asdict(settings))
    if program is None:
        note = (
            missing_note(settings.engine)
            if settings.engine in ENGINES
            else f"unknown sweep engine {settings.engine!r}; choose from {ENGINES}"
        )
        store.finish_run(conn, run_id, "failed", note)
        return SweepResult(run_id=run_id, status="failed", note=note)

    raw_dir.mkdir(parents=True, exist_ok=True)
    out_csv = raw_dir / f"sweep-{run_id}.csv"
    log_path = raw_dir / f"sweep-{run_id}.log"
    cmd = build_command(program, settings, out_csv)
    try:
        with log_path.open("w") as log:
            proc = subprocess.run(cmd, stdout=log, stderr=log, check=False)  # noqa: S603
    except KeyboardInterrupt:
        store.finish_run(conn, run_id, "interrupted")
        return SweepResult(run_id=run_id, status="interrupted")

    bins = parse_csv(out_csv.read_text().splitlines()) if out_csv.exists() else []
    if proc.returncode != 0 or not bins:
        tail = log_summary(log_path)
        note = (
            f"{settings.engine} exited {proc.returncode} with {len(bins)} bins: {tail}"
        )
        store.finish_run(conn, run_id, "failed", note)
        return SweepResult(run_id=run_id, status="failed", note=note)

    signals = tuple(find_signals(bins, detect))
    store.add_bins(conn, run_id, bins)
    store.add_signals(conn, run_id, signals)
    store.finish_run(conn, run_id, "ok")
    return SweepResult(run_id=run_id, status="ok", bins=len(bins), signals=signals)
