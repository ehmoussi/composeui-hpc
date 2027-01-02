"""The attempts of one run: each one's resources and states, and its details under its row.

The view shows what the app gives it and tells the app with its signals: the app holds the records
and the ``RunJobs``, opens the log of an attempt, and tries the run again (see "Structure an app" in
ComposeUI's guide).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import attrs
from attrs import Factory
from composeui.core.signal import Signal
from composeui.core.translation import join_text
from composeui.core.view import (
    OMIT,
    Align,
    ButtonView,
    Column,
    HorizontalView,
    RecordTableView,
    T,
    VerticalView,
    child,
    define_view,
)
from typing_extensions import assert_never, override

from composeui_hpc.app.jobs import can_read_log, can_retrieve, can_retry
from composeui_hpc.app.records import RunRecord
from composeui_hpc.app.views.details import DetailRow, details_table
from composeui_hpc.app.views.runs import connection_label, execution_label, transfer_label
from composeui_hpc.app.views.texts import text_column
from composeui_hpc.runner.bookings import cores_wanted
from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import MemoryCap, TransferState

if TYPE_CHECKING:
    from collections.abc import Hashable, Sequence

    from composeui.core.view import View

    from composeui_hpc.runner.model import Resources

__all__ = ["AttemptRow", "RunAttempts"]

_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3600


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


def attempt_rows(record: RunRecord) -> list[DetailRow]:
    """Return the facts of the attempt of ``record`` that its row in the table doesn't show."""
    execution = record.execution
    rows = [
        DetailRow(T("Folder"), str(record.attempt.folder)),
        *_allowed_rows(record.attempt.request.resources),
        *_memory_cap_rows(record),
    ]
    if execution is None:
        rows.append(DetailRow(T("Execution"), T("Not read on the machine yet")))
    else:
        rows += [
            DetailRow(T("Native state"), execution.native or ""),
            DetailRow(T("Reason"), execution.reason or ""),
            DetailRow(
                T("Exit code"), "" if execution.exit_code is None else str(execution.exit_code)
            ),
            DetailRow(T("Last seen"), f"{execution.observed_at:%Y-%m-%d %H:%M:%S}"),
        ]
    if record.transfer_reason is not None:
        transfer = T("{state}: {reason}").format(
            state=transfer_label(record.transfer), reason=record.transfer_reason
        )
        rows.append(DetailRow(T("Transfer"), transfer))
    rows.append(DetailRow(T("Connection"), connection_label(record.connection)))
    return rows


@attrs.frozen
class AttemptRow:
    """One attempt of a run, as its table lists it, and the facts that its row opens on."""

    #: what names the attempt among those of every run
    name: str
    number: int
    cores: str
    memory: str
    time_limit: str
    execution: str
    transfer: str
    details: tuple[DetailRow, ...]
    can_read_log: bool
    can_retrieve: bool

    @classmethod
    def of(cls, record: RunRecord) -> AttemptRow:
        """Return the row of the attempt of ``record``."""
        resources = record.attempt.request.resources
        return cls(
            name=record.attempt.name,
            number=record.attempt.number,
            cores=cores_text(resources),
            memory=memory_text(resources),
            time_limit=time_limit_text(resources),
            execution=execution_label(record.execution),
            transfer=transfer_label(record.transfer),
            details=tuple(attempt_rows(record)),
            can_read_log=can_read_log(record),
            can_retrieve=can_retrieve(record),
        )


@define_view
class AttemptButtons(HorizontalView):
    """The actions on one attempt."""

    align = Align.END

    log: ButtonView = child(ButtonView, text=T("Log…"), is_enabled=False)
    retrieve: ButtonView = child(ButtonView, text=T("Retrieve…"), is_enabled=False)


@define_view
class AttemptDetails(VerticalView):
    """What the row of an attempt opens on: its facts, its log and its retrieval."""

    table: RecordTableView[DetailRow] = Factory(details_table)
    buttons: AttemptButtons = Factory(AttemptButtons)

    def show(self, row: AttemptRow) -> None:
        """Show the facts of ``row``, in place of those of before."""
        self.table.records = list(row.details)
        self.buttons.log.is_enabled = row.can_read_log
        self.buttons.retrieve.is_enabled = row.can_retrieve


