"""The details of one run: who started it, where, its command and its inputs.

It shows what the app gives it and tells the app with its signals: the app holds the records
and the ``RunJobs``, and cancels the run or starts it again (see "Structure an app" in
ComposeUI's guide).
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

import attrs
from attrs import Factory
from composeui.core.signal import Signal
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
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
from typing_extensions import override

from composeui_hpc.app.jobs import (
    can_abandon,
    can_cancel,
    can_follow_again,
)
from composeui_hpc.app.records import RunRecord
from composeui_hpc.app.views.texts import text_column
from composeui_hpc.runner.model import RunRequest

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ["DetailRow", "RunDetails"]


@attrs.frozen
class DetailRow:
    """One fact of a run: its name and its value, as text."""

    name: str
    value: str


def details_table() -> RecordTableView[DetailRow]:
    """Return a table of facts, a row each."""
    return RecordTableView[DetailRow](
        columns=[text_column("name", T("Detail")), text_column("value", T("Value"))]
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


def detail_rows(record: RunRecord) -> list[DetailRow]:
    """Return the facts of the run of ``record``, the same for each of its attempts."""
    request = record.attempt.request
    return [
        DetailRow(T("Started by"), record.run.computer),
        DetailRow(T("Machine"), request.machine),
        DetailRow(T("Environment"), request.environment),
        DetailRow(T("Command"), shlex.join((request.command.program, *request.command.arguments))),
        DetailRow(T("Input folder"), request.input_folder),
        *_sent_rows(request),
    ]


@define_view
class DetailButtons(HorizontalView):
    """The actions on the run shown."""

    align = Align.END

    run_again: ButtonView = child(ButtonView, text=T("Run again on…"), is_enabled=False)
    follow_again: ButtonView = child(ButtonView, text=T("Follow again"), is_enabled=False)
    abandon: ButtonView = child(
        ButtonView, text=T("Abandon run…"), variant=ButtonVariant.DANGER, is_enabled=False
    )
    cancel: ButtonView = child(
        ButtonView, text=T("Cancel run"), variant=ButtonVariant.DANGER, is_enabled=False
    )


@define_view
class RunDetails(VerticalView):
    """The details of a run: who started it, where, its command and its inputs.

    Give it the attempts of the run selected with ``show``, again after each change of the
    records. ``RunAttempts`` shows what each attempt did. The app does what the signals ask, with
    ``RunJobs``:

    - ``cancel_clicked`` gives the ID of the run to cancel, its last attempt.
    - ``run_again_clicked`` gives the last attempt's request: the app opens
      ``MachineSelector``, then starts a new run of the request on the machine chosen.
    - ``abandon_clicked`` gives the ID of the run to abandon, such as one whose machine no
      longer answers, once the user confirms: the app calls ``RunJobs.abandon``.
    - ``follow_again_clicked`` gives the ID of an abandoned run to follow again: the app calls
      ``RunJobs.follow_again``.
    """

    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    table: RecordTableView[DetailRow] = Factory(details_table)
    buttons: DetailButtons = Factory(DetailButtons)
    confirm: DialogView = child(DialogView, kind=DialogKind.CONFIRM, is_destructive=True)
    cancel_clicked: Signal[str] = Factory(Signal[str])
    abandon_clicked: Signal[str] = Factory(Signal[str])
    follow_again_clicked: Signal[str] = Factory(Signal[str])
    run_again_clicked: Signal[RunRequest] = Factory(Signal[RunRequest])
    #: the attempts of the run shown, by number
    _records: tuple[RunRecord, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Connect the buttons."""
        super().__attrs_post_init__()
        self.buttons.cancel.clicked.connect(self._cancel)
        self.buttons.abandon.clicked.connect(self._abandon)
        self.buttons.follow_again.clicked.connect(self._follow_again)
        self.buttons.run_again.clicked.connect(self._run_again)

    def show(self, records: Sequence[RunRecord]) -> None:
        """Show the run of ``records``, its attempts by number; none shows no run."""
        self._records = tuple(records)
        last = self._records[-1] if self._records else None
        self.title.text = "" if last is None else self.tr("Run {run}").format(run=last.run.id)
        self.table.records = [] if last is None else detail_rows(last)
        self.buttons.run_again.is_enabled = last is not None
        self.buttons.cancel.is_enabled = last is not None and can_cancel(last)
        self.buttons.abandon.is_enabled = any(map(can_abandon, self._records))
        self.buttons.follow_again.is_enabled = any(map(can_follow_again, self._records))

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
