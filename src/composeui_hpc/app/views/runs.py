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
from composeui.core.signal import Signal
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
    ConsoleView,
    HorizontalView,
    LabelView,
    SourceTableView,
    T,
    TextRole,
    VerticalView,
    child,
    define_view,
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
    can_retrieve,
    stream_log,
)
from composeui_hpc.app.records import RunRecord
from composeui_hpc.app.views.texts import RowSource
from composeui_hpc.app.views.transfers import size_text
from composeui_hpc.runner.bookings import cores_wanted
from composeui_hpc.runner.model import ConnectionState, ExecutionState, RunState, TransferState
from composeui_hpc.runner.windows.provider import ENDS_WITH_THE_APP

if TYPE_CHECKING:
    from collections.abc import Iterable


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
        # it would be lost without a word: the other reasons show in the details only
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
class RunLog(VerticalView):
    """The log of one run, as it comes, with the state of its connection.

    ``follow`` shows another run's log, from its start. A dropped connection shows
    "Connection lost, reconnecting…" above the log, and the log goes on where it stopped. Once
    the run folder is gone from the machine, the log comes from its copy on this computer, or
    the view says that there is none.

    ``reported`` gives what the solver reports in its log, whose lines the console leaves out:
    connect it to ``RunProgress.show``.
    """

    notice: LabelView = child(LabelView, is_visible=False)
    console: ConsoleView = child(ConsoleView, max_lines=10_000)
    reported: Signal[LogReports] = Factory(Signal[LogReports])

    @override
    def __attrs_post_init__(self) -> None:
        """Build the task that streams the log."""
        super().__attrs_post_init__()
        task: Task[None, [LogStream], LogEvent] = self.build_task(stream_log, debounce=0)
        task.progress_reported.connect(self._show)
        task.failed.connect(self._failed)
        #: the task that streams the log: it runs while the log comes. Not a field: the
        #: state never saves it, and its type can't be read at run time on Python 3.9
        self.task = task

    def follow(self, stream: LogStream) -> None:
        """Show the log of ``stream``'s run from its start, in place of the log shown."""
        self.console.clear()
        self.notice.is_visible = False
        self.reported.emit(LogReports((), restarts=True))
        self.task.start_latest(stream)

    def stop(self) -> None:
        """Stop following the log; the text shown stays."""
        self.task.cancel()

    def _show(self, event: LogEvent) -> None:
        if self.task.is_canceled:
            return  # it came before the stream saw the stop: the run is no longer followed
        if isinstance(event, LogText):
            self.console.append(event.text)
        elif isinstance(event, LogReports):
            self.reported.emit(event)
        elif isinstance(event, LogConnection):
            self._show_connection(event)
        elif isinstance(event, LogGone):
            # not a failure: the run folder was removed, and no copy of its log is here
            self.notice.role = TextRole.BODY
            self.notice.text = self.tr(
                "No more log: the run folder is gone from the machine, "
                "and no copy of its log is on this computer."
            )
            self.notice.is_visible = True
        else:
            assert_never(event)

    def _show_connection(self, event: LogConnection) -> None:
        state = event.state
        if state is ConnectionState.reconnecting or state is ConnectionState.lost:
            self.notice.role = TextRole.WARNING
            self.notice.text = self.tr("Connection lost, reconnecting…")
            self.notice.is_visible = True
        elif state is ConnectionState.connected:
            self.notice.is_visible = False
        else:
            assert_never(state)

    def _failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            return  # stopped, or replaced by another run's log
        self.notice.role = TextRole.ERROR
        self.notice.text = self.tr("The log stopped: {error}").format(error=error)
        self.notice.is_visible = True
