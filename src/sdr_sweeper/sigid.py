# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Candidate identifications from the Signal Identification Wiki (sigidwiki.com).

The wiki states no license for its data, so nothing from it is committed to this
repository. ``update`` downloads it on request into a local cache (under the
git-ignored ``data/`` folder), and every match links back to its wiki page.

The wiki's ``Frequencies`` field is sometimes a list of specific frequencies and
sometimes just the two ends of a range (POCSAG lists 25 MHz and 932 MHz). Two
values far apart are treated as a range only, so a signal at 932 MHz is not
reported as an exact POCSAG match.
"""

from __future__ import annotations

import json
import math
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sdr_sweeper.store import utc_now

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

API_URL = "https://www.sigidwiki.com/api.php"
USER_AGENT = "sdr-sweeper/0.1 (signal survey tool)"
PAGE_SIZE = 500
MAX_PAGES = 40
PAUSE_S = 1.0  # be gentle with a volunteer-run wiki
DEFAULT_CACHE = Path("data/sigidwiki.json")

PROPERTIES = (
    "Frequencies",
    "Frequency_min",
    "Frequency_max",
    "Bandwidth",
    "Mode",
    "Modulation",
    "Location",
    "Signal_description",
)
RANGE_ENDPOINTS_APART_HZ = 2_000_000  # two listed values further apart = a range
RANGE_PAIR = 2
MIN_TOLERANCE_HZ = 100_000  # sweep bins are coarse; don't demand an exact hit
# Wideband entries (5G lists ~400 MHz) would otherwise "match" signals far away.
MAX_BANDWIDTH_TOLERANCE_HZ = 10_000_000
DESCRIPTION_CHARS = 240


@dataclass(frozen=True, slots=True)
class SigEntry:
    """One signal described on the wiki."""

    name: str
    url: str
    freqs_hz: tuple[int, ...]  # specific frequencies (empty if only a range)
    min_hz: int | None
    max_hz: int | None
    bandwidth_hz: int | None
    mode: str
    modulation: str
    location: str
    description: str


@dataclass(frozen=True, slots=True)
class Match:
    """A wiki entry that could explain a signal, and how well it fits."""

    entry: SigEntry
    kind: str  # 'frequency' (near a listed frequency) or 'range'
    distance_hz: int  # to the nearest listed frequency; 0 for range matches
    span_hz: int  # width of the entry's range; narrower = more specific


def _ints(values: Iterable[Any]) -> list[int]:
    out: list[int] = []
    for value in values:
        try:
            number = float(value)
        except TypeError, ValueError:
            continue
        if math.isfinite(number) and number > 0:
            out.append(round(number))
    return out


def _text(values: list[Any]) -> str:
    return ", ".join(str(v) for v in values if v not in (None, ""))


def parse_entry(name: str, result: dict[str, Any]) -> SigEntry:
    """Normalize one result of the wiki's semantic ``ask`` API."""
    out = result.get("printouts", {})
    listed = sorted(set(_ints(out.get("Frequencies", []))))
    lows = _ints(out.get("Frequency_min", []))
    highs = _ints(out.get("Frequency_max", []))
    min_hz = min(lows) if lows else (listed[0] if listed else None)
    max_hz = max(highs) if highs else (listed[-1] if listed else None)
    is_range_only = (
        len(listed) == RANGE_PAIR and listed[1] - listed[0] > RANGE_ENDPOINTS_APART_HZ
    )
    widths = _ints(out.get("Bandwidth", []))
    return SigEntry(
        name=name,
        url=str(result.get("fullurl", "")),
        freqs_hz=() if is_range_only else tuple(listed),
        min_hz=min_hz,
        max_hz=max_hz,
        bandwidth_hz=max(widths) if widths else None,
        mode=_text(out.get("Mode", [])),
        modulation=_text(out.get("Modulation", [])),
        location=_text(out.get("Location", [])),
        description=_text(out.get("Signal_description", []))[:DESCRIPTION_CHARS],
    )


def _http_get_json(url: str) -> dict[str, Any]:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        data = json.loads(response.read().decode("utf-8", errors="replace"))
    if not isinstance(data, dict):
        msg = "unexpected reply from sigidwiki"
        raise TypeError(msg)
    return data


def _page_url(offset: int) -> str:
    query = "[[Category:Signal]]" + "".join(f"|?{p}" for p in PROPERTIES)
    query += f"|limit={PAGE_SIZE}|offset={offset}"
    return f"{API_URL}?" + urllib.parse.urlencode(
        {"action": "ask", "query": query, "format": "json"}
    )


