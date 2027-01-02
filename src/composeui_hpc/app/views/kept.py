"""The choice of the studies whose inputs a machine no longer keeps."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.jobs import JobCanceledError, Task
from composeui.core.reactivity import reactive
from composeui.core.view import (
    OMIT,
    CellWidget,
    Column,
    ContentDialogView,
    LabelView,
    PageWidth,
    QtDialog,
    RecordTableView,
    T,
    TextualDialog,
    VerticalView,
    WebDialog,
    define_view,
)
from typing_extensions import override

from composeui_hpc.app.jobs import read_kept_inputs
from composeui_hpc.app.views.transfers import size_text
from composeui_hpc.runner.inputs import KeptStudy, freed_bytes
from composeui_hpc.runner.providers.base import Provider

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["KeptInputsDialog"]


@attrs.frozen
class KeptRow:
    """A study whose inputs the machine keeps, with its box."""

    chosen: bool
    folder: str
    size: int
    last_used: datetime
    computer: str


def _day_text(moment: datetime) -> str:
    return f"{moment.astimezone():%Y-%m-%d}"


def _columns() -> list[Column]:
    # what the user decides on comes first: in a small window, the rest scrolls, or shows once the
    # table is enlarged. No text above the boxes: the dialog says what they do
    box = Column("chosen", "", editable=True, widget=CellWidget.check_box(check_all=True))
    return [
        box,
        Column("folder", T("Input folder"), sortable=True, filterable=True),
        Column("size", T("Size"), sortable=True, text=size_text),
        Column("last_used", T("Last used"), sortable=True, text=_day_text),
        Column("computer", T("Computer"), sortable=True, filterable=True),
    ]


@define_view
class KeptChoice(VerticalView):
    """The studies, each with its box, a search, and the space that the removal frees.

    A study ticked stays ticked when the search hides it. The box of the header ticks those shown.
    """

    total: LabelView = Factory(LabelView)
    studies: RecordTableView[KeptRow] = Factory(
        lambda: RecordTableView[KeptRow](columns=_columns(), can_enlarge=True)
    )


@define_view
class KeptInputsDialog(ContentDialogView[KeptChoice]):
    """The choice of the studies whose kept inputs go, read from the machine; none is ticked."""

    content: KeptChoice = Factory(KeptChoice)
    #: the machine's provider, and its studies, a row each
    _provider: Optional[Provider] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _studies: tuple[KeptStudy, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Name the dialog, build the reading task, and follow the boxes."""
        super().__attrs_post_init__()
        self.qt = QtDialog(size=(900, None))
        self.textual = TextualDialog(width=130)
        self.web = WebDialog(width=PageWidth.WIDE)
        self.max_height = 600  # a long list scrolls, before it fills the screen
        self.accept_text = T("Remove kept inputs")
        self.is_destructive = True
        self.content.studies.cell_edit_applied.connect(lambda *_: self._show_total())
        task: Task[tuple[KeptStudy, ...], [Provider], None] = self.build_task(
            read_kept_inputs, debounce=0
        )
        task.finished.connect(self._show)
        task.failed.connect(self._failed)
        #: the task that reads the studies. Not a field: the state never saves it, and its type
        #: can't be read at run time on Python 3.9
        self.reading = task
        self.rejected.connect(task.cancel)

    def choose(
        self,
        provider: Provider,
        remove: Callable[[Provider, tuple[KeptStudy, ...]], None],
    ) -> None:
        """Open the dialog on the studies of the provider's machine.

        Once the user accepts, ``remove`` gets the provider and the studies ticked.
        """
        self._provider, self._studies = provider, ()
        self.title = self.tr("Remove the inputs kept on {name}?").format(name=provider.machine.name)
        self.text = T(
            "Tick the studies that you have finished. The next runs of a study removed send its "
            "inputs again. The runs on the machine have their own copies."
        )
        self.content.studies.records = []
        self.content.studies.search, self.content.studies.filters = "", {}  # of the last time
        self.content.total.text = self.tr("Reading the inputs kept…")
        self.is_accept_enabled = False
        self.reading.start_latest(provider)
        self.ask(lambda: remove(provider, self.chosen()))

    def chosen(self) -> tuple[KeptStudy, ...]:
        """Return the studies ticked."""
        rows = self.content.studies.records
        return tuple(study for study, row in zip(self._studies, rows) if row.chosen)

    @property
    def all_chosen(self) -> bool:
        """Whether every study is ticked."""
        return self.chosen() == self._studies

    @property
    def freed(self) -> int:
        """Return the bytes that the removal of the studies ticked frees."""
        chosen = self.chosen()
        return freed_bytes(chosen, [study for study in self._studies if study not in chosen])

    @property
    def hidden(self) -> int:
        """Return how many of the studies ticked the search hides: the removal takes them too."""
        table = self.content.studies
        shown = set(table.shown_rows)
        return sum(row.chosen and i not in shown for i, row in enumerate(table.records))

    @reactive
    def _follow_search(self) -> None:
        """Say again how many of the studies ticked are hidden, once the search changes."""
        table = self.content.studies
        _ = table.search, table.filters  # read first: they run this method again
        if self._studies:
            self._show_total()

    def _show(self, studies: tuple[KeptStudy, ...]) -> None:
        self._studies = studies
        self.content.studies.records = [
            KeptRow(
                chosen=False,
                folder=study.folder,
                size=study.size,
                last_used=study.last_used,
                computer=study.computer,
            )
            for study in studies
        ]
        self._show_total()

    def _failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            return  # closed, or another machine chosen
        self.content.total.text = str(error)

    def _show_total(self) -> None:
        self.is_accept_enabled = bool(self.chosen())
        if not self._studies:
            self.content.total.text = self.tr("The machine keeps no inputs.")
            return
        total = size_text(freed_bytes(self._studies, ()))
        hidden = self.hidden
        text = (
            T("Studies ticked: {count}, {hidden} hidden by the search. Frees {size} of {total}.")
            if hidden
            else T("Studies ticked: {count}. Frees {size} of {total}.")
        ).format(count=len(self.chosen()), hidden=hidden, size=size_text(self.freed), total=total)
        self.content.total.text = text.translated(self.tr)
