"""The calls of Windows, on Windows: what ``system.py`` promises, and an app killed meanwhile."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs
import pytest

from composeui_hpc.runner.model import ExecutionState, Local, RunRef
from composeui_hpc.runner.providers import provider_for
from composeui_hpc.runner.serialization import to_json
from composeui_hpc.runner.windows.command import Program
from composeui_hpc.runner.windows.folder import COMMAND_PID, PID
from composeui_hpc.runner.windows.system import ProcessId, Way
from tests.contract.runs import DEADLINE_S, folder_of, wait_for_state
from tests.windows.machine import (
    SOLVER,
    attempt_of,
    let_end,
    log_of,
    started,
    wait_until,
    windows_provider,
)

if TYPE_CHECKING:
    from subprocess import Popen

    from composeui_hpc.runner.model import Attempt
    from composeui_hpc.runner.windows.provider import WindowsProvider
    from composeui_hpc.runner.windows.system import System

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the calls of Windows")

_REPOSITORY = Path(__file__).parents[2]

#: an app that starts the attempt it gets, then waits to be killed. Its first argument "job" puts
#: it first in a job that Windows ends with it, as some terminals and editors do. "attached" does so
#: too, and refuses each way out of this job
_APP = """
import ctypes, sys, time
from pathlib import Path
from composeui_hpc.runner.model import Attempt, Machine
from composeui_hpc.runner.serialization import from_json
from composeui_hpc.runner.windows.provider import WindowsProvider
from composeui_hpc.runner.windows import win32
if sys.argv[1] != "no":
    job = win32._Win32Job(win32.Win32().cores())
    kernel = ctypes.WinDLL("kernel32")
    kernel.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
    assert kernel.AssignProcessToJobObject(job._handle, ctypes.c_void_p(-1))
    assert win32.Win32().ends_with_its_starter()
if sys.argv[1] == "attached":
    start = win32.Win32.start_watcher
    win32.Win32.start_watcher = lambda self, arguments, way: (
        start(self, arguments, way) if way.value == "attached" else None
    )
provider = WindowsProvider(from_json(sys.argv[2], Machine), win32.Win32(), computer="laptop")
provider.launch(from_json(sys.argv[3], Attempt))
Path(sys.argv[4]).touch()
time.sleep(100)
"""

#: a process that says which one it is, then waits for a line
_MYSELF = """
from composeui_hpc.runner.windows.win32 import Win32
print(Win32().myself().text(), flush=True)
input()
"""


def _app(provider: WindowsProvider, folder: Path, attempt: Attempt, job: str) -> Popen[bytes]:
    """Return an app that started ``attempt``, whose solver can be asked to stop."""
    provider.send(attempt)
    launched = folder / "launched"
    arguments = [job, to_json(provider.machine), to_json(attempt), str(launched)]
    app = subprocess.Popen([sys.executable, "-c", _APP, *arguments], cwd=_REPOSITORY)  # noqa: S603
    wait_until(launched.exists)
    wait_until((Path(attempt.folder.as_posix()) / "run" / "ready").exists)
    return app


def test_a_process_is_known_by_its_creation_too(system: System) -> None:
    """Windows gives the number of a process that ended to another one: it isn't the run's."""
    me = system.myself()
    other = attrs.evolve(me, created=me.created + 1)

    assert system.goes_on(me)
    assert not system.goes_on(other)
    system.kill(other)  # this test would end with it


def test_a_process_that_ended_does_not_go_on(system: System) -> None:
    """Even while a program holds it, such as this one: Windows keeps its number until then."""
    # not the launcher of a virtual environment, which would start another process
    python = getattr(sys, "_base_executable", sys.executable)
    held = subprocess.Popen(  # noqa: S603 (this Python)
        [python, "-c", _MYSELF],
        cwd=_REPOSITORY,
        env={**os.environ, "__PYVENV_LAUNCHER__": sys.executable},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert held.stdout is not None
    process = ProcessId.read(held.stdout.readline())
    assert process is not None
    assert process.pid == held.pid
    assert system.goes_on(process)

    held.communicate("\n", DEADLINE_S)

    assert not system.goes_on(process)


@pytest.mark.parametrize("job", ["no", "job"])
def test_a_run_goes_on_after_its_app_is_killed(
    provider: WindowsProvider, tmp_path: Path, job: str
) -> None:
    """The app's window closed, or its terminal: the run ends by itself, and is found again."""
    attempt = attempt_of(provider, "save")
    ref = RunRef(machine="server", folder=attempt.folder)
    app = _app(provider, tmp_path, attempt, job)

    app.kill()  # in "job", with all that its job still holds
    app.wait(DEADLINE_S)

    assert provider.states([ref])[ref].execution is ExecutionState.running
    let_end(ref)
    state = provider.wait(ref, poll=0.05, timeout=DEADLINE_S)
    assert state.execution is ExecutionState.completed


