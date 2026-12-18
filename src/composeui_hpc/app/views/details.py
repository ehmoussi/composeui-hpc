"""The details of one run: its request, its attempts, and each of their states apart.

It shows what the app gives it and tells the app with its signals: the app holds the records
and the ``RunJobs``, and cancels the run or starts it again (see "Structure an app" in
ComposeUI's guide).
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.signal import Signal
from composeui.core.translation import join_text
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
    Column,
    DialogKind,
    DialogView,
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

from composeui_hpc.app.jobs import (
    can_abandon,
    can_cancel,
    can_follow_again,
    can_retrieve,
    can_retry,
)
from composeui_hpc.app.records import RunRecord
from composeui_hpc.app.views.runs import connection_label, execution_label, transfer_label
from composeui_hpc.app.views.texts import text_column
from composeui_hpc.runner.bookings import cores_wanted
from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import MemoryCap, RunRequest, TransferState

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.runner.model import Resources

__all__ = ["AttemptRow", "DetailRow", "RunDetails"]

_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600


@attrs.frozen
class DetailRow:
    """One fact of a run: its name and its value, as text."""

    name: str
    value: str


def cores_text(resources: Resources) -> str:
    """Return the cores of a run, such as "4: 2 threads, 2 ranks"."""
    cores = cores_wanted(resources)
    if resources.ranks == 0:
        return T("{cores}: {threads} threads").format(cores=cores, threads=resources.threads)
    return T("{cores}: {threads} threads, {ranks} ranks").format(
        cores=cores, threads=resources.threads, ranks=resources.ranks
    )


def duration_text(seconds: int) -> str:
    """Return a time limit, such as "1 h 30 min" or "45 s"."""
    hours, rest = divmod(seconds, _SECONDS_PER_HOUR)
    minutes, seconds = divmod(rest, _SECONDS_PER_MINUTE)
    parts = [(hours, T("h")), (minutes, T("min")), (seconds, T("s"))]
    return join_text(" ", [join_text(" ", (str(value), unit)) for value, unit in parts if value])


def memory_text(resources: Resources) -> str:
    """Return the memory of a run, such as "4096 MB" or "No limit"."""
    if resources.memory_mb is None:
        return T("No limit")
    return T("{mb} MB").format(mb=resources.memory_mb)


def time_limit_text(resources: Resources) -> str:
    """Return the time limit of a run, such as "1 h 30 min" or "No limit"."""
    if resources.time_limit_s is None:
        return T("No limit")
    return duration_text(resources.time_limit_s)


@attrs.frozen
class AttemptRow:
    """One attempt of a run, as the details list them: its resources, and two of its states."""

    number: int
    cores: str
    memory: str
    time_limit: str
    execution: str
    transfer: str

    @classmethod
    def of(cls, record: RunRecord) -> AttemptRow:
        """Return the row of the attempt of ``record``."""
        resources = record.attempt.request.resources
        return cls(
            number=record.attempt.number,
            cores=cores_text(resources),
            memory=memory_text(resources),
            time_limit=time_limit_text(resources),
            execution=execution_label(record.execution),
            transfer=transfer_label(record.transfer),
        )


def _sent_rows(request: RunRequest) -> list[DetailRow]:
    """Return the rows of what the run takes besides its input folder, and what it keeps.

    The paths of the input folder sent, when the app named them; the inputs from earlier runs,
    each as its run folder's name and its path; and whether the run is kept on the machine.
    """
    rows = []
    if request.input_paths is not None:  # else the whole folder
        paths = ", ".join(map(str, request.input_paths.paths)) or T("None of the folder")
        rows.append(DetailRow(T("Inputs sent"), paths))
    if request.earlier_inputs:
        earlier = ", ".join(
            f"{one.folder.name}: {one.path}" for one in dict.fromkeys(request.earlier_inputs)
        )
        rows.append(DetailRow(T("Inputs from earlier runs"), earlier))
    if request.keep_on_machine:
        rows.append(DetailRow(T("Kept on the machine"), T("Yes, after its retrieval")))
    return rows


def _allowed_rows(resources: Resources) -> list[DetailRow]:
    """Return the row of the cores that the run may use, when they aren't all the machine's."""
    if resources.allowed_cores is None:
        return []
    return [DetailRow(T("Allowed cores"), format_cores(resources.allowed_cores))]


def _memory_cap_rows(record: RunRecord) -> list[DetailRow]:
    """Return the row of how the run's memory was capped, when the run asked for a cap."""
    if record.attempt.request.resources.memory_mb is None:
        return []
    cap = None if record.execution is None else record.execution.memory_cap
    if cap is None:
        text = T("Not known")
    elif cap is MemoryCap.cgroup:
        text = T("Applied, in a cgroup of the run's own")
    elif cap is MemoryCap.systemd:
        text = T("Applied, by systemd-run")
    elif cap is MemoryCap.uncapped:
        text = T("Not applied: no memory cap worked when the run started")
    else:
        assert_never(cap)
    return [DetailRow(T("Memory cap"), text)]


