"""The reference app: the fake solver, run on this computer or over SSH, on ComposeUI.

Run it on a backend of ComposeUI, from a clone of the repository:

    uv run python examples/app.py --backend qt
    uv run python examples/app.py --backend textual
    uv run python examples/app.py               # the web

The sidebar holds the case: its folder and the fake solver's settings. Run chooses a machine,
the resources and shows the script, then sends the case. The Runs page follows the runs of the
study, and the Machines page adds, tests and edits the machines.

The app keeps its files in a folder of the user's data, or in the folder that the variable
``COMPOSEUI_HPC_EXAMPLE_HOME`` names: ``machines.json``, the run records, the workspace of the
local machine, and the fake solver, installed when the app starts.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional

import attrs
from attrs import Factory
from composeui.core.application import run
from composeui.core.model import RefusedError
from composeui.core.sqlitemodel import DatabaseModel, SqliteDatabase, SqliteTable, per_session
from composeui.core.sqlitemodel import shared as shared_database
from composeui.core.sqlitemodel import table as database_table
from composeui.core.view import (
    ButtonView,
    FormFloatInputView,
    FormFolderPathInputView,
    FormIntInputView,
    FormLabel,
    FormView,
    LogType,
    MainView,
    PageView,
    PageWidth,
    Router,
    SidebarView,
    T,
    TabPage,
    TabView,
    child,
    define_view,
)
from typing_extensions import override

from composeui_hpc.app import RunChecks, RunJobs, RunRecords
from composeui_hpc.app.views import (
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
    confirms_send,
)
from composeui_hpc.runner.hooks import ExtraCheck, HelpLine, Message
from composeui_hpc.runner.machines import (
    EnvironmentChoice,
    MachineChoice,
    MachinesError,
    check_change,
    load_machines,
    update_machines,
    with_versions,
)
from composeui_hpc.runner.model import (
    WSL,
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    RunRequest,
    TransferState,
)
from composeui_hpc.runner.providers import RequestRefusedError
from composeui_hpc.runner.transfers import InputsError

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from composeui.core.jobs import Job

    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.model import Attempt
    from composeui_hpc.runner.providers import StoredRun
    from composeui_hpc.runner.transfers import FileList, RemoteFile

#: the variable that names the app's folder, in place of the one in the user's data
HOME_VARIABLE = "COMPOSEUI_HPC_EXAMPLE_HOME"
#: the fake solver of the examples, which the app installs in its environments
SOLVER = Path(__file__).resolve().with_name("solver.py")
#: the solver's name in an environment's ``bin`` folder
SOLVER_NAME = "fake-solver"
#: the case's file, written into the case's folder before each run
CASE_FILE = "case.json"
#: the versions of the fake solver that the app was tested with
TESTED = ("fake solver 1.*",)
#: how often the states of a machine's runs are read: the fake solver's runs are short
CHECK_EVERY_S = 5.0


def home() -> Path:
    """Return the app's folder: ``COMPOSEUI_HPC_EXAMPLE_HOME``, else one in the user's data."""
    named = os.environ.get(HOME_VARIABLE, "")
    if named != "":
        return Path(named)
    if sys.platform == "win32":
        data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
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


def install_solver(folder: Path) -> Path:
    """Install the fake solver as ``<folder>/bin/fake-solver``, unless it is there already.

    Return the environment's folder, ``folder``.
    """
    installed = folder / "bin" / SOLVER_NAME
    if not installed.exists() or installed.read_bytes() != SOLVER.read_bytes():
        installed.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SOLVER, installed)
    installed.chmod(0o755)
    return folder


def local_machine(folder: Path) -> Machine:
    """Return this computer as a machine: its runs and its solver are in the app's folder."""
    root = PurePosixPath(folder.as_posix())
    return Machine(
        name="local",
        kind=Local(),
        workspace=root / "workspace",
        tmpdir=root / "tmp",
        environments=(Environment(name="dev", path=root / "solver"),),
    )


def machines() -> tuple[Machine, ...]:
    """Return the machines as ``machines.json`` has them now, after the local one."""
    folder = home()
    return load_machines(folder / "machines.json", local_machine(folder))


#: the check of the runs, for the whole app: its service runs once, whatever the sessions
CHECKS = RunChecks(records_file, machines, every=CHECK_EVERY_S)


