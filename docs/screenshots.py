"""Take the screenshots of the app layer's views, in the reference app, on each renderer.

The script first makes a study in the reference app, ``examples/app.py``, as a user would: it
fills in the case, clicks Run…, and chooses this computer, where the fake solver runs for real.
One run is retrieved, one failed and was tried again, one waits for the choice of its files,
one is partly retrieved, and one goes on. Then each scene opens the study in the app, shows a
page, a tab or a dialog, and its images go to ``docs/images/``, as ``<scene>-<renderer>.png``.

Qt renders offscreen and grabs its window, or its dialog. Textual exports its screen as an SVG,
and headless Chromium turns it into a PNG. Chromium also shows the web page. It needs every
extra, for the three renderers, the ``screenshots`` dependency group, and a Chromium: ``uv run
--group screenshots playwright install chromium`` once. Run ``make screenshots``, or ``make
screenshots SCENES="runs"`` for some of them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import platform
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional

import attrs

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "images"
#: the window's size on Qt and the page's on the web, in pixels
WINDOW = (1400, 860)
#: the terminal's size on Textual, in columns and rows
TERMINAL = (160, 48)
#: a dialog's size on Qt, in pixels
DIALOG = (760, 460)
RENDERERS = ("qt", "textual", "web")
#: how long a scene may take to read what it shows
DEADLINE_S = 60.0
#: the computer that the app runs on, the runs' holder: never this computer's own name
COMPUTER = "laptop"
#: the progress of a run that has ended
PERCENT = 100
MB = 1024 * 1024

# the app's folder, the machines' bookings and the study live in a folder of their own,
# never the user's
_HOME = Path(tempfile.mkdtemp(prefix="composeui-hpc-screenshots-"))
if sys.platform != "win32":  # Playwright's browsers, in the user's cache, found by HOME
    _CACHE = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_CACHE / "ms-playwright"))
os.environ["HOME"] = str(_HOME)
os.environ["COMPOSEUI_HPC_EXAMPLE_HOME"] = str(_HOME / "app")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# the providers name this computer after its host: the images show a name of the docs' own
platform.node = lambda: COMPUTER
sys.path.insert(0, str(ROOT))  # the reference app, from the clone

# imported once HOME is set: nothing of the user's is read
import uvicorn  # noqa: E402
from composeui.core.application import ModelApplication  # noqa: E402
from composeui.core.registry import RendererType  # noqa: E402
from composeui.core.services import running_services  # noqa: E402
from composeui.core.study import open_study, save_study  # noqa: E402
from composeui.core.view import MainView, View  # noqa: E402
from composeui.qtcore.qtapplication import QtModelApplication  # noqa: E402
from composeui.textualcore.textualapplication import TextualModelApplication  # noqa: E402
from composeui.webcore.webapplication import WebModelApplication  # noqa: E402
from playwright.sync_api import Page, sync_playwright  # noqa: E402
from qtpy.QtWidgets import QAbstractScrollArea, QApplication  # noqa: E402

import composeui_hpc as hpc  # noqa: E402
from composeui_hpc.testing import FakeSSH, fake_ssh  # noqa: E402
from examples import app as example  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from playwright.sync_api import Browser
    from starlette.applications import Starlette

    from composeui_hpc.app import RunRecord


#: the fake ``ssh``, which plays the cluster
_CLUSTER = FakeSSH(_HOME / "cluster")

# ---------------------------------------------------------------------------------------------
# The study: real runs of the fake solver, started from the app


@attrs.define
class Study:
    """The study file that the scenes open, its runs, and the machines they ran on."""

    file: Path
    case: Path
    cluster: hpc.Machine
    retrieved: str = ""
    failed: str = ""
    gone: str = ""
    choose: str = ""
    partly: str = ""
    going_on: str = ""

    def runs(self) -> list[str]:
        """Return the runs of the run table, in the order they started."""
        return [self.retrieved, self.failed, self.gone, self.choose, self.partly, self.going_on]

    def stop(self) -> None:
        """End the run that goes on: its session, killed."""
        if not self.going_on:
            return
        pid = _HOME / "app" / "workspace" / self.going_on / "pid"
        with contextlib.suppress(FileNotFoundError):
            # the session, not the group: the solver has a group of its own, as `timeout` does
            subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


def _new_case() -> Path:
    """Write the case's folder: a mesh and its materials."""
    case = _HOME / "studies" / "plate"
    _write(case / "mesh" / "plate.med", 12 * MB)
    _write(case / "mesh" / "refined.med", 30 * MB)
    _write(case / "materials.csv", 40_000)
    return case


