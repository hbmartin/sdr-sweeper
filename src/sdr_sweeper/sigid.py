# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Candidate identifications from the Signal Identification Wiki (sigidwiki.com).

``update`` downloads the catalog on request into a git-ignored local cache.
Every match links back to its wiki page.

Each value in the wiki's ``Frequencies`` field is matched within tolerance.
Some entries list only band edges (Bluetooth: 2400 and 2485 MHz). A narrow
observation far from either edge can be missed. A wider observation can bring
an edge within tolerance. Range matching uses ``Frequency_min`` and
``Frequency_max`` for entries with both bounds and no listed frequencies.
The wiki entry titled ``POCSAG`` is skipped because its 25 and 932 MHz values
are the outer bounds of several paging allocations.
"""

from __future__ import annotations

import json
import math
import tempfile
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
CACHE_VERSION = 2
CLI_REFRESH_HINT = (
    "Run `sdr-sweeper sigid-update` for this database to refresh candidates."
)
MCP_REFRESH_HINT = (
    "Call update_sigidwiki to refresh the local Signal Identification Wiki cache."
)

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
MIN_TOLERANCE_HZ = 100_000  # sweep bins are coarse; don't demand an exact hit
# Wideband entries (5G lists ~400 MHz) would otherwise "match" signals far away.
MAX_BANDWIDTH_TOLERANCE_HZ = 10_000_000
DESCRIPTION_CHARS = 240


class RefreshError(ValueError):
    """The wiki did not provide a complete catalog."""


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
        if math.isfinite(number) and (rounded := round(number)) > 0:
            out.append(rounded)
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
    widths = _ints(out.get("Bandwidth", []))
    return SigEntry(
        name=name,
        url=str(result.get("fullurl", "")),
        freqs_hz=tuple(listed),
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
        raise RefreshError(msg)
    return data


def _page_url(offset: int) -> str:
    query = "[[Category:Signal]]" + "".join(f"|?{p}" for p in PROPERTIES)
    query += f"|limit={PAGE_SIZE}|offset={offset}"
    return f"{API_URL}?" + urllib.parse.urlencode(
        {"action": "ask", "query": query, "format": "json"}
    )


def _page_entries(data: dict[str, Any]) -> list[SigEntry]:
    if "error" in data:
        msg = f"sigidwiki API error: {data['error']}"
        raise RefreshError(msg)
    query = data.get("query")
    results = query.get("results") if isinstance(query, dict) else None
    if not isinstance(results, dict):
        msg = "sigidwiki response is missing its query results"
        raise RefreshError(msg)
    entries = []
    for name, result in results.items():
        fields = result.get("printouts") if isinstance(result, dict) else None
        if (
            not isinstance(fields, dict)
            or not isinstance(result.get("fullurl"), str)
            or not result["fullurl"]
            or any(not isinstance(fields.get(key, []), list) for key in PROPERTIES)
        ):
            msg = f"malformed sigidwiki result for {name!r}"
            raise RefreshError(msg)
        entries.append(parse_entry(name, result))
    return entries


def fetch_entries(
    fetch: Callable[[str], dict[str, Any]] = _http_get_json,
    pause_s: float = PAUSE_S,
) -> list[SigEntry]:
    """Download every signal from the wiki, a page at a time."""
    entries: dict[str, SigEntry] = {}
    offset = 0
    for _ in range(MAX_PAGES):
        data = fetch(_page_url(offset))
        for entry in _page_entries(data):
            if entry.name in entries:
                msg = f"duplicate sigidwiki result for {entry.name!r}"
                raise RefreshError(msg)
            entries[entry.name] = entry
        next_offset = data.get("query-continue-offset")
        if next_offset is None:
            if not entries:
                msg = "sigidwiki returned an empty catalog"
                raise RefreshError(msg)
            return sorted(entries.values(), key=lambda entry: entry.name)
        if (
            not str(next_offset).isascii()
            or not str(next_offset).isdecimal()
            or int(next_offset) <= offset
        ):
            msg = "sigidwiki pagination did not advance"
            raise RefreshError(msg)
        offset = int(next_offset)
        if pause_s:
            time.sleep(pause_s)
    msg = "sigidwiki pagination exceeded the page limit"
    raise RefreshError(msg)


def update(
    cache: Path = DEFAULT_CACHE,
    fetch: Callable[[str], dict[str, Any]] = _http_get_json,
    pause_s: float = PAUSE_S,
) -> int:
    """Refresh the local cache from the wiki; return how many signals it holds."""
    entries = fetch_entries(fetch, pause_s)
    cache.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": CACHE_VERSION,
        "source": "https://www.sigidwiki.com (Signal Identification Wiki)",
        "note": "Downloaded for local lookups only; see each entry's url.",
        "fetched_at": utc_now(),
        "entries": [asdict(e) for e in entries],
    }
    pending = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=cache.parent,
            prefix=".sigidwiki-",
            suffix=".tmp",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as output:
            pending = Path(output.name)
            json.dump(payload, output)
        pending.replace(cache)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    return len(entries)


def _opt_int(value: object) -> int | None:
    if value is not None and (type(value) is not int or value <= 0):
        msg = "invalid number in the sigidwiki cache"
        raise ValueError(msg)
    return value


def _from_cache(raw: dict[str, Any]) -> SigEntry:
    freqs = raw["freqs_hz"]
    if not isinstance(freqs, list) or any(
        type(freq) is not int or freq <= 0 for freq in freqs
    ):
        msg = "invalid frequencies in the sigidwiki cache"
        raise ValueError(msg)
    text_fields = ("name", "url", "mode", "modulation", "location", "description")
    if any(not isinstance(raw.get(field), str) for field in text_fields):
        msg = "invalid metadata in the sigidwiki cache"
        raise ValueError(msg)
    return SigEntry(
        name=raw["name"],
        url=raw["url"],
        freqs_hz=tuple(freqs),
        min_hz=_opt_int(raw.get("min_hz")),
        max_hz=_opt_int(raw.get("max_hz")),
        bandwidth_hz=_opt_int(raw.get("bandwidth_hz")),
        mode=raw["mode"],
        modulation=raw["modulation"],
        location=raw["location"],
        description=raw["description"],
    )


def load(cache: Path = DEFAULT_CACHE) -> list[SigEntry]:
    """Read a usable cache, or return an empty list when a refresh is needed."""
    try:
        raw = json.loads(cache.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and raw.get("version") == CACHE_VERSION:
            entries = raw["entries"]
            if isinstance(entries, list) and all(isinstance(e, dict) for e in entries):
                return [_from_cache(e) for e in entries]
    except KeyError, OSError, ValueError:
        return []
    return []


def candidates(
    freq_hz: float,
    entries: Iterable[SigEntry],
    width_hz: float = 0,
    limit: int | None = 5,
) -> list[Match]:
    """Wiki entries that could explain a signal at ``freq_hz``, best first.

    Entries listing a frequency within tolerance come first, nearest first.
    Range-only entries containing the signal follow, narrowest first.
    """
    base_tolerance = max(MIN_TOLERANCE_HZ, width_hz / 2)
    near: list[Match] = []
    within: list[Match] = []
    for entry in entries:
        if entry.name == "POCSAG":
            # The catalog lists the outer bounds of several paging allocations.
            continue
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
            not entry.freqs_hz
            and span > 0
            and entry.min_hz is not None
            and entry.max_hz is not None
            and entry.min_hz <= freq_hz <= entry.max_hz
        ):
            within.append(Match(entry, "range", 0, span))
    near.sort(key=lambda m: (m.distance_hz, m.span_hz, m.entry.name))
    within.sort(key=lambda m: (m.span_hz, m.entry.name))
    ranked = near + within
    return ranked if limit is None else ranked[:limit]


def match_detail(match: Match) -> str:
    """Explain the match in a CLI result or a report reference."""
    if match.kind == "frequency":
        return f"{match.distance_hz / 1e3:g} kHz from a listed frequency"
    return f"inside its {match.span_hz / 1e6:g} MHz range"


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
