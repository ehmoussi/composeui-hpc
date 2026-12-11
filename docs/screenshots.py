"""Take the screenshots of the app layer's views, on each of ComposeUI's renderers.

The script first makes a study, as a user would: it runs the fake solver of ``examples/`` for
real on this computer, through ``RunJobs``. One run is retrieved, one waits for the user's
choice, one is partly retrieved, one failed, and one goes on. Then each scene shows the views
on these runs, and its images go to ``docs/images/``, as ``<scene>-<renderer>.png``.

Qt renders offscreen and grabs its window, or its dialog. Textual exports its screen as an SVG,
and headless Chromium turns it into a PNG. Chromium also shows the web page. It needs the
``screenshots`` dependency group and a Chromium: ``uv run --group screenshots playwright
install chromium`` once. Run ``make screenshots``, or ``make screenshots SCENES="runs"`` for
some of them.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional, TypeVar

import attrs
from attrs import Factory
from typing_extensions import override

ROOT = Path(__file__).resolve().parent.parent
IMAGES = ROOT / "docs" / "images"
SOLVER = ROOT / "examples" / "solver.py"
#: the window's size on Qt and the page's on the web, in pixels
WINDOW = (1200, 800)
#: the terminal's size on Textual, in columns and rows
TERMINAL = (120, 40)
#: a dialog's size on Qt, in pixels
DIALOG = (760, 460)
RENDERERS = ("qt", "textual", "web")
#: how long a scene may take to read what it shows
DEADLINE_S = 60.0
#: the file in a run folder that lets the run that goes on end
GATE = "release"
#: the computer that the app runs on: the runs' holder
COMPUTER = "laptop"
MB = 1024 * 1024
T = TypeVar("T")

# the machines' bookings and the study live in a folder of their own, never the user's
_HOME = Path(tempfile.mkdtemp(prefix="composeui-hpc-screenshots-"))
if sys.platform != "win32":  # Playwright's browsers, in the user's cache, found by HOME
    _CACHE = Path.home() / ("Library/Caches" if sys.platform == "darwin" else ".cache")
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_CACHE / "ms-playwright"))
os.environ["HOME"] = str(_HOME)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

# imported once HOME is set: nothing of the user's is read
import uvicorn  # noqa: E402
from composeui.core.registry import RendererType  # noqa: E402
from composeui.core.sqlitemodel import DatabaseModel, shared  # noqa: E402
from composeui.core.view import MainView, View, define_view  # noqa: E402
from composeui.qtcore.qtapplication import QtApplication  # noqa: E402
from composeui.textualcore.textualapplication import TextualApplication  # noqa: E402
from composeui.webcore.webapplication import WebApplication  # noqa: E402
from playwright.sync_api import Page, sync_playwright  # noqa: E402
from qtpy.QtWidgets import QAbstractScrollArea, QApplication  # noqa: E402

from composeui_hpc.app import RunJobs, RunRecords  # noqa: E402
from composeui_hpc.app.views import (  # noqa: E402
    MachineSelector,
    MachinesScreen,
    RemoteFiles,
    ResourcesDialog,
    RetrieveDialog,
    RunDetails,
    RunLog,
    RunTable,
    SendDialog,
    SubmissionPreview,
    TestConnection,
)
from composeui_hpc.runner.machines import load_machines, save_machines  # noqa: E402
from composeui_hpc.runner.model import (  # noqa: E402
    ALL_CORES,
    SSH,
    Command,
    Environment,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
    TransferState,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from playwright.sync_api import Browser
    from starlette.applications import Starlette

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.hooks import ExtraCheck
    from composeui_hpc.runner.transfers import RemoteFile


# ---------------------------------------------------------------------------------------------
# The study: real runs of the fake solver


class Hooks:
    """The example's hooks: the fake solver's version, and no check of the app's own."""

    def version_probe(self, environment: Environment) -> Optional[Command]:
        """Return the fake solver's ``--version``."""
        del environment
        return Command(sys.executable, (str(SOLVER), "--version"))

    def extra_checks(self, machine: Machine) -> Sequence[ExtraCheck]:
        """Return no check."""
        del machine
        return ()