def _cluster() -> hpc.Machine:
    """Return a cluster over SSH that no one answers at: the machines' list has it."""
    return hpc.Machine(
        name="cluster",
        kind=hpc.SSH(address="ada@cluster.example.org", cores=(0, 1, 2, 3, 4, 5, 6, 7)),
        workspace=PurePosixPath("/scratch/ada/composeui-hpc"),
        tmpdir=PurePosixPath("/scratch/ada/tmp"),
        environments=(
            hpc.Environment(
                name="stable",
                path=PurePosixPath("/opt/fake-solver/1.0"),
                setup=("module load openmpi/4.1", "export OMP_NUM_THREADS=1"),
            ),
            hpc.Environment(name="dev", path=PurePosixPath("/opt/fake-solver/dev")),
        ),
    )


class Driver:
    """The app of the study, as a user drives it: its form, its buttons and its dialogs."""

    def __init__(self, main_view: example.ExampleMainView, model: example.Model) -> None:
        """Drive the app of ``main_view``, wired to ``model``."""
        self.main_view, self.model = main_view, model
        app = main_view.app
        if app is None:
            msg = "The app isn't wired to its model"
            raise RuntimeError(msg)
        self.app = app

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)

    def record(self, run_id: str) -> RunRecord:
        """Return the run's record."""
        return self.model.runs.records.get(run_id)

    def transfer(self, run_id: str, *states: hpc.TransferState) -> None:
        """Wait until the run's last attempt is in one of the transfer states ``states``."""
        self.wait(lambda: self.record(run_id).transfer in states)

    def folder(self, run_id: str) -> Path:
        """Return the run's folder: the local machine is this computer."""
        return Path(self.record(run_id).attempt.folder.as_posix())

    def files(self, run_id: str) -> tuple[hpc.RemoteFile, ...]:
        """Return the run's files on the machine."""
        provider = self.app.jobs.provider("local")
        return provider.results(self.record(run_id).ref).files

    def fill(self, case: Optional[Path] = None, /, **settings: float) -> None:
        """Fill in the case in the sidebar: its folder, and the solver's settings."""
        form = self.main_view.case.form
        if case is not None:
            form.folder.text = str(case)
        for name, value in settings.items():
            getattr(form, name).value = value

    def choose_local(self) -> None:
        """Choose this computer in the machine selector."""
        selector = self.main_view.selector
        names = [machine.name for machine in self.app.machines()]
        selector.content.machines.selected_rows = [names.index("local")]
        selector.accept()

    def run(self, **settings: float) -> str:
        """Fill in the case, click Run…, accept each dialog, and return the run started."""
        self.fill(**settings)
        self.main_view.case.run.clicked.emit()
        self.choose_local()
        self.main_view.resources.accept()
        before = set(self.model.study.runs.ids())
        self.main_view.preview.accept()

        def new() -> list[str]:
            ids = [run_id for run_id in self.model.study.runs.ids() if run_id not in before]
            return [run_id for run_id in ids if self.record(run_id).execution is not None]

        self.wait(lambda: bool(new()))
        return new()[0]

    def select(self, run_id: str, tab: int) -> None:
        """Show the Runs page, select the run as a click does, and show its tab ``tab``."""
        self.main_view.pages.navigate(example.RunsPage.route)
        table = self.main_view.pages.runs.runs.table
        table.selected_ids = [run_id]
        table.selection_changed.emit([run_id])
        self.main_view.pages.runs.tabs.current_index = tab

    def close(self) -> None:
        """Close the app: its jobs are canceled, its runs go on."""
        self.main_view.jobs.cancel()
        self.model.close()


