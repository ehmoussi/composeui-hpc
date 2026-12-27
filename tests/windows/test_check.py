"""Test connection on this computer under Windows: its steps, and what they say to fix."""

from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs
import pytest

from composeui_hpc.runner import check
from composeui_hpc.runner.check import (
    CheckFailed,
    CheckResult,
    CheckStep,
    CheckSucceeded,
    CheckWarning,
    check_machine,
    found_cores,
    found_versions,
    run_check_command,
)
from composeui_hpc.runner.hooks import ExtraCheck, HelpLine
from composeui_hpc.runner.model import Command, Environment, Local, Machine
from tests.windows.machine import windows_provider

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.runner.windows.system import System

#: prints on both outputs: only the standard one is the version
VERSION = "import sys; print('solver 1.0'); print('a warning', file=sys.stderr)"
CHECK_CODE = 3


class Hooks:
    """Hooks whose probe and checks are given."""

    def __init__(
        self,
        *probe: str,
        checks: Sequence[ExtraCheck] = (),
        caps_memory: bool = False,
    ) -> None:
        """Give the ``probe``'s program and arguments; without them, there is no probe."""
        self.probe = Command(probe[0], probe[1:]) if probe else None
        self.checks = tuple(checks)
        self.caps_memory = caps_memory

    def version_probe(self, environment: Environment) -> Optional[Command]:
        """Return the probe given."""
        del environment
        return self.probe

    def extra_checks(self, machine: Machine) -> Sequence[ExtraCheck]:
        """Return the checks given."""
        del machine
        return self.checks


