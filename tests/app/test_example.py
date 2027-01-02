"""The reference app, ``examples/app.py``, runs its case as a user does, through its views.

Each test builds the app in a main view that no toolkit shows, in a folder of its own, and
clicks its buttons and dialogs. The fake solver runs for real, installed by the app: on this
computer, or over the fake ``ssh``.
"""

from __future__ import annotations

import contextlib
import json
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable

import attrs
import pytest
from composeui.core.registry import RendererType
from composeui.core.study import new_study, open_study, save_study

from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded
from composeui_hpc.runner.machines import load_machines, save_machines
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Environment,
    ExecutionState,
    Machine,
    TransferState,
)
from composeui_hpc.runner.providers import provider_for
from composeui_hpc.runner.windows.system import ProcessId, this_system
from examples import app as example
from tests.app.example import Example, close_apps
from tests.app.runs import run_service, stop_apps
from tests.conftest import posix_only, remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Give the app a folder of its own; kill the sessions of its runs after the test."""
    if sys.platform not in {"linux", "win32"}:
        pytest.skip("run.sh and Test connection need Linux, its tools and /proc")
    folder = tmp_path / "home"
    monkeypatch.setenv(example.HOME_VARIABLE, str(folder))
    monkeypatch.setenv("HOME", str(tmp_path))  # the machines' bookings
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # those of this computer under Windows
    monkeypatch.setattr(example.CHECKS, "every", 0.05)
    run_service(example.CHECKS.service)
    yield folder
    try:
        stop_apps()  # the app's checks could launch a run after the kill, or read the user's home
    finally:
        for pid in tmp_path.glob("**/workspace/*/pid"):
            if sys.platform == "win32":
                watcher = ProcessId.read(pid.read_text())
                if watcher is not None:
                    this_system().kill(watcher)
                continue
            subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


@pytest.fixture
def case(tmp_path: Path) -> Path:
    """Return the case's folder."""
    folder = tmp_path / "case"
    folder.mkdir()
    return folder


@pytest.fixture
def opened(control_root: Path) -> Iterator[list[Example]]:
    """Hold the apps that a test opens, and close those still open after it.

    They close before the fake ``ssh``'s folder of sockets goes: a retrieval removes the run's
    folder on the machine once the run shows ``retrieved``.
    """
    del control_root  # requested to be removed after the apps close
    apps: list[Example] = []
    yield apps
    close_apps(apps)


@pytest.fixture
def fake_ssh(fake_ssh: Path, opened: list[Example], home: Path) -> Iterator[Path]:
    """Play the server with the fake ``ssh``, until the apps and their checks have stopped.

    Once the fake ``ssh`` ends, ``ssh`` is this computer's again: an app still open would reach
    for a real ``server``.
    """
    del home  # its service of the checks runs: stop it here, before the fake ssh goes
    yield fake_ssh
    with contextlib.ExitStack() as stopping:
        stopping.callback(stop_apps)  # last, also when a close fails
        stopping.callback(close_apps, opened)


@pytest.fixture
def open_app(home: Path, case: Path, opened: list[Example]) -> Callable[[], Example]:
    """Return a function that starts the app, its case folder filled in."""
    del home  # requested for its environment only

    def start() -> Example:
        app = Example()
        app.main_view.case.form.folder.text = str(case)
        opened.append(app)
        return app

    return start


# skipped before the fixtures: under Windows, ``home`` would start the app's service for nothing
@pytest.fixture(params=["local", pytest.param("server", marks=posix_only)])
def machine(request: pytest.FixtureRequest, home: Path) -> str:
    """Return the machine of the runs: this computer, or a server over the fake ``ssh``.

    The server's environment holds the fake solver, installed as its help says.
    """
    if request.param == "local":
        return "local"
    root = request.getfixturevalue("fake_ssh")
    assert isinstance(root, Path)
    (root / "workspace").mkdir()
    save_machines(home / "machines.json", example.local_machine(home), [_server(root)])
    example.install_solver(root / "opt" / "solver")
    return "server"


def _server(root: Path) -> Machine:
    return Machine(
        name="server",
        kind=SSH(address="server", cores=ALL_CORES),
        workspace=remote_path(root / "workspace"),
        tmpdir=remote_path(root),
        environments=(Environment(name="dev", path=remote_path(root / "opt" / "solver")),),
    )