def fetch_entries(
    fetch: Callable[[str], dict[str, Any]] = _http_get_json,
    pause_s: float = PAUSE_S,
) -> list[SigEntry]:
    """Download every signal from the wiki, a page at a time."""
    entries: list[SigEntry] = []
    offset: int | None = 0
    for _ in range(MAX_PAGES):
        if offset is None:
            break
        data = fetch(_page_url(offset))
        results = data.get("query", {}).get("results", {}) or {}
        entries += [parse_entry(name, r) for name, r in results.items()]
        next_offset = data.get("query-continue-offset")
        offset = int(next_offset) if next_offset is not None else None
        if offset is not None and pause_s:
            time.sleep(pause_s)
    return sorted(entries, key=lambda e: e.name)


def update(
    cache: Path = DEFAULT_CACHE,
    fetch: Callable[[str], dict[str, Any]] = _http_get_json,
    pause_s: float = PAUSE_S,
) -> int:
    """Refresh the local cache from the wiki; return how many signals it holds."""
    entries = fetch_entries(fetch, pause_s)
    cache.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "source": "https://www.sigidwiki.com (Signal Identification Wiki)",
        "note": "Downloaded for local lookups only; see each entry's url.",
        "fetched_at": utc_now(),
        "entries": [asdict(e) for e in entries],
    }
    cache.write_text(json.dumps(payload))
    return len(entries)


def _opt_int(value: object) -> int | None:
    return int(value) if isinstance(value, (int, float)) else None


def _from_cache(raw: dict[str, Any]) -> SigEntry:
    return SigEntry(
        name=str(raw.get("name", "")),
        url=str(raw.get("url", "")),
        freqs_hz=tuple(_ints(raw.get("freqs_hz") or [])),
        min_hz=_opt_int(raw.get("min_hz")),
        max_hz=_opt_int(raw.get("max_hz")),
        bandwidth_hz=_opt_int(raw.get("bandwidth_hz")),
        mode=str(raw.get("mode", "")),
        modulation=str(raw.get("modulation", "")),
        location=str(raw.get("location", "")),
        description=str(raw.get("description", "")),
    )


def load(cache: Path = DEFAULT_CACHE) -> list[SigEntry]:
    """Read the local cache; empty if it has not been downloaded yet."""
    if not cache.exists():
        return []
    raw = json.loads(cache.read_text())
    return [_from_cache(e) for e in raw.get("entries", []) if isinstance(e, dict)]


def candidates(
    freq_hz: float,
    entries: Iterable[SigEntry],
    width_hz: float = 0,
    limit: int | None = 5,
) -> list[Match]:
    """Wiki entries that could explain a signal at ``freq_hz``, best first.

    Entries listing a frequency within tolerance come first, nearest first.
    Entries whose range merely contains the signal follow, narrowest first,
    since a 25 MHz-932 MHz range says little about any one signal.
    """
    base_tolerance = max(MIN_TOLERANCE_HZ, width_hz / 2)
    near: list[Match] = []
    within: list[Match] = []
    for entry in entries:
        span = (
            entry.max_hz - entry.min_hz
            if entry.min_hz is not None and entry.max_hz is not None
            else 0
        )
        half_width = min((entry.bandwidth_hz or 0) / 2, MAX_BANDWIDTH_TOLERANCE_HZ)
        tolerance = max(base_tolerance, half_width)
        distance = min((abs(f - freq_hz) for f in entry.freqs_hz), default=math.inf)
        if distance <= tolerance:
            near.append(Match(entry, "frequency", round(distance), span))
        elif (
            entry.min_hz is not None
            and entry.max_hz is not None
            and entry.min_hz <= freq_hz <= entry.max_hz
        ):
            within.append(Match(entry, "range", 0, span))
    near.sort(key=lambda m: (m.distance_hz, m.span_hz, m.entry.name))
    within.sort(key=lambda m: (m.span_hz, m.entry.name))
    ranked = near + within
    return ranked if limit is None else ranked[:limit]


def describe(match: Match) -> dict[str, Any]:
    """Describe a match as a plain dict for JSON output (MCP tools, reports)."""
    e = match.entry
    return {
        "name": e.name,
        "match": match.kind,
        "distance_khz": round(match.distance_hz / 1e3, 1),
        "range_mhz": (
            [round(e.min_hz / 1e6, 4), round(e.max_hz / 1e6, 4)]
            if e.min_hz is not None and e.max_hz is not None
            else None
        ),
        "mode": e.mode,
        "modulation": e.modulation,
        "location": e.location,
        "description": e.description,
        "url": e.url,
    }
