"""The reference app on a real ``sshd``: what the first version must do, as a user does it.

The app runs in a main view that no toolkit shows, and the fake solver runs on the machine,
installed with the commands that Test connection gives. Each test plays a point of "done when"
(ROADMAP §18) through the app's views.
"""

from __future__ import annotations

import re
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import attrs
import pytest
from composeui.core.jobs import Jobs
from composeui.core.services import running_services
from composeui.core.study import open_study, save_study

from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded
from composeui_hpc.runner.machines import save_machines
from composeui_hpc.runner.model import (
    SSH,
    Environment,
    ExecutionState,
    Machine,
    TransferState,
)
from composeui_hpc.runner.transport import SSHTransport
from examples import app as example
from tests.app.example import Example
from tests.app.runs import recorded, wait_for_job_threads
from tests.sshd.conftest import HOST, unique_folder

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from composeui_hpc.runner.check import CheckResult

pytestmark = [
    pytest.mark.sshd,
    pytest.mark.skipif(sys.platform == "win32", reason="the tests' ssh is a shell script"),
]

DEADLINE_S = 60


def _sh(transport: SSHTransport, script: str, *args: str) -> str:
    completed = transport.run(["sh", "-c", script, "sh", *args], timeout=DEADLINE_S)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    return completed.stdout.decode()


@attrs.frozen
class Server:
    """The machine of the tests, as the app saved it, and the folder of the app."""

    machine: Machine
    #: the cores of the machine's runs
    cores: tuple[int, ...]
    home: Path
    config: Path

    def save(self, machine: Machine) -> None:
        """Save ``machine`` in place of the server, in the app's ``machines.json``."""
        save_machines(self.home / "machines.json", example.local_machine(self.home), [machine])

    def install_solver(self, help_commands: Sequence[str]) -> None:
        """Run the commands of Test connection's help, as the user copies them into a shell."""
        for command in help_commands:
            argv = shlex.split(command)
            if argv[0] == "scp":  # the tests' ssh config: scp doesn't run ssh from PATH
                argv[1:1] = ["-F", str(self.config)]
            subprocess.run(argv, check=True, timeout=DEADLINE_S)  # noqa: S603 (the help's own)


@pytest.fixture
def server(
    real_ssh: None,
    sshd_config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Server]:
    """Return the machine in the app's machines, its solver not installed yet.

    Kill the session of each run after the test, then remove its folders.
    """
    del real_ssh  # requested for its environment only
    home = tmp_path / "home"
    monkeypatch.setenv(example.HOME_VARIABLE, str(home))
    monkeypatch.setenv("HOME", str(tmp_path))  # the bookings of this computer's machine
    monkeypatch.setattr(example.CHECKS, "every", 0.2)
    transport = SSHTransport(HOST)
    root = unique_folder(PurePosixPath(_sh(transport, 'printf %s "$HOME"')))
    _sh(transport, 'mkdir -p -- "$1/workspace" "$1/tmp"', str(root))
    affinity = _sh(transport, "python3 -c 'import os; print(*sorted(os.sched_getaffinity(0)))'")
    cores = tuple(int(core) for core in affinity.split())[-2:]
    machine = Machine(
        name="server",
        kind=SSH(address=HOST, cores=cores),
        workspace=root / "workspace",
        tmpdir=root / "tmp",
        environments=(Environment(name="dev", path=root / "solver"),),
    )
    server = Server(machine, cores, home, sshd_config)
    server.save(machine)
    try:
        yield server
    finally:
        _sh(
            transport,
            'for p in "$1"/workspace/*/pid; do [ -e "$p" ] && pkill -KILL -s "$(cat "$p")"; done;'
            ' rm -rf -- "$1"',
            str(root),
        )


@pytest.fixture
def opened(
    server: Server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[Example]]:
    """Hold the apps that a test starts, their case in ``case/``; close those still open after.

    The check of their runs runs meanwhile, as ``run`` runs it: once the app's folder is set.
    The check's rounds end before the server's folder is removed.
    """
    del server  # requested for the app's folder
    (tmp_path / "case").mkdir()
    monkeypatch.setattr(Jobs, "__init__", recorded(Jobs.__init__))
    apps: list[Example] = []
    try:
        with running_services(example.CHECKS.service):
            yield apps
            for app in apps:
                if not app.is_closed:
                    app.close()
    finally:
        wait_for_job_threads()


def _start(opened: list[Example], case: Path) -> Example:
    app = Example()
    app.main_view.case.form.folder.text = str(case)
    opened.append(app)
    return app


def _test(app: Example, machine: Machine) -> tuple[CheckResult, ...]:
    connection = app.main_view.pages.machines.connection
    app.app.test(machine)
    app.wait(lambda: not connection.task.is_running)
    assert connection.task.result is not None
    return connection.task.result