@define_view
class AttemptTable(RecordTableView[AttemptRow]):
    """The attempts of a run, a row each, which a click opens on its details.

    ``log_clicked`` and ``retrieve_clicked`` give the name of the attempt.
    """

    log_clicked: Signal[str] = Factory(Signal[str])
    retrieve_clicked: Signal[str] = Factory(Signal[str])

    @override
    def build_detail(self, record: AttemptRow) -> AttemptDetails:
        details = AttemptDetails()
        details.show(record)
        name = record.name
        details.buttons.log.clicked.connect(lambda: self.log_clicked.emit(name))
        details.buttons.retrieve.clicked.connect(lambda: self.retrieve_clicked.emit(name))
        return details

    @override
    def detail_key(self, record: AttemptRow) -> Hashable:
        return record.name

    @override
    def update_detail(self, view: View, record: AttemptRow) -> bool:
        cast("AttemptDetails", view).show(record)
        return True


_COLUMNS = [
    Column("number", T("Attempt")),
    text_column("cores", T("Cores")),
    text_column("memory", T("Memory")),
    text_column("time_limit", T("Time limit")),
    text_column("execution", T("Execution")),
    text_column("transfer", T("Transfer")),
]


@define_view
class RetryButtons(HorizontalView):
    """The action on the run whose attempts show."""

    align = Align.END

    retry: ButtonView = child(ButtonView, text=T("Retry…"), is_enabled=False)


@define_view
class RunAttempts(VerticalView):
    """The attempts of the run that the app gives, each with its details under its row.

    Give it the attempts of the run selected with ``show``, again after each change of the
    records. A click on a row opens it, or closes it. The last attempt opens by itself. The app does
    what the signals ask:

    - ``log_clicked`` gives the record of the attempt whose log to show: the app calls
      ``RunLog.choose`` with its number.
    - ``retrieve_clicked`` gives the record of the attempt whose files to choose: the app opens
      ``RetrieveDialog``.
    - ``retry_clicked`` gives the ID of the run to try again: the app opens
      ``RetrieveDialog`` first while the choice of the last attempt's files waits, then
      ``ResourcesDialog``, then calls ``RunJobs.retry``.
    """

    table: AttemptTable = child(AttemptTable, columns=_COLUMNS, expands_on_click=True)
    buttons: RetryButtons = Factory(RetryButtons)
    log_clicked: Signal[RunRecord] = Factory(Signal[RunRecord])
    retrieve_clicked: Signal[RunRecord] = Factory(Signal[RunRecord])
    retry_clicked: Signal[str] = Factory(Signal[str])
    #: the attempts of the run shown, by number
    _records: tuple[RunRecord, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Connect the buttons, those of each attempt included."""
        super().__attrs_post_init__()
        self.buttons.retry.clicked.connect(self._retry)
        self.table.log_clicked.connect(self._open_log)
        self.table.retrieve_clicked.connect(self._retrieve)

    def show(self, records: Sequence[RunRecord]) -> None:
        """Show the attempts ``records`` of a run, by number; none shows no run.

        The last attempt opens when it comes. The others stay as the user left them.
        """
        known = {record.attempt.name for record in self._records}
        self._records = tuple(records)
        self.table.records = [AttemptRow.of(record) for record in self._records]
        last = self._records[-1] if self._records else None
        if last is not None and last.attempt.name not in known:
            self.table.expanded_rows = [*self.table.expanded_rows, len(self._records) - 1]
        self.buttons.retry.is_enabled = last is not None and _can_click_retry(last)

    # a click can come from a button shown before the run's last change, as on the web
    def _open_log(self, name: str) -> None:
        for record in self._records:
            if record.attempt.name == name and can_read_log(record):
                self.log_clicked.emit(record)

    def _retrieve(self, name: str) -> None:
        for record in self._records:
            if record.attempt.name == name and can_retrieve(record):
                self.retrieve_clicked.emit(record)

    def _retry(self) -> None:
        last = self._records[-1] if self._records else None
        if last is not None and _can_click_retry(last):
            self.retry_clicked.emit(last.run.id)


def _can_click_retry(record: RunRecord) -> bool:
    """Return whether Retry acts on the run: it can be tried again, once its files are chosen."""
    if record.transfer is TransferState.waiting_for_choice:
        record = attrs.evolve(record, transfer=TransferState.retrieved)
    return can_retry(record)
