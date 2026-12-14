"""The reference app, ``examples/app.py``, runs its case as a user does, through its views.

Each test builds the app in a main view that no toolkit shows, in a folder of its own, and
clicks its buttons and dialogs. The fake solver runs for real, installed by the app: on this
computer, or over the fake ``ssh``.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable

import pytest
from composeui.core.registry import RendererType
from composeui.core.study import open_study, save_study

from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded
from composeui_hpc.runner.machines import save_machines
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Environment,
    ExecutionState,
    Machine,
    TransferState,
)
from examples import app as example
from tests.app.example import Example
from tests.app.runs import DEADLINE_S
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Give the app a folder of its own; kill the sessions of its runs after the test."""
    if sys.platform != "linux":
        pytest.skip("run.sh and Test connection need Linux, its tools and /proc")
    folder = tmp_path / "home"
    monkeypatch.setenv(example.HOME_VARIABLE, str(folder))
    monkeypatch.setenv("HOME", str(tmp_path))  # the machines' bookings
    monkeypatch.setattr(example, "CHECK_EVERY_S", 0.05)
    yield folder
    for pid in tmp_path.glob("**/workspace/*/pid"):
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
    for app in apps:
        if not app.is_closed:
            app.close()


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


@pytest.fixture(params=["local", "server"])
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
    }
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    results = app.app.jobs.results_folder(record)
    assert json.loads((results / "result.json").read_text())["steps"] == 2
    assert app.model.study.runs.ids() == [run_id]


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
    run_id = app.run(machine, time_limit_s=1, steps=3, step_time=0.5)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert app.record(run_id).execution is not None

    app.select(run_id)
    details = app.main_view.pages.runs.tabs.details.details
    details.buttons.retry.clicked.emit()
    resources = app.main_view.resources
    assert resources.is_visible
    resources.content.time_limit.value = None
    resources.accept()
    retrying = app.app.jobs.retrying
    app.wait(lambda: not retrying.is_running)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)

    first, second = app.model.runs.records.attempts(run_id)
    assert first.execution is not None
    assert first.execution.execution is ExecutionState.timeout
    assert (second.attempt.number, second.attempt.request.resources.time_limit_s) == (2, None)
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed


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


def test_a_retry_refused_is_shown_and_forgotten(
    open_app: Callable[[], Example], home: Path, fake_ssh: Path
) -> None:
    """A run's machine removed since it ended: Retry says so, and leaves no retry waiting.

    The log of an attempt selected in the details says so too.
    """
    (fake_ssh / "workspace").mkdir()
    save_machines(home / "machines.json", example.local_machine(home), [_server(fake_ssh)])
    example.install_solver(fake_ssh / "opt" / "solver")
    app = open_app()
    run_id = app.run("server", steps=1, exit_code=3)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.app.remove_machine("server")  # no run holds it: its results are retrieved

    app.select(run_id)
    app.main_view.pages.runs.tabs.details.details.buttons.retry.clicked.emit()

    message = app.main_view.notification.message
    assert message == "The machine server is no longer in the list of machines."
    assert not app.main_view.resources.is_visible
    assert app.app.retrying is None
    app.main_view.notification.message = ""
    app.main_view.pages.runs.tabs.details.details.attempt_selected.emit(app.app.record(run_id))
    assert app.main_view.notification.message == message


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
    connection = app.main_view.pages.machines.connection
    server = next(m for m in app.app.machines() if m.name == machine)

    app.app.test(server)
    app.wait(lambda: not connection.task.is_running)
    assert connection.task.result is not None
    failed = connection.task.result[-1]

    assert isinstance(failed, CheckFailed)
    assert (failed.step, failed.subject) == (CheckStep.extra, f"{example.SOLVER_NAME} in dev")
    commands = [line.text for line in failed.help if line.is_command]
    assert commands == [
        f"ssh server 'mkdir -p {solver.parent}'",
        f"scp {example.SOLVER} server:{solver}",
        f"ssh server 'chmod +x {solver}'",
    ]

    example.install_solver(solver.parent.parent)
    app.app.test(server)
    app.wait(lambda: not connection.task.is_running)

    assert connection.task.result is not None
    ready = connection.task.result[-1]
    assert isinstance(ready, CheckSucceeded)
    assert ready.step is CheckStep.ready
    saved = next(m for m in app.app.machines() if m.name == machine)
    assert saved.environments[0].version == "fake solver 1.0"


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
    mkdir, scp, chmod = (shlex.split(line.text) for line in help_lines if line.is_command)

    # ssh joins its arguments, and the machine's shell splits them again
    assert mkdir[:2] == ["ssh", "alice@server"]
    assert shlex.split(" ".join(mkdir[2:])) == ["mkdir", "-p", "/opt/fake solver's/bin"]
    assert shlex.split(" ".join(chmod[2:])) == ["chmod", "+x", solver]
    assert scp == ["scp", str(example.SOLVER), f"alice@server:{solver}"]


