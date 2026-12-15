# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Locate the external radio programs sdr-sweeper drives.

An MCP client may start the server with a minimal PATH, so besides PATH this
also looks where Homebrew and pipx put programs.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator
    from typing import TextIO

EXTRA_DIRS = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
    Path.home() / ".local" / "bin",
)

INSTALL_HINTS = {
    "rtl_433": "brew install rtl_433",
    "rtl_power": "brew install librtlsdr",
    "soapy_power": (
        "brew install soapysdr soapyrtlsdr && pipx install --python python3.15"
        " --system-site-packages soapy_power"
    ),
}


def find_tool(name: str) -> str | None:
    """Return the absolute path of program ``name``, or None if not installed."""
    found = shutil.which(name)
    if found:
        return found
    for directory in EXTRA_DIRS:
        candidate = directory / name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def missing_note(name: str) -> str:
    """Explain how to install a missing program."""
    hint = INSTALL_HINTS.get(name)
    return f"{name} not found" + (f" ({hint})" if hint else "")


class CaptureCancelledError(Exception):
    """A capture was cancelled by its caller."""


class CaptureProcess:
    """Own one radio child and allow cancellation from another thread."""

    def __init__(self) -> None:
        self._cancelled = Event()
        self._lock = Lock()
        self._child: subprocess.Popen[str] | None = None

    def check_cancelled(self) -> None:
        """Stop capture work when cancellation has been requested."""
        if self._cancelled.is_set():
            raise CaptureCancelledError

    def cancel(self) -> None:
        """Request cancellation and stop the child, if it has started."""
        self._cancelled.set()
        with self._lock:
            if self._child is not None:
                self._stop(self._child)

    @staticmethod
    def _stop(child: subprocess.Popen[str]) -> None:
        if child.poll() is not None:
            return
        child.terminate()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()

    @contextmanager
    def open(
        self, command: list[str], *, stdout: int | TextIO, stderr: TextIO
    ) -> Generator[subprocess.Popen[str]]:
        """Start the radio command and ensure the child is reaped on exit."""
        with self._lock:
            self.check_cancelled()
            child = subprocess.Popen(  # noqa: S603 - fixed executable and argv
                command, stdout=stdout, stderr=stderr, text=True, bufsize=1
            )
            self._child = child
        with child:
            try:
                yield child
            finally:
                with self._lock:
                    self._stop(child)
                    self._child = None


ERROR_MARKERS = ("error", "not found", "no supported", "failed", "busy")


def log_summary(*paths: Path, lines: int = 3) -> str:
    """Return the most telling lines of tool logs: error lines if any, else the end."""
    for path in paths:
        try:
            text = [ln.strip() for ln in path.read_text(errors="replace").splitlines()]
        except OSError:
            continue
        text = [ln for ln in text if ln]
        if not text:
            continue
        errors = [ln for ln in text if any(m in ln.lower() for m in ERROR_MARKERS)]
        return " | ".join((errors or text)[-lines:])
    return ""
