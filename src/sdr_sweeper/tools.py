# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Locate the external radio programs sdr-sweeper drives.

An MCP client may start the server with a minimal PATH, so besides PATH this
also looks where Homebrew and pipx put programs.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING
from uuid import UUID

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
    "rtl_sdr": "brew install librtlsdr",
    "rtl_adsb": "brew install librtlsdr",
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


def _lock_dir() -> Path:
    """Return a per-account directory that ignores TMPDIR and HOME overrides."""
    if os.name == "nt":  # pragma: no cover - Windows only
        return _windows_local_app_data() / "sdr-sweeper"
    import pwd  # noqa: PLC0415 - platform-specific module

    uid = os.getuid()
    try:
        account = pwd.getpwuid(uid)
    except KeyError as exc:
        msg = f"no account record for UID {uid}. Configure an account home directory."
        raise OSError(msg) from exc
    return Path(account.pw_dir) / ".cache" / "sdr-sweeper"


def _windows_local_app_data() -> Path:
    if sys.platform != "win32":
        msg = "the Windows Local AppData folder is unavailable on this platform"
        raise OSError(msg)
    import ctypes  # noqa: PLC0415 - used only on Windows
    from ctypes import wintypes  # noqa: PLC0415 - used only on Windows

    # FOLDERID_LocalAppData, represented as a native Windows GUID.
    folder_id = (ctypes.c_ubyte * 16).from_buffer_copy(
        UUID("f1b32785-6fba-4fcf-9d55-7b8e7f157091").bytes_le
    )
    lookup = ctypes.WinDLL("shell32").SHGetKnownFolderPath
    lookup.argtypes = (
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.HANDLE,
        ctypes.POINTER(ctypes.c_wchar_p),
    )
    lookup.restype = ctypes.c_long
    free = ctypes.WinDLL("ole32").CoTaskMemFree
    free.argtypes = (ctypes.c_void_p,)
    free.restype = None
    value = ctypes.c_wchar_p()
    try:
        result = lookup(folder_id, 0, None, ctypes.byref(value))
        if result != 0 or not value.value:
            hex_result = f"{result & 0xFFFFFFFF:08X}"
            msg = f"cannot resolve Windows Local AppData (HRESULT 0x{hex_result})"
            raise OSError(msg)
        return Path(value.value)
    finally:
        free(ctypes.cast(value, ctypes.c_void_p))


def receiver_lock_path() -> Path:
    """Create the private lock directory and return the receiver lock file."""
    directory = _lock_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if os.name != "nt" and (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        msg = (
            f"unsafe receiver lock directory {directory}: it must be a directory"
            " you own that others cannot write to"
        )
        raise OSError(msg)
    return directory / "receiver.lock"


def _lock_file(fd: int) -> None:
    if os.name == "nt":  # pragma: no cover - Windows only
        import msvcrt  # noqa: PLC0415 - platform-specific module

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl  # noqa: PLC0415 - platform-specific module

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def exclusive_file_lock(path: Path, busy_note: str) -> Generator[None]:
    """Take a nonblocking OS lock on a persistent sidecar file."""
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        try:
            _lock_file(fd)
        except OSError as exc:
            if exc.errno in {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}:
                raise BlockingIOError(busy_note) from exc
            raise
        yield
    finally:
        os.close(fd)


class CaptureProcess:
    """Own one radio child and allow cancellation from another thread."""

    def __init__(self) -> None:
        self._cancelled = Event()
        self._lock = Lock()
        self._child: subprocess.Popen[str] | None = None
        self._receiver_held = False

    @contextmanager
    def receiver(self) -> Generator[None]:
        """Reserve the dongle across CLI and MCP processes on this account."""
        self.check_cancelled()
        if self._receiver_held:
            yield
            return
        with exclusive_file_lock(
            receiver_lock_path(),
            "the receiver is busy with another sdr-sweeper capture",
        ):
            self._receiver_held = True
            try:
                yield
            finally:
                self._receiver_held = False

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
        with self.receiver():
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