def _wait_for_choice(driver: Driver, study: Study) -> None:
    """Make two runs whose results wait for the choice of their files, then retrieve a part."""
    # their results are bigger than the machine's limit
    home = _HOME / "app"
    local = attrs.evolve(example.local_machine(home), retrieve_choose_mb=1)
    # every session's machines come from the app's checks
    example.CHECKS.machines = lambda: hpc.load_machines(home / "machines.json", local)
    for name in ("choose", "partly"):
        run_id = driver.run(steps=4, step_time=1.0)
        # the fields are written while the run goes on: its results are whole once it ends
        driver.wait((driver.folder(run_id) / "run" / "log").exists)
        _write(driver.folder(run_id) / "run" / "fields" / "displacement.vtu", 3 * MB)
        _write(driver.folder(run_id) / "run" / "fields" / "stress.vtu", 5 * MB)
        setattr(study, name, run_id)
        driver.transfer(run_id, hpc.TransferState.waiting_for_choice)
    # Retrieve…, with the fields left out
    driver.select(study.partly, 0)
    driver.main_view.pages.runs.runs.buttons.retrieve.clicked.emit()
    choice = driver.main_view.choice
    driver.wait(lambda: not choice.reading.is_running)
    rows = choice.content.files.records
    for row, file in enumerate(rows):
        if file.name.startswith("fields/"):
            choice.content.files.edit_cell(row, 0, "False")
    choice.accept()
    driver.transfer(study.partly, hpc.TransferState.retrieved)
    example.CHECKS.machines = example.machines


def make_study() -> Study:
    """Run the fake solver from the app until each run is in its scene's state, then save."""
    home = _HOME / "app"
    (home / "workspace").mkdir(parents=True, mode=0o700)  # private, as Test connection asks
    cluster = _cluster()
    hpc.save_machines(home / "machines.json", example.local_machine(home), [cluster])
    study = Study(_HOME / f"plate{example.ExampleMainView.extension}", _new_case(), cluster)
    example.CHECKS.every = 0.2  # the solver's runs are short: their ends come soon
    application = ModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=example.connect,
    )
    # saved with the study: each scene's app has it as the study opens
    _quiet(application.main_view)
    driver = Driver(application.main_view, application.model)
    driver.fill(study.case)
    study.retrieved = driver.run(steps=4, step_time=0.1)
    driver.transfer(study.retrieved, hpc.TransferState.retrieved)
    study.failed = driver.run(steps=2, step_time=0.1, exit_code=3)
    driver.transfer(study.failed, hpc.TransferState.retrieved)
    # Retry… under its attempts, with a time limit: it fails again, as its case does
    driver.select(study.failed, 0)
    driver.main_view.pages.runs.tabs.attempts.attempts.buttons.retry.clicked.emit()
    driver.main_view.resources.content.time_limit.value = 3600
    driver.main_view.resources.accept()
    driver.wait(lambda: driver.record(study.failed).attempt.number > 1)
    driver.transfer(study.failed, hpc.TransferState.retrieved)
    # a run removed from the machine after its retrieval, whose log's copy is gone too
    study.gone = driver.run(steps=1, step_time=0.1, exit_code=0)
    driver.transfer(study.gone, hpc.TransferState.retrieved)
    driver.wait(lambda: driver.record(study.gone).removed_after_retrieval)
    (driver.app.jobs.results_folder(driver.record(study.gone)) / "log").unlink()
    _wait_for_choice(driver, study)
    study.going_on = driver.run(steps=3600, step_time=1.0)
    driver.wait(
        lambda: (
            (execution := driver.record(study.going_on).execution) is not None
            and execution.execution is hpc.ExecutionState.running
        )
    )
    # Copy… in its files, while it goes on
    copies: list[Path] = []
    copy = driver.app.jobs.copy(study.going_on, driver.files(study.going_on))
    if copy is None:
        msg = "The copy didn't start"
        raise RuntimeError(msg)
    copy.finished.connect(copies.append)
    driver.wait(lambda: bool(copies))
    driver.fill(steps=8, step_time=0.5)  # the case as the user left it
    save_study(driver.main_view, driver.model, study.file)
    driver.main_view.jobs.cancel()
    driver.main_view.jobs.wait(DEADLINE_S)  # the jobs end before their records close
    driver.close()
    example.CHECKS.every = 5.0
    return study


# ---------------------------------------------------------------------------------------------
# The scenes