def test_a_case_runs_on_the_machine_chosen_and_its_results_come_back(
    open_app: Callable[[], Example], machine: str, case: Path
) -> None:
    """Run writes the case's settings, and the installed solver runs them; result.json comes."""
    app = open_app()

    run_id = app.run(machine, steps=2, step_time=0.1, exit_code=0)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)

    assert json.loads((case / example.CASE_FILE).read_text()) == {
        "steps": 2,
        "step_time": 0.1,
        "exit_code": 0,
        "memory_mb": 0,
        "report": True,
    }
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    results = app.app.jobs.results_folder(record)
    assert json.loads((results / "result.json").read_text())["steps"] == 2
    assert app.model.study.runs.ids() == [run_id]


def test_the_run_selected_shows_its_progress_and_its_residual(
    open_app: Callable[[], Example], machine: str
) -> None:
    """The solver reports with the module copied beside it. New shows no run's progress."""
    app = open_app()
    run_id = app.run(machine, steps=3, step_time=0.0, exit_code=0)
    progress = app.main_view.pages.runs.tabs.progress.progress

    app.select(run_id)

    app.wait(lambda: str(progress.label.text) == "3 / 3 · Solving")
    app.wait(lambda: any(series.x == [1, 2, 3] for series in progress.chart.series))

    new_study(app.main_view, app.model)

    assert str(progress.label.text) == "The solver has reported no progress."
    assert (progress.bar.is_visible, progress.chart.is_visible) == (False, False)


@posix_only
@pytest.mark.parametrize("machine", ["server"], indirect=True)
def test_a_solver_installed_without_its_worker_still_runs(
    open_app: Callable[[], Example], machine: str, fake_ssh: Path
) -> None:
    """A server that an older version of the app installed has the solver's file only."""
    (fake_ssh / "opt" / "solver" / "bin" / example.WORKER_NAME).unlink()
    app = open_app()

    run_id = app.run(machine, steps=1, step_time=0.0, exit_code=0)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)

    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    log = app.app.jobs.results_folder(record) / "log"
    assert "no reports: composeui_hpc_worker.py" in log.read_text(encoding="utf-8")


@pytest.mark.parametrize("machine", ["server"], indirect=True)  # local is the first machine
def test_run_again_on_opens_on_the_run_s_machine(
    open_app: Callable[[], Example], machine: str
) -> None:
    """The machine selector of "Run again on…" has the run's machine selected, not the first."""
    app = open_app()
    run_id = app.run(machine, steps=1)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    selector = app.main_view.selector
    selector.content.machines.selected_rows = []

    app.main_view.pages.runs.tabs.details.details.run_again_clicked.emit(record.run.request)

    assert selector.is_visible
    chosen = (selector.selected_machine, selector.selected_environment)
    assert [None if part is None else part.name for part in chosen] == [machine, "dev"]


def test_a_run_past_its_time_limit_is_tried_again_without_it(
    open_app: Callable[[], Example], machine: str
) -> None:
    """Retry… opens the resources of the run's attempt; the next attempt runs with the new ones."""
    app = open_app()
    run_id = app.run(machine, time_limit_s=5, steps=60, step_time=0.1)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert app.record(run_id).execution is not None

    app.select(run_id)
    progress = app.main_view.pages.runs.tabs.progress.progress
    app.wait(lambda: re.match(r"[1-5]?\d / 60 · Solving", str(progress.label.text)) is not None)
    attempts = app.main_view.pages.runs.tabs.attempts.attempts
    attempts.buttons.retry.clicked.emit()
    resources = app.main_view.resources
    assert resources.is_visible
    resources.content.time_limit.value = None
    resources.accept()
    app.wait(lambda: app.record(run_id).attempt.number == 2)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)

    first, second = app.model.runs.records.attempts(run_id)
    assert first.execution is not None
    assert first.execution.execution is ExecutionState.timeout
    assert (second.attempt.number, second.attempt.request.resources.time_limit_s) == (2, None)
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    # the last attempt shows by itself
    app.wait(lambda: str(progress.label.text) == "60 / 60 · Solving")
    attempts.log_clicked.emit(first)
    tabs = app.main_view.pages.runs.tabs
    assert tabs.current_tab is tabs.log
    log = tabs.log.log
    app.wait(lambda: not log.task.is_running)
    assert log.choice.attempt.value == 1
    assert "step 1/60" in log.console.text
    assert "step 60/60" not in log.console.text  # its own log, cut by the time limit
    app.wait(lambda: re.match(r"[1-5]?\d / 60 · Solving", str(progress.label.text)) is not None)


