"""The reference app: the fake solver, run on this computer or over SSH, on ComposeUI.

Run it on a backend of ComposeUI, from a clone of the repository:

    uv run python examples/app.py --backend qt
    uv run python examples/app.py --backend textual
    uv run python examples/app.py               # the web

The sidebar holds the case: its folder and the fake solver's settings. Run chooses a machine,
the resources and shows the script, then sends the case. The Runs page follows the runs of the
study, and the Machines page adds, tests and edits the machines.

The app keeps its files in a folder of the user's data, or of the home folder on Windows, or in the
folder that the variable ``COMPOSEUI_HPC_EXAMPLE_HOME`` names: ``machines.json``, the run records,
the workspace of the local machine, and the fake solver, installed when the app starts.
"""

from __future__ import annotations

import contextlib
import importlib.resources
import json
import os
import shlex
import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional

import attrs
import composeui as cui
from attrs import Factory
from typing_extensions import override

import composeui_hpc as hpc
from composeui_hpc.app import RunChecks, RunJobs, RunRecords
from composeui_hpc.app.views import (
    MachineSelector,
    MachinesScreen,
    RemoteFiles,
    ResourcesDialog,
    RetrieveDialog,
    RunAttempts,
    RunDetails,
    RunLog,
    RunProgress,
    RunTable,
    SendDialog,
    SubmissionPreview,
    confirms_send,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from composeui_hpc.app import RunRecord

#: the variable that names the app's folder, in place of the usual one
HOME_VARIABLE = "COMPOSEUI_HPC_EXAMPLE_HOME"
#: the fake solver of the examples, which the app installs in its environments
SOLVER = Path(__file__).resolve().with_name("solver.py")
#: the solver's name in an environment's ``bin`` folder
SOLVER_NAME = "fake-solver"
#: the module that the fake solver reports with, beside it in the ``bin`` folder
WORKER_NAME = "composeui_hpc_worker.py"
#: the case's file, written into the case's folder before each run
CASE_FILE = "case.json"
#: the versions of the fake solver that the app was tested with
TESTED = ("fake solver 1.*",)
#: how often the states of a machine's runs are read: the fake solver's runs are short
CHECK_EVERY_S = 5.0


def home() -> Path:
    """Return the app's folder: ``COMPOSEUI_HPC_EXAMPLE_HOME``, or its usual folder."""
    named = os.environ.get(HOME_VARIABLE, "")
    if named != "":
        return Path(named)
    if sys.platform == "win32":
        # not in AppData: a Python of the Microsoft Store writes there into a copy of its own,
        # which the solver doesn't see
        data = Path.home()
    elif sys.platform == "darwin":
        data = Path.home() / "Library" / "Application Support"
    else:
        data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return data / "composeui-hpc-example"


def records_file() -> Path:
    """Return the file of the run records, in the app's folder, made at the first start."""
    folder = home()
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "runs.sqlite"


def worker_file() -> Path:
    """Return the module of ComposeUI HPC that reports a solver's progress: one file, to copy."""
    return Path(str(importlib.resources.files("composeui_hpc.runner") / "worker.py"))


def install_solver(folder: Path) -> Path:
    """Install the fake solver in ``<folder>/bin``, unless it is there already, and its worker.

    Windows runs no script by its first line: a batch file, ``fake-solver.bat``, starts it there.
    Return the environment's folder, ``folder``.
    """
    on_windows = sys.platform == "win32"
    installed = folder / "bin" / (f"{SOLVER_NAME}.py" if on_windows else SOLVER_NAME)
    if not installed.exists() or installed.read_bytes() != SOLVER.read_bytes():
        installed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOLVER, installed)
    installed.chmod(0o755)
    worker, copy = worker_file(), installed.with_name(WORKER_NAME)
    # not at each start: a run that starts meanwhile imports it
    if not copy.exists() or copy.read_bytes() != worker.read_bytes():
        shutil.copyfile(worker, copy)
    if on_windows:
        lines = ("@echo off", "chcp 65001 >nul", f'"{sys.executable}" "%~dp0{installed.name}" %*')
        installed.with_suffix(".bat").write_bytes("\r\n".join((*lines, "")).encode())
    return folder