class Records(DatabaseModel):
    """The app's run records, in the study's folder."""

    runs = shared(RunRecords, location=_HOME / "runs.sqlite")


@attrs.define
class Study:
    """The runs of the scenes, made once, and the machines they ran on."""

    model: Records
    local: Machine
    machines_path: Path
    case: Path
    retrieved: str = ""
    choose: str = ""
    partly: str = ""
    failed: str = ""
    going_on: str = ""
    gone: str = ""

    @property
    def records(self) -> RunRecordTable:
        """Return the run records; the model that holds them stays open with the study."""
        return self.model.runs.records

    def machines(self) -> tuple[Machine, ...]:
        """Return the machines as ``machines.json`` has them, after the local one."""
        return load_machines(self.machines_path, self.local)

    def jobs(self, main_view: MainView, every: float = 30.0) -> RunJobs:
        """Return the ``RunJobs`` of a scene's main view, on this study's records."""
        return RunJobs(
            main_view,
            self.records,
            lambda: [self.local],
            lambda _run_id: None,
            computer=COMPUTER,
            every=every,
            always_retrieve=("*.json",),
        )

    def request(self, *solver_args: str) -> RunRequest:
        """Return a request of the fake solver, on the case's inputs."""
        return RunRequest(
            machine="local",
            environment="dev",
            command=Command(sys.executable, (str(SOLVER), *solver_args)),
            input_folder=LocalPath(str(self.case)),
            resources=Resources(threads=2),
        )

    def folder(self, run_id: str) -> Path:
        """Return the run's folder: the local machine is this computer."""
        return Path(self.records.get(run_id).attempt.folder.as_posix())

    def release(self) -> None:
        """Let the run that goes on end."""
        if self.going_on:
            (self.folder(self.going_on) / GATE).touch()


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))


def _fields(folder: Path) -> None:
    """Write the fields that a solver writes beside its log, in the run's working folder."""
    _write(folder / "run" / "fields" / "displacement.vtu", 3 * MB)
    _write(folder / "run" / "fields" / "stress.vtu", 5 * MB)


def _new_study() -> Study:
    """Write the machines and the study's input folder; no run yet."""
    local = Machine(
        name="local",
        kind=Local(cores=ALL_CORES),
        workspace=PurePosixPath((_HOME / "workspace").as_posix()),
        tmpdir=PurePosixPath(_HOME.as_posix()),
        environments=(Environment(name="dev", path=PurePosixPath(_HOME.as_posix())),),
        remove_after_retrieval=False,
    )
    (_HOME / "workspace").mkdir(mode=0o700)  # private, as Test connection asks
    cluster = Machine(
        name="cluster",
        kind=SSH(address="ada@cluster.example.org", cores=(0, 1, 2, 3, 4, 5, 6, 7)),
        workspace=PurePosixPath("/scratch/ada/composeui-hpc"),
        tmpdir=PurePosixPath("/scratch/ada/tmp"),
        environments=(
            Environment(
                name="stable",
                path=PurePosixPath("/opt/solver/2.4"),
                setup=("module load openmpi/4.1", "export OMP_NUM_THREADS=1"),
            ),
            Environment(name="dev", path=PurePosixPath("/opt/solver/dev")),
        ),
    )
    machines_path = _HOME / "config" / "machines.json"
    machines_path.parent.mkdir()
    save_machines(machines_path, local, [cluster])
    case = _HOME / "studies" / "plate"
    case.mkdir(parents=True)
    (case / "case.json").write_text('{"steps": 4}\n')
    _write(case / "mesh" / "plate.med", 12 * MB)
    _write(case / "mesh" / "refined.med", 30 * MB)
    _write(case / "materials.csv", 40_000)
    return Study(Records(), local, machines_path, case)


def _needed(value: Optional[T], what: str) -> T:
    if value is None:
        msg = f"The study couldn't be made: {what}"
        raise RuntimeError(msg)
    return value


