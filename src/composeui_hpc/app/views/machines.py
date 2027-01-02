"""The Machines screen: the machines, their editing by the rules, and the runs stored on each one.

It shows what the app gives it and tells the app with its signals: the app holds
``machines.json``, the records and the ``RunJobs``, and wires them (see "Structure an app" in
ComposeUI's guide).
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Callable, Optional, Union, cast

import attrs
from attrs import Factory
from composeui.core.jobs import JobCanceledError, Task
from composeui.core.signal import Signal
from composeui.core.translation import TranslatedText, join_text
from composeui.core.view import (
    OMIT,
    STRETCH,
    Align,
    ButtonVariant,
    ButtonView,
    DialogKind,
    DialogView,
    DownloadedFile,
    DownloadView,
    FileUploadView,
    FormCheckBoxView,
    FormComboBoxView,
    FormInputView,
    FormIntInputView,
    FormLabel,
    FormTextAreaView,
    FormView,
    HorizontalView,
    LabelView,
    PageWidth,
    QtDialog,
    SelectionMode,
    SourceTableView,
    T,
    TableView,
    TabPage,
    TabView,
    TextRole,
    TextualDialog,
    TypedFormDialogView,
    VerticalView,
    WebDialog,
    child,
    define_view,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.jobs import read_stored_runs, read_stored_sizes, remove_kept_inputs
from composeui_hpc.app.views.connection import TestConnection, clear_test, translatable
from composeui_hpc.app.views.kept import KeptInputsDialog
from composeui_hpc.app.views.runs import execution_label
from composeui_hpc.app.views.texts import RowSource, login_invitation, ssh_failure_label
from composeui_hpc.app.views.transfers import size_text
from composeui_hpc.runner.check import CheckStep, CheckSucceeded
from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.machines import (
    MachinesError,
    SharedMachine,
    export_machine,
    import_machine,
)
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    Environment,
    ExecutionState,
    Local,
    Machine,
    MachineKind,
    Slurm,
)
from composeui_hpc.runner.providers.base import (
    Provider,
    StoredRun,
    StoredRuns,
    StoredSizes,
    UnreadableFolder,
)
from composeui_hpc.runner.serialization import UnreadableError
from composeui_hpc.runner.transport.errors import ConnectionFailedError, SSHErrorKind

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from composeui.core.jobs import Job
    from composeui.core.view import UploadedFile
    from typing_extensions import TypeAlias

    from composeui_hpc.app.login import ConnectionProgress
    from composeui_hpc.runner.inputs import KeptStudy

    _Kind: TypeAlias = Union[Local, SSH, WSL, Slurm]
    _Field: TypeAlias = Union[
        FormInputView, FormIntInputView, FormCheckBoxView, FormComboBoxView[MachineKind]
    ]
    """A field of the machine's form."""

__all__ = ["MachineDialog", "MachineRow", "MachinesScreen", "StoredRow"]

_LOGGER = logging.getLogger(__name__)
_MB = 1024 * 1024
_GB = 1024 * _MB
_ALL = "all"  # the cores field's text for ALL_CORES
#: the settings that a new machine starts with: the machine's own temporary folder, which the
#: user can change
_NEW_MACHINE = SharedMachine(
    name="",
    kind=MachineKind.ssh,
    tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (a folder on the machine, not here)
    address="",
)


def kind_label(kind: _Kind) -> str:
    """Return the name of a machine's kind, as the table shows it."""
    if isinstance(kind, Local):
        return T("This computer")
    if isinstance(kind, SSH):
        return T("SSH")
    if isinstance(kind, WSL):
        return T("WSL")
    if isinstance(kind, Slurm):
        return T("SLURM")
    assert_never(kind)


def _editable(kind: _Kind) -> bool:
    """Return whether the screen edits a machine of ``kind``.

    The app gives the local machine: only its workspace, cores and environments are edited.
    This version can't reach a WSL machine yet.
    """
    if isinstance(kind, (SSH, Local, Slurm)):
        return True
    if isinstance(kind, WSL):
        return False
    assert_never(kind)


def _read_runs(
    job: Job[Union[StoredRuns, ConnectionFailedError], None], provider: Provider
) -> Union[StoredRuns, ConnectionFailedError]:
    """Return the runs, or why ``ssh`` failed: the function of a job.

    A machine that can't be reached is an everyday case, such as before the first login. An error
    of the job would log it as a bug of the app, with its traceback.
    """
    try:
        return read_stored_runs(cast("Job[StoredRuns, None]", job), provider)
    except ConnectionFailedError as error:
        reason = ssh_failure_label(error.kind)
        _LOGGER.warning("The runs of %s couldn't be read: %s", provider.machine.name, reason)
        return error


def _read_sizes(
    job: Job[Union[StoredSizes, ConnectionFailedError], None], provider: Provider
) -> Union[StoredSizes, ConnectionFailedError]:
    """Return the sizes, or why ``ssh`` failed, as ``_read_runs`` does."""
    try:
        return read_stored_sizes(cast("Job[StoredSizes, None]", job), provider)
    except ConnectionFailedError as error:
        reason = ssh_failure_label(error.kind)
        _LOGGER.warning("The sizes on %s couldn't be read: %s", provider.machine.name, reason)
        return error


def _same_settings(one: Machine, other: Machine) -> bool:
    """Return whether they are one machine, whatever the versions that Test connection found."""
    bare = [
        attrs.evolve(
            machine, environments=tuple(attrs.evolve(e, version=None) for e in machine.environments)
        )
        for machine in (one, other)
    ]
    return bare[0] == bare[1]


def _shared(kind: _Kind) -> bool:
    """Return whether a machine of ``kind`` is exported: every app has the local one."""
    if isinstance(kind, (SSH, WSL, Slurm)):
        return True
    if isinstance(kind, Local):
        return False
    assert_never(kind)


def _cores_text(machine: Machine) -> str:
    if isinstance(machine.kind, Slurm):
        return ""  # SLURM chooses them
    cores = machine.kind.cores
    return _ALL if cores is ALL_CORES else format_cores(cores)


@attrs.frozen
class MachineRow:
    """A machine as its table shows it."""

    name: str
    kind: str
    address: str
    cores: str
    environments: str

    @classmethod
    def of(cls, machine: Machine, allowed: Optional[tuple[int, ...]] = None) -> MachineRow:
        """Return the row of ``machine``: each environment with its version, once tested.

        ``allowed`` gives the cores that Test connection found for a machine without a core
        list: they show after ``all``, as ``all — 0-5``.
        """
        kind = machine.kind
        cores = _cores_text(machine)
        return cls(
            name=machine.name,
            kind=kind_label(kind),
            address="" if isinstance(kind, Local) else kind.address,
            cores=cores if allowed is None else f"{cores} — {format_cores(allowed)}",
            environments=", ".join(
                f"{env.name} — {env.version}" if env.version else env.name
                for env in machine.environments
            ),
        )


_MACHINE_HEADERS = {
    "name": T("Machine"),
    "kind": T("Kind"),
    "address": T("Address"),
    "cores": T("Cores"),
    "environments": T("Environments"),
}


@attrs.frozen
class StoredRow:
    """A folder of a machine's workspace as its table shows it, read or not.

    A folder that can't be read has no run, environment or state: ``problem`` says why.
    ``size_mb`` is ``None`` until its size is read. It is a number, so that the table sorts by it.
    """

    folder: str
    run: str
    environment: str
    started_by: str
    holder: str
    execution: str
    retrieved_by: str
    size_mb: Optional[float]
    problem: str

    @classmethod
    def of_run(
        cls,
        run: StoredRun,
        size: Optional[int] = None,
        *,
        cannot_start_yet: Optional[Mapping[str, Optional[str]]] = None,
    ) -> StoredRow:
        """Return the row of a run read from its folder.

        A run that waits shows why its last launch failed. For a run that this computer launches,
        ``cannot_start_yet`` says it, or ``None``: its records know when the reason is over. For
        another computer's, the folder says it.
        """
        problems = [] if run.problem is None else [str(run.problem)]
        if run.other_app:
            problems.append("Another app on this computer took the run over.")
        state = run.state
        if state is not None and state.execution is ExecutionState.waiting_for_cores:
            state = attrs.evolve(
                state, reason=(cannot_start_yet or {}).get(run.attempt.name, state.reason)
            )
            problems.extend([] if state.reason is None else [state.reason])
        return cls(
            folder=run.ref.folder.name,
            run=run.attempt.run_id,
            environment=run.attempt.request.environment,
            started_by=run.computer,
            holder=run.holder or "",
            execution=execution_label(state),
            retrieved_by=", ".join(sorted({retrieval.computer for retrieval in run.retrieved})),
            size_mb=_in_mb(size),
            problem=" ".join(problems),
        )

    @classmethod
    def of_unreadable(cls, folder: UnreadableFolder, size: Optional[int] = None) -> StoredRow:
        """Return the row of a folder whose ``request.json`` can't be read, with the reason."""
        return cls(
            folder=folder.ref.folder.name,
            run="",
            environment="",
            started_by="",
            holder=folder.holder or "",
            execution="",
            retrieved_by=", ".join(sorted({retrieval.computer for retrieval in folder.retrieved})),
            size_mb=_in_mb(size),
            problem=str(folder.problem),
        )


