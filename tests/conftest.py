# Copyright 2026 Harold Martin
# SPDX-License-Identifier: Apache-2.0
"""Keep the receiver lock out of the developer's home directory."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from sdr_sweeper import tools

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture(scope="session")
def lock_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One lock directory shared by every test, like one account's real one."""
    return tmp_path_factory.mktemp("lock") / "sdr-sweeper"


@pytest.fixture(autouse=True)
def _private_lock_dir(monkeypatch: pytest.MonkeyPatch, lock_dir: Path) -> None:
    monkeypatch.setattr(tools, "_lock_dir", lambda: lock_dir)
