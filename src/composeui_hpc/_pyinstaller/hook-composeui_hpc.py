"""PyInstaller's hook: the modules imported by their name, and the files sent to a machine."""

from __future__ import annotations

from PyInstaller.utils.hooks import (  # type: ignore[import-untyped, unused-ignore]
    collect_data_files,
    collect_submodules,
)

hiddenimports = ["composeui_hpc.errors", *collect_submodules("composeui_hpc.runner")]
datas = collect_data_files(
    "composeui_hpc.runner", include_py_files=True, includes=["*_remote.py", "worker.py"]
)