def _in_mb(size: Optional[int]) -> Optional[float]:
    return None if size is None else size / _MB


_STORED_HEADERS = {
    "folder": T("Folder"),
    "run": T("Run"),
    "environment": T("Environment"),
    "started_by": T("Started by"),
    "holder": T("Held by"),
    "execution": T("Execution"),
    "retrieved_by": T("Retrieved by"),
    "size_mb": T("Size (MB)"),
    "problem": T("Problem"),
}


# ---------------------------------------------------------------------------------------------
# The machine's dialog


def _is_folder(text: str, *, local: bool) -> bool:
    """Return whether ``text`` is a full path: from ``/``, or on this computer from ``C:/``.

    The local machine's folders are this computer's: on Windows, the app writes them with a
    drive.
    """
    return text.startswith("/") or (local and PureWindowsPath(text).is_absolute())


def _environment(name: str, path: str, setup: str, before: Optional[Environment]) -> Environment:
    """Return the environment of these texts; it keeps the version ``before`` had.

    A new name or folder drops the version: the next Test connection reads it again.
    """
    name, folder = name.strip(), PurePosixPath(path.strip())
    same = before is not None and (before.name, before.path) == (name, folder)
    return Environment(
        name=name,
        path=folder,
        setup=tuple(line for line in setup.splitlines() if line.strip()),
        version=before.version if same and before is not None else None,
    )


@define_view
class ConnectionForm(FormView):
    """How to reach the machine: its name, its kind, its address and its folders.

    Then what its kind needs: the cores and the cgroup, or the settings of the SLURM cluster.
    """

    name: FormInputView = child(FormInputView, label=T("Name"))
    kind: FormComboBoxView[MachineKind] = child(
        FormComboBoxView[MachineKind],
        label=FormLabel(
            T("Kind"), T("SSH: a Linux machine. SLURM: a cluster, reached on its login node")
        ),
    )
    address: FormInputView = child(
        FormInputView,
        label=FormLabel(T("Address"), T("user@host, or a Host of ~/.ssh/config")),
    )
    workspace: FormInputView = child(
        FormInputView,
        label=FormLabel(T("Workspace"), T("The folder on the machine where the run folders go")),
    )
    tmpdir: FormInputView = child(FormInputView, label=T("Temporary folder"))
    cores: FormInputView = child(
        FormInputView,
        label=FormLabel(T("Cores"), T("A core list, such as 0-15 or 0-7,32-39, or all")),
        text=_ALL,
    )
    memory_cgroup: FormInputView = child(
        FormInputView,
        label=FormLabel(
            T("Memory cgroup"),
            T(
                "A cgroup that the administrator gave the account, such as /sys/fs/cgroup/runs. "
                "Empty: systemd-run --user caps the memory, where it works"
            ),
        ),
    )
    partition: FormInputView = child(
        FormInputView,
        label=FormLabel(T("Partition"), T("Empty: the cluster's default partition")),
    )
    account: FormInputView = child(
        FormInputView,
        label=FormLabel(T("Account"), T("The account that SLURM charges. Empty: your default")),
    )
    qos: FormInputView = child(
        FormInputView,
        label=FormLabel(T("QOS"), T("The quality of service. Empty: your default")),
    )
    constraint: FormInputView = child(
        FormInputView,
        label=FormLabel(T("Constraint"), T("What the nodes must have. Empty: any node")),
    )
    options: FormInputView = child(
        FormInputView,
        label=FormLabel(
            T("Other options"),
            T("Long options of sbatch, separated by spaces, such as --gres=gpu:1"),
        ),
    )


@define_view
class ConnectionTab(TabPage):
    """The tab of the machine's connection."""

    form: ConnectionForm = Factory(ConnectionForm)


@define_view
class EnvironmentButtons(HorizontalView):
    """Add an environment, or remove the one selected."""

    add: ButtonView = child(ButtonView, text=T("Add environment"))
    remove: ButtonView = child(
        ButtonView, text=T("Remove"), variant=ButtonVariant.DANGER, is_enabled=False
    )


@define_view
class SetupForm(FormView):
    """The setup lines of the environment selected."""

    setup: FormTextAreaView = child(
        FormTextAreaView,
        label=FormLabel(
            T("Setup lines"),
            T("Run before the solver, one per line, such as module load openmpi"),
        ),
        is_enabled=False,
    )


#: the columns of the environments' table
_ENVIRONMENT, _FOLDER = 0, 1


