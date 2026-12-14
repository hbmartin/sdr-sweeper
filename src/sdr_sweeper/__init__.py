# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Capture what an RTL-SDR can hear and keep it in one queryable SQLite file."""

import sys


def main() -> None:
    """Console-script entry point."""
    from sdr_sweeper.cli import main as cli_main  # noqa: PLC0415 - keep import light

    sys.exit(cli_main())