def local_machine(folder: Path) -> hpc.Machine:
    """Return this computer as a machine: its runs and its solver are in the app's folder."""
    root = PurePosixPath(folder.as_posix())
    return hpc.Machine(
        name="local",
        kind=hpc.Local(),
        workspace=root / "workspace",
        tmpdir=root / "tmp",
        environments=(hpc.Environment(name="dev", path=root / "solver"),),
    )


def machines() -> tuple[hpc.Machine, ...]:
    """Return the machines as ``machines.json`` has them now, after the local one."""
    folder = home()
    return hpc.load_machines(folder / "machines.json", local_machine(folder))


#: the check of the runs, for the whole app: its service runs once, whatever the sessions
CHECKS = RunChecks(records_file, machines, every=CHECK_EVERY_S)


def install_help(machine: hpc.Machine, environment: hpc.Environment) -> tuple[hpc.HelpLine, ...]:
    """Return the help of a fake solver missing from ``environment``: how to install it."""
    bin_folder = environment.path / "bin"
    solver = bin_folder / SOLVER_NAME
    if isinstance(machine.kind, hpc.Local):
        text = "Start the app again: it installs the fake solver in {folder}."
        return (hpc.HelpLine(hpc.Message(text, folder=bin_folder)),)
    if isinstance(machine.kind, hpc.WSL):
        text = "Copy {source} to {path}, then make it executable."
        return (hpc.HelpLine(hpc.Message(text, source=SOLVER, path=solver)),)
    address = machine.kind.address  # an SSH machine, or the login node of a SLURM cluster

    def on_machine(*argv: str) -> str:
        # the machine's shell parses the command again: each value is quoted twice
        return f"ssh {shlex.quote(address)} {shlex.quote(shlex.join(argv))}"

    return (
        hpc.HelpLine(
            "Install the fake solver in the environment's bin folder, from your computer:"
        ),
        hpc.HelpLine(on_machine("mkdir", "-p", str(bin_folder)), is_command=True),
        hpc.HelpLine(
            f"scp {shlex.quote(str(SOLVER))} {shlex.quote(f'{address}:{solver}')}", is_command=True
        ),
        hpc.HelpLine(
            f"scp {shlex.quote(str(worker_file()))} "
            f"{shlex.quote(f'{address}:{bin_folder / WORKER_NAME}')}",
            is_command=True,
        ),
        hpc.HelpLine(on_machine("chmod", "+x", str(solver)), is_command=True),
    )


class Hooks:
    """The app's part of Test connection: the fake solver's version, and whether it is there."""

    # the resources let the user give a memory limit: Test connection says if it can apply
    caps_memory = True

    def version_probe(self, environment: hpc.Environment) -> Optional[hpc.Command]:
        """Return ``fake-solver --version``: the environment's ``bin`` is first on ``PATH``."""
        del environment
        return hpc.Command(SOLVER_NAME, ("--version",))

    def extra_checks(self, machine: hpc.Machine) -> Sequence[hpc.ExtraCheck]:
        """Return a check per environment that the fake solver is installed there."""
        here_on_windows = sys.platform == "win32" and isinstance(machine.kind, hpc.Local)
        find = (
            hpc.Command("where", (SOLVER_NAME,))
            if here_on_windows
            else hpc.Command("sh", ("-c", f"command -v {SOLVER_NAME}"))
        )
        return [
            hpc.ExtraCheck(
                name=hpc.Message(
                    "{program} in {environment}", program=SOLVER_NAME, environment=environment.name
                ),
                command=find,
                environment=environment.name,
                help=install_help(machine, environment),
            )
            for environment in machine.environments
        ]


# ---------------------------------------------------------------------------------------------
# The model: the run records of this computer, and the runs of the study


class StudyRuns(cui.SqliteTable):
    """The IDs of the study's runs, in the order they started."""

    create = """
        CREATE TABLE study_run (
            position INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT UNIQUE NOT NULL
        );
    """

    def ids(self) -> list[str]:
        """Return the IDs of the study's runs, the first started first."""
        return [str(run_id) for run_id in self.fetch_column(_IDS)]

    def add(self, run_id: str) -> None:
        """Add a run to the study; a run added again keeps its place."""
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO study_run (run_id) VALUES (?)", (run_id,))


