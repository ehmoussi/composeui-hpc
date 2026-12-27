"""What PyInstaller needs to package an app that uses ComposeUI HPC: it finds this by itself."""

from __future__ import annotations

from pathlib import Path


def get_hook_dirs() -> list[str]:
    """Return the folder of the hooks: the entry point ``hook-dirs`` of PyInstaller."""
    return [str(Path(__file__).parent)]