def _results_wait_for_a_choice(home: Path, machine: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every result of ``machine`` wait for the user's choice."""
    if machine == "local":
        made = example.local_machine

        def chosen(folder: Path) -> Machine:
            return attrs.evolve(made(folder), retrieve_choose_mb=0)

        monkeypatch.setattr(example, "local_machine", chosen)
    else:
        local = example.local_machine(home)
        (server,) = (m for m in load_machines(home / "machines.json", local) if m.name == machine)
        save_machines(home / "machines.json", local, [attrs.evolve(server, retrieve_choose_mb=0)])


def test_the_files_of_a_run_are_read_again_once_the_last_ones_are_retrieved(
    open_app: Callable[[], Example], home: Path, machine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine removes the folder then: no row, nor a removal that would count lost files."""
    app = open_app()
    _results_wait_for_a_choice(home, machine, monkeypatch)
    run_id = app.run(machine, steps=1)
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    app.select(run_id)
    files = app.main_view.pages.runs.tabs.files.files
    app.wait(lambda: len(files.files.records) == 2)

    for row in range(2):
        files.files.edit_cell(row, 0, "True")
    files.buttons.retrieve.clicked.emit()

    app.wait(lambda: files.files.records == [])
    assert app.record(run_id).removed_after_retrieval
    assert files.notice.text == "The run's folder is no longer on the machine."
    assert not files.buttons.remove_run.is_enabled


def test_remove_all_retrieved_removes_the_run_from_its_machine(
    open_app: Callable[[], Example], home: Path, machine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user left a file on the machine, so its folder is there: the button removes it."""
    app = open_app()
    _results_wait_for_a_choice(home, machine, monkeypatch)
    run_id = app.run(machine, steps=1)
    record = app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    log, _ = app.app.jobs.provider(machine).results(record.ref).files
    retrieval = app.app.jobs.retrieve(record.attempt, [log])
    assert retrieval is not None
    ended: list[object] = []
    retrieval.finished.connect(ended.append)
    app.wait(lambda: bool(ended))  # not only its state: it then looks whether to remove the run
    app.app.show_machines()
    screen = app.app.machines_screen
    screen.machines.selected_ids = [machine]
    screen.machines.selection_changed.emit([machine])
    app.wait(lambda: screen.stored_buttons.remove_retrieved.is_enabled)

    screen.stored_buttons.remove_retrieved.clicked.emit()
    screen.confirm.accept()

    app.wait_for_transfer(run_id, TransferState.removed)


def test_a_study_opened_again_finds_its_run_and_retrieves_it(
    open_app: Callable[[], Example], machine: str, tmp_path: Path
) -> None:
    """The study holds its runs' IDs: Open follows them, and no run starts a second time."""
    first = open_app()
    run_id = first.run(machine, steps=3, step_time=0.5)
    first.wait(lambda: first.record(run_id).transfer is TransferState.sent)
    study = tmp_path / f"study{example.ExampleMainView.extension}"
    save_study(first.main_view, first.model, study)
    first.close()

    second = open_app()
    open_study(second.main_view, second.model, study)  # emits loaded
    record = second.wait_for_transfer(run_id, TransferState.retrieved)

    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    assert second.model.study.runs.ids() == [run_id]
    assert [r.run.id for r in second.app.study_records()] == [run_id]
    assert len(second.model.runs.records.attempts(run_id)) == 1


def test_the_progress_goes_on_after_open_in_the_same_app(
    open_app: Callable[[], Example], tmp_path: Path
) -> None:
    """Open stops the log of the run selected: the app reads it again."""
    app = open_app()
    run_id = app.run("local", steps=2)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.select(run_id)
    progress = app.main_view.pages.runs.tabs.progress.progress
    app.wait(lambda: str(progress.label.text) == "2 / 2 · Solving")
    study = tmp_path / f"study{example.ExampleMainView.extension}"
    save_study(app.main_view, app.model, study)
    progress.label.text = ""

    open_study(app.main_view, app.model, study)

    assert app.main_view.pages.runs.runs.selected_run == run_id
    app.wait(lambda: str(progress.label.text) == "2 / 2 · Solving")


def test_a_study_opens_on_a_computer_that_did_not_record_its_selected_run(
    open_app: Callable[[], Example], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The study keeps the run's ID; the table leaves the run and its selection out."""
    first = open_app()
    run_id = first.run("local", steps=1)
    first.wait_for_transfer(run_id, TransferState.retrieved)
    first.select(run_id)
    study = tmp_path / f"study{example.ExampleMainView.extension}"
    save_study(first.main_view, first.model, study)
    first.close()

    monkeypatch.setenv(example.HOME_VARIABLE, str(tmp_path / "another computer"))
    second = open_app()
    open_study(second.main_view, second.model, study)

    assert second.model.study.runs.ids() == [run_id]
    assert second.app.study_records() == []
    assert second.main_view.pages.runs.runs.table.selected_ids == []


def test_a_run_taken_over_brings_its_results_into_the_case_s_folder(
    open_app: Callable[[], Example],
    home: Path,
    machine: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Take over asks for a case folder first; the run's results then go there."""
    app = open_app()
    _results_wait_for_a_choice(home, machine, monkeypatch)
    run_id = app.run(machine, steps=1)
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    provider = app.app.jobs.provider(machine)
    provider_for(provider.machine, computer="desktop").take_over(app.record(run_id).ref)
    here = tmp_path / "here"
    here.mkdir()
    (stored,) = provider.stored_runs().runs
    screen, folder = app.app.machines_screen, app.main_view.case.form.folder

    folder.text = ""
    screen.take_over_clicked.emit(stored)
    assert "case's folder" in screen.notice.text
    folder.text = str(here)
    screen.take_over_clicked.emit(stored)

    app.wait(lambda: app.record(run_id).run.request.input_folder == str(here))
    app.wait(lambda: provider.results(app.record(run_id).ref).holder == provider.computer)
    assert app.app.jobs.results_folder(app.record(run_id)) == here / "results" / run_id


def test_a_run_held_here_that_no_record_follows_can_be_taken_over(
    open_app: Callable[[], Example], home: Path, machine: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as after an app that stopped during a takeover: the screen gets the runs followed."""
    app = open_app()
    _results_wait_for_a_choice(home, machine, monkeypatch)  # the run stays on the machine
    run_id = app.run(machine, steps=1)
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    screen = app.app.machines_screen
    app.app.show_machines()
    screen.machines.selected_ids = [machine]
    screen.machines.selection_changed.emit([machine])
    app.wait(lambda: not screen.reading.is_running)
    take_over = screen.stored_buttons.take_over

    screen.stored.selected_ids = [run_id]
    screen.stored.selection_changed.emit([run_id])
    assert not take_over.is_enabled
    app.app.model.runs.records.set_transfer(
        app.record(run_id).attempt, TransferState.taken_over, datetime.now(timezone.utc)
    )
    app.app.show_machines()

    assert take_over.is_enabled


@posix_only
def test_a_retry_refused_is_shown_and_forgotten(
    open_app: Callable[[], Example], home: Path, fake_ssh: Path
) -> None:
    """A run's machine removed since it ended: Retry says so, and leaves no retry waiting.

    The log of the run selected again says so too.
    """
    (fake_ssh / "workspace").mkdir()
    save_machines(home / "machines.json", example.local_machine(home), [_server(fake_ssh)])
    example.install_solver(fake_ssh / "opt" / "solver")
    app = open_app()
    run_id = app.run("server", steps=1, exit_code=3)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.select(run_id)
    attempts = app.main_view.pages.runs.tabs.attempts.attempts
    app.app.remove_machine("server")  # no run holds it: its results are retrieved
    message = "The machine server is no longer in the list of machines."
    table = app.main_view.pages.runs.runs.table
    table.selected_ids = []
    table.selection_changed.emit([])
    app.main_view.notification.message = ""

    table.selected_ids = [run_id]
    app.app.show_runs()
    assert app.main_view.pages.runs.tabs.log.log.notice.text == f"The log stopped: {message}"
    assert app.main_view.notification.message == ""

    attempts.buttons.retry.clicked.emit()

    assert app.main_view.notification.message == message
    assert not app.main_view.resources.is_visible
    assert app.app.retrying is None


@posix_only
@pytest.mark.parametrize("machine", ["server"], indirect=True)
def test_test_connection_tells_how_to_install_the_solver_on_a_server(
    open_app: Callable[[], Example], machine: str, fake_ssh: Path
) -> None:
    """A server without the fake solver fails the app's check, with the commands to install it.

    Once installed, Test connection reads its version, and the app saves it.
    """
    app = open_app()
    solver = fake_ssh / "opt" / "solver" / "bin" / example.SOLVER_NAME
    solver.unlink()
    connection = app.main_view.pages.machines.machines.connection
    server = next(m for m in app.app.machines() if m.name == machine)

    app.app.test(server)
    app.wait(lambda: not connection.task.is_running)
    failed = connection.steps.items[-1]

    assert isinstance(failed, CheckFailed)
    assert (failed.step, failed.subject) == (CheckStep.extra, f"{example.SOLVER_NAME} in dev")
    commands = [line.text for line in failed.help if line.is_command]
    assert commands == [
        f"ssh server 'mkdir -p {solver.parent}'",
        f"scp {example.SOLVER} server:{solver}",
        f"scp {example.worker_file()} server:{solver.with_name(example.WORKER_NAME)}",
        f"ssh server 'chmod +x {solver}'",
    ]

    example.install_solver(solver.parent.parent)
    app.app.test(server)
    app.wait(lambda: not connection.task.is_running)

    ready = connection.steps.items[-1]
    assert isinstance(ready, CheckSucceeded)
    assert ready.step is CheckStep.ready
    saved = next(m for m in app.app.machines() if m.name == machine)
    assert saved.environments[0].version == "fake solver 1.0"


@pytest.mark.parametrize(
    ("backend", "allowed"), [(RendererType.QT, True), (RendererType.WEB, False)]
)
def test_the_user_logs_in_from_the_app_of_their_computer_alone(
    open_app: Callable[[], Example],
    monkeypatch: pytest.MonkeyPatch,
    backend: RendererType,
    *,
    allowed: bool,
) -> None:
    """On the web, the connection is the server's: every user of the app would use it."""
    monkeypatch.setattr("examples.app.cui.current_backend", lambda: backend)

    assert open_app().main_view.pages.machines.machines.connection.can_log_in is allowed


def test_test_connection_finds_the_solver_that_the_app_installed_here(
    open_app: Callable[[], Example],
) -> None:
    """On your computer, nothing is left to install, also on Windows."""
    app = open_app()
    connection = app.main_view.pages.machines.machines.connection

    app.app.test(app.app.machines()[0])
    app.wait(lambda: not connection.task.is_running)

    assert connection.steps.items[-1].step is CheckStep.ready
    assert app.app.machines()[0].environments[0].version == "fake solver 1.0"


def test_the_install_commands_reach_the_machine_s_shell_quoted() -> None:
    """Each path of the install help reaches the machine's shell as one word, spaces and all."""
    environment = Environment(name="dev", path=PurePosixPath("/opt/fake solver's"))
    machine = Machine(
        name="server",
        kind=SSH(address="alice@server", cores=ALL_CORES),
        workspace=PurePosixPath("/scratch"),
        tmpdir=PurePosixPath("/scratch/tmp"),
        environments=(environment,),
    )
    solver = "/opt/fake solver's/bin/fake-solver"

    help_lines = example.install_help(machine, environment)
    mkdir, scp, scp_worker, chmod = (
        shlex.split(line.text) for line in help_lines if line.is_command
    )

    # ssh joins its arguments, and the machine's shell splits them again
    assert mkdir[:2] == ["ssh", "alice@server"]
    assert shlex.split(" ".join(mkdir[2:])) == ["mkdir", "-p", "/opt/fake solver's/bin"]
    assert shlex.split(" ".join(chmod[2:])) == ["chmod", "+x", solver]
    assert scp == ["scp", str(example.SOLVER), f"alice@server:{solver}"]
    worker = "/opt/fake solver's/bin/composeui_hpc_worker.py"
    assert scp_worker == ["scp", str(example.worker_file()), f"alice@server:{worker}"]