@define_view
class EnvironmentsTab(TabPage):
    """The machine's environments: a row each, then the setup lines of the one selected.

    It keeps each environment as the machine had it, and its setup lines, by its row.
    """

    table: TableView = child(
        TableView,
        headers=[T("Environment"), T("Folder")],
        editable_columns=[_ENVIRONMENT, _FOLDER],
    )
    buttons: EnvironmentButtons = Factory(EnvironmentButtons)
    setup_form: SetupForm = Factory(SetupForm)
    #: by row: the environment as the machine had it, None for a new one, and its setup lines.
    #: Private: a renderer draws each public field
    _before: list[Optional[Environment]] = attrs.field(
        factory=list, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _setups: list[str] = attrs.field(
        factory=list, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Show the setup lines of the row selected, and keep what the user types in them."""
        super().__attrs_post_init__()
        self.table.selection_changed.connect(lambda _rows: self._show_setup())
        self.setup_form.setup.text_edited.connect(self._keep_setup)
        self.buttons.add.clicked.connect(self.add)
        self.buttons.remove.clicked.connect(self._remove)

    def fill(self, environments: Iterable[Environment]) -> None:
        """Show ``environments``, in place of those shown, the first one selected."""
        shown = tuple(environments)
        self._before = list(shown)
        self._setups = ["\n".join(environment.setup) for environment in shown]
        self.table.rows = [[environment.name, environment.path.as_posix()] for environment in shown]
        self._select(0 if shown else None)

    def add(self) -> None:
        """Add a row for a new environment, after the others, and select it."""
        self._before = [*self._before, None]
        self._setups = [*self._setups, ""]
        self.table.rows = [*self.table.rows, ["", ""]]
        self._select(len(self._before) - 1)

    def environments(self) -> tuple[Environment, ...]:
        """Return the environments of the rows, in order."""
        return tuple(
            _environment(row[_ENVIRONMENT], row[_FOLDER], setup, before)
            for row, setup, before in zip(self.table.rows, self._setups, self._before)
        )

    def _selected(self) -> Optional[int]:
        rows = self.table.selected_rows
        return rows[0] if rows else None

    def _select(self, row: Optional[int]) -> None:
        self.table.selected_rows = [] if row is None else [row]
        self._show_setup()

    def _show_setup(self) -> None:
        row = self._selected()
        setup = self.setup_form.setup
        setup.text = "" if row is None else self._setups[row]
        setup.is_enabled = self.buttons.remove.is_enabled = row is not None

    def _keep_setup(self, text: str) -> None:
        row = self._selected()
        if row is not None:
            self._setups = [
                text if index == row else lines for index, lines in enumerate(self._setups)
            ]

    def _remove(self) -> None:
        row = self._selected()
        if row is None:
            return
        self._before = [*self._before[:row], *self._before[row + 1 :]]
        self._setups = [*self._setups[:row], *self._setups[row + 1 :]]
        self.table.rows = [*self.table.rows[:row], *self.table.rows[row + 1 :]]
        self._select(min(row, len(self._before) - 1) if self._before else None)


@define_view
class TransfersForm(FormView):
    """How the files go to the machine and come back."""

    compress: FormCheckBoxView = child(
        FormCheckBoxView, label=T("Compression"), text=T("Compress the transfers")
    )
    send_confirm_mb: FormIntInputView = child(
        FormIntInputView, label=T("Confirm a send above"), unit=T("MB"), minimum=0
    )
    retrieve_choose_mb: FormIntInputView = child(
        FormIntInputView,
        label=T("Choose the files to retrieve above"),
        unit=T("MB"),
        minimum=0,
    )
    remove_after_retrieval: FormCheckBoxView = child(
        FormCheckBoxView,
        label=T("After retrieval"),
        text=T("Remove the remote copy once everything is retrieved"),
    )
    workspace_warn_gb: FormIntInputView = child(
        FormIntInputView,
        label=T("Warn when the workspace passes"),
        unit=T("GB"),
        minimum=0,
    )
    keep_inputs_gb: FormIntInputView = child(
        FormIntInputView,
        label=T("Keep big inputs for the next runs, up to"),
        unit=T("GB"),
        minimum=0,
    )


@define_view
class TransfersTab(TabPage):
    """The tab of the machine's transfers."""

    form: TransfersForm = Factory(TransfersForm)


@define_view
class MachineTabs(TabView):
    """The machine's settings, a tab per topic."""

    connection: ConnectionTab = child(ConnectionTab, title=T("Connection"))
    environments: EnvironmentsTab = child(EnvironmentsTab, title=T("Environments"))
    transfers: TransfersTab = child(TransfersTab, title=T("Transfers"))


@define_view
class MachineForm(FormView):
    """The settings of a machine: how to reach it, its environments, its transfers."""

    tabs: MachineTabs = Factory(MachineTabs)
    #: whether the form holds the local machine. Private: a renderer draws each public field
    _local: bool = attrs.field(
        default=False, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Check each field as the user types."""
        super().__attrs_post_init__()
        self.kind.values = {T("SSH"): MachineKind.ssh, T("SLURM"): MachineKind.slurm}
        self.kind.value = MachineKind.ssh
        self.kind.value_changed.connect(self._choose_kind)
        for row in (self.partition, self.account, self.qos, self.constraint, self.options):
            row.set_validator(self._check_slurm(row), row.text_edited)
        self._show_kind()
        for row in (self.name, self.address):
            row.set_validator(_required(row), row.text_edited)
        # a row keeps one validator
        self.workspace.set_validator(self._check_workspace, self.workspace.text_edited)
        self.tmpdir.set_validator(self._absolute(self.tmpdir), self.tmpdir.text_edited)
        self.cores.set_validator(self._check_cores, self.cores.text_edited)
        self.memory_cgroup.set_validator(
            self._absolute(self.memory_cgroup), self.memory_cgroup.text_edited
        )
        for number in (
            self.send_confirm_mb,
            self.retrieve_choose_mb,
            self.workspace_warn_gb,
            self.keep_inputs_gb,
        ):
            number.set_validator(_count(number), number.text_edited)

    @property
    def name(self) -> FormInputView:
        """The machine's name, on the Connection tab."""
        return self.tabs.connection.form.name

    @property
    def address(self) -> FormInputView:
        """The machine's address, on the Connection tab."""
        return self.tabs.connection.form.address

    @property
    def kind(self) -> FormComboBoxView[MachineKind]:
        """The machine's kind, on the Connection tab: SSH or SLURM."""
        return self.tabs.connection.form.kind

    @property
    def partition(self) -> FormInputView:
        """The cluster's partition, on the Connection tab."""
        return self.tabs.connection.form.partition

    @property
    def account(self) -> FormInputView:
        """The account that SLURM charges, on the Connection tab."""
        return self.tabs.connection.form.account

    @property
    def qos(self) -> FormInputView:
        """The cluster's quality of service, on the Connection tab."""
        return self.tabs.connection.form.qos

    @property
    def constraint(self) -> FormInputView:
        """What the cluster's nodes must have, on the Connection tab."""
        return self.tabs.connection.form.constraint

    @property
    def options(self) -> FormInputView:
        """The other options of ``sbatch``, on the Connection tab."""
        return self.tabs.connection.form.options

    @property
    def workspace(self) -> FormInputView:
        """The machine's workspace, on the Connection tab."""
        return self.tabs.connection.form.workspace

    @property
    def tmpdir(self) -> FormInputView:
        """The machine's temporary folder, on the Connection tab."""
        return self.tabs.connection.form.tmpdir

    @property
    def cores(self) -> FormInputView:
        """The machine's cores, on the Connection tab."""
        return self.tabs.connection.form.cores

    @property
    def memory_cgroup(self) -> FormInputView:
        """The cgroup that caps the machine's runs, on the Connection tab."""
        return self.tabs.connection.form.memory_cgroup

    @property
    def environments(self) -> EnvironmentsTab:
        """The machine's environments, on their tab."""
        return self.tabs.environments

    @property
    def compress(self) -> FormCheckBoxView:
        """Whether the transfers are compressed, on the Transfers tab."""
        return self.tabs.transfers.form.compress

    @property
    def send_confirm_mb(self) -> FormIntInputView:
        """The size above which a send asks first, on the Transfers tab."""
        return self.tabs.transfers.form.send_confirm_mb

    @property
    def retrieve_choose_mb(self) -> FormIntInputView:
        """The size above which the user chooses the files to retrieve, on the Transfers tab."""
        return self.tabs.transfers.form.retrieve_choose_mb

    @property
    def remove_after_retrieval(self) -> FormCheckBoxView:
        """Whether the remote copy goes once retrieved, on the Transfers tab."""
        return self.tabs.transfers.form.remove_after_retrieval

    @property
    def workspace_warn_gb(self) -> FormIntInputView:
        """The workspace's size that warns, on the Transfers tab."""
        return self.tabs.transfers.form.workspace_warn_gb

    @property
    def keep_inputs_gb(self) -> FormIntInputView:
        """The size of the inputs that the machine keeps, on the Transfers tab."""
        return self.tabs.transfers.form.keep_inputs_gb

    def fill(self, machine: Union[Machine, SharedMachine]) -> None:
        """Fill the fields with ``machine``; a shared machine leaves the personal ones empty."""
        self.name.text = machine.name
        self.tmpdir.text = machine.tmpdir.as_posix()
        self.compress.is_checked = machine.compress
        self.send_confirm_mb.value = machine.send_confirm_mb
        self.retrieve_choose_mb.value = machine.retrieve_choose_mb
        self.remove_after_retrieval.is_checked = machine.remove_after_retrieval
        self.workspace_warn_gb.value = machine.workspace_warn_gb
        self.keep_inputs_gb.value = machine.keep_inputs_gb
        cgroup = machine.memory_cgroup
        self.memory_cgroup.text = "" if cgroup is None else cgroup.as_posix()
        self.environments.fill(machine.environments)
        self._local = isinstance(machine, Machine) and isinstance(machine.kind, Local)
        if isinstance(machine, SharedMachine):
            self.address.text = machine.address
            self.workspace.text = ""
            self.cores.text = ""
            self._fill_slurm(machine if machine.kind is MachineKind.slurm else None)
        else:
            kind = machine.kind
            self.address.text = "" if isinstance(kind, Local) else kind.address
            self.workspace.text = machine.workspace.as_posix()
            self.cores.text = _cores_text(machine)
            self._fill_slurm(kind if isinstance(kind, Slurm) else None)

    def _fill_slurm(self, cluster: Union[Slurm, SharedMachine, None]) -> None:
        """Fill the kind and the settings of a cluster, or empty them for another machine."""
        self.kind.value = MachineKind.ssh if cluster is None else MachineKind.slurm
        self.partition.text = (cluster and cluster.partition) or ""
        self.account.text = (cluster.account or "") if isinstance(cluster, Slurm) else ""
        self.qos.text = (cluster and cluster.qos) or ""
        self.constraint.text = (cluster and cluster.constraint) or ""
        self.options.text = " ".join(cluster.options) if cluster else ""
        self._show_kind()

    def _choose_kind(self, *_args: object) -> None:
        """Show the fields of the kind that the user chose: a cluster left the cores empty."""
        self._show_kind()
        if self.kind.value is MachineKind.ssh and not self.cores.text.strip():
            self.cores.text = _ALL

    def _show_kind(self) -> None:
        """Show the fields of the kind chosen. The checks leave out a hidden field."""
        slurm = self.kind.value is MachineKind.slurm
        self.kind.is_visible = not self._local
        for row in (self.cores, self.memory_cgroup):
            row.is_visible = not slurm
        for row in (self.partition, self.account, self.qos, self.constraint, self.options):
            row.is_visible = slurm

    def _slurm(self) -> Slurm:
        """Return the cluster of the fields. Raise ``ValueError`` for a value that it refuses."""

        def text(row: FormInputView) -> Optional[str]:
            return row.text.strip() or None

        return Slurm(
            address=self.address.text.strip(),
            partition=text(self.partition),
            account=text(self.account),
            qos=text(self.qos),
            constraint=text(self.constraint),
            options=tuple(self.options.text.split()),
        )

    def _machine_kind(self) -> Union[SSH, Slurm]:
        if self.kind.value is MachineKind.slurm:
            return self._slurm()
        text = self.cores.text.strip()
        cores = ALL_CORES if text == _ALL else parse_cores(text)
        return SSH(address=self.address.text.strip(), cores=cores)

    def machine(self) -> Machine:
        """Return the machine of the fields, SSH or SLURM, once the form's checks pass."""
        kind = self._machine_kind()
        cgroup = "" if isinstance(kind, Slurm) else self.memory_cgroup.text.strip()
        return Machine(
            name=self.name.text.strip(),
            kind=kind,
            workspace=PurePosixPath(self.workspace.text.strip()),
            tmpdir=PurePosixPath(self.tmpdir.text.strip()),
            compress=self.compress.is_checked,
            send_confirm_mb=self.send_confirm_mb.value or 0,
            retrieve_choose_mb=self.retrieve_choose_mb.value or 0,
            remove_after_retrieval=self.remove_after_retrieval.is_checked,
            workspace_warn_gb=self.workspace_warn_gb.value or 0,
            keep_inputs_gb=self.keep_inputs_gb.value or 0,
            environments=self.environments.environments(),
            memory_cgroup=PurePosixPath(cgroup) if cgroup else None,
        )

    @property
    def is_local(self) -> bool:
        """Return whether the form holds the local machine, whose folders are this computer's."""
        return self._local

    def _absolute(self, row: FormInputView) -> Callable[[], Optional[str]]:
        def check() -> Optional[str]:
            text = row.text.strip()
            # a field that the dialog locks keeps the machine's value
            checked = row.is_enabled and row.is_visible and text
            if checked and not _is_folder(text, local=self._local):
                # a change of language checks the row again before it reaches the form
                return row.tr("A folder on the machine starts with /.")
            return None

        return check

    def _check_workspace(self) -> Optional[str]:
        return _required(self.workspace)() or self._absolute(self.workspace)()

    def _check_slurm(self, row: FormInputView) -> Callable[[], Optional[str]]:
        def check() -> Optional[str]:
            if not row.is_visible:
                return None
            options = row.text.split() if row is self.options else ()
            text = None if row is self.options else row.text.strip() or None
            try:
                Slurm(address="", partition=text, options=tuple(options))
            except ValueError:
                if row is self.options:
                    return row.tr(
                        "Write long options with their value after =, such as --gres=gpu:1. "
                        "ComposeUI HPC sets the job's name, output and requeue itself."
                    )
                return row.tr("No space, quote, backslash or # here.")
            return None

        return check

    def _check_cores(self) -> Optional[str]:
        text = self.cores.text.strip()
        if text == _ALL or not self.cores.is_visible:
            return None
        try:
            parse_cores(text)
        except CoreListError as error:
            texts = [translatable(text) for text in (error.message, error.help) if text]
            # a change of language checks the row again before it reaches the form
            return join_text(" ", texts).translated(self.cores.tr)
        return None


def _required(row: FormInputView) -> Callable[[], Optional[str]]:
    def check() -> Optional[str]:
        # a field that the dialog locks keeps the machine's value, such as the local one's
        # empty address
        return row.tr("Required.") if row.is_enabled and not row.text.strip() else None

    return check


def _count(row: FormIntInputView) -> Callable[[], Optional[str]]:
    def check() -> Optional[str]:
        if row.value is None or row.value < 0:
            return row.tr("A number of 0 or more is required.")
        return None

    return check


@define_view
class MachineDialog(TypedFormDialogView[MachineForm]):
    """The dialog that adds a machine, imports one, or edits one by the rules of its runs.

    While the machine has runs that hold it, its name, kind, address and workspace can't change:
    their fields are disabled, and the dialog's text names the runs. Of the local machine, which
    the app gives, only the workspace, the cores and the environments can change.

    Save checks the environments: a row being filled in shows no error before. Once Save is
    refused for them, each change of the rows checks them again, until they pass.
    """

    form: MachineForm = Factory(MachineForm)
    #: the machine edited, None for a new one, and the names of the other machines: a name
    #: can't be taken twice. Private: a renderer draws each public field
    _editing: Optional[Machine] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _taken: tuple[str, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: why Save refused the environments, None while nothing is to correct. The dialog's check
    #: gives it as it is: typing the machine's name runs that check too
    _environments_error: Optional[TranslatedText] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Check that the name is free, and the environments' names and folders."""
        super().__attrs_post_init__()
        self.qt = QtDialog(size=(700, None))
        self.textual = TextualDialog(width=130)
        self.web = WebDialog(width=PageWidth.WIDE)
        self.accept_text = T("Save")
        self.add_check(self._name_is_free, self.form.name.text_edited)
        self.add_check(self._environments_refused)
        # the tab's own handlers run first: its rows have changed
        environments = self.form.environments
        environments.table.cell_edit_applied.connect(self._correct_environments)
        environments.buttons.add.clicked.connect(self._correct_environments)
        environments.buttons.remove.clicked.connect(self._correct_environments)

    @override
    def check(self) -> None:
        """Run every check now, the environments' included."""
        self._environments_error = self._check_environments()
        super().check()

    @property
    def editing(self) -> Optional[Machine]:
        """Return the machine edited, ``None`` for a new one."""
        return self._editing

    def add(self, taken: Iterable[str]) -> None:
        """Open the dialog for a new machine, among the machines named ``taken``."""
        self._lock()
        self._open(self.tr("Add a machine"), "", None, taken, _NEW_MACHINE)

    def import_shared(self, shared: SharedMachine, taken: Iterable[str]) -> None:
        """Open the dialog for an imported machine: the user fills in the personal settings."""
        self._lock()
        self._open(
            self.tr("Import a machine"),
            self.tr(
                "Add your user name to the address, then fill in the workspace and the account."
            )
            if shared.kind is MachineKind.slurm
            else self.tr(
                "Add your user name to the address, then fill in the workspace and the cores."
            ),
            None,
            taken,
            shared,
        )

    def edit(self, machine: Machine, taken: Iterable[str], holding: Sequence[str]) -> None:
        """Open the dialog on ``machine``, whose runs ``holding`` lock the fields that find them."""
        texts = []
        if isinstance(machine.kind, Local):
            texts.append(
                T(
                    "The app gives this machine: only its workspace, its cores and its "
                    "environments can change. Your environments are added to the app's, and "
                    "win over one of the same name."
                )
            )
        if holding:
            texts.append(
                T(
                    "The name, the kind, the address and the workspace can't change while these "
                    "runs go on or aren't retrieved: {runs}."
                ).format(runs=", ".join(holding))
            )
        self._lock(
            *(self._app_fields if isinstance(machine.kind, Local) else ()),
            *(self._run_fields if holding else ()),
        )
        self._open(
            self.tr("Edit {name}").format(name=machine.name),
            join_text(" ", texts).translated(self.tr),
            machine,
            taken,
            machine,
        )

    def machine(self) -> Machine:
        """Return the machine of the fields, once the form's checks pass.

        The local machine keeps all but its workspace, cores and environments.
        """
        machine = self.form.machine()
        editing = self._editing
        if editing is None or not isinstance(editing.kind, Local):
            return machine
        text = self.form.cores.text.strip()
        return attrs.evolve(
            editing,
            kind=Local(cores=ALL_CORES if text == _ALL else parse_cores(text)),
            workspace=machine.workspace,
            environments=machine.environments,
        )

    @property
    def _run_fields(self) -> tuple[_Field, ...]:
        """Return the fields that find the machine's runs (``RUN_FIELDS``)."""
        form = self.form
        return (form.name, form.kind, form.address, form.workspace)

    @property
    def _app_fields(self) -> tuple[_Field, ...]:
        """Return the fields of the local machine that the app gives, which never change."""
        form = self.form
        return (
            form.name,
            form.kind,
            form.address,
            form.tmpdir,
            form.memory_cgroup,
            form.compress,
            form.send_confirm_mb,
            form.retrieve_choose_mb,
            form.remove_after_retrieval,
            form.workspace_warn_gb,
            form.keep_inputs_gb,
        )

    def _open(
        self,
        title: str,
        text: str,
        editing: Optional[Machine],
        taken: Iterable[str],
        filled: Union[Machine, SharedMachine],
    ) -> None:
        self.title, self.text, self._editing = title, text, editing
        # without the errors of the machine shown before
        self._taken, self._environments_error = (), None
        self.validate()
        self._taken = tuple(name for name in taken if editing is None or name != editing.name)
        self.form.fill(filled)
        self.open()

    def _lock(self, *fields: _Field) -> None:
        """Disable ``fields`` and no other.

        Call it before the dialog opens: the opening runs again the checks that failed, and they
        pass a locked field.
        """
        for field in (self.form.workspace, *self._app_fields):
            field.is_enabled = True
        for field in fields:
            field.is_enabled = False

    def _name_is_free(self) -> Optional[str]:
        name = self.form.name.text.strip()
        if name in self._taken:
            return self.tr("Another machine is named {name}.").format(name=name)
        return None

    def _correct_environments(self, *_args: object) -> None:
        """Check the environments again, once Save refused them."""
        if self._environments_error is not None:
            self._environments_error = self._check_environments()
            self.validate()

    def _environments_refused(self) -> Optional[str]:
        """Return why Save refused the environments, in the language set since."""
        error = self._environments_error
        return None if error is None else error.translated(self.tr)

    def _check_environments(self) -> Optional[TranslatedText]:
        names: set[str] = set()
        for environment in self.form.environments.environments():
            if not environment.name:
                return T("Each environment needs a name.")
            if environment.name in names:
                return T("Two environments are named {name}.").format(name=environment.name)
            names.add(environment.name)
            if not _is_folder(environment.path.as_posix(), local=self.form.is_local):
                return T("The folder of the environment {name} starts with /.").format(
                    name=environment.name
                )
        return None


# ---------------------------------------------------------------------------------------------
# The screen


@define_view
class MachineButtons(HorizontalView):
    """The actions on the machines: add, import, and those on the machine selected."""

    add: ButtonView = child(ButtonView, text=T("Add…"))
    # as wide as its button, as the others: with a share of the row, the web lets it shrink
    # below its text. The dialog that it opens names the file: no name beside the button
    import_: FileUploadView = attrs.field(
        factory=lambda: FileUploadView(
            extensions={T("Machine"): (".json",)}, browse_text=T("Import…"), empty_text=""
        ),
        metadata={STRETCH: 0},
    )
    edit: ButtonView = child(ButtonView, text=T("Edit…"), is_enabled=False)
    test: ButtonView = child(ButtonView, text=T("Test connection"), is_enabled=False)
    export: DownloadView = child(DownloadView, text=T("Export…"), is_enabled=False)
    remove: ButtonView = child(
        ButtonView, text=T("Remove"), variant=ButtonVariant.DANGER, is_enabled=False
    )


@define_view
class StoredButtons(HorizontalView):
    """The actions on the runs stored on the machine selected, and on the inputs that it keeps."""

    align = Align.END

    refresh: ButtonView = child(ButtonView, text=T("Refresh"), is_enabled=False)
    take_over: ButtonView = child(ButtonView, text=T("Take over"), is_enabled=False)
    remove_retrieved: ButtonView = child(
        ButtonView,
        text=T("Remove all retrieved"),
        variant=ButtonVariant.DANGER,
        is_enabled=False,
    )
    remove: ButtonView = child(
        ButtonView, text=T("Remove runs"), variant=ButtonVariant.DANGER, is_enabled=False
    )
    remove_kept_inputs: ButtonView = child(
        ButtonView, text=T("Remove kept inputs…"), variant=ButtonVariant.DANGER, is_enabled=False
    )


@define_view
class StoredTab(TabPage):
    """The runs stored on the machine selected."""

    stored_title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    stored_total: LabelView = child(LabelView, is_visible=False)
    stored: SourceTableView = child(
        SourceTableView,
        selection_mode=SelectionMode.MULTIPLE,
        column_formats={"size_mb": ",.2f"},
    )
    stored_notice: LabelView = child(LabelView, is_visible=False)
    stored_buttons: StoredButtons = Factory(StoredButtons)


@define_view
class TestTab(TabPage):
    """Test connection of the machine selected."""

    connection: TestConnection = Factory(TestConnection)


@define_view
class SelectionTabs(TabView):
    """What the screen shows of the machine selected: its runs, and Test connection."""

    stored: StoredTab = child(StoredTab, title=T("Stored runs"))
    connection: TestTab = child(TestTab, title=T("Test connection"))


@define_view
class MachinesScreen(VerticalView):
    """The machines, their editing, and two tabs about the machine selected.

    The tabs are the runs stored on it, and ``connection``, its Test connection. Another machine
    selected, or an edit of this one, clears the test and ends it.

    Give it the machines with ``show``, with the runs that hold each one, again after each
    change, and before the test of a new one. The app does the work that its signals ask for:

    - ``machine_saved`` gives the old name, ``None`` for a new machine, and the machine to
      save. The app saves it under the rules of ``check_change``: a ``RefusedError`` that it
      raises shows in the dialog, which stays open.
    - ``machine_removed`` gives the name of the machine to remove, once the user confirms.
    - ``test_clicked`` gives the machine to test: the app calls ``connection.start``, which opens
      the tab. Give ``show_cores`` what the test found.
    - ``stored_runs_wanted`` gives the machine whose runs to read: the app calls
      ``read_stored`` with its provider. It comes again once a test logs in, when ``ssh`` failed,
      and when the runs given to ``show`` say that one started, was retrieved or left the machine.
    - ``remove_runs_clicked`` and ``take_over_clicked`` give the runs to remove, once the
      user confirms, and the run to take over.
    - ``remove_retrieved_clicked`` gives the runs of "Remove all retrieved", once the user
      confirms: those retrieved that this computer holds. ``RunJobs.remove_retrieved`` keeps
      those whose results are no longer here.

    A folder that can't be read shows with its reason, at its place: nothing acts on it.

    The screen reads the sizes itself, once the runs show. It warns when the workspace holds
    more than the machine's ``workspace_warn_gb``. Without the sizes, the runs stay usable.
    The screen itself also removes the inputs that the machine keeps, for the studies that the
    user ticks.
    """

    # the machine selected and what the tabs show of it stay out of the study: they are about the
    # machines of this computer, and Open would select one and leave the runs of another
    machines: SourceTableView = attrs.field(factory=SourceTableView, metadata={OMIT: True})
    machine_buttons: MachineButtons = attrs.field(factory=MachineButtons, metadata={OMIT: True})
    notice: LabelView = child(LabelView, role=TextRole.ERROR, is_visible=False)
    tabs: SelectionTabs = attrs.field(factory=SelectionTabs, metadata={OMIT: True})
    editor: MachineDialog = Factory(MachineDialog)
    confirm: DialogView = child(DialogView, kind=DialogKind.CONFIRM, is_destructive=True)
    kept_inputs: KeptInputsDialog = Factory(KeptInputsDialog)
    machine_saved: Signal[Optional[str], Machine] = Factory(Signal[Optional[str], Machine])
    machine_removed: Signal[str] = Factory(Signal[str])
    test_clicked: Signal[Machine] = Factory(Signal[Machine])
    stored_runs_wanted: Signal[str] = Factory(Signal[str])
    remove_runs_clicked: Signal[tuple[StoredRun, ...]] = Factory(Signal[tuple[StoredRun, ...]])
    remove_retrieved_clicked: Signal[tuple[StoredRun, ...]] = Factory(Signal[tuple[StoredRun, ...]])
    take_over_clicked: Signal[StoredRun] = Factory(Signal[StoredRun])
    #: the sources of the tables, kept typed: a table's field holds any source
    _machine_source: RowSource[MachineRow] = attrs.field(
        factory=lambda: RowSource(MachineRow, _MACHINE_HEADERS, id_field="name"),
        init=False,
        repr=False,
        eq=False,
        metadata={OMIT: True},
    )
    _stored_source: RowSource[StoredRow] = attrs.field(
        factory=lambda: RowSource(StoredRow, _STORED_HEADERS, id_field="folder"),
        init=False,
        repr=False,
        eq=False,
        metadata={OMIT: True},
    )
    #: the machines shown, by name, and the runs that hold each one
    _machines: dict[str, Machine] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _holding: dict[str, tuple[str, ...]] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the cores that Test connection found during this session, by machine name, with the
    #: machine's kind as tested: they show while the machine keeps that kind, address and all
    _allowed: dict[str, tuple[Union[Local, SSH, WSL, Slurm], tuple[int, ...]]] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the names of the attempts whose results this computer retrieved, by machine
    _retrieved: dict[str, frozenset[str]] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the names of the attempts that this computer follows, by machine
    _followed: dict[str, frozenset[str]] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: why each attempt that waits can't start yet, by its name, by machine
    _cannot_start_yet: dict[str, dict[str, Optional[str]]] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the runs read on the machine shown, by folder name: the folders that can't be read
    #: aren't there, so nothing acts on them
    _runs: dict[str, StoredRun] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the provider of the machine whose runs show, or ``None`` when none is selected
    _provider: Optional[Provider] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the runs shown, and the sizes on their machine: why they can't be read, or ``None``
    #: until they are
    _stored_runs: StoredRuns = attrs.field(
        factory=StoredRuns, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _sizes: Union[StoredSizes, Exception, None] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: the machine whose kept inputs were last removed, and the space that they took: ``None`` for
    #: all of them
    _removing_from: str = attrs.field(
        default="", init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _freed: Optional[int] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    #: whether the runs were read again while the sizes were: the sizes are then read again too
    _sizes_outdated: bool = attrs.field(
        default=False, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Give the tables their sources, connect the buttons, and build the reading task."""
        super().__attrs_post_init__()
        self.machines.source = self._machine_source
        self.stored.source = self._stored_source
        buttons = self.machine_buttons
        self.machines.selection_changed.connect(self._machine_selected)
        buttons.add.clicked.connect(lambda: self.editor.add(self._machines))
        buttons.import_.uploaded.connect(self._import)
        buttons.edit.clicked.connect(self._edit)
        buttons.test.clicked.connect(self._test)
        buttons.export.content = self._export
        buttons.remove.clicked.connect(self._remove_machine)
        self.editor.accepting.connect(self._save)
        self.stored.selection_changed.connect(self._update_stored_buttons)
        self.stored_buttons.refresh.clicked.connect(self.refresh)
        self.stored_buttons.take_over.clicked.connect(self._take_over)
        self.stored_buttons.remove.clicked.connect(self._remove_runs)
        self.stored_buttons.remove_retrieved.clicked.connect(self._remove_retrieved)
        self.stored_buttons.remove_kept_inputs.clicked.connect(self._remove_kept_inputs)
        task: Task[Union[StoredRuns, ConnectionFailedError], [Provider], None] = self.build_task(
            _read_runs, debounce=0
        )
        task.finished.connect(self._show_stored)
        task.failed.connect(self._stored_failed)
        task.changed.connect(self._reading_changed)
        task.disables(self.stored_buttons.refresh)
        #: the task that reads the runs stored on a machine. Not a field: the state never
        #: saves it, and its type can't be read at run time on Python 3.9
        self.reading = task
        sizing: Task[Union[StoredSizes, ConnectionFailedError], [Provider], None] = self.build_task(
            _read_sizes, debounce=0
        )
        sizing.finished.connect(self._show_sizes)
        sizing.failed.connect(self._sizes_failed)
        sizing.changed.connect(self._sizing_changed)
        #: the task that reads the sizes, apart: ``du`` can be slow, and the runs don't wait
        self.sizing = sizing
        removing: Task[None, [Provider, tuple[KeptStudy, ...]], None] = self.build_task(
            remove_kept_inputs
        )
        removing.changed.connect(self._update_stored_buttons)
        removing.finished.connect(self._kept_inputs_removed)
        removing.failed.connect(self._kept_inputs_stay)
        #: the task that removes the inputs that a machine keeps
        self.removing = removing
        self.kept_inputs.reading.finished.connect(self._kept_inputs_read)
        clear_test(self.connection)
        #: the machine whose test the tab was last opened for, and the machine last selected
        self._tested: Optional[Machine] = None
        self._selected: Optional[str] = None
        #: whether the runs are being read; whether they couldn't be, as ``ssh`` failed; and
        #: whether the machine let Test connection in since that read started
        self._reads = self._unread = self._lets_in = False
        #: whether the runs changed while they were being read: that read can have missed it
        self._reads_again = False
        #: the runs that the app followed there as that read started
        self._followed_at_read: frozenset[str] = frozenset()
        self.connection.task.changed.connect(self._test_changed)
        self.connection.task.progress_reported.connect(self._step_ended)
        self.connection.task.finished.connect(self._test_ended)

    @property
    def stored_title(self) -> LabelView:
        """Return the title above the runs stored."""
        return self.tabs.stored.stored_title

    @property
    def stored_total(self) -> LabelView:
        """Return the text of what the workspace holds."""
        return self.tabs.stored.stored_total

    @property
    def stored(self) -> SourceTableView:
        """Return the table of the runs stored."""
        return self.tabs.stored.stored

    @property
    def stored_notice(self) -> LabelView:
        """Return the text under the runs, such as why they can't be read."""
        return self.tabs.stored.stored_notice

    @property
    def stored_buttons(self) -> StoredButtons:
        """Return the buttons under the runs."""
        return self.tabs.stored.stored_buttons

    @property
    def connection(self) -> TestConnection:
        """Return Test connection of the machine selected, in its tab."""
        return self.tabs.connection.connection

    @property
    def selected_machine(self) -> Optional[Machine]:
        """Return the machine selected, or ``None``."""
        selected = [name for name in self.machines.selected_ids if name in self._machines]
        return self._machines[str(selected[0])] if selected else None

    @property
    def selected_runs(self) -> tuple[StoredRun, ...]:
        """Return the runs selected that could be read; a folder that can't be read isn't."""
        return tuple(self._runs[str(f)] for f in self.stored.selected_ids if f in self._runs)

    @property
    def _stored_machine(self) -> Optional[str]:
        """Return the name of the machine whose runs show."""
        return None if self._provider is None else self._provider.machine.name

    @property
    def _computer(self) -> str:
        """Return the computer that reads the runs shown, as its provider names it."""
        return "" if self._provider is None else self._provider.computer

    def show(
        self,
        machines: Iterable[Machine],
        holding: Optional[Mapping[str, Sequence[str]]] = None,
        retrieved: Optional[Mapping[str, Sequence[str]]] = None,
        *,
        cannot_start_yet: Optional[Mapping[str, Mapping[str, Optional[str]]]] = None,
        followed: Optional[Mapping[str, Sequence[str]]] = None,
    ) -> None:
        """Show ``machines``, with the runs that hold each one, and the attempts retrieved.

        A machine with runs that go on or aren't retrieved (``holding``, their IDs) can't be
        removed, and its name, kind, address and workspace can't change. "Remove all retrieved"
        removes the attempts that ``retrieved`` names (``RunRecordTable.retrieved``). A run
        stored there that ``cannot_start_yet`` names shows its reason
        (``RunRecordTable.cannot_start_yet``). The others show the reason of their folder. A run
        that this computer holds can be taken over too when ``followed`` doesn't name it
        (``RunRecordTable.followed``), such as after an app that stopped as it took the run over.
        Without ``followed``, only a run that another computer or app holds can.
        """
        reasons = {name: dict(runs) for name, runs in (cannot_start_yet or {}).items()}
        changed = reasons != self._cannot_start_yet
        self._cannot_start_yet = reasons
        before, self._machines = self._machines, {machine.name: machine for machine in machines}
        self._clear_edited(before)
        provider, listed = self._provider, self._listed()
        self._holding = {name: tuple(runs) for name, runs in (holding or {}).items() if runs}
        self._retrieved = {name: frozenset(runs) for name, runs in (retrieved or {}).items()}
        self._followed = {name: frozenset(runs) for name, runs in (followed or {}).items()}
        self._show_machines()
        self._machine_selected()
        if changed:
            self._show_runs(self._stored_runs)
        self._update_stored_buttons()
        self._show_total()  # the machine's workspace_warn_gb may have changed
        if provider is self._provider:  # else another read has just started
            self._read_if_changed(listed)

    def _listed(self) -> tuple[frozenset[str], frozenset[str]]:
        """Return the attempts that the app follows on the machine shown, and those retrieved."""
        name = self._stored_machine or ""
        return self._followed.get(name, frozenset()), self._retrieved.get(name, frozenset())

    def _read_if_changed(self, before: tuple[frozenset[str], frozenset[str]]) -> None:
        """Read the runs again when one started, was retrieved or left the machine since ``before``.

        A run is followed before its folder is there: while the list misses it, each change of the
        records reads again, unless the machine couldn't be reached.
        """
        now = self._listed()
        folders = {row.folder for row in self._stored_source.records}
        if now == before and (self._unread or now[0] <= folders):
            return
        if self._reads:
            self._reads_again = True
        else:
            self.refresh()

    def show_cores(self, machine: Machine, cores: tuple[int, ...]) -> None:
        """Show ``cores`` as those that ``machine``, as tested, lets the account use.

        For a machine without a core list: Test connection gives them (``cores_found``). They
        aren't saved: they show until the app closes, while the machine keeps the kind,
        address and cores that it was tested with. A machine with a core list shows its list
        alone: the call does nothing.
        """
        if isinstance(machine.kind, Slurm) or machine.kind.cores is not ALL_CORES:
            return
        self._allowed[machine.name] = (machine.kind, cores)
        self._show_machines()

    def _show_machines(self) -> None:
        rows = []
        for machine in self._machines.values():
            tested = self._allowed.get(machine.name)
            # another address, or a core list since, makes the cores found wrong for it
            allowed = tested[1] if tested is not None and tested[0] == machine.kind else None
            rows.append(MachineRow.of(machine, allowed))
        self._machine_source.show(rows, self.tr)

    @override
    def retranslate(self) -> None:
        """Show the rows of both tables in the language set."""
        self._machine_source.show(self._machine_source.records, self.tr)
        self._stored_source.show(self._stored_source.records, self.tr)

    def show_error(self, text: str) -> None:
        """Show ``text`` above the machines' actions, such as why a change was refused."""
        self.notice.text = text
        self.notice.is_visible = True

    def read_stored(self, provider: Provider) -> None:
        """Read the runs stored on the provider's machine, in place of those shown."""
        name = provider.machine.name
        if name != self._stored_machine:
            self._clear_stored()
        self._provider = provider
        self.stored_title.text = self.tr("Runs on {name}").format(name=name)
        self.stored_notice.role = TextRole.BODY
        self.stored_notice.text = self.tr("Reading the runs…")
        self.stored_notice.is_visible = True
        self._reads, self._unread, self._lets_in = True, False, False
        self._reads_again, self._followed_at_read = False, self._listed()[0]
        self.reading.start_latest(provider)

    def refresh(self) -> None:
        """Ask the app to read the runs of the machine selected again."""
        machine = self.selected_machine
        if machine is not None:
            self.stored_runs_wanted.emit(machine.name)

    def _machine_selected(self) -> None:
        machine = self.selected_machine
        buttons = self.machine_buttons
        kind = None if machine is None else machine.kind
        buttons.edit.is_enabled = kind is not None and _editable(kind)
        buttons.test.is_enabled = machine is not None
        buttons.export.is_enabled = kind is not None and _shared(kind)
        buttons.remove.is_enabled = (
            machine is not None and _shared(machine.kind) and machine.name not in self._holding
        )
        self.stored_buttons.refresh.is_enabled = machine is not None
        name = None if machine is None else machine.name
        self._leave_test(name)
        read = None if self._provider is None else self._provider.machine
        if read is machine is None or (
            read is not None
            and machine is not None
            and (read.name, read.kind, read.workspace)
            == (machine.name, machine.kind, machine.workspace)
        ):
            return
        self.reading.cancel()
        self._reads = self._unread = False
        self._provider = None
        self._clear_stored()
        self.stored_title.text = ""
        self.stored_notice.is_visible = False
        if name is not None:
            self.stored_runs_wanted.emit(name)

    def _edit(self) -> None:
        machine = self.selected_machine
        if machine is not None and _editable(machine.kind):
            self.editor.edit(machine, self._machines, self._holding.get(machine.name, ()))

    def _test(self) -> None:
        machine = self.selected_machine
        if machine is not None:
            self._tested = None  # its tab opens, also for a second test
            self.test_clicked.emit(machine)

    def _test_changed(self) -> None:
        """Open the tab of a test that starts, and select its machine, such as one just added.

        The test that follows a login opens nothing: the user may look at the runs meanwhile.
        """
        machine, task = self.connection.machine, self.connection.task
        if machine is not None and not task.is_running and task.result is None:
            if task.error is None:  # New or Open dropped the test
                clear_test(self.connection)
            return
        if machine is self._tested:
            return
        self._tested = machine
        if machine is None:
            return
        if machine.name in self._machines and machine.name != self._selected:
            self.machines.selected_ids = [machine.name]
            self._machine_selected()
        self.tabs.current_index = self.tabs.tabs.index(self.tabs.connection)

    def _leave_test(self, name: Optional[str]) -> None:
        """Clear the test once the user selects another machine. The tab stays as they chose."""
        left, self._selected = name != self._selected, name
        tested = self.connection.machine
        if left and tested is not None and name != tested.name:
            clear_test(self.connection)
            self._tested = None

    def _clear_edited(self, before: Mapping[str, Machine]) -> None:
        """Clear the test of a machine that changed since ``before``.

        "Log in…" would reach the old address, and the test after it the old environments. The
        app can test a machine that the list doesn't hold as such: only a change of it counts.
        """
        tested = self.connection.machine
        if tested is None:
            return
        old, now = before.get(tested.name), self._machines.get(tested.name)
        if old is None or now is None or _same_settings(old, now) or _same_settings(tested, now):
            return
        clear_test(self.connection)
        self._tested = None

    def _step_ended(self, progress: ConnectionProgress) -> None:
        """Read the runs again once the machine lets the app in, if they couldn't be read."""
        if self.connection.machine is None or not isinstance(progress, CheckSucceeded):
            return  # without a machine, the step is about the one that the user left
        if progress.step is CheckStep.login:
            self._lets_in = True
            if self._unread:
                self.refresh()

    def _test_ended(self) -> None:
        """Let the next test open the tab, also of the same machine."""
        if not self.connection.task.is_running:  # else the test that follows a login goes on
            self._tested = None

    def _export(self) -> DownloadedFile:
        machine = self.selected_machine
        if machine is None:
            msg = "Select the machine to export."
            raise MachinesError(msg)
        content = export_machine(machine).encode()
        return DownloadedFile(f"{machine.name}.json", content, "application/json")

    def _import(self, file: UploadedFile) -> None:
        try:
            shared = import_machine(file.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, UnreadableError, MachinesError) as error:
            self.show_error(
                self.tr("{name} can't be imported: {error}").format(name=file.name, error=error)
            )
            return
        self.notice.is_visible = False
        self.editor.import_shared(shared, self._machines)

    def _save(self) -> None:
        # the app checks the change again: a run can start while the dialog is open
        editing = self.editor.editing
        with self.editor.refusing(T("{error}")):
            self.machine_saved.emit(
                None if editing is None else editing.name, self.editor.machine()
            )
        self.notice.is_visible = False

    def _remove_machine(self) -> None:
        machine = self.selected_machine
        if machine is None or not _shared(machine.kind) or machine.name in self._holding:
            return  # a click from a button shown before the last change, as on the web
        name = machine.name
        self.confirm.title = self.tr("Remove {name}?").format(name=name)
        self.confirm.text = self.tr("The machine leaves the list. Its runs stay on the machine.")
        self.confirm.accept_text = self.tr("Remove")
        self.confirm.ask(lambda: self.machine_removed.emit(name))

    def _show_stored(self, stored: Union[StoredRuns, ConnectionFailedError]) -> None:
        self._reads = False
        if isinstance(stored, ConnectionFailedError):
            self._show_unreachable(stored.kind)
            return
        # a run that left meanwhile was read as its folder went: its state can be wrong
        left = self._followed_at_read - self._listed()[0]
        stored = StoredRuns(
            runs=tuple(run for run in stored.runs if run.ref.folder.name not in left),
            unreadable=tuple(f for f in stored.unreadable if f.ref.folder.name not in left),
        )
        self._show_runs(stored)
        self.stored_notice.role = TextRole.BODY
        self.stored_notice.text = self._no_run()
        self.stored_notice.is_visible = not stored.runs and not stored.unreadable
        if self._reads_again:
            self.refresh()
            return
        # after the runs, over the connection that they opened; a machine that doesn't answer
        # says so once
        self._read_sizes()

    def _no_run(self) -> str:
        """Return what shows without a run: a run that ended is no longer there by default."""
        machine = self._machines.get(self._stored_machine or "")
        if machine is None or not machine.remove_after_retrieval:
            return self.tr("No run on this machine.")
        if isinstance(machine.kind, Local):
            return self.tr(
                "No run folder on this computer now. The folder of a run goes once its results "
                "are retrieved."
            )
        return self.tr(
            "No run folder on {name} now. A run leaves the machine once its results are on your "
            "computer."
        ).format(name=machine.name)

    def _read_sizes(self) -> None:
        """Read the sizes, after the read that goes on, if any.

        A ``du`` canceled here still runs on the machine: two would slow each other.
        """
        self._sizes_outdated = self.sizing.is_running
        if self._provider is not None and not self._sizes_outdated:
            self.sizing.start_latest(self._provider)
        self._show_total()

    def _reading_changed(self) -> None:
        """Leave "Reading the runs…" once New or Open dropped the read: Refresh reads them."""
        task = self.reading
        if self._reads and not task.is_running and task.result is None and task.error is None:
            self._reads = False
            self.stored_notice.is_visible = False

    def _sizing_changed(self) -> None:
        """Leave "Reading the sizes…", as ``_reading_changed`` does."""
        task = self.sizing
        if not task.is_running and task.result is None and task.error is None:
            self._show_total()

    def _clear_stored(self) -> None:
        """Show no runs and no sizes: those shown are another machine's."""
        self.sizing.cancel()
        self._sizes, self._sizes_outdated = None, False
        self._show_runs(StoredRuns())
        self._show_total()

    def _show_sizes(self, sizes: Union[StoredSizes, Exception]) -> None:
        self._sizes = sizes
        self._show_runs(self._stored_runs)
        self._show_total()
        if self._sizes_outdated:
            self._read_sizes()

    def _sizes_failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            return  # another machine selected, or read again
        self._show_sizes(error)

    def _show_total(self) -> None:
        """Show what the workspace holds, with a warning above the machine's limit."""
        machine, sizes = self._machines.get(self._stored_machine or ""), self._sizes
        self.stored_total.is_visible = machine is not None and (
            sizes is not None or self.sizing.is_running
        )
        if machine is None:
            return
        if sizes is None:
            self.stored_total.role = TextRole.MUTED
            self.stored_total.text = self.tr("Reading the sizes…")
            return
        if isinstance(sizes, Exception):
            self.stored_total.role = TextRole.MUTED
            self.stored_total.text = self.tr("The sizes couldn't be read: {error}").format(
                error=sizes
            )
            return
        size = size_text(sizes.total)
        if not sizes.complete:
            size = T("at least {size}").format(size=size)
        too_much = sizes.total > machine.workspace_warn_gb * _GB
        self.stored_total.role = TextRole.WARNING if too_much else TextRole.MUTED
        if too_much and sizes.kept_inputs:
            text = T(
                "Your workspace on {name} holds {size}, more than {limit} GB, with {kept} of "
                "inputs kept for the next runs. Remove the runs or the inputs that you no longer "
                "need."
            )
        elif too_much:
            text = T(
                "Your workspace on {name} holds {size}, more than {limit} GB. "
                "Remove the runs that you no longer need."
            )
        elif sizes.kept_inputs:
            text = T(
                "Your workspace on {name} holds {size}, with {kept} of inputs kept for the next "
                "runs."
            )
        else:
            text = T("Your workspace on {name} holds {size}.")
        self.stored_total.text = text.format(
            name=machine.name,
            size=size,
            limit=machine.workspace_warn_gb,
            kept=size_text(sizes.kept_inputs),
        ).translated(self.tr)

    def _show_runs(self, stored: StoredRuns) -> None:
        self._stored_runs = stored
        self._runs = {run.ref.folder.name: run for run in stored.runs}
        known = self._sizes.folders if isinstance(self._sizes, StoredSizes) else ()
        sizes = {folder.ref: folder.size for folder in known}
        reasons = self._cannot_start_yet.get(self._stored_machine or "", {})
        rows = [
            StoredRow.of_run(run, sizes.get(run.ref), cannot_start_yet=reasons)
            for run in stored.runs
        ]
        rows += [
            StoredRow.of_unreadable(folder, sizes.get(folder.ref)) for folder in stored.unreadable
        ]
        # the folders' names start with the time of the run: by name is by time
        self._stored_source.show(sorted(rows, key=lambda row: row.folder), self.tr)
        self._update_stored_buttons()

    def _stored_failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            return  # another machine selected, or read again
        self._reads = False
        self.stored_notice.role = TextRole.ERROR
        self.stored_notice.text = self.tr("The runs couldn't be read: {error}").format(error=error)
        self.stored_notice.is_visible = True

    def _show_unreachable(self, kind: SSHErrorKind) -> None:
        """Say why ``ssh`` failed, or ask the user to log in when that is all it takes."""
        if self._lets_in:  # meanwhile: once, as a read that starts forgets it
            self.refresh()
            return
        self._unread = True
        # a warning: as plain text, it would pass for "No run"
        if login_invitation(kind) is not None:
            self.stored_notice.role = TextRole.WARNING
            text = self.tr("Log in to {name} to see its runs: click “Test connection”.").format(
                name=self._stored_machine
            )
        else:
            self.stored_notice.role = TextRole.ERROR
            text = self.tr(
                T(
                    "The runs couldn't be read: {reason}. Click “Test connection” to see why."
                ).format(reason=ssh_failure_label(kind))
            )
        self.stored_notice.text = text
        self.stored_notice.is_visible = True

    def _removable(self, run: StoredRun) -> bool:
        """Return whether this app can remove ``run``: it holds it, and the run has ended."""
        return (
            run.holder == self._computer
            and not run.other_app
            and (run.state is None or run.state.execution.ended)
        )

    def _takeable(self, run: StoredRun) -> bool:
        """Return whether ``run`` can be taken over.

        Another computer or app holds it, or no record of this app follows it.
        """
        if run.holder != self._computer or run.other_app:
            return True
        followed = self._followed.get(self._stored_machine or "")
        return followed is not None and run.attempt.name not in followed

    def _update_stored_buttons(self) -> None:
        selected = self.stored.selected_ids
        runs = self.selected_runs
        readable = bool(runs) and len(runs) == len(selected)
        self.stored_buttons.remove.is_enabled = readable and all(map(self._removable, runs))
        self.stored_buttons.take_over.is_enabled = (
            readable and len(runs) == 1 and self._takeable(runs[0])
        )
        self.stored_buttons.remove_retrieved.is_enabled = bool(self._retrieved_runs())
        self.stored_buttons.remove_kept_inputs.is_enabled = self._can_remove_kept_inputs()

    def _retrieved_runs(self) -> tuple[StoredRun, ...]:
        """Return the runs shown that this computer can remove and whose results it retrieved."""
        retrieved = self._retrieved.get(self._stored_machine or "", frozenset())
        return tuple(
            run
            for run in self._runs.values()
            if run.attempt.name in retrieved and self._removable(run)
        )

    def _remove_runs(self) -> None:
        runs = self.selected_runs
        if not runs or len(runs) != len(self.stored.selected_ids):
            return
        if not all(map(self._removable, runs)):
            return  # a click from a button shown before the last change, as on the web
        self.confirm.title = self.tr("Remove {count} runs from {name}?").format(
            count=len(runs), name=self._stored_machine
        )
        self.confirm.text = self.tr(
            "Their folders are deleted from the machine, with the results not retrieved. "
            "Results that are no longer whole on your computer are lost for good."
        )
        self.confirm.accept_text = self.tr("Remove runs")
        self.confirm.ask(lambda: self.remove_runs_clicked.emit(runs))

    def _remove_retrieved(self) -> None:
        runs = tuple(sorted(self._retrieved_runs(), key=lambda run: run.ref.folder))
        if not runs:
            return  # a click from a button shown before the last change, as on the web
        self.confirm.title = self.tr("Remove the {count} retrieved runs from {name}?").format(
            count=len(runs), name=self._stored_machine
        )
        self.confirm.text = self.tr(
            "Their folders are deleted from the machine, with the files that weren't retrieved. "
            "A run whose retrieved results are no longer whole on your computer stays."
        )
        self.confirm.accept_text = self.tr("Remove runs")
        self.confirm.ask(lambda: self.remove_retrieved_clicked.emit(runs))

    def _can_remove_kept_inputs(self) -> bool:
        """Return whether the machine shown keeps inputs, or may: its sizes can't be read."""
        if (
            self._provider is None
            or isinstance(self._provider.machine.kind, Local)
            or self.removing.is_running
        ):
            return False
        if isinstance(self._sizes, StoredSizes):
            return self._sizes.kept_inputs > 0
        return self._sizes is not None

    def _remove_kept_inputs(self) -> None:
        provider = self._provider
        if provider is None or not self._can_remove_kept_inputs():
            return  # a click from a button shown before the last change, as on the web
        self.kept_inputs.choose(provider, self._start_removing)

    def _kept_inputs_read(self, studies: tuple[KeptStudy, ...]) -> None:
        if not studies:  # they went since the sizes were read
            self._read_sizes()

    def _start_removing(self, provider: Provider, studies: tuple[KeptStudy, ...]) -> None:
        self.notice.is_visible = False
        self._freed = None if self.kept_inputs.all_chosen else self.kept_inputs.freed
        self._removing_from = provider.machine.name
        self.removing.start(provider, studies)

    def _kept_inputs_removed(self, _result: None) -> None:
        if self._removing_from != self._stored_machine:
            return  # another machine was selected meanwhile
        if isinstance(self._sizes, StoredSizes):  # until they are read again, which can be slow
            kept = 0 if self._freed is None else max(0, self._sizes.kept_inputs - self._freed)
            total = self._sizes.total - self._sizes.kept_inputs + kept
            self._sizes = attrs.evolve(self._sizes, total=total, kept_inputs=kept)
        self._read_sizes()
        self._update_stored_buttons()

    def _kept_inputs_stay(self, error: Exception) -> None:
        self.show_error(
            self.tr("The inputs kept on {name} couldn't be removed: {error}").format(
                name=self._removing_from, error=error
            )
        )
        if self._removing_from == self._stored_machine:
            self._read_sizes()  # some can be gone

    def _take_over(self) -> None:
        runs = self.selected_runs
        if len(runs) == 1 and len(self.stored.selected_ids) == 1 and self._takeable(runs[0]):
            self.take_over_clicked.emit(runs[0])