def install_help(machine: Machine, environment: Environment) -> tuple[HelpLine, ...]:
    """Return the help of a fake solver missing from ``environment``: how to install it."""
    bin_folder = environment.path / "bin"
    solver = bin_folder / SOLVER_NAME
    if isinstance(machine.kind, Local):
        text = "Start the app again: it installs the fake solver as {path}."
        return (HelpLine(Message(text, path=solver)),)
    if isinstance(machine.kind, WSL):
        text = "Copy {source} to {path}, then make it executable."
        return (HelpLine(Message(text, source=SOLVER, path=solver)),)
    address = machine.kind.address

    def on_machine(*argv: str) -> str:
        # the machine's shell parses the command again: each value is quoted twice
        return f"ssh {shlex.quote(address)} {shlex.quote(shlex.join(argv))}"

    return (
        HelpLine("Install the fake solver in the environment's bin folder, from your computer:"),
        HelpLine(on_machine("mkdir", "-p", str(bin_folder)), is_command=True),
        HelpLine(
            f"scp {shlex.quote(str(SOLVER))} {shlex.quote(f'{address}:{solver}')}", is_command=True
        ),
        HelpLine(on_machine("chmod", "+x", str(solver)), is_command=True),
    )


class Hooks:
    """The app's part of Test connection: the fake solver's version, and whether it is there."""

    # the resources let the user give a memory limit: Test connection says if it can apply
    caps_memory = True

    def version_probe(self, environment: Environment) -> Optional[Command]:
        """Return ``fake-solver --version``: the environment's ``bin`` is first on ``PATH``."""
        del environment
        return Command(SOLVER_NAME, ("--version",))

    def extra_checks(self, machine: Machine) -> Sequence[ExtraCheck]:
        """Return a check per environment that the fake solver is installed there."""
        return [
            ExtraCheck(
                name=Message(
                    "{program} in {environment}", program=SOLVER_NAME, environment=environment.name
                ),
                command=Command("sh", ("-c", f"command -v {SOLVER_NAME}")),
                environment=environment.name,
                help=install_help(machine, environment),
            )
            for environment in machine.environments
        ]


# ---------------------------------------------------------------------------------------------
# The model: the run records of this computer, and the runs of the study


class StudyRuns(SqliteTable):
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


class StudyDatabase(SqliteDatabase):
    """The study's data: the IDs of its runs. Their records are this computer's."""

    runs = database_table(StudyRuns)


class Model(DatabaseModel):
    """The run records, shared by every study, and the study's runs."""

    runs = shared_database(RunRecords, location=records_file)
    study = per_session(StudyDatabase, data_name="runs.sqlite")


# ---------------------------------------------------------------------------------------------
# The views


