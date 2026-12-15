# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Plain data records shared by the capture, store and report modules."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class IsmEvent:
    """One packet decoded by rtl_433."""

    ts: str
    model: str
    device_id: str | None
    channel: str | None
    freq_mhz: float | None
    rssi: float | None
    snr: float | None
    raw: str


@dataclass(frozen=True, slots=True)
class Bin:
    """Average power in one frequency bin of a sweep."""

    ts: str
    freq_hz: int
    power_db: float


@dataclass(frozen=True, slots=True)
class SweepWindow:
    """One set of tuning hops and the frequency intervals it actually sampled."""

    started_at: str
    ended_at: str
    bin_hz: float
    hop_count: int
    coverage: tuple[tuple[int, int], ...]
    bins: tuple[Bin, ...]


@dataclass(frozen=True, slots=True)
class Signal:
    """A run of adjacent bins that stand above the local noise floor."""

    low_hz: int
    high_hz: int
    peak_hz: int
    peak_db: float
    floor_db: float
    band: str | None

    @property
    def snr_db(self) -> float:
        """How far the peak stands above the local noise floor."""
        return self.peak_db - self.floor_db

    @property
    def width_hz(self) -> int:
        """Occupied width, from the lowest to the highest bin above threshold."""
        return self.high_hz - self.low_hz
