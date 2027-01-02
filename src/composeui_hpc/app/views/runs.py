"""The views of the runs: their table, with Cancel, and the log of one run.

They show what the app gives them and tell the app with their signals: the app holds the
records and the ``RunJobs``, and wires them (see "Structure an app" in ComposeUI's guide).
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.jobs import JobCanceledError, Task
from composeui.core.signal import Signal, SignalNoArgs
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
    ComboBoxView,
    ConsoleView,
    HorizontalView,
    LabelView,
    SourceTableView,
    T,
    TextRole,
    VerticalView,
    child,
    define_view,
    field,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.jobs import (
    LogConnection,
    LogEvent,
    LogGone,
    LogReports,
    LogStream,
    LogText,
    can_cancel,
    can_read_log,
    can_retrieve,
    stream_log,
)
from composeui_hpc.app.records import RunRecord
from composeui_hpc.app.views.texts import RowSource
from composeui_hpc.app.views.transfers import size_text
from composeui_hpc.runner.bookings import cores_wanted
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import ConnectionState, ExecutionState, RunState, TransferState
from composeui_hpc.runner.providers.base import RequestRefusedError
from composeui_hpc.runner.windows.provider import ENDS_WITH_THE_APP

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence


__all__ = ["RunLog", "RunRow", "RunTable"]


@attrs.frozen
class RunRow:
    """A run as its table shows it: each of its states in a column of its own (§6)."""

    id: str
    #: the number of the run's last attempt, from 1
    attempt: int
    machine: str
    environment: str
    cores: int
    execution: str
    transfer: str
    connection: str
    #: when the execution state was last read on the machine
    last_seen: Optional[datetime]

    @classmethod
    def of(cls, record: RunRecord) -> RunRow:
        """Return the row of ``record``."""
        request = record.attempt.request
        execution = record.execution
        return cls(
            id=record.run.id,
            attempt=record.attempt.number,
            machine=request.machine,
            environment=request.environment,
            cores=cores_wanted(request.resources),
            execution=execution_label(execution),
            transfer=transfer_label(record.transfer),
            connection=connection_label(record.connection),
            last_seen=None if execution is None else execution.observed_at,
        )


_HEADERS = {
    "id": T("Run"),
    "attempt": T("Attempt"),
    "machine": T("Machine"),
    "environment": T("Environment"),
    "cores": T("Cores"),
    "execution": T("Execution"),
    "transfer": T("Transfer"),
    "connection": T("Connection"),
    "last_seen": T("Last seen"),
}


# one branch per state, so that mypy refuses a new state without its text
def execution_label(state: Optional[RunState]) -> str:  # noqa: C901, PLR0911
    """Return the text of an execution state; empty before a provider has read one."""
    if state is None:
        return ""
    execution = state.execution
    if execution is ExecutionState.waiting_for_cores:
        # with a reason, its last launch failed: it doesn't wait for its cores only
        return T("Waiting for cores") if state.reason is None else T("Can't start yet")
    if execution is ExecutionState.submitting:
        return T("Starting")
    if execution is ExecutionState.unknown:
        return T("Unknown")
    if execution is ExecutionState.pending:
        return T("Pending")
    if execution is ExecutionState.running:
        # it would be lost without a word: the other reasons show in the attempt's details only
        ends = state.reason == ENDS_WITH_THE_APP
        return T("Running while the app is open") if ends else T("Running")
    if execution is ExecutionState.completed:
        return T("Completed")
    if execution is ExecutionState.failed:
        return T("Failed")
    if execution is ExecutionState.canceled:
        return T("Canceled")
    if execution is ExecutionState.timeout:
        return T("Time limit reached")
    if execution is ExecutionState.out_of_memory:
        return T("Out of memory")
    if execution is ExecutionState.machine_stopped:
        return T("Machine stopped")
    assert_never(execution)


# one branch per state, so that mypy refuses a new state without its text
def transfer_label(transfer: TransferState) -> str:  # noqa: C901, PLR0911, PLR0912
    """Return the text of a transfer state."""
    if transfer is TransferState.waiting_to_send:
        return T("Waiting to send")
    if transfer is TransferState.sending:
        return T("Sending")
    if transfer is TransferState.sent:
        return T("Sent")
    if transfer is TransferState.send_canceled:
        return T("Send canceled")
    if transfer is TransferState.waiting_for_choice:
        return T("Choose the files")
    if transfer is TransferState.waiting_to_retrieve:
        return T("Waiting to retrieve")
    if transfer is TransferState.retrieving:
        return T("Retrieving")
    if transfer is TransferState.retrieved:
        return T("Retrieved")
    if transfer is TransferState.partly_retrieved:
        return T("Partly retrieved")
    if transfer is TransferState.failed:
        return T("Transfer failed")
    if transfer is TransferState.destination_missing:
        return T("Destination missing")
    if transfer is TransferState.taken_over:
        return T("Taken over")
    if transfer is TransferState.removed:
        return T("Removed")
    if transfer is TransferState.abandoned:
        return T("Abandoned")
    assert_never(transfer)


def connection_label(connection: ConnectionState) -> str:
    """Return the text of a connection state."""
    if connection is ConnectionState.connected:
        return T("Connected")
    if connection is ConnectionState.reconnecting:
        return T("Reconnecting…")
    if connection is ConnectionState.lost:
        return T("Connection lost")
    assert_never(connection)


@define_view
class RunButtons(HorizontalView):
    """The actions on the run selected in the table."""

    align = Align.END

    retrieve: ButtonView = child(ButtonView, text=T("Retrieve…"), is_enabled=False)
    cancel: ButtonView = child(
        ButtonView, text=T("Cancel run"), variant=ButtonVariant.DANGER, is_enabled=False
    )


@define_view
class RunTable(VerticalView):
    """The runs that the app gives, a row each, with Cancel and Retrieve for the run selected.

    Give it the study's records with ``show``, again after each change of the records, and
    the bytes of a transfer as it goes with ``show_progress``. ``cancel_clicked`` gives the ID
    of the run to cancel: the app cancels it with ``RunJobs``. ``retrieve_clicked`` gives the
    ID of an ended run whose files to choose: the app opens ``RetrieveDialog``.
    """

    #: at most 300 pixels (about 7 rows on the web): the tabs of the run selected stay in view
    table: SourceTableView = child(
        SourceTableView, column_formats={"last_seen": "%Y-%m-%d %H:%M:%S"}, max_height=300
    )
    buttons: RunButtons = Factory(RunButtons)
    cancel_clicked: Signal[str] = Factory(Signal[str])
    retrieve_clicked: Signal[str] = Factory(Signal[str])
    #: the rows' source, kept typed: the table's field holds any source
    _source: RowSource[RunRow] = attrs.field(
        factory=lambda: RowSource(RunRow, _HEADERS, id_field="id"),
        init=False,
        repr=False,
        eq=False,
        metadata={OMIT: True},
    )
    #: the records shown, by run ID
    _records: dict[str, RunRecord] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Give the table its source, and enable Cancel for a run that can be canceled."""
        super().__attrs_post_init__()
        self.table.source = self._source
        self.table.selection_changed.connect(self._update_buttons)
        self.buttons.cancel.clicked.connect(self._cancel)
        self.buttons.retrieve.clicked.connect(self._retrieve)

    @property
    def selected_run(self) -> Optional[str]:
        """Return the ID of the run selected, or ``None``."""
        selected = [run_id for run_id in self.table.selected_ids if run_id in self._records]
        return str(selected[0]) if selected else None

    def show(self, records: Iterable[RunRecord]) -> None:
        """Show ``records``, a row each, in their order; the selection stays on its run."""
        self._records = {record.run.id: record for record in records}
        self._source.show(map(RunRow.of, self._records.values()), self.tr)
        self._update_buttons()

    def show_progress(self, run_id: str, done: int, total: int) -> None:
        """Show the bytes of the run's transfer, such as "Retrieving: 40 / 120 MB"."""
        record = self._records.get(run_id)
        if record is None:
            return  # a run of another study
        label = transfer_label(record.transfer)
        text = T("{state}: {done} / {total}").format(
            state=label, done=size_text(done), total=size_text(max(total, done))
        )
        rows = [
            attrs.evolve(row, transfer=text) if row.id == run_id else row
            for row in self._source.records
        ]
        self._source.show(rows, self.tr)

    @override
    def retranslate(self) -> None:
        """Show the rows in the language set."""
        self._source.show(self._source.records, self.tr)

    def _update_buttons(self) -> None:
        run_id = self.selected_run
        record = None if run_id is None else self._records[run_id]
        self.buttons.cancel.is_enabled = record is not None and can_cancel(record)
        self.buttons.retrieve.is_enabled = record is not None and can_retrieve(record)

    def _cancel(self) -> None:
        # a click can come from a button shown before the run's last change, as on the web
        run_id = self.selected_run
        if run_id is not None and can_cancel(self._records[run_id]):
            self.cancel_clicked.emit(run_id)

    def _retrieve(self) -> None:
        run_id = self.selected_run
        if run_id is not None and can_retrieve(self._records[run_id]):
            self.retrieve_clicked.emit(run_id)


