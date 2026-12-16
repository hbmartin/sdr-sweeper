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
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from statistics import median
from typing import TYPE_CHECKING

from sdr_sweeper import bands, store
from sdr_sweeper.models import Bin, Signal, SweepWindow
from sdr_sweeper.tools import (
    CaptureCancelledError,
    CaptureProcess,
    find_tool,
    log_summary,
    missing_note,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence
    from datetime import tzinfo
    from pathlib import Path

CSV_FIXED_FIELDS = 6  # date, time, Hz low, Hz high, Hz step, samples
ENGINES = ("soapy_power", "rtl_power")
CSV_MIN_BINS = 2
RTL_POWER_ROUNDING_BINS = 0.25


class SweepSettingsError(ValueError):
    """The selected engine cannot run the requested sweep."""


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


def _csv_timestamp(date: str, time: str, engine: str, zone: tzinfo | None) -> str:
    stamp = datetime.fromisoformat(f"{date}T{time}")
    if stamp.tzinfo is None and engine == "soapy_power":
        stamp = stamp.replace(tzinfo=UTC)
    elif stamp.tzinfo is None and zone is not None:
        stamp = stamp.replace(tzinfo=zone)
    stamp = stamp.astimezone(UTC)
    return stamp.isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Hop:
    ts: str
    low: float
    step: float
    samples: list[str]


def _hops(
    lines: Iterable[str], engine: str, zone: tzinfo | None = None
) -> Iterator[_Hop]:
    for line in lines:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) <= CSV_FIXED_FIELDS:
            continue
        try:
            ts = _csv_timestamp(parts[0], parts[1], engine, zone)
            low, high, step = (float(parts[i]) for i in (2, 3, 4))
        except ValueError:
            continue
        if not math.isfinite(low + (len(parts) - CSV_FIXED_FIELDS) * step) or step <= 0:
            continue
        samples = parts[CSV_FIXED_FIELDS:]
        declared = (high - low) / step
        # rtl_power prints the last value twice in FFT mode. Match the header
        # geometry and the repeated value before dropping the extra column.
        if (
            engine == "rtl_power"
            and len(samples) > CSV_MIN_BINS
            and math.isfinite(declared)
            and abs(declared - (len(samples) - 1)) < RTL_POWER_ROUNDING_BINS
            and samples[-1] == samples[-2]
        ):
            samples.pop()
        yield _Hop(ts, low, step, samples)


def _merge_bins(hops: Iterable[_Hop]) -> list[Bin]:
    acc: dict[int, tuple[float, int, str]] = {}
    for hop in hops:
        for i, cell in enumerate(hop.samples):
            try:
                power = float(cell)
            except ValueError:
                continue
            if not math.isfinite(power):
                continue
            freq = round(hop.low + i * hop.step)
            total, count, stamp = acc.get(freq, (0.0, 0, hop.ts))
            acc[freq] = (total + power, count + 1, stamp)
    return [
        Bin(ts=stamp, freq_hz=freq, power_db=total / count)
        for freq, (total, count, stamp) in sorted(acc.items())
    ]


def complete_lines(lines: Iterable[str]) -> Iterator[str]:
    """Yield the lines of a file, dropping a final row cut off mid-write.

    Both engines end every row with a newline, so a last line without one is
    a snapshot of a row still being written, and its last value may be cut.
    """
    for line in lines:
        if line.endswith("\n"):
            yield line


def parse_csv(lines: Iterable[str], *, engine: str = "rtl_power") -> list[Bin]:
    """Parse one pass, averaging bins that overlap between tuning hops."""
    return _merge_bins(_hops(lines, engine))


def _window(hops: list[_Hop]) -> SweepWindow:
    bins = _merge_bins(hops)
    spacing = median(hop.step for hop in hops)
    coverage: list[tuple[int, int]] = []
    if bins:
        start = previous = bins[0].freq_hz
        for entry in bins[1:]:
            if entry.freq_hz - previous > spacing + 2:
                coverage.append(
                    (round(start - spacing / 2), round(previous + spacing / 2))
                )
                start = entry.freq_hz
            previous = entry.freq_hz
        coverage.append((round(start - spacing / 2), round(previous + spacing / 2)))
    return SweepWindow(
        min(hop.ts for hop in hops),
        max(hop.ts for hop in hops),
        spacing,
        len(hops),
        tuple(coverage),
        tuple(bins),
    )


def parse_windows(
    lines: Iterable[str],
    *,
    engine: str,
    zone: tzinfo | None = None,
    repeated: bool = True,
) -> Iterator[SweepWindow]:
    """Yield each pass, keeping overlap averages inside that pass."""
    pending: list[_Hop] = []
    for hop in _hops(lines, engine, zone):
        if repeated and pending:
            previous = pending[-1]
            # Hops rise within a pass, so a repeated or lower start begins the
            # next one. rtl_power also stamps every hop of a pass alike.
            if hop.low <= previous.low or (
                engine == "rtl_power" and hop.ts != previous.ts
            ):
                yield _window(pending)
                pending = []
        pending.append(hop)
    if pending:
        yield _window(pending)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