def test_a_run_that_cannot_leave_its_app_says_so_and_ends_with_it(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """Windows refused every way out: the user reads it before they close the app."""
    attempt = attempt_of(provider, "save")
    ref = RunRef(machine="server", folder=attempt.folder)
    app = _app(provider, tmp_path, attempt, "attached")
    state = provider.states([ref])[ref]
    assert state.execution is ExecutionState.running
    assert "when the app that started it closes" in (state.reason or "")

    app.kill()
    app.wait(DEADLINE_S)

    wait_for_state(provider, ref, ExecutionState.machine_stopped)


def test_a_run_keeps_to_its_cores(system: System, tmp_path: Path) -> None:
    """Its solver can't take the others: Windows holds it to those of its job."""
    core = system.cores()[-1]
    provider = windows_provider(tmp_path / "machine", system, local=Local(cores=(core,)))

    ref = provider.start(attempt_of(provider, "cores"))

    provider.wait(ref, poll=0.05, timeout=DEADLINE_S)
    assert log_of(ref).split() == [str(1 << core)]


def test_a_batch_file_gets_its_arguments_and_saves_when_canceled(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """A solver often starts by one. Its arguments keep their spaces and their signs."""
    batch = tmp_path / "machine" / "solver" / "solve.bat"
    batch.parent.mkdir(parents=True)
    batch.write_text(f'@echo off\necho %1 %2\n"{sys.executable}" "{SOLVER}" save\n')
    attempt = attempt_of(provider, "a b", "c&d", program="solve.bat")
    provider.cancel_grace = 10
    ref = provider.start(attempt)
    wait_until((folder_of(ref) / "run" / "ready").exists)

    provider.cancel(ref)

    assert '"a b" "c&d"' in log_of(ref)
    assert (folder_of(ref) / "run" / "saved.txt").exists()
    assert provider.states([ref])[ref].execution is ExecutionState.canceled


def test_windows_ends_the_command_of_a_watcher_that_was_killed(
    provider: WindowsProvider, system: System
) -> None:
    """Whatever it started: nothing computes without a watcher."""
    ref = started(provider, "deaf")
    watcher, command = (
        ProcessId.read((folder_of(ref) / name).read_text()) for name in (PID, COMMAND_PID)
    )
    assert watcher is not None
    assert command is not None

    system.kill(watcher)

    wait_until(lambda: not system.goes_on(command))


def test_the_provider_of_this_computer_runs_on_windows(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """A script names the machine alone, with a space in its folders and one not made yet."""
    folder = PurePosixPath((tmp_path / "my runs").as_posix())
    machine = attrs.evolve(provider.machine, workspace=folder / "all", tmpdir=folder / "tmp")
    here = provider_for(machine)
    attempt = here.new_attempt(attempt_of(provider, "print", "TEMP").request)

    ref = here.start(attempt)

    assert here.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed
    assert log_of(ref).strip() == f"TEMP={tmp_path / 'my runs' / 'tmp'}"
    assert (tmp_path / "my runs" / "tmp").is_dir()


@pytest.mark.parametrize("call", ["", "cmd /d /c inner.bat"], ids=["itself", "through another"])
def test_a_cancel_starts_no_other_line_of_a_batch_file(
    provider: WindowsProvider, tmp_path: Path, call: str
) -> None:
    """``cmd.exe`` goes on with the next one after Ctrl+Break: a mesh, then a solver on half of it.

    The solver that ran saves, and the run isn't ``completed``.
    """
    folder = tmp_path / "machine" / "solver"
    folder.mkdir(parents=True)
    lines = f'"{sys.executable}" "{SOLVER}" save\necho next > next.txt\nexit /b 0\n'
    (folder / "solve.bat").write_text(f"@echo off\n{call}\n" if call else f"@echo off\n{lines}")
    (folder / "inner.bat").write_text(f"@echo off\n{lines}")
    provider.cancel_grace = 10
    ref = provider.start(attempt_of(provider, program="solve.bat"))
    wait_until((folder_of(ref) / "run" / "ready").exists)

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    assert (folder_of(ref) / "run" / "saved.txt").exists()
    assert not (folder_of(ref) / "run" / "next.txt").exists()


def _kernel() -> ctypes.CDLL:
    if sys.platform == "win32":
        return ctypes.WinDLL("kernel32")
    msg = "Only Windows runs these tests."
    raise OSError(msg)


def test_a_command_gets_no_dll_folder_of_a_packaged_app(
    system: System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PyInstaller sets one for its process, and Windows gives it to what starts: a wrong Qt."""
    kernel = _kernel()
    show = (
        "import ctypes; text = ctypes.create_unicode_buffer(999); "
        "ctypes.WinDLL('kernel32').GetDllDirectoryW(999, text); print(repr(text.value))"
    )
    python = Program(Path(sys.executable), ("-c", show))

    def shown() -> str:
        job, log = system.new_job(system.cores()), tmp_path / "log"
        with log.open("wb") as output:
            command = job.start(python, dict(os.environ), tmp_path, output)
            command.resume()
            assert command.ended(DEADLINE_S) == 0
        job.close()
        return log.read_text().strip()

    kernel.SetDllDirectoryW(str(tmp_path))
    try:
        given = shown()
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        packaged = shown()
        own = ctypes.create_unicode_buffer(999)
        kernel.GetDllDirectoryW(999, own)
    finally:
        kernel.SetDllDirectoryW(None)

    assert given == repr(str(tmp_path))
    assert packaged == repr("")
    assert own.value == str(tmp_path)


@pytest.mark.parametrize("way", [Way.detached, Way.service])
def test_the_watcher_of_a_packaged_app_gets_no_splash_screen_and_no_dll_folder(
    system: System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, way: Way
) -> None:
    """The screen would stay as long as the run, and a DLL of the app could stop the start."""
    kernel = _kernel()
    given: list[str] = []
    started: list[dict[str, str]] = []

    def refused(*_: object, env: Optional[dict[str, str]] = None, **__: object) -> None:
        folder = ctypes.create_unicode_buffer(999)
        kernel.GetDllDirectoryW(999, folder)
        given.append(folder.value)
        started.append(env or {})
        raise PermissionError

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(subprocess, "Popen", refused)
    kernel.SetDllDirectoryW(str(tmp_path))
    try:
        assert system.start_watcher(("watch",), way) is None
    finally:
        kernel.SetDllDirectoryW(None)

    assert given == [""]
    if way is Way.detached:  # the service gets its variables from PowerShell's input
        assert started[0]["PYINSTALLER_SUPPRESS_SPLASH_SCREEN"] == "1"
        assert started[0]["NUITKA_SPLASH_SCREEN"] == "0"