@attrs.frozen
class Scene:
    """The app's window, set up on the study once it is open, and captured once ``ready``."""

    name: str
    prepare: Callable[[Driver, Study], None]
    #: the page shown, by its route: the web opens it by its address
    route: str = example.RunsPage.route
    ready: Callable[[example.ExampleMainView], bool] = lambda _main_view: True
    #: the dialog that is the scene's image on Qt, in place of the window
    dialog: Optional[Callable[[example.ExampleMainView], View]] = None
    #: the dialog's size on Qt, in pixels
    size: tuple[int, int] = DIALOG


def _runs(driver: Driver, study: Study) -> None:
    driver.select(study.going_on, 2)


def _log(driver: Driver, study: Study) -> None:
    # the first of its two attempts, as its "Log…" shows it
    driver.select(study.failed, 1)
    table = driver.main_view.pages.runs.tabs.attempts.attempts.table
    table.log_clicked.emit(table.records[0].name)


def _progress(driver: Driver, study: Study) -> None:
    # not the run that goes on: its residual falls too low for a readable axis
    driver.select(study.retrieved, 3)


def _log_gone(driver: Driver, study: Study) -> None:
    driver.select(study.gone, 2)


def _details(driver: Driver, study: Study) -> None:
    driver.select(study.failed, 0)


def _attempts(driver: Driver, study: Study) -> None:
    driver.select(study.failed, 1)


def _files(driver: Driver, study: Study) -> None:
    driver.select(study.partly, 4)
    _tick(driver, "fields/displacement.vtu", "fields/stress.vtu")


def _copies(driver: Driver, study: Study) -> None:
    driver.select(study.going_on, 4)
    _tick(driver, "log")


def _tick(driver: Driver, *names: str) -> None:
    """Tick files of the run selected, once its read that goes on ends."""
    files = driver.main_view.pages.runs.tabs.files.files

    def tick(_results: object) -> None:
        for row, record in enumerate(files.files.records):
            if record.name in names:
                files.files.edit_cell(row, 0, "True")

    files.reading.finished.connect(tick)


def _send(driver: Driver, study: Study) -> None:
    # Run… on the cluster: its limit asks before a big send. Its address answers no one, so
    # the confirmation is opened as the app opens it
    driver.fill(study.case, steps=8)
    driver.main_view.case.run.clicked.emit()
    driver.main_view.selector.reject()
    request = driver.record(study.retrieved).run.request
    request = attrs.evolve(request, machine="cluster", environment="stable")
    driver.main_view.send.confirm(request, driver.app.jobs.inputs(request))
    driver.main_view.send.content.files.edit_cell(0, 0, "False")


def _choice(driver: Driver, study: Study) -> None:
    driver.select(study.choose, 0)
    driver.main_view.pages.runs.runs.buttons.retrieve.clicked.emit()


def _selector(driver: Driver, study: Study) -> None:
    driver.fill(study.case)
    driver.main_view.case.run.clicked.emit()
    # the versions that Test connection would read; the app was tested with 1.* only. The
    # cluster's name isn't found: it can't be chosen
    local = next(machine for machine in driver.app.machines() if machine.name == "local")
    folder = local.environments[0].path
    local = attrs.evolve(
        local,
        environments=(
            hpc.Environment(name="stable", path=folder, version="fake solver 1.0"),
            hpc.Environment(name="dev", path=folder, version="fake solver 2.0-beta"),
            hpc.Environment(name="old", path=folder),
        ),
    )
    driver.main_view.selector.choose([local, study.cluster], example.TESTED)


def _resources(driver: Driver, study: Study) -> None:
    # Retry… on the failed run: the user gives it more memory
    driver.select(study.failed, 0)
    driver.main_view.pages.runs.tabs.attempts.attempts.buttons.retry.clicked.emit()
    driver.main_view.resources.content.memory.value = 8192


def _preview(driver: Driver, study: Study) -> None:
    driver.fill(study.case, steps=8)
    driver.main_view.case.run.clicked.emit()
    driver.choose_local()
    driver.main_view.resources.content.threads.value = 2
    driver.main_view.resources.content.time_limit.value = 3600
    driver.main_view.resources.accept()


def _machines(driver: Driver, study: Study) -> None:
    del study
    driver.main_view.pages.navigate(example.MachinesPage.route)
    screen = driver.app.machines_screen
    screen.machines.selected_ids = ["local"]
    screen.machines.selection_changed.emit(["local"])


def _connection(driver: Driver, study: Study) -> None:
    _machines(driver, study)
    local = next(machine for machine in driver.app.machines() if machine.name == "local")
    driver.app.test(local)