def make_study() -> Study:
    """Run the fake solver on this computer until each run is in its scene's state."""
    study = _new_study()
    main_view = MainView()
    jobs = study.jobs(main_view, every=0.2)

    def wait(until: Callable[[], bool]) -> None:
        main_view.jobs.wait(DEADLINE_S, until=until)

    def run(*solver_args: str) -> str:
        request = study.request(*solver_args)
        if not jobs.run(request, jobs.inputs(request)):
            msg = "Another start goes on"
            raise RuntimeError(msg)
        wait(lambda: not jobs.starting.is_running)
        if jobs.starting.error is not None:
            raise jobs.starting.error
        return _needed(jobs.starting.result, "a run has no ID")

    def transfer(run_id: str, *states: TransferState) -> None:
        wait(lambda: study.records.get(run_id).transfer in states)

    def files(run_id: str) -> tuple[RemoteFile, ...]:
        return jobs.provider("local").results(study.records.get(run_id).ref).files

    study.retrieved = run("--steps", "4")
    transfer(study.retrieved, TransferState.retrieved)
    study.failed = run("--steps", "2", "--exit-code", "3")
    transfer(study.failed, TransferState.retrieved)
    # tried again with a time limit: it fails again, as its command does
    _retry(study, main_view, jobs, study.failed, Resources(threads=2, time_limit_s=3600))
    transfer(study.failed, TransferState.retrieved)
    # a run removed from the machine, whose log's copy is gone from this computer too
    study.gone = run("--steps", "1")
    transfer(study.gone, TransferState.retrieved)
    shutil.rmtree(study.folder(study.gone))
    (jobs.results_folder(study.records.get(study.gone)) / "log").unlink()
    # the next runs' results are bigger than the machine's limit: they wait for the choice
    study.local = attrs.evolve(study.local, retrieve_choose_mb=1)
    for name in ("choose", "partly"):
        # the fields are written while the run goes on: its results are whole once it ends
        run_id = run("--steps", "4", "--wait-for", f"../{GATE}")
        wait((study.folder(run_id) / "run" / "log").exists)
        _fields(study.folder(run_id))
        (study.folder(run_id) / GATE).touch()
        setattr(study, name, run_id)
        transfer(run_id, TransferState.waiting_for_choice)
    small = [file for file in files(study.partly) if not str(file.name).startswith("fields/")]
    _needed(
        jobs.retrieve(study.records.get(study.partly).attempt, small), "the retrieval didn't start"
    )
    transfer(study.partly, TransferState.retrieved)
    study.going_on = run("--steps", "50", "--wait-for", f"../{GATE}")
    wait(lambda: _execution(study, study.going_on) is ExecutionState.running)
    copies: list[Path] = []
    copy = _needed(jobs.copy(study.going_on, files(study.going_on)), "the copy didn't start")
    copy.finished.connect(copies.append)
    wait(lambda: bool(copies))
    for task in jobs.checks.values():
        task.cancel()
    main_view.jobs.wait(DEADLINE_S)
    return study


def _retry(
    study: Study, main_view: MainView, jobs: RunJobs, run_id: str, resources: Resources
) -> None:
    """Start the run's next attempt with ``resources``, and wait for its start."""
    request = study.records.get(run_id).run.request
    if not jobs.retry(run_id, resources, jobs.inputs(request)):
        msg = "Another retry goes on"
        raise RuntimeError(msg)
    main_view.jobs.wait(DEADLINE_S, until=lambda: not jobs.retrying.is_running)
    if jobs.retrying.error is not None:
        raise jobs.retrying.error


def _execution(study: Study, run_id: str) -> Optional[ExecutionState]:
    execution = study.records.get(run_id).execution
    return None if execution is None else execution.execution


# ---------------------------------------------------------------------------------------------
# The scenes


@define_view
class RunsView(MainView):
    """The runs of the study, and the log of the run that goes on."""

    runs: RunTable = Factory(RunTable)
    log: RunLog = Factory(RunLog)


@define_view
class FilesView(MainView):
    """The files of a run on its machine."""

    files: RemoteFiles = Factory(RemoteFiles)


