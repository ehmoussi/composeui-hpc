"""The programs of a packaged app: its own ``.exe``, started again, before the app's code.

An app packaged by PyInstaller or Nuitka has no ``python.exe`` to run ``main.py``. The import of
``composeui_hpc`` calls ``play_role``, and PyInstaller makes this import before the app's code.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from collections.abc import Mapping

ROLE = "--composeui-hpc-role"
"""The first argument of the ``.exe`` when it plays the program of ``main.py``."""

OF_A_WATCHER = {
    # a one-file app of PyInstaller unpacks its files again: the first ones go with the app
    "PYINSTALLER_RESET_ENVIRONMENT": "1",
    # the splash screen would stay until the end of the run
    "PYINSTALLER_SUPPRESS_SPLASH_SCREEN": "1",
    "NUITKA_SPLASH_SCREEN": "0",
}
"""The variables of the ``.exe`` started to watch a run."""

# what tells a one-file ``.exe`` that another one unpacked its files
_OF_THE_PACKAGE = ("_PYI_", "_MEIPASS", "PYINSTALLER_", "NUITKA_")


def _nuitka() -> Any:  # noqa: ANN401 (a class of Nuitka's own)
    """Return what Nuitka says of the ``.exe``, or ``None`` when it didn't make it."""
    compiled = globals().get("__compiled__")
    return compiled if getattr(compiled, "standalone", False) else None


def executable() -> Optional[str]:
    """Return the ``.exe`` of the packaged app, or ``None`` when a Python runs the app."""
    if _nuitka() is not None:
        # its sys.executable is a python.exe that isn't there
        return _STARTED_AS
    return sys.executable if getattr(sys, "frozen", False) else None


# now: the app can change its folder or its arguments later
_STARTED_AS = str(Path(sys.argv[0]).absolute()) if sys.argv else sys.executable


def _files() -> Optional[Path]:
    """Return the folder where the packaged app has its files."""
    nuitka = _nuitka()
    if nuitka is not None:
        return Path(__file__).parents[3]
    unpacked = getattr(sys, "_MEIPASS", None)
    return None if unpacked is None else Path(unpacked)


def without_package(variables: Mapping[str, str]) -> dict[str, str]:
    """Return ``variables`` for another program: without those that lead to the app's files.

    A Tcl or a Qt of the app would else be the solver's.
    """
    files = _files()
    if executable() is None or files is None:
        return dict(variables)
    kept: dict[str, str] = {}
    for name, value in variables.items():
        if name.upper().startswith(_OF_THE_PACKAGE):
            continue
        parts = value.split(os.pathsep)
        others = [part for part in parts if not _is_in(part, files)]
        if others:
            kept[name] = value if others == parts else os.pathsep.join(others)
    return kept


def _is_in(text: str, folder: Path) -> bool:
    path = Path(text)
    return path == folder or folder in path.parents


def play_role() -> None:
    """End this process as a watcher or a log reader when it was started to be one."""
    if executable() is None or sys.argv[1:2] != [ROLE]:
        return
    code = 1
    try:
        from composeui_hpc.runner.windows.main import main  # noqa: PLC0415 (in this role only)
        from composeui_hpc.runner.windows.system import this_system  # noqa: PLC0415

        code = main(sys.argv[2:], this_system())
    finally:
        # at once: PyInstaller shows an error in a window, and no code of the app must run
        os._exit(code)
