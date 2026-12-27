"""The provider of the tests of Windows."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import pytest

from tests.windows.machine import own_windows, windows_provider

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui_hpc.runner.windows.provider import WindowsProvider
    from composeui_hpc.runner.windows.system import System


@pytest.fixture
def system(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[System]:
    """Return the calls of Windows, or their fake on Linux, with bookings of the test's own."""
    if sys.platform not in {"linux", "win32"}:
        pytest.skip("the fake Windows reads /proc")
    with own_windows(tmp_path, monkeypatch) as here:
        yield here


@pytest.fixture
def provider(system: System, tmp_path: Path) -> WindowsProvider:
    """Return the provider of this computer: its runs are in ``tmp_path / "machine"``."""
    return windows_provider(tmp_path / "machine", system)