@define_view
class CaseForm(FormView):
    """The case: its folder, and the fake solver's settings, written to ``case.json``."""

    folder: FormFolderPathInputView = child(
        FormFolderPathInputView,
        label=FormLabel(
            T("Case folder"),
            T("The folder sent to the machine. The results come back into its results folder."),
        ),
    )
    steps: FormIntInputView = child(
        FormIntInputView, label=T("Steps"), value=5, minimum=1, maximum=100_000
    )
    step_time: FormFloatInputView = child(
        FormFloatInputView,
        label=T("Time per step"),
        unit="s",
        value=1.0,
        minimum=0.0,
        maximum=3600.0,
        decimals=1,
    )
    exit_code: FormIntInputView = child(
        FormIntInputView,
        label=FormLabel(T("Exit code"), T("Anything but 0 makes the run fail.")),
        value=0,
        minimum=0,
        maximum=255,
    )
    memory: FormIntInputView = child(
        FormIntInputView,
        label=FormLabel(
            T("Memory used"), T("Past the run's memory limit, the machine stops the run.")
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
        }


@define_view
class CaseSidebar(SidebarView):
    """The case, and Run, beside each page."""

    form: CaseForm = Factory(CaseForm)
    run: ButtonView = child(ButtonView, text=T("Run…"))

    @override
    def __attrs_post_init__(self) -> None:
        super().__attrs_post_init__()
        self.title = self.tr("Case")


@define_view
class DetailsTab(TabPage):
    """The details of the run selected."""

    details: RunDetails = Factory(RunDetails)


@define_view
class LogTab(TabPage):
    """The log of the run selected, as it comes."""

    log: RunLog = Factory(RunLog)


@define_view
class FilesTab(TabPage):
    """The files of the run selected, on its machine."""

    files: RemoteFiles = Factory(RemoteFiles)


@define_view
class RunTabs(TabView):
    """The run selected: its details, its log and its files."""

    details: DetailsTab = child(DetailsTab, title=T("Details"))
    log: LogTab = child(LogTab, title=T("Log"))
    files: FilesTab = child(FilesTab, title=T("Files"))


@define_view
class RunsPage(PageView):
    """The runs of the study, and the run selected."""

    route = "runs"
    page_title = T("Runs")
    width = PageWidth.WIDE

    runs: RunTable = Factory(RunTable)
    tabs: RunTabs = Factory(RunTabs)


@define_view
class MachinesPage(PageView):
    """The machines, the runs stored on them, and Test connection."""

    route = "machines"
    page_title = T("Machines")
    width = PageWidth.WIDE

    machines: MachinesScreen = Factory(MachinesScreen)
    connection: TestConnection = Factory(TestConnection)


@define_view
class Pages(Router):
    """The pages of the app."""

    runs: RunsPage = Factory(RunsPage)
    machines: MachinesPage = Factory(MachinesPage)


@define_view
class ExampleMainView(MainView):
    """The reference app's window: the case beside the pages, and the dialogs of a run."""

    app_title = T("ComposeUI HPC example")
    extension = ".hpcexample"
    width = PageWidth.WIDE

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
        self._waiting: Optional[RunRequest] = None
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

    def machines(self) -> tuple[Machine, ...]:
        """Return the machines as ``machines.json`` has them now, after the local one."""
        return machines()

    def machine(self, name: str) -> Optional[Machine]:
        """Return the machine named ``name``, or ``None``."""
        return next((m for m in self.machines() if m.name == name), None)

    def error(self, error: BaseException) -> None:
        """Show an error to the user."""
        self.main_view.notify(str(error), LogType.ERROR)

    @contextlib.contextmanager
    def refusals_shown(self) -> Iterator[None]:
        """Show the refusal of a user's action, such as one on a run whose machine is removed.

        The run, its machine or its case folder can change after the run started: another
        computer takes the run over, the machine is removed, the folder is moved.
        """
        try:
            yield
        except (RequestRefusedError, MachinesError, InputsError) as error:
            self.error(error)

    def _on_failure(self, job: Optional[Job[Any, Any]]) -> None:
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
        details.retry_clicked.connect(self.retry)
        details.retrieve_clicked.connect(self.choose)
        details.attempt_selected.connect(self.show_log)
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
        self._show_details()

    def show_selected(self) -> None:
        """Show the details, the log and the files of the run selected."""
        self._show_details()
        run_id = self.runs_page.runs.selected_run
        tabs = self.runs_page.tabs
        if run_id is None:
            tabs.log.log.stop()
            tabs.files.files.clear()
            return
        with self.refusals_shown():
            tabs.log.log.follow(self.jobs.log(run_id))
            self.read_files(run_id)

    def _show_details(self) -> None:
        run_id = self.runs_page.runs.selected_run
        records = () if run_id is None else self.model.runs.records.attempts(run_id)
        self.runs_page.tabs.details.details.show(records)

    def show_log(self, record: RunRecord) -> None:
        """Show the log of an attempt that the user selected in the details."""
        with self.refusals_shown():
            self.runs_page.tabs.log.log.follow(self.jobs.log(record.run.id, record.attempt.number))

    def read_files(self, run_id: str) -> None:
        """Read the files of the run on its machine."""
        record = self.record(run_id)
        with self.refusals_shown():
            provider = self.jobs.provider(record.run.request.machine)
            self.runs_page.tabs.files.files.read(record, provider, self.jobs.copies(run_id))

    def retrieve_files(self, attempt: Attempt, files: tuple[RemoteFile, ...]) -> None:
        """Retrieve the files chosen in the run's files."""
        with self.refusals_shown():
            self._then_read_files(attempt.run_id, self.jobs.retrieve(attempt, files))

    def copy(self, run_id: str, files: tuple[RemoteFile, ...]) -> None:
        """Copy the files chosen of a run that goes on."""
        with self.refusals_shown():
            self._then_read_files(run_id, self.jobs.copy(run_id, files))

    def remove_copies(self, run_id: str) -> None:
        """Remove the copies of a run's files."""
        with self.refusals_shown():
            self._then_read_files(run_id, self.jobs.remove_copies(run_id))

    def remove_run(self, run: StoredRun) -> None:
        """Remove the folder of an ended run from its machine."""
        with self.refusals_shown():
            self._then_read_files(run.attempt.run_id, self.jobs.remove([run]))

    def _then_read_files(self, run_id: str, job: Optional[Job[Any, Any]]) -> None:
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
        request = RunRequest(
            machine="",  # chosen next
            environment="",
            command=Command(SOLVER_NAME, (f"../inputs/{CASE_FILE}",)),
            input_folder=LocalPath(str(folder)),
        )
        self.choose_machine(request)

    def choose_machine(self, request: RunRequest) -> None:
        """Choose the machine of a new run: the case's, or a run's for "Run again on…".

        "Run again on…" opens on the run's machine and environment.
        """
        self._waiting = request
        choice = (
            MachineChoice(request.machine, environment=EnvironmentChoice(request.environment))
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

    def resources_chosen(self, request: RunRequest) -> None:
        """Retry with the resources chosen, or show the script of a new run."""
        run_id, self.retrying = self.retrying, None
        with self.refusals_shown():
            if run_id is not None:
                inputs = self._inputs(request)
                self._on_failure(self.jobs.retry(run_id, request.resources, inputs))
            else:
                self.main_view.preview.preview(request, self.jobs.provider(request.machine))

    def send(self, request: RunRequest) -> None:
        """Send the case: above the machine's limit, the user confirms first."""
        with self.refusals_shown():
            inputs = self._inputs(request)
            machine = self.machine(request.machine)
            if machine is not None and confirms_send(machine, inputs):
                self.main_view.send.confirm(request, inputs)
            else:
                self._run(request, inputs)

    def _inputs(self, request: RunRequest) -> FileList:
        """Return the inputs, with the case file as it is now: the next run may change it."""
        case = Path(request.input_folder) / CASE_FILE
        return self.jobs.inputs(request).holding([case])

    def _run(self, request: RunRequest, inputs: FileList) -> None:
        self._on_failure(self.jobs.run(request, inputs))

    def retry(self, run_id: str) -> None:
        """Try a run again: its files first if their choice waits, then its resources."""
        record = self.record(run_id)
        with self.refusals_shown():
            if record.transfer is TransferState.waiting_for_choice:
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
        self, attempt: Attempt, files: tuple[RemoteFile, ...], into: Optional[Path]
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
        screen.take_over_clicked.connect(self.take_over)
        connection = self.main_view.pages.machines.connection
        connection.versions_found.connect(self.save_versions)
        connection.cores_found.connect(screen.show_cores)
        self.model.runs.records.changed.connect(self.show_machines)

    def show_machines(self) -> None:
        """Show the machines, with the runs that hold each one."""
        try:
            machines = self.machines()
        except MachinesError as error:
            self.machines_screen.show_error(str(error))
            return
        records = self.model.runs.records
        self.machines_screen.show(
            machines,
            {m.name: records.holding(m.name) for m in machines},
            {m.name: records.retrieved(m.name) for m in machines},
        )

    def _update(self, change: Callable[[tuple[Machine, ...]], Sequence[Machine]]) -> None:
        update_machines(self.machines_path, self.local, change)
        self.show_machines()

    def save_machine(self, old: Optional[str], machine: Machine) -> None:
        """Save a machine added, imported or edited, under the rules of its runs."""

        def change(machines: tuple[Machine, ...]) -> list[Machine]:
            if old is None:
                return [*machines, machine]
            # the rules apply to the machine as the file has it now, with the runs as they are
            current = next(m for m in machines if m.name == old)
            check_change(current, machine, self.model.runs.records.holding(old))
            return [machine if m.name == old else m for m in machines]

        try:
            self._update(change)
        except MachinesError as error:
            raise RefusedError(str(error)) from error  # the dialog shows it, and stays open
        if old is None:
            self.test(machine)

    def remove_machine(self, name: str) -> None:
        """Remove a machine that no run holds."""

        def change(machines: tuple[Machine, ...]) -> list[Machine]:
            current = next(m for m in machines if m.name == name)
            check_change(current, None, self.model.runs.records.holding(name))
            return [m for m in machines if m.name != name]

        try:
            self._update(change)
        except MachinesError as error:
            self.machines_screen.show_error(str(error))

    def test(self, machine: Machine) -> None:
        """Test the connection to a machine, with the fake solver's checks."""
        self.main_view.pages.machines.connection.start(machine, self.hooks)

    def save_versions(self, name: str, versions: dict[str, str]) -> None:
        """Save the versions that Test connection found.

        Of the local machine, the app's own versions win: a version read is kept for an
        environment that the app gives without one.
        """
        self._update(lambda ms: [with_versions(m, versions) if m.name == name else m for m in ms])

    def read_stored(self, name: str) -> None:
        """Read the runs stored on a machine."""
        try:
            provider = self.jobs.provider(name)
        except (RequestRefusedError, MachinesError) as error:
            self.machines_screen.show_error(str(error))
            return
        self.machines_screen.read_stored(provider)

    def take_over(self, stored: StoredRun) -> None:
        """Take over a run that another computer holds, and add it to the study.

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

    def _then_read(self, job: Job[Any, Any]) -> None:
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
    run(ExampleMainView, build_model=Model, setup_model=connect, services=[CHECKS.service])


if __name__ == "__main__":
    main()
