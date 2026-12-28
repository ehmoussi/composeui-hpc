"""A packaged app starts its own ``.exe`` to watch a run: what it starts, and what it leaves out.

The last test packages an app with PyInstaller, where it is installed: the CI does. Nuitka takes
minutes, and is tried by hand (``docs/technical-guide/development.md``).
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from composeui_hpc._pyinstaller import get_hook_dirs
from composeui_hpc.runner.model import ExecutionState, RunRef
from composeui_hpc.runner.windows import main as main_module
from composeui_hpc.runner.windows import packaged
from composeui_hpc.runner.windows import system as system_module
from composeui_hpc.runner.windows.command import own_variables
from composeui_hpc.runner.windows.main import FOLLOW
from composeui_hpc.runner.windows.packaged import ROLE, play_role
from tests.contract.runs import wait_for_state
from tests.windows.machine import SOLVER, let_end, wait_until, windows_provider

if TYPE_CHECKING:
    from composeui_hpc.runner.windows.provider import WindowsProvider
    from composeui_hpc.runner.windows.system import System


class _EndedError(Exception):
    """The process would have ended here."""


@pytest.fixture(params=["pyinstaller", "nuitka"])
def exe(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Play an app packaged in one file, whose files are in ``tmp_path / "unpacked"``."""
    path, files = tmp_path / "my app.exe", tmp_path / "unpacked"
    if request.param == "pyinstaller":
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(files), raising=False)
        monkeypatch.setattr(sys, "executable", str(path))
    else:
        nuitka = SimpleNamespace(standalone=True)
        monkeypatch.setattr(packaged, "__compiled__", nuitka, raising=False)
        monkeypatch.setattr(packaged, "_STARTED_AS", str(path))
        file = files / "composeui_hpc" / "runner" / "windows" / "packaged.py"
        # coverage reads __file__ once, at the module's first call, to decide whether to measure it
        packaged.executable()
        monkeypatch.setattr(packaged, "__file__", str(file))
    return path


def test_the_log_is_followed_by_the_app_s_own_exe(provider: WindowsProvider, exe: Path) -> None:
    """There is no ``python.exe`` to run a script."""
    ref = RunRef("server", PurePosixPath("C:/runs/run-1"))

    assert provider.follow_log(ref, 3) == (
        *(str(exe), ROLE, FOLLOW),
        *(str(Path("C:/runs/run-1")), "3"),
    )


@pytest.mark.usefixtures("exe")
def test_the_solver_gets_nothing_of_the_app_s_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A solver with a Tcl or a Qt of its own, or packaged too, would load the app's."""
    files = tmp_path / "unpacked"
    given = {
        "TCL_LIBRARY": str(files / "tcl"),
        "PATH": os.pathsep.join((str(files), "/solver/bin", str(files / "qt"))),
        "LICENSE": f"1234@server{os.pathsep}other",
        "EMPTY": "",
        "_PYI_ARCHIVE_FILE": "app.exe",
        "NUITKA_ONEFILE_PARENT": "12",
        "PYINSTALLER_RESET_ENVIRONMENT": "1",
    }
    for name in tuple(os.environ):
        monkeypatch.delenv(name)
    for name, value in given.items():
        monkeypatch.setenv(name, value)

    assert own_variables() == {
        "PATH": "/solver/bin",
        "LICENSE": given["LICENSE"],
        "EMPTY": "",
    }


def test_an_app_that_a_python_runs_keeps_its_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing was unpacked: a variable of Nuitka is the user's own."""
    monkeypatch.setenv("NUITKA_CACHE_DIR", "/cache")

    assert own_variables()["NUITKA_CACHE_DIR"] == "/cache"


@pytest.mark.usefixtures("exe")
@pytest.mark.parametrize("fails", [False, True])
def test_the_exe_started_for_a_run_never_reaches_the_app_s_code(
    monkeypatch: pytest.MonkeyPatch, *, fails: bool
) -> None:
    """It ends with the program's code: 1 for an error, without PyInstaller's window."""
    played: list[list[str]] = []

    def main(arguments: list[str], _: object) -> int:
        played.append(arguments)
        if fails:
            raise OSError
        return 3

    def end(code: int) -> None:
        raise _EndedError(code)

    monkeypatch.setattr(main_module, "main", main)
    monkeypatch.setattr(system_module, "this_system", lambda: None)
    monkeypatch.setattr(os, "_exit", end)
    monkeypatch.setattr(sys, "argv", ["app.exe", ROLE, "log", "C:/runs/run-1", "0"])

    with pytest.raises(_EndedError) as ended:
        play_role()

    assert ended.value.args == (1 if fails else 3,)
    assert played == [["log", "C:/runs/run-1", "0"]]


@pytest.mark.usefixtures("exe")
def test_an_exe_that_the_user_starts_is_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    """Its arguments are the app's own."""
    monkeypatch.setattr(sys, "argv", ["app.exe", "study.hpcexample"])

    play_role()


def test_pyinstaller_finds_the_hooks() -> None:
    """The entry point names their folder: PyInstaller reads each file there by its name."""
    (folder,) = map(Path, get_hook_dirs())

    assert (folder / "hook-composeui_hpc.py").is_file()
    assert (folder / "rthooks" / "pyi_rth_composeui_hpc.py").is_file()
    assert "pyi_rth_composeui_hpc.py" in (folder / "rthooks.dat").read_text()


@pytest.mark.skipif(
    importlib.util.find_spec("PyInstaller") is None or sys.platform != "win32",
    reason="packages an app with PyInstaller, on Windows",
)
def test_a_run_outlives_an_app_packaged_in_one_file(system: System, tmp_path: Path) -> None:
    """The developer gives PyInstaller no option: the ``.exe`` starts again to watch the run.

    The app has no console. It is killed: the run goes on, and ends with its whole log.
    """
    subprocess.run(  # noqa: S603 (the tests' own app)
        [
            *(sys.executable, "-m", "PyInstaller", "--onefile", "--noconsole", "--noconfirm"),
            *("--name", "app", "--distpath", ".", str(Path(__file__).with_name("packaged_app.py"))),
        ],
        cwd=tmp_path,
        check=True,
    )
    exe, folder = tmp_path / "app.exe", tmp_path / "machine"

    app = subprocess.Popen(  # noqa: S603 (the .exe just made)
        [exe, folder, "start", sys.executable, SOLVER, "say"]
    )
    try:
        wait_until((folder / "started").exists)
        ref = RunRef("server", PurePosixPath((folder / "started").read_text()))
        wait_until((Path(ref.folder.as_posix()) / "run" / "ready").exists)
    finally:
        # the .exe unpacks its files, then starts the app: both, but not the watcher, which left
        for window in tmp_path.glob("window-*"):
            subprocess.run(["taskkill", "/F", "/PID", window.name[7:]], check=False)  # noqa: S603, S607
        try:
            app.wait(60)  # it removes the files that it unpacked: the watcher has its own
        finally:
            app.kill()
    here = windows_provider(folder, system)
    running = here.states([ref])[ref].execution
    let_end(ref)
    state = wait_for_state(here, ref, ExecutionState.completed)
    subprocess.run([exe, folder, "log", str(ref.folder)], check=True, timeout=60)  # noqa: S603

    assert running is ExecutionState.running
    assert state.exit_code == 0
    assert (folder / "log").read_bytes() == b"first\nlast\n"
    assert len(list(tmp_path.glob("window-*"))) == 2