def detail_rows(record: RunRecord) -> list[DetailRow]:
    """Return the facts of ``record``: the request, the attempt, then each state apart (§6)."""
    request = record.attempt.request
    resources = request.resources
    execution = record.execution
    rows = [
        DetailRow(T("Started by"), record.run.computer),
        DetailRow(T("Machine"), request.machine),
        DetailRow(T("Environment"), request.environment),
        DetailRow(T("Command"), shlex.join((request.command.program, *request.command.arguments))),
        DetailRow(T("Input folder"), request.input_folder),
        *_sent_rows(request),
        DetailRow(T("Cores"), cores_text(resources)),
        *_allowed_rows(resources),
        DetailRow(T("Memory"), memory_text(resources)),
        *_memory_cap_rows(record),
        DetailRow(T("Time limit"), time_limit_text(resources)),
        DetailRow(
            T("Attempt"),
            T("{number}, in {folder}").format(
                number=record.attempt.number, folder=record.attempt.folder
            ),
        ),
    ]
    if execution is None:
        rows.append(DetailRow(T("Execution"), T("Not read on the machine yet")))
    else:
        rows += [
            DetailRow(T("Execution"), execution_label(execution)),
            DetailRow(T("Native state"), execution.native or ""),
            DetailRow(T("Reason"), execution.reason or ""),
            DetailRow(
                T("Exit code"), "" if execution.exit_code is None else str(execution.exit_code)
            ),
            DetailRow(T("Last seen"), f"{execution.observed_at:%Y-%m-%d %H:%M:%S}"),
        ]
    transfer = transfer_label(record.transfer)
    if record.transfer_reason is not None:
        transfer = T("{state}: {reason}").format(state=transfer, reason=record.transfer_reason)
    rows += [
        DetailRow(T("Transfer"), transfer),
        DetailRow(T("Connection"), connection_label(record.connection)),
    ]
    return rows


@define_view
class DetailButtons(HorizontalView):
    """The actions on the run shown, and on its attempt selected."""

    align = Align.END

    retrieve: ButtonView = child(ButtonView, text=T("Retrieve…"), is_enabled=False)
    retry: ButtonView = child(ButtonView, text=T("Retry…"), is_enabled=False)
    run_again: ButtonView = child(ButtonView, text=T("Run again on…"), is_enabled=False)
    follow_again: ButtonView = child(ButtonView, text=T("Follow again"), is_enabled=False)
    abandon: ButtonView = child(
        ButtonView, text=T("Abandon run…"), variant=ButtonVariant.DANGER, is_enabled=False
    )
    cancel: ButtonView = child(
        ButtonView, text=T("Cancel run"), variant=ButtonVariant.DANGER, is_enabled=False
    )


_ATTEMPT_COLUMNS = [
    Column("number", T("Attempt")),
    text_column("cores", T("Cores")),
    text_column("memory", T("Memory")),
    text_column("time_limit", T("Time limit")),
    text_column("execution", T("Execution")),
    text_column("transfer", T("Transfer")),
]