@define_view
class LogNotice(LabelView):
    """What a stream of a log says of itself: its connection, its end, or its error."""

    #: it says something else, or nothing any more
    changed: SignalNoArgs = Factory(SignalNoArgs)

    def clear(self) -> None:
        """Say nothing, such as for another log."""
        self.is_visible = False
        self.changed.emit()

    def copy(self, other: LogNotice) -> None:
        """Say what ``other`` says."""
        self.role, self.text, self.is_visible = other.role, other.text, other.is_visible

    def show_connection(self, state: ConnectionState) -> None:
        """Say that the connection is lost, until it comes back."""
        if state is ConnectionState.reconnecting or state is ConnectionState.lost:
            self._say(TextRole.WARNING, self.tr("Connection lost, reconnecting…"))
        elif state is ConnectionState.connected:
            self.clear()
        else:
            assert_never(state)

    def show_gone(self) -> None:
        """Say that there is no more log: not a failure, as the run folder was removed."""
        self._say(
            TextRole.BODY,
            self.tr(
                "No more log: the run folder is gone from the machine, "
                "and no copy of its log is on this computer."
            ),
        )

    def show_no_log(self, transfer: TransferState) -> None:
        """Say why the log of an attempt in ``transfer`` can't be read (``can_read_log``)."""
        if transfer is TransferState.abandoned:
            text = self.tr("No log: this run was abandoned before its state was read.")
        else:
            text = self.tr("No log: this attempt has not been sent.")
        self._say(TextRole.BODY, text)

    def show_failure(self, error: Exception) -> None:
        """Say why the log stopped; nothing when the app stopped it, or shows another one."""
        if not isinstance(error, JobCanceledError):
            self._say(TextRole.ERROR, self.tr("The log stopped: {error}").format(error=error))

    def _say(self, role: TextRole, text: str) -> None:
        self.role = role
        self.text = text
        self.is_visible = True
        self.changed.emit()


