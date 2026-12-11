"""The details of one run: its request, its attempt, and each of its states apart.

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
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
    Column,
    HorizontalView,
    LabelView,
    RecordTableView,
    T,
    TextRole,
    VerticalView,
    child,
    define_view,
)
from typing_extensions import override

from composeui_hpc.app.jobs import can_cancel
from composeui_hpc.app.records import RunRecord
from composeui_hpc.app.views.runs import connection_label, execution_label, transfer_label
from composeui_hpc.runner.bookings import cores_wanted
from composeui_hpc.runner.model import RunRequest

if TYPE_CHECKING:
    from composeui_hpc.runner.model import Resources

__all__ = ["DetailRow", "RunDetails"]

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
    return " ".join(f"{value} {unit}" for value, unit in parts if value)


def detail_rows(record: RunRecord) -> list[DetailRow]:
    """Return the facts of ``record``: the request, the attempt, then each state apart (§6)."""
    request = record.attempt.request
    resources = request.resources
    execution = record.execution
    no_limit = T("No limit")
    rows = [
        DetailRow(T("Started by"), record.run.computer),
        DetailRow(T("Machine"), request.machine),
        DetailRow(T("Environment"), request.environment),
        DetailRow(T("Command"), shlex.join((request.command.program, *request.command.arguments))),
        DetailRow(T("Input folder"), request.input_folder),
        DetailRow(T("Cores"), cores_text(resources)),
        DetailRow(
            T("Memory"),
            no_limit
            if resources.memory_mb is None
            else T("{mb} MB").format(mb=resources.memory_mb),
        ),
        DetailRow(
            T("Time limit"),
            no_limit if resources.time_limit_s is None else duration_text(resources.time_limit_s),
        ),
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
        transfer = f"{transfer}: {record.transfer_reason}"
    rows += [
        DetailRow(T("Transfer"), transfer),
        DetailRow(T("Connection"), connection_label(record.connection)),
    ]
    return rows


@define_view
class DetailButtons(HorizontalView):
    """The actions on the run shown."""

    align = Align.END

    run_again: ButtonView = child(ButtonView, text=T("Run again on…"), is_enabled=False)
    cancel: ButtonView = child(
        ButtonView, text=T("Cancel run"), variant=ButtonVariant.DANGER, is_enabled=False
    )


@define_view
class RunDetails(VerticalView):
    """The details of the run that the app gives: its request, its attempt and its states.

    Give it the run selected with ``show``, again after each change of the records.
    ``cancel_clicked`` gives the ID of the run to cancel: the app cancels it with
    ``RunJobs``. ``run_again_clicked`` gives the run's request: the app opens
    ``MachineSelector``, then starts a new run of the request on the machine chosen.
    """

    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    table: RecordTableView[DetailRow] = Factory(
        lambda: RecordTableView[DetailRow](
            columns=[Column("name", T("Detail")), Column("value", T("Value"))]
        )
    )
    buttons: DetailButtons = Factory(DetailButtons)
    cancel_clicked: Signal[str] = Factory(Signal[str])
    run_again_clicked: Signal[RunRequest] = Factory(Signal[RunRequest])
    #: the run shown
    _record: Optional[RunRecord] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Connect the buttons."""
        super().__attrs_post_init__()
        self.buttons.cancel.clicked.connect(self._cancel)
        self.buttons.run_again.clicked.connect(self._run_again)

    def show(self, record: Optional[RunRecord]) -> None:
        """Show the details of ``record``, in place of those shown; ``None`` shows no run."""
        self._record = record
        if record is None:
            self.title.text = ""
            self.table.records = []
        else:
            self.title.text = T("Run {run}").format(run=record.run.id)
            self.table.records = detail_rows(record)
        self.buttons.run_again.is_enabled = record is not None
        self.buttons.cancel.is_enabled = record is not None and can_cancel(record)

    def _cancel(self) -> None:
        # a click can come from a button shown before the run's last change, as on the web
        record = self._record
        if record is not None and can_cancel(record):
            self.cancel_clicked.emit(record.run.id)

    def _run_again(self) -> None:
        if self._record is not None:
            self.run_again_clicked.emit(self._record.run.request)