def _commands(result: CheckResult) -> list[str]:
    assert isinstance(result, CheckFailed), result
    return [line.text for line in result.help if line.is_command]


def _installed(app: Example, server: Server) -> tuple[CheckResult, ...]:
    """Follow Test connection's help until it passes, as the user does on a new server.

    Return the results of each test, the last one first.
    """
    missing_folder = _test(app, server.machine)[-1]
    for command in _commands(missing_folder):  # to run on the machine, as given
        _sh(SSHTransport(HOST), command)
    missing_solver = _test(app, server.machine)[-1]
    server.install_solver(_commands(missing_solver))  # to run on this computer
    return (_test(app, server.machine)[-1], missing_solver, missing_folder)


def test_test_connection_tells_how_to_install_the_solver_and_then_passes(
    server: Server, opened: list[Example], tmp_path: Path
) -> None:
    """Point 1: on a new server, the help makes the environment's folder, then installs the solver.

    Each failure says what to fix, with the commands that fix it; they work as given.
    """
    app = _start(opened, tmp_path / "case")

    ready, missing_solver, missing_folder = _installed(app, server)

    assert (missing_folder.step, missing_folder.subject) == (CheckStep.environment, "dev")
    assert (missing_solver.step, missing_solver.subject) == (
        CheckStep.extra,
        f"{example.SOLVER_NAME} in dev",
    )
    assert isinstance(ready, CheckSucceeded)
    assert ready.step is CheckStep.ready
    saved = next(m for m in app.app.machines() if m.name == server.machine.name)
    assert saved.environments[0].version == "fake solver 1.0"


def test_a_run_is_followed_on_its_cores_and_canceled(
    server: Server, opened: list[Example], tmp_path: Path
) -> None:
    """Point 2: the run's log comes as it is written, from the core booked; Cancel ends it."""
    app = _start(opened, tmp_path / "case")
    _installed(app, server)

    run_id = app.run("server", steps=1000, step_time=0.1)
    app.select(run_id)
    console = app.main_view.pages.runs.tabs.log.log.console
    app.wait(lambda: "step 3/1000" in console.text)
    # the solver's first line names the cores it may run on: one of the machine's, booked
    cores = re.search(r"cores ([0-9,]+)", console.text)
    assert cores is not None
    assert [int(core) for core in cores.group(1).split(",")] in [[core] for core in server.cores]
    app.main_view.pages.runs.runs.buttons.cancel.clicked.emit()
    app.wait(lambda: app.record(run_id).transfer is TransferState.retrieved)

    execution = app.record(run_id).execution
    assert execution is not None
    assert execution.execution is ExecutionState.canceled


def test_a_run_past_its_time_limit_is_tried_again_once_its_files_are_chosen(
    server: Server, opened: list[Example], tmp_path: Path
) -> None:
    """Point 3: above the machine's limit, the user chooses the files; Retry asks for it first."""
    server.save(attrs.evolve(server.machine, retrieve_choose_mb=0))
    app = _start(opened, tmp_path / "case")
    _installed(app, server)
    run_id = app.run("server", time_limit_s=1, steps=3, step_time=1.0)
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)

    app.select(run_id)
    app.main_view.pages.runs.tabs.details.details.buttons.retry.clicked.emit()
    choice = app.main_view.choice
    app.wait(lambda: not choice.reading.is_running)
    choice.accept()  # the files of the first attempt, then its resources
    resources = app.main_view.resources
    assert resources.is_visible
    resources.content.time_limit.value = None
    resources.accept()
    app.wait(lambda: app.record(run_id).attempt.number == 2)
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    app.main_view.pages.runs.runs.buttons.retrieve.clicked.emit()
    app.wait(lambda: not choice.reading.is_running)
    choice.accept()
    record = app.wait_for_transfer(run_id, TransferState.retrieved)

    first, second = app.model.runs.records.attempts(run_id)
    assert first.execution is not None
    assert first.execution.execution is ExecutionState.timeout
    assert first.transfer is TransferState.retrieved
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    assert (app.app.jobs.results_folder(second) / "result.json").exists()


def test_a_study_closed_while_its_run_goes_on_finds_it_again(
    server: Server, opened: list[Example], tmp_path: Path
) -> None:
    """Point 4: the app closes, the run goes on; Open finds it, ended and retrieved, once."""
    first = _start(opened, tmp_path / "case")
    _installed(first, server)
    run_id = first.run("server", steps=4, step_time=0.5)
    first.wait(lambda: first.record(run_id).execution is not None)
    study = tmp_path / f"study{example.ExampleMainView.extension}"
    save_study(first.main_view, first.model, study)
    first.close()

    second = _start(opened, tmp_path / "case")
    open_study(second.main_view, second.model, study)
    record = second.wait_for_transfer(run_id, TransferState.retrieved)

    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    assert [r.run.id for r in second.app.study_records()] == [run_id]
    assert len(second.model.runs.records.attempts(run_id)) == 1