_IDS = "SELECT run_id FROM study_run ORDER BY position"


class StudyDatabase(cui.SqliteDatabase):
    """The study's data: the IDs of its runs. Their records are this computer's."""

    runs = cui.table(StudyRuns)


class Model(cui.DatabaseModel):
    """The run records, shared by every study, and the study's runs."""

    runs = cui.shared(RunRecords, location=records_file)
    study = cui.per_session(StudyDatabase, data_name="runs.sqlite")


# ---------------------------------------------------------------------------------------------
# The views


@cui.define_view
class CaseForm(cui.FormView):
    """The case: its folder, and the fake solver's settings, written to ``case.json``."""

    folder: cui.FormFolderPathInputView = cui.child(
        cui.FormFolderPathInputView,
        label=cui.FormLabel(
            cui.T("Case folder"),
            cui.T("The folder sent to the machine. The results come back into its results folder."),
        ),
    )
    steps: cui.FormIntInputView = cui.child(
        cui.FormIntInputView, label=cui.T("Steps"), value=5, minimum=1, maximum=100_000
    )
    step_time: cui.FormFloatInputView = cui.child(
        cui.FormFloatInputView,
        label=cui.T("Time per step"),
        unit="s",
        value=1.0,
        minimum=0.0,
        maximum=3600.0,
        decimals=1,
    )
    exit_code: cui.FormIntInputView = cui.child(
        cui.FormIntInputView,
        label=cui.FormLabel(cui.T("Exit code"), cui.T("Anything but 0 makes the run fail.")),
        value=0,
        minimum=0,
        maximum=255,
    )
    memory: cui.FormIntInputView = cui.child(
        cui.FormIntInputView,
        label=cui.FormLabel(
            cui.T("Memory used"), cui.T("Past the run's memory limit, the machine stops the run.")
        ),
        unit="MB",
        value=0,
        minimum=0,
        maximum=1_000_000,
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Check that the case's folder exists."""
        super().__attrs_post_init__()
        self.folder.set_validator(self._check_folder, self.folder.editing_finished)

    def _check_folder(self) -> Optional[str]:
        folder = self.folder.path
        if folder is None:
            return self.tr("Choose the case's folder.")
        if not folder.is_dir():
            return self.tr("This folder doesn't exist.")
        return None

    def case(self) -> dict[str, Any]:
        """Return the settings of ``case.json``."""
        return {
            "steps": self.steps.value or 1,
            "step_time": self.step_time.value or 0.0,
            "exit_code": self.exit_code.value or 0,
            "memory_mb": self.memory.value or 0,
            "report": True,
        }


@cui.define_view
class CaseSidebar(cui.SidebarView):
    """The case, and Run, beside each page."""

    form: CaseForm = Factory(CaseForm)
    run: cui.ButtonView = cui.child(cui.ButtonView, text=cui.T("Run…"))

    @override
    def __attrs_post_init__(self) -> None:
        super().__attrs_post_init__()
        self.title = self.tr("Case")


@cui.define_view
class DetailsTab(cui.TabPage):
    """The details of the run selected."""

    details: RunDetails = Factory(RunDetails)


@cui.define_view
class AttemptsTab(cui.TabPage):
    """The attempts of the run selected, each with its details and its log."""

    attempts: RunAttempts = Factory(RunAttempts)


@cui.define_view
class LogTab(cui.TabPage):
    """The log of an attempt of the run selected: the last one, or the one chosen."""

    log: RunLog = Factory(RunLog)


@cui.define_view
class ProgressTab(cui.TabPage):
    """How far the solver of an attempt of the run selected is."""

    progress: RunProgress = Factory(RunProgress)

    @override
    def __attrs_post_init__(self) -> None:
        super().__attrs_post_init__()
        # the fake solver's residual, divided by 10 at each step
        self.progress.chart.y = cui.Axis(cui.T("Residual"), scale=cui.Scale.LOG)


@cui.define_view
class FilesTab(cui.TabPage):
    """The files of the run selected, on its machine."""

    files: RemoteFiles = Factory(RemoteFiles)


@cui.define_view
class RunTabs(cui.TabView):
    """The run selected: its details, its attempts, its log, its progress and its files."""

    details: DetailsTab = cui.child(DetailsTab, title=cui.T("Details"))
    attempts: AttemptsTab = cui.child(AttemptsTab, title=cui.T("Attempts"))
    log: LogTab = cui.child(LogTab, title=cui.T("Log"))
    progress: ProgressTab = cui.child(ProgressTab, title=cui.T("Progress"))
    files: FilesTab = cui.child(FilesTab, title=cui.T("Files"))


@cui.define_view
class RunsPage(cui.PageView):
    """The runs of the study, and the run selected."""

    route = "runs"
    page_title = cui.T("Runs")
    web = cui.WebPage(width=cui.PageWidth.WIDE)

    runs: RunTable = Factory(RunTable)
    tabs: RunTabs = Factory(RunTabs)


@cui.define_view
class MachinesPage(cui.PageView):
    """The machines, the runs stored on them, and Test connection."""

    route = "machines"
    page_title = cui.T("Machines")
    web = cui.WebPage(width=cui.PageWidth.WIDE)

    machines: MachinesScreen = Factory(MachinesScreen)


@cui.define_view
class Pages(cui.Router):
    """The pages of the app."""

    runs: RunsPage = Factory(RunsPage)
    machines: MachinesPage = Factory(MachinesPage)


@cui.define_view
class ExampleMainView(cui.MainView):
    """The reference app's window: the case beside the pages, and the dialogs of a run."""

    app_title = cui.T("ComposeUI HPC example")
    extension = ".hpcexample"
    web = cui.WebPage(width=cui.PageWidth.WIDE)
    # the tables and the tabs under them show without scrolling
    qt = cui.QtWindow(size=(1200, 800))

    case: CaseSidebar = Factory(CaseSidebar)
    pages: Pages = Factory(Pages)
    selector: MachineSelector = Factory(MachineSelector)
    resources: ResourcesDialog = Factory(ResourcesDialog)
    preview: SubmissionPreview = Factory(SubmissionPreview)
    send: SendDialog = Factory(SendDialog)
    choice: RetrieveDialog = Factory(RetrieveDialog)

    @override
    def __attrs_post_init__(self) -> None:
        super().__attrs_post_init__()
        #: what the app does with the views' signals, once the model is built (``connect``).
        #: Not a field: the study never saves it
        self.app: Optional[ExampleApp] = None


# ---------------------------------------------------------------------------------------------
# The wiring: what the app does with the views' signals


class ExampleApp:
    """The app of a main view and its model: the machines, ``RunJobs``, and the views' signals.

    The web builds one per session; Qt and Textual one.
    """

    def __init__(self, main_view: ExampleMainView, model: Model) -> None:
        """Install the fake solver, then wire ``main_view`` to ``model`` and the machines."""
        self.main_view, self.model = main_view, model
        folder = home()
        self.machines_path = folder / "machines.json"
        install_solver(folder / "solver")
        self.local = local_machine(folder)
        self.hooks = Hooks()
        self.jobs = RunJobs(
            main_view,
            model.runs.records,
            CHECKS,
            model.study.runs.add,
            always_retrieve=("result.json",),
        )
        #: the run whose next attempt waits for its resources, or for the choice of its files
        self.retrying: Optional[str] = None
        #: the request whose machine is being chosen: the case's, or a run's for "Run again on…"
        self._waiting: Optional[hpc.RunRequest] = None
        self._wire_runs()
        self._wire_dialogs()
        self._wire_machines()
        self.show_runs()
        self.show_machines()

    @property
    def runs_page(self) -> RunsPage:
        """Return the Runs page."""
        return self.main_view.pages.runs

    @property
    def machines_screen(self) -> MachinesScreen:
        """Return the Machines screen."""
        return self.main_view.pages.machines.machines

    def machines(self) -> tuple[hpc.Machine, ...]:
        """Return the machines as ``machines.json`` has them now, after the local one."""
        return machines()

    def machine(self, name: str) -> Optional[hpc.Machine]:
        """Return the machine named ``name``, or ``None``."""
        return next((m for m in self.machines() if m.name == name), None)

    def error(self, error: BaseException) -> None:
        """Show an error to the user."""
        self.main_view.notify(str(error), cui.LogType.ERROR)

    @contextlib.contextmanager
    def refusals_shown(self) -> Iterator[None]:
        """Show the refusal of a user's action, such as one on a run whose machine is removed.

        The run, its machine or its case folder can change after the run started: another
        computer takes the run over, the machine is removed, the folder is moved.
        """
        try:
            yield
        except (hpc.RequestRefusedError, hpc.MachinesError, hpc.InputsError) as error:
            self.error(error)

    def _on_failure(self, job: Optional[cui.Job[Any, Any]]) -> None:
        if job is not None:
            job.failed.connect(self.error)

    # -- the runs ----------------------------------------------------------------------------

    def _wire_runs(self) -> None:
        page, model, jobs = self.runs_page, self.model, self.jobs
        model.runs.records.changed.connect(self.show_runs)
        model.study.runs.changed.connect(self.show_runs)
        page.runs.table.selection_changed.connect(self.show_selected)
        page.runs.cancel_clicked.connect(self.cancel)
        page.runs.retrieve_clicked.connect(lambda run_id: self.choose(self.record(run_id)))
        jobs.transfer_progress.connect(page.runs.show_progress)
        details = page.tabs.details.details
        details.cancel_clicked.connect(self.cancel)
        details.abandon_clicked.connect(self.abandon)
        details.follow_again_clicked.connect(self.follow_again)
        details.run_again_clicked.connect(self.choose_machine)
        page.tabs.progress.progress.follow(page.tabs.log.log)
        attempts = page.tabs.attempts.attempts
        attempts.log_clicked.connect(self.show_log)
        attempts.retrieve_clicked.connect(self.choose)
        attempts.retry_clicked.connect(self.retry)
        files = page.tabs.files.files
        files.files_wanted.connect(self.read_files)
        files.retrieve_clicked.connect(self.retrieve_files)
        files.copy_clicked.connect(self.copy)
        files.remove_copies_clicked.connect(self.remove_copies)
        files.remove_run_clicked.connect(self.remove_run)
        self.main_view.case.run.clicked.connect(self.start)
        self.main_view.loaded.connect(self.opened)

    def record(self, run_id: str) -> RunRecord:
        """Return the record of a run of the study."""
        return self.model.runs.records.get(run_id)

    def study_records(self) -> list[RunRecord]:
        """Return the records of the study's runs that this computer recorded."""
        found = (self._recorded(run_id) for run_id in self.model.study.runs.ids())
        return [record for record in found if record is not None]

    def _recorded(self, run_id: str) -> Optional[RunRecord]:
        try:
            return self.record(run_id)
        except KeyError:
            return None  # a run of the study, recorded on another computer

    def show_runs(self) -> None:
        """Show the study's runs, and the run selected again: its states changed."""
        self.runs_page.runs.show(self.study_records())
        self._show_run()

    def show_selected(self) -> None:
        """Show the details, the attempts, the log and the files of the run selected."""
        self._show_run()
        run_id = self.runs_page.runs.selected_run
        if run_id is None:
            self.runs_page.tabs.files.files.clear()
            return
        with self.refusals_shown():
            self.read_files(run_id)

    def _show_run(self) -> None:
        run_id = self.runs_page.runs.selected_run
        records = () if run_id is None else self.model.runs.records.attempts(run_id)
        tabs = self.runs_page.tabs
        tabs.details.details.show(records)
        tabs.attempts.attempts.show(records)
        tabs.log.log.follow_attempts(records, self.jobs.log)

    def show_log(self, record: RunRecord) -> None:
        """Open the Log tab on the log of an attempt."""
        tabs = self.runs_page.tabs
        tabs.log.log.choose(record.attempt.number)
        tabs.current_index = tabs.tabs.index(tabs.log)

    def read_files(self, run_id: str) -> None:
        """Read the files of the run on its machine."""
        record = self.record(run_id)
        with self.refusals_shown():
            provider = self.jobs.provider(record.run.request.machine)
            self.runs_page.tabs.files.files.read(
                record,
                provider,
                self.jobs.copies(run_id),
                folder=self.jobs.results_folder(record),
            )

    def retrieve_files(self, attempt: hpc.Attempt, files: tuple[hpc.RemoteFile, ...]) -> None:
        """Retrieve the files chosen in the run's files."""
        with self.refusals_shown():
            self._then_read_files(attempt.run_id, self.jobs.retrieve(attempt, files))

    def copy(self, run_id: str, files: tuple[hpc.RemoteFile, ...]) -> None:
        """Copy the files chosen of a run that goes on."""
        with self.refusals_shown():
            self._then_read_files(run_id, self.jobs.copy(run_id, files))

    def remove_copies(self, run_id: str) -> None:
        """Remove the copies of a run's files."""
        with self.refusals_shown():
            self._then_read_files(run_id, self.jobs.remove_copies(run_id))

    def remove_run(self, run: hpc.StoredRun) -> None:
        """Remove the folder of an ended run from its machine."""
        with self.refusals_shown():
            self._then_read_files(run.attempt.run_id, self.jobs.remove([run]))

    def _then_read_files(self, run_id: str, job: Optional[cui.Job[Any, Any]]) -> None:
        """Read the run's files again once the job ended, if they still show."""
        self._on_failure(job)
        if job is not None:
            job.finished.connect(lambda _result: self._read_files_again(run_id))

    def _read_files_again(self, run_id: str) -> None:
        if self.runs_page.runs.selected_run == run_id:
            self.read_files(run_id)

    def opened(self) -> None:
        """Follow the runs of the study just opened, and show them."""
        self.retrying = self._waiting = None
        self.jobs.follow(self.model.study.runs.ids())
        self.show_runs()
        self.show_selected()

    def cancel(self, run_id: str) -> None:
        """Cancel a run; a cancel of the run that goes on already does nothing."""
        with self.refusals_shown():
            self._on_failure(self.jobs.cancel(run_id))

    def abandon(self, run_id: str) -> None:
        """Stop following a run, such as one whose machine no longer answers."""
        with self.refusals_shown():
            self.jobs.abandon(run_id)

    def follow_again(self, run_id: str) -> None:
        """Follow an abandoned run again, once its machine answers."""
        with self.refusals_shown():
            self._on_failure(self.jobs.follow_again(run_id))

    # -- before a run: the machine, the resources, the script, the send ----------------------

    def _wire_dialogs(self) -> None:
        view = self.main_view
        view.selector.chosen.connect(self.chosen)
        view.resources.chosen.connect(self.resources_chosen)
        view.resources.rejected.connect(self._forget_retry)
        view.preview.run_clicked.connect(self.send)
        view.send.send_clicked.connect(self._run)
        view.choice.retrieve_clicked.connect(self.retrieve)
        view.choice.rejected.connect(self._forget_retry)

    def start(self) -> None:
        """Write the case into its folder, then choose the machine of its run."""
        form = self.main_view.case.form
        form.check()
        folder = form.folder.path
        if not form.is_valid or folder is None:
            self.main_view.status_bar.show_message(self.main_view.tr("Check the case first."))
            return
        try:
            (folder / CASE_FILE).write_text(
                json.dumps(form.case(), indent=2) + "\n", encoding="utf-8"
            )
        except OSError as error:
            self.error(error)
            return
        request = hpc.RunRequest(
            machine="",  # chosen next
            environment="",
            command=hpc.Command(SOLVER_NAME, (f"../inputs/{CASE_FILE}",)),
            input_folder=hpc.LocalPath(str(folder)),
        )
        self.choose_machine(request)

    def choose_machine(self, request: hpc.RunRequest) -> None:
        """Choose the machine of a new run: the case's, or a run's for "Run again on…".

        "Run again on…" opens on the run's machine and environment.
        """
        self._waiting = request
        choice = (
            hpc.MachineChoice(
                request.machine, environment=hpc.EnvironmentChoice(request.environment)
            )
            if request.machine
            else None
        )
        self.main_view.selector.choose(self.machines(), TESTED, choice)

    def chosen(self, machine: str, environment: str) -> None:
        """Edit the resources of the request on the machine chosen."""
        if self._waiting is None:
            return  # a choice from before the study was opened
        request = attrs.evolve(self._waiting, machine=machine, environment=environment)
        self._waiting = None
        with self.refusals_shown():
            self.main_view.resources.edit(request, self.jobs.provider(machine))

    def resources_chosen(self, request: hpc.RunRequest) -> None:
        """Retry with the resources chosen, or show the script of a new run."""
        run_id, self.retrying = self.retrying, None
        with self.refusals_shown():
            if run_id is not None:
                inputs = self._inputs(request)
                self._on_failure(self.jobs.retry(run_id, request.resources, inputs))
            else:
                self.main_view.preview.preview(request, self.jobs.provider(request.machine))

    def send(self, request: hpc.RunRequest) -> None:
        """Send the case: above the machine's limit, the user confirms first."""
        with self.refusals_shown():
            inputs = self._inputs(request)
            machine = self.machine(request.machine)
            if machine is not None and confirms_send(machine, inputs):
                self.main_view.send.confirm(request, inputs)
            else:
                self._run(request, inputs)

    def _inputs(self, request: hpc.RunRequest) -> hpc.FileList:
        """Return the inputs, with the case file as it is now: the next run may change it."""
        case = Path(request.input_folder) / CASE_FILE
        return self.jobs.inputs(request).holding([case])

    def _run(self, request: hpc.RunRequest, inputs: hpc.FileList) -> None:
        self._on_failure(self.jobs.run(request, inputs))

    def retry(self, run_id: str) -> None:
        """Try a run again: its files first if their choice waits, then its resources."""
        record = self.record(run_id)
        with self.refusals_shown():
            if record.transfer is hpc.TransferState.waiting_for_choice:
                self._open_choice(record)
            else:
                self._edit_retry(run_id)
            self.retrying = run_id  # once its dialog is open: a refusal leaves no retry waiting

    def _edit_retry(self, run_id: str) -> None:
        record = self.record(run_id)
        provider = self.jobs.provider(record.run.request.machine)
        self.main_view.resources.edit(record.attempt.request, provider)

    def _forget_retry(self) -> None:
        self.retrying = None

    def choose(self, record: RunRecord) -> None:
        """Open the choice of the files to retrieve of an ended run."""
        with self.refusals_shown():
            self._open_choice(record)

    def _open_choice(self, record: RunRecord) -> None:
        provider = self.jobs.provider(record.run.request.machine)
        into = self.jobs.results_folder(record)
        self.main_view.choice.choose(record, provider, into, self.jobs.always_retrieve)

    def retrieve(
        self, attempt: hpc.Attempt, files: tuple[hpc.RemoteFile, ...], into: Optional[Path]
    ) -> None:
        """Retrieve the files chosen; a retry that waited for them edits its resources next."""
        with self.refusals_shown():
            self._then_read_files(attempt.run_id, self.jobs.retrieve(attempt, files, into))
        run_id, self.retrying = self.retrying, None
        if run_id is not None:
            with self.refusals_shown():
                self._edit_retry(run_id)
                self.retrying = run_id

    # -- the machines ------------------------------------------------------------------------

    def _wire_machines(self) -> None:
        screen = self.machines_screen
        screen.machine_saved.connect(self.save_machine)
        screen.machine_removed.connect(self.remove_machine)
        screen.test_clicked.connect(self.test)
        screen.stored_runs_wanted.connect(self.read_stored)
        screen.remove_runs_clicked.connect(lambda runs: self._then_read(self.jobs.remove(runs)))
        screen.remove_retrieved_clicked.connect(
            lambda runs: self._then_read(self.jobs.remove_retrieved(runs))
        )
        screen.take_over_clicked.connect(self.take_over)
        connection = screen.connection
        # not on the web: the connection is the server's, and every user of the app would use it
        connection.can_log_in = cui.current_backend() is not cui.RendererType.WEB
        connection.versions_found.connect(self.save_versions)
        connection.cores_found.connect(screen.show_cores)
        self.model.runs.records.changed.connect(self.show_machines)

    def show_machines(self) -> None:
        """Show the machines, with the runs that hold each one."""
        try:
            machines = self.machines()
        except hpc.MachinesError as error:
            self.machines_screen.show_error(str(error))
            return
        records = self.model.runs.records
        self.machines_screen.show(
            machines,
            {m.name: records.holding(m.name) for m in machines},
            {m.name: records.retrieved(m.name) for m in machines},
            cannot_start_yet={m.name: records.cannot_start_yet(m.name) for m in machines},
            followed={m.name: records.followed(m.name) for m in machines},
        )

    def _update(self, change: Callable[[tuple[hpc.Machine, ...]], Sequence[hpc.Machine]]) -> None:
        hpc.update_machines(self.machines_path, self.local, change)
        self.show_machines()

    def save_machine(self, old: Optional[str], machine: hpc.Machine) -> None:
        """Save a machine added, imported or edited, under the rules of its runs."""

        def change(machines: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
            if old is None:
                return [*machines, machine]
            # the rules apply to the machine as the file has it now, with the runs as they are
            current = next(m for m in machines if m.name == old)
            hpc.check_change(current, machine, self.model.runs.records.holding(old))
            return [machine if m.name == old else m for m in machines]

        try:
            self._update(change)
        except hpc.MachinesError as error:
            raise cui.RefusedError(str(error)) from error  # the dialog shows it, and stays open
        if old is None:
            self.test(machine)

    def remove_machine(self, name: str) -> None:
        """Remove a machine that no run holds."""

        def change(machines: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
            current = next(m for m in machines if m.name == name)
            hpc.check_change(current, None, self.model.runs.records.holding(name))
            return [m for m in machines if m.name != name]

        try:
            self._update(change)
        except hpc.MachinesError as error:
            self.machines_screen.show_error(str(error))

    def test(self, machine: hpc.Machine) -> None:
        """Test the connection to a machine, with the fake solver's checks."""
        self.machines_screen.connection.start(machine, self.hooks)

    def save_versions(self, name: str, versions: dict[str, str]) -> None:
        """Save the versions that Test connection found.

        Of the local machine, the app's own versions win: a version read is kept for an
        environment that the app gives without one.
        """
        self._update(
            lambda ms: [hpc.with_versions(m, versions) if m.name == name else m for m in ms]
        )

    def read_stored(self, name: str) -> None:
        """Read the runs stored on a machine."""
        try:
            provider = self.jobs.provider(name)
        except (hpc.RequestRefusedError, hpc.MachinesError) as error:
            self.machines_screen.show_error(str(error))
            return
        self.machines_screen.read_stored(provider)

    def take_over(self, stored: hpc.StoredRun) -> None:
        """Take over a run of the Machines screen, and add it to the study.

        Its results come into the case's folder: the folder of its request is a path of the
        computer that started it.
        """
        folder = self.main_view.case.form.folder.path
        if folder is None or not folder.is_dir():
            self.machines_screen.show_error(
                self.main_view.tr("Choose the case's folder first: the run's results go there.")
            )
            return
        with self.refusals_shown():
            self._then_read(self.jobs.take_over(stored, folder))

    def _then_read(self, job: cui.Job[Any, Any]) -> None:
        job.finished.connect(lambda _result: self.machines_screen.refresh())
        job.failed.connect(self._failed)

    def _failed(self, error: Exception) -> None:
        self.machines_screen.show_error(str(error))
        self.machines_screen.refresh()


def connect(main_view: ExampleMainView, model: Model) -> None:
    """Wire a main view to its model: ``run``'s ``setup_model``."""
    main_view.app = ExampleApp(main_view, model)


def main() -> None:
    """Run the app on the backend that the command line names."""
    cui.run(ExampleMainView, build_model=Model, setup_model=connect, services=[CHECKS.service])


if __name__ == "__main__":
    main()