@define_view
class AttemptChoice(HorizontalView):
    """The list of a run's attempts, for the one to show; hidden while there is only one."""

    # no wider than its choices
    attempt: ComboBoxView[int] = field(
        child(ComboBoxView[int], tooltip=T("The attempt shown")), stretch=0
    )
    #: it shows other attempts, or has another one chosen
    changed: SignalNoArgs = Factory(SignalNoArgs)

    def show(self, numbers: Sequence[int], chosen: Optional[int]) -> None:
        """List the attempts ``numbers``, with ``chosen`` chosen."""
        values = {self._label(number, numbers[-1]): number for number in numbers}
        if values != self.attempt.values:
            self.attempt.value = None  # before the values: the old one may be gone
            self.attempt.values = values
        if chosen != self.attempt.value:
            self.attempt.value = chosen
        self.is_visible = len(numbers) > 1
        self.changed.emit()

    def copy(self, other: AttemptChoice) -> None:
        """Show what ``other`` shows."""
        self.show(list(other.attempt.values.values()), other.attempt.value)

    def _label(self, number: int, last: int) -> str:
        if number == last:
            return self.tr("Attempt {number} (last)").format(number=number)
        return self.tr("Attempt {number}").format(number=number)


@define_view
class RunLog(VerticalView):
    """The log of one attempt of a run, as it comes, with the state of its connection.

    ``follow_attempts`` shows the log of the run selected: call it again after each change of the
    records. With several attempts, a list above the log chooses the one to show, as ``choose``
    does. ``follow`` shows the log of a stream alone, without the list.

    A dropped connection shows "Connection lost, reconnecting…" above the log, and the log goes on
    where it stopped. Once the run folder is gone from the machine, the log comes from its copy on
    this computer, or the view says that there is none.

    The console leaves out what the solver reports in its log: ``RunProgress.follow`` shows it.
    ``reported`` gives it to a view of your own.
    """

    choice: AttemptChoice = field(child(AttemptChoice, is_visible=False), omit=True)
    notice: LogNotice = field(child(LogNotice, is_visible=False), omit=True)
    console: ConsoleView = child(ConsoleView, max_lines=10_000, can_enlarge=True)
    reported: Signal[LogReports] = Factory(Signal[LogReports])

    @override
    def __attrs_post_init__(self) -> None:
        """Build the task that streams the log."""
        super().__attrs_post_init__()
        task: Task[None, [LogStream], LogEvent] = self.build_task(stream_log, debounce=0)
        task.progress_reported.connect(self._show)
        task.failed.connect(self._failed)
        task.changed.connect(self._changed)
        #: the task that streams the log: it runs while the log comes. Not a field: the
        #: state never saves it, and its type can't be read at run time on Python 3.9
        self.task = task
        #: whether the task reads the log that shows, not one that was stopped
        self._reads = False
        #: the attempts of the run shown, by number, and how to read the log of each
        self._records: tuple[RunRecord, ...] = ()
        self._log: Optional[Callable[[str, int], LogStream]] = None
        #: the names of the last attempts given: a new one shows by itself
        self._names: tuple[str, ...] = ()
        #: the attempt that shows, by name, and its transfer when its log can't be read
        self._followed: Optional[tuple[str, Optional[TransferState]]] = None
        #: the attempt to show, by number
        self._number: Optional[int] = None
        self.choice.attempt.value_changed.connect(self.choose)

    def follow(self, stream: LogStream) -> None:
        """Show the log of ``stream``'s run from its start, in place of the log shown."""
        self._records, self._names, self._followed = (), (), None
        self.choice.show((), None)
        self._clear()
        self._read(stream)

    def follow_attempts(
        self, records: Sequence[RunRecord], log: Callable[[str, int], LogStream]
    ) -> None:
        """Show the log of an attempt among ``records``, those of a run by number, or no run.

        The last attempt shows, until the user chooses another one. A later attempt shows as it
        comes, such as after a Retry. ``log`` is ``RunJobs.log``, called once for each attempt that
        shows: a log followed already goes on. The log of an attempt is read once the record says
        that it is sent. When ``log`` refuses, the view says why.
        """
        self._records, self._log = tuple(records), log
        if not self._records:
            # the names stay: the same run shown again, such as after Open, keeps its choice
            self._followed = None
            self.choice.show((), None)
            self._clear()
            return
        names = tuple(record.attempt.name for record in self._records)
        numbers = [record.attempt.number for record in self._records]
        is_new = names != self._names[: len(names)]
        self._names = names
        if is_new or self._number not in numbers:
            self._number = numbers[-1]
        self._show_attempt()

    def choose(self, number: Optional[int]) -> None:
        """Show the log of the attempt ``number``, as the user does in the list.

        A log that stopped, or that was refused, is read again; one that goes on isn't. Nothing
        changes when the attempt isn't among those given, such as one forgotten meanwhile.
        """
        if any(record.attempt.number == number for record in self._records):
            self._number = number
            if not self._reads or self.task.error is not None:
                self._followed = None
            self._show_attempt()

    def stop(self) -> None:
        """Stop following the log; the text shown stays.

        ``follow_attempts`` leaves it stopped, until another attempt shows. ``choose`` and
        ``follow`` read again.
        """
        self._reads = False
        self.task.cancel()
        self.notice.clear()

    def _show_attempt(self) -> None:
        """Show the attempt chosen in the list, and read its log unless it is followed already."""
        self.choice.show([record.attempt.number for record in self._records], self._number)
        record = next(record for record in self._records if record.attempt.number == self._number)
        unread = None if can_read_log(record) else record.transfer
        followed = (record.attempt.name, unread)
        if followed == self._followed:
            return
        self._followed = followed  # first: a refusal of the log isn't asked again at each change
        self._clear()
        if unread is not None:
            self.notice.show_no_log(unread)
            return
        assert self._log is not None  # noqa: S101 (given with the records)
        try:
            stream = self._log(record.run.id, record.attempt.number)
        except KeyError:
            return  # forgotten meanwhile: the change of the records that comes shows it
        except (MachinesError, RequestRefusedError) as error:
            self.notice.show_failure(error)
            return
        self._read(stream)

    def _clear(self) -> None:
        """Forget the log shown, and stop reading it."""
        self._reads = False
        self.task.cancel()
        self.console.clear()
        self.notice.clear()
        self.reported.emit(LogReports((), restarts=True))

    def _read(self, stream: LogStream) -> None:
        self.task.start_latest(stream)
        self._reads = True

    def _failed(self, error: Exception) -> None:
        # a stream that was stopped can still fail: its log no longer shows
        if self._reads:
            self.notice.show_failure(error)

    def _changed(self) -> None:
        # New and Open forget the stream: nothing else would say that it no longer reconnects, and
        # the same attempt must be read again
        if self._reads and not (
            self.task.is_running or self.task.has_result or self.task.error is not None
        ):
            self._reads = False
            self._followed = None
            self.notice.clear()

    def _show(self, event: LogEvent) -> None:
        if self.task.is_canceled:
            return  # it came before the stream saw the stop: the run is no longer followed
        if isinstance(event, LogText):
            self.console.append(event.text)
        elif isinstance(event, LogReports):
            self.reported.emit(event)
        elif isinstance(event, LogConnection):
            self.notice.show_connection(event.state)
        elif isinstance(event, LogGone):
            self.notice.show_gone()
        else:
            assert_never(event)