# ---------------------------------------------------------------------------------------------
# On each backend: the views render, and Run opens the choice of a machine


def _drawn(view: example.ExampleMainView) -> Any:  # noqa: ANN401 (each backend's own, untyped)
    """Return what the backend drew the main view with: Qt's window, or Textual's app."""
    return view.renderer


def test_on_qt_run_opens_the_choice_of_a_machine(
    home: Path, case: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qt renders the app's views; a click on Run opens the machine selector."""
    del home  # requested for its environment only
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets")
    qt = pytest.importorskip("composeui.qtcore.qtapplication")

    qt_app = widgets.QApplication.instance() or widgets.QApplication([])
    application = qt.QtModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=example.connect,
    )
    main_view = application.main_view
    assert isinstance(main_view, example.ExampleMainView)
    main_view.case.form.folder.text = str(case)
    application.render(RendererType.QT)
    window = _drawn(main_view).qt_object
    window.show()
    try:
        buttons = window.findChildren(widgets.QPushButton)
        button = next(b for b in buttons if b.text() == "Run…")
        button.click()
        qt_app.processEvents()

        assert main_view.selector.is_visible
    finally:
        window.close()
        main_view.jobs.cancel()
        application.model.close()


def test_on_textual_run_opens_the_choice_of_a_machine(home: Path, case: Path) -> None:
    """Textual renders the app's views; a click on Run opens the machine selector."""
    del home  # requested for its environment only
    textual_widgets = pytest.importorskip("textual.widgets")
    textual = pytest.importorskip("composeui.textualcore.textualapplication")

    application = textual.TextualModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=example.connect,
    )
    main_view = application.main_view
    assert isinstance(main_view, example.ExampleMainView)
    main_view.case.form.folder.text = str(case)

    async def click_run() -> bool:
        # rendered in the event loop: on Python 3.9, a widget's lock takes the running one
        application.render(RendererType.TEXTUAL)
        textual_app = _drawn(main_view).app
        async with textual_app.run_test(size=(160, 50)) as pilot:
            buttons = textual_app.screen.query(textual_widgets.Button)
            button = next(b for b in buttons if str(b.label) == "Run…")
            await pilot.click(button)
            await pilot.pause()
            return main_view.selector.is_visible

    try:
        assert asyncio.run(click_run())
    finally:
        main_view.jobs.cancel()
        application.model.close()


def test_on_the_web_the_page_shows_the_case_and_its_run_button(home: Path) -> None:
    """The web serves the app's page, with the case's form and Run, in a session of its own."""
    del home  # requested for its environment only
    uvicorn = pytest.importorskip("uvicorn")
    web = pytest.importorskip("composeui.webcore.webapplication")

    application = web.WebModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=example.connect,
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = uvicorn.Config(
        application.create_starlette_app(), host="127.0.0.1", port=port, log_level="error"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + DEADLINE_S
        while not server.started:
            assert time.monotonic() < deadline, "the web server didn't start"
            time.sleep(0.01)
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=DEADLINE_S) as page:
            html = page.read().decode()
    finally:
        server.should_exit = True
        thread.join()

    assert "Case folder" in html
    assert "Run…" in html
