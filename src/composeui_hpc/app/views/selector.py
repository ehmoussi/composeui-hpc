"""The choice of a machine and an environment: each machine checked, each version weighed.

It shows what the app gives it and tells the app with its signal: the app gives the machines
and the versions it was tested with, and starts the run on the machine chosen (see "Structure
an app" in ComposeUI's guide).
"""

from __future__ import annotations

import fnmatch
import sys
from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.jobs import JobCanceledError, Task
from composeui.core.signal import Signal
from composeui.core.view import (
    OMIT,
    Align,
    ButtonView,
    CellStyle,
    Column,
    ContentDialogView,
    HorizontalView,
    LabelView,
    RecordTableView,
    T,
    TextRole,
    VerticalView,
    child,
    define_view,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.jobs import NotReachable, Reach, Reachable, check_reachable
from composeui_hpc.app.views.machines import kind_label
from composeui_hpc.app.views.texts import text_column
from composeui_hpc.runner.machines import match_choice
from composeui_hpc.runner.model import Local, Machine
from composeui_hpc.runner.transport.errors import ConnectionFailedError, SSHErrorKind

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.runner import machines as saved
    from composeui_hpc.runner.model import Environment

__all__ = ["EnvironmentRow", "MachineSelector", "ReachRow", "is_tested", "ssh_failure_label"]


def is_tested(version: str, tested: Sequence[str]) -> bool:
    """Return whether ``version`` matches one of the app's ``tested`` patterns, such as ``18.1.*``.

    An app that gives no pattern tested every version.
    """
    return not tested or any(fnmatch.fnmatchcase(version, pattern) for pattern in tested)


# one branch per kind, so that mypy refuses a new kind without its text
def ssh_failure_label(kind: SSHErrorKind) -> str:  # noqa: C901, PLR0911
    """Return why ``ssh`` failed, in a few words, such as "it didn't answer".

    ``kind`` is that of a ``ConnectionFailedError``. The text follows the language of the view
    that keeps it. Test connection tells what to do.
    """
    if kind is SSHErrorKind.login_refused:
        return T("the login was refused")
    if kind is SSHErrorKind.key_locked:
        return T("the key is locked")
    if kind is SSHErrorKind.key_permissions:
        return T("the key file is open to others")
    if kind is SSHErrorKind.host_unknown:
        return T("the host is unknown")
    if kind is SSHErrorKind.host_changed:
        return T("the host's key changed")
    if kind is SSHErrorKind.name_not_found:
        return T("its name wasn't found")
    if kind is SSHErrorKind.timeout:
        return T("it didn't answer")
    if kind is SSHErrorKind.refused:
        return T("it refused the connection")
    if kind is SSHErrorKind.connection_lost:
        return T("the connection was lost")
    if kind is SSHErrorKind.unknown:
        return T("ssh failed")
    assert_never(kind)


def reach_label(reach: Optional[Reach]) -> str:
    """Return the state of a machine: checking, before its answer, then its answer."""
    if reach is None:
        return T("Checking…")
    if isinstance(reach, Reachable):
        return T("Reachable")
    if isinstance(reach, NotReachable):
        error = reach.error
        reason = (
            ssh_failure_label(error.kind) if isinstance(error, ConnectionFailedError) else error
        )
        return T("Not reachable: {reason}").format(reason=reason)
    assert_never(reach)


@attrs.frozen
class ReachRow:
    """A machine as the choice shows it: its name, its kind and whether it answers."""

    machine: str
    kind: str
    state: str


@attrs.frozen
class EnvironmentRow:
    """An environment as the choice shows it, such as ``stable — 18.1.0``, and a note."""

    environment: str
    note: str


def environment_row(
    environment: Environment,
    tested: Sequence[str],
    machine: Machine,
    *,
    windows: bool = sys.platform == "win32",
) -> EnvironmentRow:
    """Return the row of ``environment`` on ``machine``: its version, and a note on it.

    A version unknown asks for Test connection, except on the local machine on Windows, where
    Test connection reads none. ``windows`` says that this computer runs Windows.
    """
    version = environment.version
    if version is None:
        local_on_windows = windows and isinstance(machine.kind, Local)
        return EnvironmentRow(
            T("{name} — version unknown").format(name=environment.name),
            "" if local_on_windows else T("Test the connection to read its version."),
        )
    note = "" if is_tested(version, tested) else T("Not tested with this app.")
    return EnvironmentRow(f"{environment.name} — {version}", note)


@define_view
class ReachButtons(HorizontalView):
    """The action on the machines' checks."""

    align = Align.END

    check_again: ButtonView = child(ButtonView, text=T("Check again"))


@define_view
class MachineChoice(VerticalView):
    """The machines with their state, and the environments of the machine selected."""

    machines: RecordTableView[ReachRow] = Factory(
        lambda: RecordTableView[ReachRow](
            columns=[
                Column("machine", T("Machine")),
                text_column("kind", T("Kind")),
                text_column("state", T("State")),
            ]
        )
    )
    buttons: ReachButtons = Factory(ReachButtons)
    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    environments: RecordTableView[EnvironmentRow] = Factory(
        lambda: RecordTableView[EnvironmentRow](
            columns=[
                text_column("environment", T("Environment")),
                text_column("note", T("Note")),
            ]
        )
    )


@define_view
class MachineSelector(ContentDialogView[MachineChoice]):
    """The choice of a machine, checked as the dialog opens, then of one of its environments.

    ``choose`` opens it on the machines that the app gives, and runs ``true`` on each at once.
    A machine that doesn't answer can't be chosen: "Check again" checks them all again. A
    version that matches none of the app's ``tested`` patterns shows a warning, and can still
    be chosen. "OK" emits ``chosen`` with the names of the machine and the environment: the
    app starts the run there.
    """

    content: MachineChoice = Factory(MachineChoice)
    chosen: Signal[str, str] = Factory(Signal[str, str])
    #: the machines shown, the app's tested versions, and each machine's answer, by its name
    _machines: tuple[Machine, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _tested: tuple[str, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _reach: dict[str, Reach] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Name the dialog, build the checking task, and check the choice."""
        super().__attrs_post_init__()
        self.title = T("Choose a machine")
        self.accept_text = T("Choose")
        content = self.content
        content.machines.selection_changed.connect(lambda _: self._show_environments())
        content.buttons.check_again.clicked.connect(self._check)
        self.add_check(
            self._check_choice,
            content.machines.selection_changed,
            content.environments.selection_changed,
        )
        self.accepting.connect(self._choose)
        task: Task[None, [Sequence[Machine]], Reach] = self.build_task(check_reachable, debounce=0)
        task.progress_reported.connect(self._show_reach)
        task.failed.connect(self._failed)
        task.disables(content.buttons.check_again)
        #: the task that checks the machines. Not a field: the state never saves it, and its
        #: type can't be read at run time on Python 3.9
        self.checking = task
        self.accepted.connect(task.cancel)
        self.rejected.connect(task.cancel)

    @property
    def selected_machine(self) -> Optional[Machine]:
        """Return the machine selected, or ``None``."""
        rows = self.content.machines.selected_rows
        return self._machines[rows[0]] if rows else None

    @property
    def selected_environment(self) -> Optional[Environment]:
        """Return the environment selected, or ``None``."""
        machine, rows = self.selected_machine, self.content.environments.selected_rows
        return machine.environments[rows[0]] if machine is not None and rows else None

    def choose(
        self,
        machines: Sequence[Machine],
        tested: Sequence[str] = (),
        choice: Optional[saved.MachineChoice] = None,
    ) -> None:
        """Open the dialog on ``machines``, the study's ``choice`` selected, and check them all.

        ``tested`` holds the versions that the app was tested with, as patterns such as
        ``18.1.*``. ``choice`` is found as ``match_choice`` finds it: by host, then by name,
        and its environment by name, then by version. Without it, or when it isn't among
        ``machines``, the first machine and its first environment are selected.
        """
        self._machines, self._tested = tuple(machines), tuple(tested)
        self.content.machines.selected_rows = []
        self._check()
        found = None if choice is None else match_choice(choice, self._machines)
        if found is None:
            self.content.machines.selected_rows = [0] if self._machines else []
            self._show_environments()
        else:
            self.content.machines.selected_rows = [self._machines.index(found.machine)]
            self._show_environments()
            if found.environment is not None:
                environments = found.machine.environments
                self.content.environments.selected_rows = [environments.index(found.environment)]
        if self.has_failing_check:
            # a refusal of the last opening, which a selection set here doesn't check again
            self.validate()
        self.open()

    def _check(self) -> None:
        self._reach = {}
        self._show_machines()
        self.checking.start_latest(self._machines)

    def _show_reach(self, reach: Reach) -> None:
        # a check that another replaced never reports: the answer is of a machine shown
        self._reach[reach.machine] = reach
        self._show_machines()

    def _failed(self, error: Exception) -> None:
        # A canceled job: closed, or checked again. check_reachable reports each other failure
        # as a machine's: only a bug reaches the block
        if not isinstance(error, JobCanceledError):  # pragma: no cover
            self.content.title.text = self.tr("The machines couldn't be checked: {error}").format(
                error=error
            )

    def _show_machines(self) -> None:
        table = self.content.machines
        selected = table.selected_rows
        table.records = [
            ReachRow(
                machine.name, kind_label(machine.kind), reach_label(self._reach.get(machine.name))
            )
            for machine in self._machines
        ]
        table.cell_styles = {
            (row, column): CellStyle(is_enabled=False)
            for row, machine in enumerate(self._machines)
            if isinstance(self._reach.get(machine.name), NotReachable)
            for column in range(len(table.columns))
        }
        table.selected_rows = selected

    def _show_environments(self) -> None:
        machine = self.selected_machine
        environments = self.content.environments
        if machine is None:
            self.content.title.text = ""
            environments.records = []
            return
        self.content.title.text = self.tr("Environments on {machine}").format(machine=machine.name)
        environments.records = [
            environment_row(environment, self._tested, machine)
            for environment in machine.environments
        ]
        environments.selected_rows = [0] if machine.environments else []

    def _check_choice(self) -> Optional[str]:
        machine = self.selected_machine
        if machine is None:
            return self.tr("Select a machine.")
        if isinstance(self._reach.get(machine.name), NotReachable):
            return self.tr("{machine} doesn't answer: check again once it can be reached.").format(
                machine=machine.name
            )
        if not machine.environments:
            return self.tr("{machine} has no environment: add one in the Machines screen.").format(
                machine=machine.name
            )
        if self.selected_environment is None:
            return self.tr("Select an environment.")
        return None

    def _choose(self) -> None:
        machine, environment = self.selected_machine, self.selected_environment
        # the check refuses the dialog without both
        if machine is not None and environment is not None:  # pragma: no branch
            self.chosen.emit(machine.name, environment.name)