def _login(driver: Driver, study: Study) -> None:
    """Test the cluster, which asks for a password here, and click "Log in…"."""
    _machines(driver, study)
    connection = driver.main_view.pages.machines.machines.connection
    connection.can_log_in = True  # also for the web's image: an app on its user's computer
    _CLUSTER.work()
    _CLUSTER.require_login(password="secret")  # noqa: S106 (the fake's)
    # as a user does, once the test has failed: its button shows then
    connection.task.finished.connect(lambda _outcome: connection.login.log_in.clicked.emit())
    driver.app.test(study.cluster)


def _machine_dialog(driver: Driver, study: Study) -> None:
    _machines(driver, study)
    # the dialog of Edit, on the cluster: no machine answers at its address, so its runs
    # aren't read
    names = [machine.name for machine in driver.app.machines()]
    driver.app.machines_screen.editor.edit(study.cluster, names, ())


def _machine_environments(driver: Driver, study: Study) -> None:
    _machine_dialog(driver, study)
    driver.app.machines_screen.editor.form.tabs.current_index = 1


def _files_read(v: example.ExampleMainView) -> bool:
    return not v.pages.runs.tabs.files.files.reading.is_running


def _machines_read(v: example.ExampleMainView) -> bool:
    screen = v.pages.machines.machines
    return not screen.reading.is_running and not screen.sizing.is_running


MACHINES = example.MachinesPage.route


def scenes() -> list[Scene]:
    """Return the scenes, in the order of the user guide."""
    return [
        Scene("runs", _runs, ready=lambda v: "step 8/" in v.pages.runs.tabs.log.log.console.text),
        Scene("run-log", _log, ready=lambda v: "done" in v.pages.runs.tabs.log.log.console.text),
        Scene("log-gone", _log_gone, ready=lambda v: v.pages.runs.tabs.log.log.notice.is_visible),
        Scene(
            "progress",
            _progress,
            ready=lambda v: v.pages.runs.tabs.progress.progress.bar.value == PERCENT,
        ),
        Scene("send-dialog", _send, dialog=lambda v: v.send),
        Scene(
            "retrieve-dialog",
            _choice,
            ready=lambda v: not v.choice.reading.is_running,
            dialog=lambda v: v.choice,
        ),
        Scene("run-details", _details),
        Scene("run-attempts", _attempts),
        Scene(
            "machine-selector",
            _selector,
            ready=lambda v: not v.selector.checking.is_running,
            dialog=lambda v: v.selector,
        ),
        Scene("submission-preview", _preview, dialog=lambda v: v.preview),
        Scene("resources-dialog", _resources, dialog=lambda v: v.resources),
        Scene("remote-files", _files, ready=_files_read),
        Scene("copies", _copies, ready=_files_read),
        Scene("machines", _machines, MACHINES, _machines_read),
        Scene(
            "test-connection",
            _connection,
            MACHINES,
            lambda v: (
                _machines_read(v) and not v.pages.machines.machines.connection.task.is_running
            ),
        ),
        Scene(
            "login-dialog",
            _login,
            MACHINES,
            lambda v: _machines_read(v) and v.pages.machines.machines.connection.answer.is_visible,
            dialog=lambda v: v.pages.machines.machines.connection.answer,
            size=(480, 130),
        ),
        Scene(
            "machine-dialog",
            _machine_dialog,
            MACHINES,
            _machines_read,
            dialog=lambda v: v.pages.machines.machines.editor,
        ),
        Scene(
            "machine-environments",
            _machine_environments,
            MACHINES,
            _machines_read,
            dialog=lambda v: v.pages.machines.machines.editor,
        ),
    ]


def _opened(main_view: Any, model: Any, scene: Scene, study: Study) -> Driver:  # noqa: ANN401 (the app's views and model, as a renderer's app types them)
    """Open the study in the app, then set the scene up."""
    _CLUSTER.work()
    _CLUSTER.fail("name_not_found")  # except in the scene of the login
    driver = Driver(main_view, model)
    open_study(driver.main_view, driver.model, study.file)
    scene.prepare(driver, study)
    return driver


# ---------------------------------------------------------------------------------------------
# The renderers


