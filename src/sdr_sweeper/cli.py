# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Command line: ``sdr-sweeper ism | sweep | report``."""

from __future__ import annotations

import argparse
import os
import re
import sys
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from sdr_sweeper import ism, report, store, sweep

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sdr_sweeper.models import IsmEvent

SUFFIXES = {"": 1, "k": 1e3, "m": 1e6, "g": 1e9}
HZ_PATTERN = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([kKmMgG]?)(?:[hH][zZ])?\s*$")


def parse_hz(text: str) -> int:
    """Parse a frequency such as ``433.92M``, ``250k`` or ``1.7G`` into Hz."""
    match = HZ_PATTERN.match(text)
    if match is None:
        msg = f"not a frequency: {text!r} (try 433.92M, 250k, 1.7G)"
        raise argparse.ArgumentTypeError(msg)
    return round(float(match.group(1)) * SUFFIXES[match.group(2).lower()])


def _print_event(event: IsmEvent) -> None:
    where = f"{event.freq_mhz:.3f} MHz" if event.freq_mhz else ""
    rssi = f"{event.rssi:.1f} dB" if event.rssi is not None else ""
    print(f"  {event.ts}  {event.model}  id={event.device_id}  {where}  {rssi}")


def _cmd_ism(args: argparse.Namespace) -> int:
    settings = ism.IsmSettings(
        freqs_hz=tuple(args.freq or [433_920_000]),
        seconds=args.seconds,
        hop_seconds=args.hop,
        gain=args.gain,
    )
    mhz = ", ".join(f"{f / 1e6:g}" for f in settings.freqs_hz)
    print(
        f"Listening on {mhz} MHz for {settings.seconds}s with rtl_433 (Ctrl-C stops)..."
    )
    with closing(store.connect(args.db)) as conn:
        result = ism.capture(conn, settings, args.raw_dir, on_event=_print_event)
    print(
        f"Run {result.run_id}: {result.status}, {result.events} packets"
        f" from {len(result.devices)} devices."
    )
    if result.note:
        print(f"  {result.note}")
    return 0 if result.status != "failed" else 1


def _cmd_sweep(args: argparse.Namespace) -> int:
    settings = sweep.SweepSettings(
        start_hz=args.start,
        stop_hz=args.stop,
        bin_hz=args.bin,
        gain=args.gain,
        interval_s=args.interval,
    )
    detect = sweep.DetectSettings(threshold_db=args.threshold)
    print(
        f"Sweeping {settings.start_hz / 1e6:g}-{settings.stop_hz / 1e6:g} MHz"
        f" in {settings.bin_hz / 1e3:g} kHz bins with rtl_power (one pass)..."
    )
    with closing(store.connect(args.db)) as conn:
        result = sweep.capture(conn, settings, args.raw_dir, detect)
    print(
        f"Run {result.run_id}: {result.status}, {result.bins} bins,"
        f" {len(result.signals)} signals."
    )
    if result.note:
        print(f"  {result.note}")
    return 0 if result.status == "ok" else 1


def _cmd_report(args: argparse.Namespace) -> int:
    with closing(store.connect(args.db)) as conn:
        print(report.render(conn, top=args.top))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser for all subcommands."""
    default_db = Path(os.environ.get("SDR_SWEEPER_DB") or store.DEFAULT_DB)
    parser = argparse.ArgumentParser(
        prog="sdr-sweeper",
        description="Capture what an RTL-SDR can hear and keep it in one SQLite file.",
    )
    parser.add_argument(
        "--db", type=Path, default=default_db, help=f"default: {default_db}"
    )
    parser.add_argument(
        "--raw-dir",
        type=Path,
        default=default_db.parent / "raw",
        help="where raw CSVs and tool logs go (default: next to the database)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("ism", help="decode ISM-band devices with rtl_433")
    p.add_argument(
        "-f",
        "--freq",
        type=parse_hz,
        action="append",
        help="frequency to listen on; repeat to hop"
        " (default 433.92M; US: 315M, 345M, 915M)",
    )
    p.add_argument("-t", "--seconds", type=int, default=300, help="how long to listen")
    p.add_argument(
        "--hop", type=int, default=60, help="seconds per frequency when hopping"
    )
    p.add_argument(
        "-g", "--gain", type=float, default=None, help="tuner gain dB (default auto)"
    )
    p.set_defaults(func=_cmd_ism)

    p = sub.add_parser(
        "sweep", help="one rtl_power pass over a range, then find signals"
    )
    p.add_argument("--start", type=parse_hz, default=24_000_000, help="default 24M")
    p.add_argument("--stop", type=parse_hz, default=1_700_000_000, help="default 1700M")
    p.add_argument(
        "--bin", type=parse_hz, default=250_000, help="bin width, default 250k"
    )
    p.add_argument(
        "-g", "--gain", type=float, default=30.0, help="fixed gain dB, default 30"
    )
    p.add_argument("-i", "--interval", type=int, default=10, help="integration seconds")
    p.add_argument(
        "--threshold",
        type=float,
        default=8.0,
        help="dB above local floor to count as a signal",
    )
    p.set_defaults(func=_cmd_sweep)

    p = sub.add_parser("report", help="summarize everything captured so far")
    p.add_argument("--top", type=int, default=25, help="rows per table")
    p.set_defaults(func=_cmd_report)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``sdr-sweeper`` command."""
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