@define_view
class SendView(MainView):
    """The confirmation before a big send."""

    runs: RunTable = Factory(RunTable)
    send: SendDialog = Factory(SendDialog)


@define_view
class ChoiceView(MainView):
    """The choice of the results to retrieve."""

    runs: RunTable = Factory(RunTable)
    choice: RetrieveDialog = Factory(RetrieveDialog)


@define_view
class DetailsView(MainView):
    """The runs of the study, and the details of the run selected."""

    runs: RunTable = Factory(RunTable)
    details: RunDetails = Factory(RunDetails)


@define_view
class BeforeRunView(MainView):
    """The choice of a machine, and the preview of a request, before a run."""

    runs: RunTable = Factory(RunTable)
    selector: MachineSelector = Factory(MachineSelector)
    preview: SubmissionPreview = Factory(SubmissionPreview)
    resources: ResourcesDialog = Factory(ResourcesDialog)


@define_view
class MachinesView(MainView):
    """The Machines screen, and Test connection."""

    machines: MachinesScreen = Factory(MachinesScreen)
    connection: TestConnection = Factory(TestConnection)


@attrs.frozen
class Scene:
    """A main view to build, set up on the study, and capture once ``ready`` says so."""

    name: str
    build_main_view: Callable[[], MainView]
    prepare: Callable[[Any, Study], None]
    ready: Callable[[Any], bool] = lambda _main_view: True
    #: the dialog that is the scene's image on Qt, in place of the window
    dialog: Optional[Callable[[Any], View]] = None


def _records(study: Study) -> list[Any]:
    run_ids = (study.retrieved, study.failed, study.choose, study.partly, study.going_on)
    return [study.records.get(run_id) for run_id in run_ids]


def _runs(main_view: RunsView, study: Study) -> None:
    jobs = study.jobs(main_view)
    main_view.runs.show(_records(study))
    main_view.runs.table.select_at(4)
    main_view.log.follow(jobs.log(study.going_on))


def _log_gone(main_view: RunsView, study: Study) -> None:
    jobs = study.jobs(main_view)
    main_view.runs.show([*_records(study), study.records.get(study.gone)])
    main_view.runs.table.select_at(5)
    main_view.log.follow(jobs.log(study.gone))


def _files(main_view: FilesView, study: Study) -> None:
    jobs = study.jobs(main_view)
    record = study.records.get(study.partly)
    main_view.files.read(record, jobs.provider("local"))
    main_view.files.files.selected_ids = ["fields/displacement.vtu", "fields/stress.vtu"]
    main_view.files.files.selection_changed.emit(main_view.files.files.selected_ids)


def _copies(main_view: FilesView, study: Study) -> None:
    jobs = study.jobs(main_view)
    record = study.records.get(study.going_on)
    main_view.files.read(record, jobs.provider("local"), jobs.copies(study.going_on))
    main_view.files.files.selected_ids = ["log", "result.json"]
    main_view.files.files.selection_changed.emit(main_view.files.files.selected_ids)


def _send(main_view: SendView, study: Study) -> None:
    main_view.runs.show(_records(study))
    request = attrs.evolve(study.request("--steps", "8"), machine="cluster")
    main_view.send.confirm(request, study.jobs(main_view).inputs(request))
    main_view.send.content.files.edit_cell(0, 0, "False")


def _choice(main_view: ChoiceView, study: Study) -> None:
    jobs = study.jobs(main_view)
    main_view.runs.show(_records(study))
    record = study.records.get(study.choose)
    main_view.choice.choose(
        record, jobs.provider("local"), jobs.results_folder(record), jobs.always_retrieve
    )


def _details(main_view: DetailsView, study: Study) -> None:
    main_view.runs.show(_records(study))
    main_view.runs.table.select_at(1)
    main_view.details.show(study.records.attempts(study.failed))


def _selector(main_view: BeforeRunView, study: Study) -> None:
    main_view.runs.show(_records(study))
    # the versions that Test connection would read; the app was tested with 1.0 only. The
    # cluster's name isn't found: it can't be chosen
    folder = study.local.environments[0].path
    local = attrs.evolve(
        study.local,
        environments=(
            Environment(name="stable", path=folder, version="1.0.2"),
            Environment(name="dev", path=folder, version="1.1.0-beta"),
            Environment(name="old", path=folder),
        ),
    )
    main_view.selector.choose([local, *study.machines()[1:]], tested=("1.0.*",))