@pytest.fixture
def machine(system: System, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    """Return this computer as a machine, its environment there, checked through ``system``."""
    monkeypatch.setattr(check, "this_system", lambda: system)
    (tmp_path / "machine" / "solver" / "bin").mkdir(parents=True)
    return windows_provider(tmp_path / "machine", system).machine


def _with_setup(machine: Machine, *setup: str) -> Machine:
    (environment,) = machine.environments
    return attrs.evolve(machine, environments=(attrs.evolve(environment, setup=setup),))


def _results(
    machine: Machine, hooks: Optional[Hooks] = None, timeout: float = 60
) -> list[CheckResult]:
    hooks = Hooks() if hooks is None else hooks
    return list(check_machine(machine, hooks=hooks, timeout=timeout, windows=True))


def _failed(results: list[CheckResult]) -> CheckFailed:
    last = results[-1]
    assert isinstance(last, CheckFailed), last
    return last


def test_this_computer_passes_each_step(machine: Machine, system: System, tmp_path: Path) -> None:
    """The version is the probe's own output, without the setup's or its errors.

    Nothing stays in the temporary folder, and the memory's warning says that nothing caps it.
    """
    hooks = Hooks(
        *(sys.executable, "-c", VERSION),
        checks=[ExtraCheck("solver", Command(sys.executable, ("-c", "")))],
        caps_memory=True,
    )
    before = set((tmp_path / "machine").iterdir()) | {tmp_path / "machine" / "workspace"}

    results = _results(_with_setup(machine, "echo from the setup"), hooks)

    assert [(result.step, type(result)) for result in results] == [
        (CheckStep.system, CheckSucceeded),
        (CheckStep.cores, CheckSucceeded),
        (CheckStep.workspace, CheckSucceeded),
        (CheckStep.tmpdir, CheckSucceeded),
        (CheckStep.environment, CheckSucceeded),
        (CheckStep.extra, CheckSucceeded),
        (CheckStep.memory_cap, CheckWarning),
        (CheckStep.ready, CheckSucceeded),
    ]
    assert found_versions(results) == {"dev": "solver 1.0"}
    assert found_cores(results) == system.cores()
    assert results[0].message == "server is your computer, which runs Windows."
    assert "GB free" in results[2].message
    assert results[-2].message == "Memory is not capped on server yet."
    assert set((tmp_path / "machine").iterdir()) == before


def test_the_probe_gets_the_setup_s_variables_and_the_environment_s_programs(
    machine: Machine,
) -> None:
    """A check of the environment runs as a run does; one of the machine without the setup."""
    show = "import os; print(os.environ['PATH'].split(os.pathsep)[0], os.environ.get('LICENSE'))"
    (environment,) = machine.environments

    results = _results(_with_setup(machine, "set LICENSE=1234"), Hooks(sys.executable, "-c", show))

    assert found_versions(results) == {"dev": f"{Path(environment.path.as_posix()) / 'bin'} 1234"}
    without = Command(sys.executable, ("-c", "import os; assert 'LICENSE' not in os.environ"))
    results = _results(
        _with_setup(machine, "set LICENSE=1234"), Hooks(checks=[ExtraCheck("none", without)])
    )
    assert results[-1].step is CheckStep.ready


def test_a_missing_environment_folder_s_help_makes_it(machine: Machine) -> None:
    """The command is one of Windows, with its separators."""
    gone = Environment(name="dev", path=PurePosixPath("C:/my solvers/gone"))

    failed = _failed(_results(attrs.evolve(machine, environments=(gone,))))

    assert failed.step is CheckStep.environment
    assert "doesn't exist on server" in failed.message
    assert failed.help[-1] == HelpLine('mkdir "C:\\my solvers\\gone"', is_command=True)


@pytest.mark.parametrize(
    ("setup", "probe", "said"),
    [
        (("echo no licence", "exit /b 3"), (), "The setup lines ended before their last one"),
        (("exit /b 0",), (), "(exit code 0)"),
        ((), ("no-such-solver",), "no-such-solver: not found in the environment's PATH"),
    ],
)
def test_an_environment_that_fails_shows_why(
    machine: Machine, setup: tuple[str, ...], probe: tuple[str, ...], said: str
) -> None:
    """The setup's output comes with it. A setup that ends early fails, whatever its code."""
    failed = _failed(_results(_with_setup(machine, *setup), Hooks(*probe)))

    assert failed.message == "The version of the environment dev couldn't be read."
    assert said in failed.output
    assert ("no licence" in failed.output) == ("echo no licence" in setup)


def test_a_file_that_is_no_program_fails_with_the_reason(machine: Machine) -> None:
    """Windows refuses to start it: the test says so."""
    (environment,) = machine.environments
    broken = Path(environment.path.as_posix()) / "bin" / "broken.exe"
    broken.write_bytes(b"not a program")
    broken.chmod(0o755)

    failed = _failed(_results(machine, Hooks("broken.exe")))

    assert "broken.exe: " in failed.output
    assert "not found" not in failed.output


def test_an_app_check_that_fails_shows_its_help(machine: Machine) -> None:
    """The check runs before the probe's failure shows, as on Linux."""
    install = (HelpLine("Install the solver."),)
    absent = ExtraCheck(
        "solver",
        Command(sys.executable, ("-c", f"import sys; sys.exit({CHECK_CODE})")),
        environment="dev",
        help=install,
    )

    failed = _failed(_results(machine, Hooks("no-such-solver", checks=[absent])))

    assert (failed.step, failed.help) == (CheckStep.extra, install)


def test_a_program_that_waits_is_ended_at_the_timeout(machine: Machine, tmp_path: Path) -> None:
    """Its process ends with the check. The help isn't that of a network."""
    wait = "import time; time.sleep(600)"

    failed = _failed(_results(machine, Hooks(sys.executable, "-c", wait), timeout=0.5))

    assert failed.message == "server didn't answer within 0.5 s."
    assert "in a terminal" in failed.help[0].text
    assert not list((tmp_path / "machine").glob("chpc-check-*"))


def test_the_folder_of_an_app_closed_during_a_test_goes_later(
    machine: Machine, tmp_path: Path
) -> None:
    """Its setup's variables can be secret. A recent one can be in use by another app."""
    left, in_use = (tmp_path / "machine" / f"chpc-check-{name}" for name in ("left", "used"))
    for folder in (left, in_use):
        folder.mkdir()
        (folder / "setup.variables").touch()
    two_days_ago = time.time() - 2 * 24 * 3600
    os.utime(left, (two_days_ago, two_days_ago))

    _results(machine, Hooks())

    assert not left.exists()
    assert in_use.exists()


def test_folders_that_can_t_be_read_fail_their_step(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under another user's profile, Windows refuses even to look into it."""

    def refused(*_: object, **__: object) -> None:
        raise PermissionError(13, "Access is denied")

    with monkeypatch.context() as patched:  # the end of the test looks for its runs
        patched.setattr(Path, "glob", refused)
        patched.setattr(tempfile, "TemporaryFile", refused)
        failed = _failed(_results(machine, Hooks()))

    assert failed.step is CheckStep.workspace


def test_a_disk_that_fills_up_during_the_checks_says_so(
    machine: Machine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step fails with the reason: the test doesn't stop on an error."""

    def full(*_: object, **__: object) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(tempfile, "mkdtemp", full)

    failed = _failed(_results(machine))

    assert failed.step is CheckStep.environment
    assert "No space left on device" in failed.message


def test_a_workspace_that_can_t_be_made_fails(machine: Machine, tmp_path: Path) -> None:
    """The output is the reason of Windows."""
    (tmp_path / "file").touch()
    workspace = PurePosixPath((tmp_path / "file" / "workspace").as_posix())

    failed = _failed(_results(attrs.evolve(machine, workspace=workspace)))

    assert failed.step is CheckStep.workspace
    assert failed.output


def test_cores_that_this_computer_lacks_are_named(machine: Machine, system: System) -> None:
    """The cores are those that Windows lets the app use."""
    absent = max(system.cores()) + 1

    failed = _failed(_results(attrs.evolve(machine, kind=Local(cores=(0, absent)))))

    assert failed.step is CheckStep.cores
    assert f"The cores {absent} don't exist" in failed.message


@pytest.mark.skipif(sys.platform != "win32", reason="the command checks the real system")
def test_the_command_of_a_terminal_checks_this_computer(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    """It needs no transport, which Windows doesn't have for this computer."""
    assert run_check_command([machine], "server", Hooks()) == 0

    assert capsys.readouterr().out.endswith("cores, dev\n")
