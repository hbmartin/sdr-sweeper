# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Sweep a wide frequency range with rtl_power and pick out the signals.

The dongle only sees ~2.4 MHz at a time, so rtl_power retunes hop by hop and
averages the power in each bin. After one pass, every bin is compared against
the local noise floor (a low percentile of its neighbors), and runs of bins
that stand well above it become signals, each tagged with its likely band.
"""

from __future__ import annotations

import bisect
import math
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sdr_sweeper import bands, store
from sdr_sweeper.models import Bin, Signal

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable
    from pathlib import Path

CSV_FIXED_FIELDS = 6  # date, time, Hz low, Hz high, Hz step, samples


@dataclass(frozen=True, slots=True)
class SweepSettings:
    """Range, resolution and receiver settings for one rtl_power pass."""

    start_hz: int = 24_000_000
    stop_hz: int = 1_700_000_000
    bin_hz: int = 250_000
    gain: float = 30.0
    interval_s: int = 10
    crop: float = 0.25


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


def build_command(rtl_power: str, settings: SweepSettings, out_csv: Path) -> list[str]:
    """Build the rtl_power argument list for a single pass."""
    return [
        rtl_power,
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
    """Run one rtl_power pass, then store its bins and detected signals."""
    rtl_power = shutil.which("rtl_power")
    run_id = store.start_run(conn, "sweep", asdict(settings))
    if rtl_power is None:
        note = "rtl_power not found (brew install librtlsdr)"
        store.finish_run(conn, run_id, "failed", note)
        return SweepResult(run_id=run_id, status="failed", note=note)

    raw_dir.mkdir(parents=True, exist_ok=True)
    out_csv = raw_dir / f"sweep-{run_id}.csv"
    log_path = raw_dir / f"sweep-{run_id}.log"
    cmd = build_command(rtl_power, settings, out_csv)
    try:
        with log_path.open("w") as log:
            proc = subprocess.run(cmd, stdout=log, stderr=log, check=False)  # noqa: S603
    except KeyboardInterrupt:
        store.finish_run(conn, run_id, "interrupted")
        return SweepResult(run_id=run_id, status="interrupted")

    bins = parse_csv(out_csv.read_text().splitlines()) if out_csv.exists() else []
    if proc.returncode != 0 or not bins:
        tail = " | ".join(
            log_path.read_text(errors="replace").strip().splitlines()[-5:]
        )
        note = f"rtl_power exited {proc.returncode} with {len(bins)} bins: {tail}"
        store.finish_run(conn, run_id, "failed", note)
        return SweepResult(run_id=run_id, status="failed", note=note)

    signals = tuple(find_signals(bins, detect))
    store.add_bins(conn, run_id, bins)
    store.add_signals(conn, run_id, signals)
    store.finish_run(conn, run_id, "ok")
    return SweepResult(run_id=run_id, status="ok", bins=len(bins), signals=signals)