def _preview(main_view: BeforeRunView, study: Study) -> None:
    main_view.runs.show(_records(study))
    request = attrs.evolve(
        study.request("--steps", "8"), resources=Resources(threads=2, time_limit_s=3600)
    )
    main_view.preview.preview(request, study.jobs(main_view).provider("local"))


def _resources(main_view: BeforeRunView, study: Study) -> None:
    main_view.runs.show(_records(study))
    # the failed run again, with its resources: the user gives it more memory
    request = attrs.evolve(
        study.records.get(study.failed).run.request,
        resources=Resources(threads=2, memory_mb=4096, time_limit_s=3600),
    )
    main_view.resources.edit(request, study.jobs(main_view).provider("local"))
    main_view.resources.content.memory.value = 8192


def _machines(main_view: MachinesView, study: Study) -> None:
    jobs = study.jobs(main_view)
    screen = main_view.machines
    machines = study.machines()
    screen.stored_runs_wanted.connect(lambda name: screen.read_stored(jobs.provider(name)))
    screen.show(
        machines,
        {m.name: study.records.holding(m.name) for m in machines},
        {m.name: study.records.retrieved(m.name) for m in machines},
    )
    screen.machines.selected_ids = ["local"]
    screen.machines.selection_changed.emit(["local"])


def _connection(main_view: MachinesView, study: Study) -> None:
    _machines(main_view, study)
    main_view.connection.start(study.local, Hooks())


def _machine_dialog(main_view: MachinesView, study: Study) -> None:
    _machines(main_view, study)
    # the dialog of Edit, on the cluster: no machine answers at its address, so its runs
    # aren't read
    machines = study.machines()
    cluster = next(machine for machine in machines if machine.name == "cluster")
    main_view.machines.editor.edit(cluster, [m.name for m in machines], ())


def _machine_environments(main_view: MachinesView, study: Study) -> None:
    _machine_dialog(main_view, study)
    main_view.machines.editor.form.tabs.current_index = 1


def scenes() -> list[Scene]:
    """Return the scenes, in the order of the user guide."""
    return [
        Scene("runs", RunsView, _runs, lambda v: "step" in v.log.console.text),
        Scene("log-gone", RunsView, _log_gone, lambda v: v.log.notice.is_visible),
        Scene("send-dialog", SendView, _send, dialog=lambda v: v.send),
        Scene(
            "retrieve-dialog",
            ChoiceView,
            _choice,
            lambda v: not v.choice.reading.is_running,
            dialog=lambda v: v.choice,
        ),
        Scene("run-details", DetailsView, _details),
        Scene(
            "machine-selector",
            BeforeRunView,
            _selector,
            lambda v: not v.selector.checking.is_running,
            dialog=lambda v: v.selector,
        ),
        Scene("submission-preview", BeforeRunView, _preview, dialog=lambda v: v.preview),
        Scene("resources-dialog", BeforeRunView, _resources, dialog=lambda v: v.resources),
        Scene("remote-files", FilesView, _files, lambda v: not v.files.reading.is_running),
        Scene("copies", FilesView, _copies, lambda v: not v.files.reading.is_running),
        Scene("machines", MachinesView, _machines, lambda v: not v.machines.reading.is_running),
        Scene(
            "test-connection",
            MachinesView,
            _connection,
            lambda v: not v.machines.reading.is_running and not v.connection.task.is_running,
        ),
        Scene(
            "machine-dialog",
            MachinesView,
            _machine_dialog,
            lambda v: not v.machines.reading.is_running,
            dialog=lambda v: v.machines.editor,
        ),
        Scene(
            "machine-environments",
            MachinesView,
            _machine_environments,
            lambda v: not v.machines.reading.is_running,
            dialog=lambda v: v.machines.editor,
        ),
    ]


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