@define_view
class RunDetails(VerticalView):
    """The details of the run that the app gives: its request, its attempts and their states.

    Give it the attempts of the run selected with ``show``, again after each change of the
    records.
    From two attempts, a table lists them, and the details are those of the attempt selected,
    the last one first. The app does what the signals ask, with ``RunJobs``:

    - ``cancel_clicked`` gives the ID of the run to cancel, its last attempt.
    - ``run_again_clicked`` gives the last attempt's request: the app opens
      ``MachineSelector``, then starts a new run of the request on the machine chosen.
    - ``retry_clicked`` gives the ID of the run to try again: the app opens
      ``RetrieveDialog`` first while the choice of the last attempt's files waits, then
      ``ResourcesDialog``, then calls ``RunJobs.retry``.
    - ``abandon_clicked`` gives the ID of the run to abandon, such as one whose machine no
      longer answers, once the user confirms: the app calls ``RunJobs.abandon``.
    - ``follow_again_clicked`` gives the ID of an abandoned run to follow again: the app calls
      ``RunJobs.follow_again``.
    - ``retrieve_clicked`` gives the record of the attempt selected, whose files to choose: the
      app opens ``RetrieveDialog``.
    - ``attempt_selected`` gives the record of the attempt that the user selects: the app
      shows its log.
    """

    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    attempts: RecordTableView[AttemptRow] = Factory(
        lambda: RecordTableView[AttemptRow](columns=_ATTEMPT_COLUMNS, is_visible=False)
    )
    table: RecordTableView[DetailRow] = Factory(
        lambda: RecordTableView[DetailRow](
            columns=[text_column("name", T("Detail")), text_column("value", T("Value"))]
        )
    )
    buttons: DetailButtons = Factory(DetailButtons)
    confirm: DialogView = child(DialogView, kind=DialogKind.CONFIRM, is_destructive=True)
    cancel_clicked: Signal[str] = Factory(Signal[str])
    abandon_clicked: Signal[str] = Factory(Signal[str])
    follow_again_clicked: Signal[str] = Factory(Signal[str])
    run_again_clicked: Signal[RunRequest] = Factory(Signal[RunRequest])
    retry_clicked: Signal[str] = Factory(Signal[str])
    retrieve_clicked: Signal[RunRecord] = Factory(Signal[RunRecord])
    attempt_selected: Signal[RunRecord] = Factory(Signal[RunRecord])
    #: the attempts of the run shown, by number, and the index of the one selected
    _records: tuple[RunRecord, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _selected: int = attrs.field(default=0, init=False, repr=False, eq=False, metadata={OMIT: True})

    @override
    def __attrs_post_init__(self) -> None:
        """Connect the buttons and the choice of an attempt."""
        super().__attrs_post_init__()
        self.buttons.cancel.clicked.connect(self._cancel)
        self.buttons.abandon.clicked.connect(self._abandon)
        self.buttons.follow_again.clicked.connect(self._follow_again)
        self.buttons.run_again.clicked.connect(self._run_again)
        self.buttons.retry.clicked.connect(self._retry)
        self.buttons.retrieve.clicked.connect(self._retrieve)
        self.attempts.selection_changed.connect(self._select)

    @property
    def selected(self) -> Optional[RunRecord]:
        """Return the record of the attempt whose details show, or ``None`` without a run."""
        return self._records[self._selected] if self._records else None

    def show(self, records: Sequence[RunRecord]) -> None:
        """Show the run of ``records``, its attempts by number; none shows no run.

        The last attempt is selected first, and a later one that comes takes its place. An
        earlier attempt that the user selected stays selected while its run shows.
        """
        records = tuple(records)
        previous = self.selected
        same_run = previous is not None and bool(records) and previous.run.id == records[0].run.id
        earlier = same_run and self._selected < len(self._records) - 1
        number = previous.attempt.number if earlier and previous is not None else None
        self._records = records
        numbers = [record.attempt.number for record in self._records]
        self._selected = numbers.index(number) if number in numbers else len(numbers) - 1
        self.attempts.records = [AttemptRow.of(record) for record in self._records]
        self.attempts.is_visible = len(self._records) > 1
        if self._records:
            self.attempts.selected_rows = [self._selected]
        self._show_selected()

    def _show_selected(self) -> None:
        selected = self.selected
        last = self._records[-1] if self._records else None
        if selected is None or last is None:
            self.title.text = ""
            self.table.records = []
        else:
            self.title.text = self.tr("Run {run}").format(run=selected.run.id)
            self.table.records = detail_rows(selected)
        self.buttons.run_again.is_enabled = last is not None
        self.buttons.cancel.is_enabled = last is not None and can_cancel(last)
        self.buttons.abandon.is_enabled = any(map(can_abandon, self._records))
        self.buttons.follow_again.is_enabled = any(map(can_follow_again, self._records))
        self.buttons.retry.is_enabled = last is not None and _can_click_retry(last)
        self.buttons.retrieve.is_enabled = selected is not None and can_retrieve(selected)

    def _select(self, rows: list[int]) -> None:
        if not rows or rows[0] == self._selected:
            return
        self._selected = rows[0]
        self._show_selected()
        selected = self.selected
        if selected is not None:
            self.attempt_selected.emit(selected)

    # a click can come from a button shown before the run's last change, as on the web
    def _cancel(self) -> None:
        last = self._records[-1] if self._records else None
        if last is not None and can_cancel(last):
            self.cancel_clicked.emit(last.run.id)

    def _abandon(self) -> None:
        if not any(map(can_abandon, self._records)):
            return
        run_id = self._records[-1].run.id
        self.confirm.title = self.tr("Abandon the run {run}?").format(run=run_id)
        self.confirm.text = self.tr(
            "This computer stops following it, and lets its machine go. Nothing is done on the "
            "machine: the run and its folder stay there. Follow it again once the machine "
            "answers."
        )
        self.confirm.accept_text = self.tr("Abandon run")
        self.confirm.ask(lambda: self.abandon_clicked.emit(run_id))

    def _follow_again(self) -> None:
        if any(map(can_follow_again, self._records)):
            self.follow_again_clicked.emit(self._records[-1].run.id)

    def _run_again(self) -> None:
        if self._records:
            self.run_again_clicked.emit(self._records[-1].attempt.request)

    def _retry(self) -> None:
        last = self._records[-1] if self._records else None
        if last is not None and _can_click_retry(last):
            self.retry_clicked.emit(last.run.id)

    def _retrieve(self) -> None:
        selected = self.selected
        if selected is not None and can_retrieve(selected):
            self.retrieve_clicked.emit(selected)


def _can_click_retry(record: RunRecord) -> bool:
    """Return whether Retry acts on the run: it can be tried again, once its files are chosen."""
    if record.transfer is TransferState.waiting_for_choice:
        record = attrs.evolve(record, transfer=TransferState.retrieved)
    return can_retry(record)