def noise_floor(bins: Sequence[Bin], detect: DetectSettings) -> list[float]:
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


def find_signals(
    bins: Sequence[Bin],
    detect: DetectSettings | None = None,
    *,
    bin_hz: float | None = None,
) -> list[Signal]:
    """Group bins that stand above the local floor into signals."""
    detect = detect or DetectSettings()
    if not bins:
        return []
    floors = noise_floor(bins, detect)
    signals: list[Signal] = []
    group: list[tuple[Bin, float]] = []
    gap = 0
    previous = bins[0].freq_hz
    for b, floor in zip(bins, floors, strict=True):
        if group and bin_hz is not None and b.freq_hz - previous > bin_hz + 2:
            signals.append(_to_signal(group))
            group, gap = [], 0
        previous = b.freq_hz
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


def validate_settings(settings: SweepSettings) -> tuple[float, float] | None:
    """Validate the sweep and return Soapy's nominal bin spacing and crop fraction."""
    if settings.engine not in ENGINES:
        msg = f"unknown sweep engine {settings.engine!r}; choose from {ENGINES}"
        raise SweepSettingsError(msg)
    if not 0 < settings.start_hz < settings.stop_hz:
        msg = "the sweep needs positive start and stop frequencies in ascending order"
        raise SweepSettingsError(msg)
    if settings.bin_hz <= 0 or settings.interval_s <= 0:
        msg = "bin width and integration time must be positive"
        raise SweepSettingsError(msg)
    if not math.isfinite(settings.gain) or not 0 <= settings.crop < 1:
        msg = "gain must be finite and crop must be between 0 (inclusive) and 1"
        raise SweepSettingsError(msg)
    if settings.engine == "rtl_power":
        return None
    if settings.sample_rate <= 0:
        msg = "soapy_power needs a positive sample rate"
        raise SweepSettingsError(msg)

    bins = math.ceil(settings.sample_rate / settings.bin_hz)
    # Matches soapy_power: power.py's nearest_overlap rounds crop * bins up to an
    # even count, then psd.py removes half of it from each edge. psd.py alone
    # looks like round(crop * bins / 2) per edge, which is not the whole story.
    cropped = 2 * math.ceil(settings.crop * bins / 2)
    if bins - cropped < CSV_MIN_BINS:
        msg = (
            f"soapy_power retains fewer than two FFT bins at {settings.bin_hz / 1e3:g}"
            " kHz. Choose a smaller bin width or use --engine rtl_power"
            " (engine='rtl_power' in MCP)."
        )
        raise SweepSettingsError(msg)
    return settings.sample_rate / bins, cropped / bins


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


def capture(  # noqa: PLR0913 - capture settings, destination and run linkage
    conn: sqlite3.Connection,
    settings: SweepSettings,
    raw_dir: Path,
    detect: DetectSettings | None = None,
    *,
    control: CaptureProcess | None = None,
    parent_id: int | None = None,
    verification: bool = False,
) -> SweepResult:
    """Run one pass, then store its bins and detected signals."""
    validate_settings(settings)
    control = control if control is not None else CaptureProcess()
    params = {**asdict(settings), "verification": verification}
    run_id = store.start_run(conn, "sweep", params, parent_id=parent_id)
    try:
        control.check_cancelled()
        program = find_tool(settings.engine)
        if program is None:
            note = missing_note(settings.engine)
        else:
            raw_dir.mkdir(parents=True, exist_ok=True)
            out_csv = raw_dir / f"sweep-{run_id}.csv"
            log_path = raw_dir / f"sweep-{run_id}.log"
            cmd = build_command(program, settings, out_csv)
            with (
                log_path.open("w") as log,
                control.open(cmd, stdout=log, stderr=log) as proc,
            ):
                returncode = proc.wait()
            control.check_cancelled()
            window = None
            if returncode == 0 and out_csv.exists():
                with out_csv.open() as source:
                    window = next(
                        parse_windows(source, engine=settings.engine, repeated=False),
                        None,
                    )
            if window is not None and window.bins:
                signals = tuple(find_signals(window.bins, detect, bin_hz=window.bin_hz))
                with conn:
                    store.add_window(conn, run_id, 1, window, signals)
                    control.check_cancelled()
                    params["artifact"] = str(out_csv.resolve())
                    store.update_run_params(conn, run_id, params)
                    store.finish_run(conn, run_id, "ok", commit=False)
                return SweepResult(run_id, "ok", len(window.bins), signals)
            tail = log_summary(log_path)
            note = f"{settings.engine} exited {returncode} with no bins: {tail}"
    except CaptureCancelledError, KeyboardInterrupt:
        store.finish_run(conn, run_id, "interrupted")
        return SweepResult(run_id=run_id, status="interrupted")
    except (OSError, ValueError, sqlite3.Error) as exc:
        note = f"{settings.engine} capture failed: {exc}"
    store.finish_run(conn, run_id, "failed", note)
    return SweepResult(run_id=run_id, status="failed", note=note)