# the renderer's own object is the backend's: a Qt widget, or Textual's app
def _renderer(view: View) -> Any:  # noqa: ANN401 (each backend's renderer, untyped here)
    """Return the view's renderer, as the renderer that drew it: its widget or its app."""
    return view.renderer


def _quiet(main_view: MainView) -> None:
    # a status bar message stays: no timer thread clearing it while the image is taken
    main_view.status_bar.timeout = 0


def _wait_until(ready: Callable[[], bool], step: Callable[[], None]) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not ready():
        if time.monotonic() > deadline:
            msg = f"The scene wasn't ready after {DEADLINE_S} s"
            raise TimeoutError(msg)
        step()


#: how many times the image grows by what still scrolls: a taller view can lay out anew
_GROWTHS = 5


#: a log and a script scroll by design, at the height that their window gives them
_TEXT_BOXES = ("QConsoleBox", "ComposeConsoleBox", "QTextEditorBox", "ComposeTextEditorBox")


def _in_text(widget: Any, parent: str) -> bool:  # noqa: ANN401 (a widget of either toolkit)
    """Return whether ``widget`` is a log or a script, or in one, by its ``parent`` attribute."""
    while widget is not None:
        if type(widget).__name__ in _TEXT_BOXES:
            return True
        widget = getattr(widget, parent)
        widget = widget() if callable(widget) else widget
    return False


def _qt_unscroll(target: Any, step: Callable[[], None]) -> None:  # noqa: ANN401 (a Qt widget)
    """Make ``target`` taller by what its scroll areas hide, other than a log or a script."""
    for _ in range(_GROWTHS):
        hidden = max(
            (
                area.verticalScrollBar().maximum()
                for area in target.findChildren(QAbstractScrollArea)
                if area.isVisible() and not _in_text(area, "parentWidget")
            ),
            default=0,
        )
        if hidden == 0:
            return
        target.resize(target.width(), target.height() + hidden)
        for _ in range(10):
            step()


def qt_screenshot(scene: Scene, study: Study, path: Path) -> None:
    """Render ``scene`` on Qt, offscreen, and save its window, or its dialog."""
    qt_app = QApplication.instance() or QApplication(sys.argv[:1])
    app = QtModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=example.connect,
    )
    main_view = app.main_view
    _quiet(main_view)
    app.render(RendererType.QT)
    window = _renderer(main_view).qt_object
    window.resize(*WINDOW)
    window.show()
    driver = _opened(main_view, app.model, scene, study)

    def step() -> None:
        qt_app.processEvents()
        time.sleep(0.05)

    _wait_until(lambda: scene.ready(driver.main_view), step)
    for _ in range(10):  # the layouts settle
        step()
    target = window
    if scene.dialog is not None:
        # a dialog opens at its smallest: the size of the web's, to show its rows
        target = _renderer(scene.dialog(driver.main_view)).qt_object
        # sized once shown: Qt sizes a dialog to its content as it shows it
        for _ in range(10):
            step()
        target.resize(scene.size[0], max(scene.size[1], target.height()))
        for _ in range(10):
            step()
    _qt_unscroll(target, step)
    try:
        if not target.grab().save(str(path)):
            msg = f"Could not save {path}"
            raise OSError(msg)
    finally:
        driver.close()  # its jobs first: none answers a window gone
        if target is not window:
            target.close()
        window.close()


async def _textual_unscroll(textual_app: Any, pilot: Any) -> None:  # noqa: ANN401 (Textual's)
    """Make the terminal taller by the rows that the dialog's scrolling views hide."""
    rows = TERMINAL[1]
    for _ in range(_GROWTHS):
        screen = textual_app.screen
        hidden = max(
            (
                int(widget.max_scroll_y)
                for widget in (screen, *screen.query("*"))
                if widget.show_vertical_scrollbar
                and not _in_text(widget, "parent")
                and all(node.display for node in widget.ancestors_with_self)
            ),
            default=0,
        )
        if hidden == 0:
            return
        rows += hidden
        await pilot.resize_terminal(TERMINAL[0], rows)
        await pilot.pause(0.3)


@attrs.frozen
class TextualShot:
    """Textual's screen as an SVG, and the dialog's box in it, in cells, if one is open."""

    svg: str
    #: column, row, width and height
    box: Optional[tuple[int, int, int, int]]


