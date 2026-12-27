"""The provider of this computer: with the real calls on Windows, and a fake of them on Linux."""

from __future__ import annotations

import contextlib
import sys
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

from composeui_hpc.runner.model import (
    Attempt,
    Command,
    EarlierInput,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRef,
    RunRequest,
)
from composeui_hpc.runner.windows.folder import read
from composeui_hpc.runner.windows.provider import WindowsProvider
from composeui_hpc.runner.windows.system import ProcessId
from tests.contract.runs import DEADLINE_S, OBSERVED_AT, folder_of
from tests.windows.fake import FakeSystem

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    import pytest

    from composeui_hpc.runner.windows.system import System

NO_RESOURCES = Resources()


def system_here() -> System:
    """Return the calls of Windows, or a fake that keeps the same promises on Linux."""
    if sys.platform == "win32":
        from composeui_hpc.runner.windows.win32 import Win32  # noqa: PLC0415 (Windows only)

        return Win32()
    return FakeSystem()


@contextlib.contextmanager
def own_windows(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[System]:
    """Give the calls of Windows, with bookings of the test's own; end its runs after it."""
    monkeypatch.setenv("HOME", str(folder))
    monkeypatch.setenv("USERPROFILE", str(folder))
    (folder / "machine" / "workspace").mkdir(parents=True)
    system = system_here()
    try:
        yield system
    finally:
        for pid in (folder / "machine" / "workspace").glob("*/pid"):
            watcher = ProcessId.read(pid.read_text())
            if watcher is not None and system.goes_on(watcher):
                system.kill(watcher)


def windows_provider(
    folder: Path,
    system: System,
    *,
    app: Optional[str] = None,
    setup: tuple[str, ...] = (),
    local: Optional[Local] = None,
) -> WindowsProvider:
    """Return the provider of this computer, whose runs go in ``folder``."""
    root = PurePosixPath(folder.as_posix())
    machine = Machine(
        name="server",
        kind=Local() if local is None else local,
        workspace=root / "workspace",
        tmpdir=root,
        environments=(Environment(name="dev", path=root / "solver", setup=setup),),
    )
    return WindowsProvider(
        machine,
        system,
        computer="laptop",
        app=app,
        cancel_grace=1,
        clock=lambda: OBSERVED_AT,
    )


SOLVER = Path(__file__).with_name("solver.py")


def attempt_of(
    provider: WindowsProvider,
    *arguments: str,
    run_id: str = "run-1",
    program: str = sys.executable,
    resources: Resources = NO_RESOURCES,
    earlier: tuple[EarlierInput, ...] = (),
) -> Attempt:
    """Return an attempt of the tests' solver, or of another ``program``."""
    request = RunRequest(
        machine="server",
        environment="dev",
        command=Command(
            program, (str(SOLVER), *arguments) if program == sys.executable else arguments
        ),
        input_folder=LocalPath("C:/Users/me/case"),
        resources=resources,
        earlier_inputs=earlier,
    )
    return Attempt(run_id, 1, request, provider.machine.workspace / run_id)


def wait_until(condition: Callable[[], object]) -> None:
    """Wait for what another process or thread does."""
    deadline = time.monotonic() + DEADLINE_S
    while not condition():
        if time.monotonic() > deadline:
            msg = "It never came."
            raise AssertionError(msg)
        time.sleep(0.01)


def started(provider: WindowsProvider, *arguments: str, run_id: str = "run-1") -> RunRef:
    """Start the tests' solver, and return once it can be asked to stop."""
    ref = provider.start(attempt_of(provider, *arguments, run_id=run_id))
    wait_until((folder_of(ref) / "run" / "ready").exists)
    return ref


def let_end(ref: RunRef) -> None:
    """Let the solver of a run end by itself, with 0."""
    (folder_of(ref) / "run" / "end").touch()


def wait_for_the_last_file(ref: RunRef) -> None:
    """Wait until the watcher has written all: a test can then change or remove its files.

    A run has ended before that, once its ``exit_code`` is there.
    """
    wait_until(lambda: read(folder_of(ref) / "state") == "ended\n")


def log_of(ref: RunRef) -> str:
    """Return what the run's log says."""
    return (folder_of(ref) / "run" / "log").read_text(encoding="utf-8", errors="replace")