def _qt_unscroll(target: Any, step: Callable[[], None]) -> None:  # noqa: ANN401 (a Qt widget)
    """Make ``target`` taller by what its scroll areas hide, until none scrolls."""
    for _ in range(_GROWTHS):
        hidden = max(
            (
                area.verticalScrollBar().maximum()
                for area in target.findChildren(QAbstractScrollArea)
                if area.isVisible()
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
    app = QtApplication(build_main_view=scene.build_main_view)
    main_view = app.main_view
    _quiet(main_view)
    app.render(RendererType.QT)
    window = _renderer(main_view).qt_object
    window.resize(*WINDOW)
    window.show()
    scene.prepare(main_view, study)

    def step() -> None:
        qt_app.processEvents()
        time.sleep(0.05)

    _wait_until(lambda: scene.ready(main_view), step)
    for _ in range(10):  # the layouts settle
        step()
    target = window
    if scene.dialog is not None:
        # a dialog opens at its smallest: the size of the web's, to show its rows
        target = _renderer(scene.dialog(main_view)).qt_object
        # sized once shown: Qt sizes a dialog to its content as it shows it
        for _ in range(10):
            step()
        target.resize(*DIALOG)
        for _ in range(10):
            step()
        _qt_unscroll(target, step)
    try:
        if not target.grab().save(str(path)):
            msg = f"Could not save {path}"
            raise OSError(msg)
    finally:
        if target is not window:
            target.close()
        window.close()
    main_view.jobs.cancel()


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
    app = TextualApplication(build_main_view=scene.build_main_view)
    main_view = app.main_view
    _quiet(main_view)

    async def export() -> TextualShot:
        # rendered in the event loop: on Python 3.9, a widget's lock takes the running one
        app.render(RendererType.TEXTUAL)
        textual_app = _renderer(main_view).app
        async with textual_app.run_test(size=TERMINAL) as pilot:
            textual_app.theme = "textual-light"
            scene.prepare(main_view, study)
            deadline = time.monotonic() + DEADLINE_S
            while not scene.ready(main_view):
                if time.monotonic() > deadline:
                    msg = f"{scene.name} wasn't ready after {DEADLINE_S} s"
                    raise TimeoutError(msg)
                await pilot.pause(0.05)
            await pilot.pause(0.5)
            if scene.dialog is not None:
                await _textual_unscroll(textual_app, pilot)
            for widget in textual_app.screen.query("*"):
                if widget.is_scrollable:
                    widget.scroll_home(animate=False)
            await pilot.pause(0.2)
            box = None
            if scene.dialog is not None:
                # the modal screen's first widget is the dialog's frame
                region = textual_app.screen.children[0].region
                box = (region.x, region.y, region.width, region.height)
            return TextualShot(str(textual_app.export_screenshot()), box)

    try:
        return asyncio.run(export())
    finally:
        main_view.jobs.cancel()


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


def _web_app(scene: Scene, study: Study, shown: list[MainView]) -> Starlette:
    class SceneApp(WebApplication):  # type: ignore[type-arg]
        @override
        def setup_session(self, main_view: MainView) -> None:
            super().setup_session(main_view)
            _quiet(main_view)
            scene.prepare(main_view, study)
            shown.append(main_view)

    return SceneApp(build_main_view=scene.build_main_view).create_starlette_app()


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
    shown: list[MainView] = []
    with _serve(_web_app(scene, study, shown)) as url:
        context = browser.new_context(
            viewport={"width": WINDOW[0], "height": WINDOW[1]}, color_scheme="light"
        )
        page = context.new_page()
        page.goto(url)
        page.wait_for_load_state("load")  # a stream keeps the network busy
        _wait_until(
            lambda: bool(shown) and scene.ready(shown[0]), lambda: page.wait_for_timeout(50)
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
            page.locator("dialog[open] > .modal-box").last.screenshot(path=str(path))
        context.close()
        shown[0].jobs.cancel()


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
    study = make_study()
    try:
        capture(chosen, study, args.renderer)
    finally:
        study.release()


if __name__ == "__main__":
    main()