def textual_svg(scene: Scene, study: Study) -> TextualShot:
    """Render ``scene`` on Textual, and return its screen as an SVG."""
    app = TextualModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=example.connect,
    )
    main_view = app.main_view
    _quiet(main_view)
    drivers: list[Driver] = []

    async def export() -> TextualShot:
        # rendered in the event loop: on Python 3.9, a widget's lock takes the running one
        app.render(RendererType.TEXTUAL)
        textual_app = _renderer(main_view).app
        async with textual_app.run_test(size=TERMINAL) as pilot:
            textual_app.theme = "textual-light"
            drivers.append(_opened(main_view, app.model, scene, study))
            deadline = time.monotonic() + DEADLINE_S
            while not scene.ready(drivers[0].main_view):
                if time.monotonic() > deadline:
                    msg = f"{scene.name} wasn't ready after {DEADLINE_S} s"
                    raise TimeoutError(msg)
                await pilot.pause(0.05)
            await pilot.pause(0.5)
            if scene.dialog is not None:  # a page's tables grow with the terminal
                await _textual_unscroll(textual_app, pilot)
            for widget in textual_app.screen.query("*"):
                if widget.is_scrollable:
                    widget.scroll_home(animate=False)
            await pilot.pause(0.2)
            box = None
            if scene.dialog is not None:
                # the modal screen's first widget is the dialog's frame
                frame = textual_app.screen.children[0]
                # inside the frame's border: its color, 80% opaque, shows the screen under it
                region = frame.region.shrink(frame.styles.border.spacing)
                box = (region.x, region.y, region.width, region.height)
            return TextualShot(str(textual_app.export_screenshot()), box)

    try:
        return asyncio.run(export())
    finally:
        for driver in drivers:
            driver.close()


# where Rich's ``export_svg`` draws a cell: its size, and the terminal's corner in the SVG
_CELL_WIDTH = 20 * 0.61
_CELL_HEIGHT = 20 * 1.22
_TERMINAL_X = 1 + 8
_TERMINAL_Y = 1 + 40


def svg_to_png(browser: Browser, shot: TextualShot, path: Path) -> None:
    """Draw Textual's screen in Chromium, and save it, or only its dialog, as a PNG."""
    page = browser.new_page()
    page.set_content(f'<body style="margin:0;background:#fff">{shot.svg}</body>')
    page.wait_for_timeout(300)
    svg = page.locator("svg").first
    if shot.box is None:
        svg.screenshot(path=str(path))
    else:
        bounds = svg.bounding_box()
        if bounds is None:
            msg = "Textual's screen isn't drawn"
            raise RuntimeError(msg)
        # the SVG drawn as wide as the page: its units are scaled
        width = page.evaluate("document.querySelector('svg').viewBox.baseVal.width")
        scale = bounds["width"] / width
        column, row, columns, rows = shot.box
        page.screenshot(
            path=str(path),
            full_page=True,
            clip={
                "x": bounds["x"] + (_TERMINAL_X + column * _CELL_WIDTH) * scale,
                "y": bounds["y"] + (_TERMINAL_Y + row * _CELL_HEIGHT) * scale,
                "width": columns * _CELL_WIDTH * scale,
                "height": rows * _CELL_HEIGHT * scale,
            },
        )
    page.close()


def _web_app(scene: Scene, study: Study, shown: list[Driver]) -> Starlette:
    def setup(main_view: example.ExampleMainView, model: example.Model) -> None:
        _quiet(main_view)
        example.connect(main_view, model)
        shown.append(_opened(main_view, model, scene, study))

    return WebModelApplication(
        build_main_view=example.ExampleMainView,
        build_model=example.Model,
        setup_model=setup,
    ).create_starlette_app()


@contextlib.contextmanager
def _serve(app: Starlette) -> Iterator[str]:
    """Serve ``app`` on a free local port while the block runs; yield its base URL."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join()


# the rows that the open dialog's scrolling boxes hide, the tallest of them
_DIALOG_HIDDEN = """() => Math.max(0, ...Array.from(
    document.querySelectorAll("dialog[open], dialog[open] *"),
    (box) => box.scrollHeight - box.clientHeight,
))"""


# the open dialog alone, on a transparent page: its round corners show the page of the docs
_DIALOG_ALONE = """
html, body, dialog[open], dialog[open]::backdrop { background: transparent !important; }
body * { visibility: hidden; }
dialog[open], dialog[open] * { visibility: visible; }
dialog[open] > .modal-box { box-shadow: none !important; }
"""


def _web_unscroll(page: Page) -> None:
    """Make the page taller by what the open dialog scrolls, until it shows whole."""
    height = WINDOW[1]
    for _ in range(_GROWTHS):
        hidden = int(page.evaluate(_DIALOG_HIDDEN))
        if hidden <= 0:
            return
        height += hidden
        page.set_viewport_size({"width": WINDOW[0], "height": height})
        page.wait_for_timeout(300)


def web_screenshot(browser: Browser, scene: Scene, study: Study, path: Path) -> None:
    """Show ``scene``'s page in Chromium, and save it once the scene is ready."""
    shown: list[Driver] = []
    with _serve(_web_app(scene, study, shown)) as url:
        context = browser.new_context(
            viewport={"width": WINDOW[0], "height": WINDOW[1]},
            color_scheme="light",
            # the app's policy refuses a <style> element: the dialog alone needs one
            bypass_csp=scene.dialog is not None,
        )
        page = context.new_page()
        page.goto(f"{url}/{scene.route}")
        page.wait_for_load_state("load")  # a stream keeps the network busy
        _wait_until(
            lambda: bool(shown) and scene.ready(shown[0].main_view),
            lambda: page.wait_for_timeout(50),
        )
        page.wait_for_timeout(1000)  # the page draws what the session sent
        if scene.dialog is None:
            # the page's own height: what the bottom bar, fixed to the window, would cover
            page.set_viewport_size({"width": WINDOW[0], "height": 100})
            height = max(WINDOW[1], page.evaluate("document.documentElement.scrollHeight"))
            page.set_viewport_size({"width": WINDOW[0], "height": height})
            page.wait_for_timeout(500)
            page.screenshot(path=str(path))
        else:
            _web_unscroll(page)
            # the dialog alone, without the page under it
            page.add_style_tag(content=_DIALOG_ALONE)
            page.wait_for_timeout(300)
            page.locator("dialog[open] > .modal-box").last.screenshot(
                path=str(path), omit_background=True
            )
        context.close()
        for driver in shown:
            driver.close()


def capture(chosen: Sequence[Scene], study: Study, renderer: Optional[str]) -> None:
    """Capture each scene on each renderer, or on ``renderer`` alone."""
    # Qt and Textual first: Playwright's sync API keeps an event loop running, which
    # Textual's own can't run beside
    shots: dict[Path, TextualShot] = {}
    for scene in chosen:
        if renderer in (None, "qt"):
            path = IMAGES / f"{scene.name}-qt.png"
            qt_screenshot(scene, study, path)
            print(path.relative_to(ROOT))  # noqa: T201 (the command's output)
        if renderer in (None, "textual"):
            shots[IMAGES / f"{scene.name}-textual.png"] = textual_svg(scene, study)
    if renderer == "qt":
        return
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        for path, shot in shots.items():
            svg_to_png(browser, shot, path)
            print(path.relative_to(ROOT))  # noqa: T201 (the command's output)
        for scene in chosen:
            if renderer in (None, "web"):
                path = IMAGES / f"{scene.name}-web.png"
                web_screenshot(browser, scene, study, path)
                print(path.relative_to(ROOT))  # noqa: T201 (the command's output)
        browser.close()


def main() -> None:
    """Make the study, then capture the scenes named, or all of them."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("names", nargs="*", help="the scenes to capture; all by default")
    parser.add_argument("--renderer", choices=RENDERERS, help="capture on this renderer only")
    args = parser.parse_args()
    available = scenes()
    names = set(args.names)
    unknown = names.difference(scene.name for scene in available)
    if unknown:
        parser.error(f"unknown scenes: {', '.join(sorted(unknown))}")
    chosen = [scene for scene in available if not names or scene.name in names]
    IMAGES.mkdir(parents=True, exist_ok=True)
    # the apps of the scenes are built without run(): the block runs the check of their runs
    with fake_ssh(_CLUSTER.folder), running_services(example.CHECKS.service):
        _CLUSTER.fail("name_not_found")
        study = make_study()
        try:
            capture(chosen, study, args.renderer)
        finally:
            study.stop()


if __name__ == "__main__":
    main()
