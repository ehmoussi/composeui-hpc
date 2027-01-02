"""The views of the transfers: the confirmation of a send, the choice of the results, the files.

The confirmation comes before a big send, the choice before a big retrieval, and the files are
those of a run on its machine.

They show what the app gives them and tell the app with their signals: the app holds the
records and the ``RunJobs``, and wires them (see "Structure an app" in ComposeUI's guide).
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs
from attrs import Factory
from composeui.core.jobs import JobCanceledError, Task
from composeui.core.signal import Signal
from composeui.core.translation import TranslatedText, join_text
from composeui.core.view import (
    OMIT,
    Align,
    ButtonVariant,
    ButtonView,
    CellStyle,
    CellWidget,
    Column,
    ContentDialogView,
    DialogKind,
    DialogView,
    FormFolderPathInputView,
    HorizontalView,
    LabelView,
    PageWidth,
    QtDialog,
    RecordTableView,
    T,
    TextRole,
    TextualDialog,
    VerticalView,
    WebDialog,
    child,
    define_view,
)
from typing_extensions import override

from composeui_hpc.app.jobs import (
    always_retrieved,
    can_copy,
    can_retrieve,
    missing_files,
    read_results,
    whole_files,
)
from composeui_hpc.app.records import RunRecord, removed_from_machine
from composeui_hpc.app.views.texts import text_column
from composeui_hpc.runner.model import Attempt, Machine, RunRequest
from composeui_hpc.runner.providers.base import RemoteCopyGoneError, StoredRun
from composeui_hpc.runner.transfers import FileList, ListedFile, RemoteFile

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui.core.jobs import Job

    from composeui_hpc.runner.model import RunRef
    from composeui_hpc.runner.providers.base import Provider

__all__ = [
    "FileRow",
    "RemoteFileRow",
    "RemoteFiles",
    "RetrieveDialog",
    "SendDialog",
    "confirms_send",
    "size_text",
]

_MB = 1024 * 1024
_UNITS = (T("bytes"), T("KB"), T("MB"), T("GB"), T("TB"))
_KB = 1024
#: the biggest files that the confirmation before a send shows, each with its box
_SHOWN = 10


def size_text(size: int) -> TranslatedText:
    """Return ``size``, in bytes, as the views show it, such as ``1.2 GB``.

    Its unit follows the language of the view that keeps it.
    """
    value, power = float(size), 0
    while value >= _KB and power < len(_UNITS) - 1:
        value, power = value / _KB, power + 1
    return join_text(" ", (f"{value:.1f}" if power else str(size), _UNITS[power]))


def confirms_send(machine: Machine, files: FileList) -> bool:
    """Return whether sending ``files`` to ``machine`` asks first: above its ``send_confirm_mb``."""
    return files.total > machine.send_confirm_mb * _MB


@attrs.frozen
class FileRow:
    """A file as a choice shows it: whether it goes, its name and its size."""

    chosen: bool
    name: str
    size: str


def _file_columns() -> list[Column]:
    return [Column("name", T("File")), text_column("size", T("Size"))]


def _choice_columns(header: str) -> list[Column]:
    """Return the columns of the files, each file with its box under ``header``."""
    box = Column("chosen", header, editable=True, widget=CellWidget.check_box(check_all=True))
    return [box, *_file_columns()]


def _choice_table(header: str) -> RecordTableView[FileRow]:
    return RecordTableView[FileRow](columns=_choice_columns(header))


# ---------------------------------------------------------------------------------------------
# The confirmation before a send


@define_view
class SendChoice(VerticalView):
    """The total to send, and the biggest files, each with its box when they can be left out."""

    total: LabelView = Factory(LabelView)
    files: RecordTableView[FileRow] = Factory(lambda: _choice_table(T("Send")))


@define_view
class SendDialog(ContentDialogView[SendChoice]):
    """The confirmation before a send above the machine's ``send_confirm_mb``.

    ``confirm`` shows the total and the biggest files. The user unticks the files to leave
    out of this run: the total follows. With ``choosable=False``, the files have no box, and
    all of them go. "Send" emits ``send_clicked`` with the request and the files kept; the app
    starts the run with them (``RunJobs.run``).
    """

    content: SendChoice = Factory(SendChoice)
    send_clicked: Signal[RunRequest, FileList] = Factory(Signal[RunRequest, FileList])
    #: the request and the files shown, and the biggest files, a row each
    _request: Optional[RunRequest] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _files: FileList = attrs.field(
        factory=lambda: FileList(()), init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _shown: tuple[ListedFile, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Name the dialog, and follow the boxes."""
        super().__attrs_post_init__()
        self.qt = QtDialog(size=(900, None))
        self.textual = TextualDialog(width=130)
        self.web = WebDialog(width=PageWidth.WIDE)
        self.title = T("Send the inputs?")
        self.accept_text = T("Send")
        self.content.files.cell_edit_applied.connect(lambda *_: self._show_total())
        self.accepting.connect(self._send)

    def confirm(self, request: RunRequest, files: FileList, *, choosable: bool = True) -> None:
        """Ask before ``files`` of ``request`` are sent: open the dialog with every box ticked.

        Without ``choosable``, the files have no box: for a run that needs each of its files.
        """
        self._request, self._files = request, files
        self._shown = files.biggest(_SHOWN)
        self.content.files.columns = _choice_columns(T("Send")) if choosable else _file_columns()
        self.content.files.records = [
            FileRow(chosen=True, name=str(file.name), size=size_text(file.size))
            for file in self._shown
        ]
        self._show_total()
        self.open()

    def kept(self) -> FileList:
        """Return the files to send: those shown and unticked are left out."""
        rows = self.content.files.records
        left_out = {file.name for file, row in zip(self._shown, rows) if not row.chosen}
        return FileList(tuple(file for file in self._files.files if file.name not in left_out))

    def _send(self) -> None:
        if self._request is not None:  # pragma: no branch (it opens from ``confirm`` only)
            self.send_clicked.emit(self._request, self.kept())

    def _show_total(self) -> None:
        total = self._files.total
        kept = self.kept().total
        machine = "" if self._request is None else self._request.machine
        text = T("{size} to send to {machine}. The biggest files:").format(
            size=size_text(total), machine=machine
        )
        if kept != total:
            text = T("{size} to send to {machine}, {kept} once the files unticked are left out.")
            text = text.format(size=size_text(total), machine=machine, kept=size_text(kept))
        self.content.total.text = text.translated(self.tr)


# ---------------------------------------------------------------------------------------------
# The choice before a retrieval


def _read_missing(
    job: Job[tuple[RemoteFile, ...], None], provider: Provider, ref: RunRef, folder: Path
) -> tuple[RemoteFile, ...]:
    """Return the files of the run to retrieve into ``folder``: the function of a job."""
    return missing_files(read_results(job, provider, ref), provider.computer, folder)


@define_view
class RetrieveChoice(VerticalView):
    """The results not retrieved yet, each with its box, and where they go."""

    total: LabelView = Factory(LabelView)
    files: RecordTableView[FileRow] = Factory(lambda: _choice_table(T("Retrieve")))
    into: FormFolderPathInputView = child(FormFolderPathInputView, label=T("Retrieve into"))


@define_view
class RetrieveDialog(ContentDialogView[RetrieveChoice]):
    """The choice of the results to retrieve, read from the machine.

    ``choose`` reads the files of the run that aren't in its results folder yet, each ticked. The
    files that ``always`` matches, such as ``*.log``, stay ticked. "Retrieve" emits
    ``retrieve_clicked`` with the run's attempt, the files ticked, and the folder to retrieve
    into, ``None`` for the folder that ``choose`` got: the app calls ``RunJobs.retrieve``.
    """

    content: RetrieveChoice = Factory(RetrieveChoice)
    retrieve_clicked: Signal[Attempt, tuple[RemoteFile, ...], Optional[Path]] = Factory(
        Signal[Attempt, tuple[RemoteFile, ...], Optional[Path]]
    )
    #: the run whose files show, its default folder, and the files, a row each
    _record: Optional[RunRecord] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _into: Optional[Path] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _always: tuple[str, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _files: tuple[RemoteFile, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Name the dialog, build the reading task, and check the choice."""
        super().__attrs_post_init__()
        self.qt = QtDialog(size=(900, None))
        self.textual = TextualDialog(width=130)
        self.web = WebDialog(width=PageWidth.WIDE)
        self.max_height = 600  # a long list scrolls, before it fills the screen
        self.title = T("Choose the files to retrieve")
        self.accept_text = T("Retrieve")
        files = self.content.files
        files.cell_edit_applied.connect(lambda *_: self._show_total())
        self.add_check(self._check, files.cell_edit_applied, self.content.into.text_changed)
        self.accepting.connect(self._retrieve)
        task: Task[tuple[RemoteFile, ...], [Provider, RunRef, Path], None] = self.build_task(
            _read_missing, debounce=0
        )
        task.finished.connect(self._show)
        task.failed.connect(self._failed)
        #: the task that reads the files. Not a field: the state never saves it, and its type
        #: can't be read at run time on Python 3.9
        self.reading = task
        self.rejected.connect(task.cancel)

    def choose(
        self, record: RunRecord, provider: Provider, into: Path, always: Sequence[str] = ()
    ) -> None:
        """Open the dialog on the run's files to retrieve into ``into``.

        ``into`` is the folder that "Retrieve into" holds first: ``RunJobs.results_folder``. The
        files that this computer retrieved before, and that are still in ``into``, don't show.
        """
        self._record, self._always = record, tuple(always)
        self._into = into
        self._files = ()
        self.content.files.records = []
        self.content.files.cell_styles = {}
        self.content.into.text = str(into)
        self.content.total.text = self.tr("Reading the files…")
        self.is_accept_enabled = False
        self.reading.start_latest(provider, record.ref, into)
        self.open()

    def chosen(self) -> tuple[RemoteFile, ...]:
        """Return the files ticked."""
        rows = self.content.files.records
        return tuple(file for file, row in zip(self._files, rows) if row.chosen)

    def _retrieve(self) -> None:
        record = self._record
        if record is None:  # pragma: no cover (the check refuses the dialog without a run)
            return
        text = self.content.into.text.strip()
        into = None if text == str(self._into) else Path(text)
        self.retrieve_clicked.emit(record.attempt, self.chosen(), into)

    def _show(self, files: tuple[RemoteFile, ...]) -> None:
        self._files = files
        self.content.files.records = [
            FileRow(chosen=True, name=str(file.name), size=size_text(file.size))
            for file in self._files
        ]
        self.content.files.cell_styles = {
            (row, 0): CellStyle(is_enabled=False)
            for row, file in enumerate(self._files)
            if always_retrieved(file.name, self._always)
        }
        self.is_accept_enabled = bool(self._files)
        self._show_total()

    def _failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            return  # closed, or another run chosen
        self.content.total.text = self.tr("The files couldn't be read: {error}").format(error=error)

    def _show_total(self) -> None:
        if not self._files:
            self.content.total.text = self.tr("Every file of the run is retrieved.")
            return
        text = T("{size} of {total} ticked.").format(
            size=size_text(sum(file.size for file in self.chosen())),
            total=size_text(sum(file.size for file in self._files)),
        )
        self.content.total.text = text.translated(self.tr)

    def _check(self) -> Optional[str]:
        # the dialog may show a run before its last change, as on the web
        if self._record is None or not can_retrieve(self._record):
            return self.tr(
                "The run can't be retrieved now: another computer or app holds it, or it is gone."
            )
        if not self.chosen():
            return self.tr("Tick the files to retrieve.")
        if not self.content.into.text.strip():
            return self.tr("Choose the folder to retrieve into.")
        return None


# ---------------------------------------------------------------------------------------------
# The files of a run on its machine


@attrs.frozen
class RemoteFileRow:
    """A file of a run on its machine, with its box; ``size`` is in bytes."""

    chosen: bool
    name: str
    size: int
    retrieved: bool


def _remote_columns() -> list[Column]:
    # no text above the boxes: they serve both "Fetch a copy" and "Retrieve"
    box = Column("chosen", "", editable=True, widget=CellWidget.check_box(check_all=True))
    return [
        box,
        Column("name", T("File"), sortable=True),
        Column("size", T("Size"), sortable=True, text=size_text),
        Column("retrieved", T("Retrieved"), sortable=True, text=_yes_text),
    ]


def _yes_text(value: bool) -> str:  # noqa: FBT001 (a column's text gets the value alone)
    return T("Yes") if value else ""


@attrs.frozen
class _FilesRead:
    """The files of a run on its machine, and the names of those that count as retrieved."""

    files: tuple[RemoteFile, ...]
    retrieved: frozenset[PurePosixPath]


def _read_files(
    job: Job[Optional[_FilesRead], None],
    provider: Provider,
    ref: RunRef,
    folders: tuple[Path, ...],
) -> Optional[_FilesRead]:
    """Return the run's files, or ``None`` when the run folder is gone.

    With ``folders``, a file retrieved before counts only while it is whole in one of them. A
    run folder gone, such as one removed after its retrieval, is an outcome to show: ComposeUI
    logs each job that fails as an error.
    """
    try:
        results = read_results(job, provider, ref)
    except RemoteCopyGoneError:
        return None
    retrieved = results.retrieved_by(provider.computer)
    if folders:
        retrieved &= frozenset().union(*(whole_files(results.files, each) for each in folders))
    return _FilesRead(results.files, retrieved)


@define_view
class RemoteFileButtons(HorizontalView):
    """The actions on the files of the run shown."""

    align = Align.END

    refresh: ButtonView = child(ButtonView, text=T("Refresh"), is_enabled=False)
    copy: ButtonView = child(ButtonView, text=T("Fetch a copy"), is_enabled=False)
    retrieve: ButtonView = child(ButtonView, text=T("Retrieve"), is_enabled=False)
    remove_copies: ButtonView = child(
        ButtonView, text=T("Remove copies"), variant=ButtonVariant.DANGER, is_enabled=False
    )
    remove_run: ButtonView = child(
        ButtonView,
        text=T("Remove from the machine…"),
        variant=ButtonVariant.DANGER,
        is_enabled=False,
    )


@define_view
class RemoteFiles(VerticalView):
    """The files of a run on its machine, with what this computer retrieved of them.

    Give it a run with ``read``: it reads the files in a job. The app does the work that its
    signals ask for:

    - ``retrieve_clicked`` gives the run's attempt and the files ticked, once it has ended:
      the app calls ``RunJobs.retrieve``.
    - ``copy_clicked`` gives them while the run goes on: the app calls ``RunJobs.copy``.
    - ``remove_copies_clicked`` gives the run's ID, once the user confirms, also while the run
      goes on: the app calls ``RunJobs.remove_copies``, then ``read`` with the copies left.
    - ``remove_run_clicked`` gives the ended run whose folder to remove from its machine, with
      every file, once the user confirms: the app calls ``RunJobs.remove([run])``, then ``read``.
    - ``files_wanted`` gives the run's ID to read again, from Refresh.
    """

    title: LabelView = child(LabelView, role=TextRole.SUBTITLE)
    notice: LabelView = child(LabelView, is_visible=False)
    #: at most 400 pixels (about 10 rows on the web): the buttons stay in view, also for a run
    #: of many files
    files: RecordTableView[RemoteFileRow] = Factory(
        lambda: RecordTableView[RemoteFileRow](columns=_remote_columns(), max_height=400)
    )
    buttons: RemoteFileButtons = Factory(RemoteFileButtons)
    confirm: DialogView = child(DialogView, kind=DialogKind.CONFIRM, is_destructive=True)
    retrieve_clicked: Signal[Attempt, tuple[RemoteFile, ...]] = Factory(
        Signal[Attempt, tuple[RemoteFile, ...]]
    )
    copy_clicked: Signal[str, tuple[RemoteFile, ...]] = Factory(Signal[str, tuple[RemoteFile, ...]])
    remove_copies_clicked: Signal[str] = Factory(Signal[str])
    remove_run_clicked: Signal[StoredRun] = Factory(Signal[StoredRun])
    files_wanted: Signal[str] = Factory(Signal[str])
    #: the run shown, the folder of its results, its files by name, and its copies
    _record: Optional[RunRecord] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _folder: Optional[Path] = attrs.field(
        default=None, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _files: dict[str, RemoteFile] = attrs.field(
        factory=dict, init=False, repr=False, eq=False, metadata={OMIT: True}
    )
    _copies: tuple[Path, ...] = attrs.field(
        default=(), init=False, repr=False, eq=False, metadata={OMIT: True}
    )

    @override
    def __attrs_post_init__(self) -> None:
        """Follow the boxes, connect the buttons, and build the reading task."""
        super().__attrs_post_init__()
        self.files.cell_edit_applied.connect(lambda *_: self._update_buttons())
        buttons = self.buttons
        buttons.refresh.clicked.connect(self._refresh)
        buttons.retrieve.clicked.connect(self._retrieve)
        buttons.copy.clicked.connect(self._copy)
        buttons.remove_copies.clicked.connect(self._remove_copies)
        buttons.remove_run.clicked.connect(self._remove_run)
        task: Task[Optional[_FilesRead], [Provider, RunRef, tuple[Path, ...]], None] = (
            self.build_task(_read_files, debounce=0)
        )
        task.finished.connect(self._show)
        task.failed.connect(self._failed)
        task.disables(buttons.refresh)
        #: the task that reads the files. Not a field: the state never saves it, and its type
        #: can't be read at run time on Python 3.9
        self.reading = task

    @property
    def selected_files(self) -> tuple[RemoteFile, ...]:
        """Return the files ticked."""
        rows = self.files.records
        return tuple(self._files[r.name] for r in rows if r.chosen and r.name in self._files)

    def read(
        self,
        record: RunRecord,
        provider: Provider,
        copies: Sequence[Path] = (),
        *,
        folder: Optional[Path] = None,
    ) -> None:
        """Read the files of ``record``'s run, in place of those shown; ``copies`` are its copies.

        ``folder`` is the run's results folder, ``RunJobs.results_folder``: a file shows as
        retrieved while it is whole there, or in the folder that the user chose for the run's last
        retrieval. Without ``folder``, a file that the user deleted since still does.
        The files and their ticks stay while the same run is read again. A run whose folder is
        removed (``removed_from_machine``) has none: its machine isn't asked.
        """
        if self._record is None or self._record.run.id != record.run.id:
            self._show_files(())
        self._record, self._folder, self._copies = record, folder, tuple(copies)
        self.title.text = self.tr("Files of {run} on {machine}").format(
            run=record.run.id, machine=record.run.request.machine
        )
        if removed_from_machine(record):
            self.reading.cancel()
            self._show(None)
            return
        self._show_notice(self.tr("Reading the files…"), TextRole.BODY)
        chosen = None if record.choice is None else record.choice.into
        folders = () if folder is None else (folder, Path(chosen or folder))
        self.reading.start_latest(provider, record.ref, folders)
        self._update_buttons()

    def clear(self) -> None:
        """Show no run: stop reading, and empty the table."""
        self.reading.cancel()
        self._record, self._copies = None, ()
        self._show_files(())
        self.title.text = ""
        self.notice.is_visible = False
        self._update_buttons()

    def _show(self, results: Optional[_FilesRead]) -> None:
        if results is None:
            self._show_files(())
            text = self.tr("The run's folder is no longer on the machine.")
            self._show_notice(text, TextRole.BODY)
            return
        self.notice.is_visible = False
        self._show_files(results.files, results.retrieved)
        if not results.files:
            self._show_notice(self.tr("The run wrote no file."), TextRole.BODY)

    def _show_files(
        self, files: Sequence[RemoteFile], retrieved: frozenset[PurePosixPath] = frozenset()
    ) -> None:
        ticked = {file.name for file in self.selected_files}
        self._files = {str(file.name): file for file in files}
        self.files.records = [
            RemoteFileRow(
                chosen=file.name in ticked,
                name=str(file.name),
                size=file.size,
                retrieved=file.name in retrieved,
            )
            for file in files
        ]
        self._update_buttons()

    def _failed(self, error: Exception) -> None:
        if isinstance(error, JobCanceledError):
            return  # another run shown, or read again
        text = self.tr("The files couldn't be read: {error}").format(error=error)
        self._show_notice(text, TextRole.ERROR)

    def _show_notice(self, text: str, role: TextRole) -> None:
        self.notice.text, self.notice.role = text, role
        self.notice.is_visible = True

    def _update_buttons(self) -> None:
        record, selected = self._record, bool(self.selected_files)
        buttons = self.buttons
        buttons.refresh.is_enabled = record is not None
        buttons.retrieve.is_enabled = record is not None and selected and can_retrieve(record)
        buttons.copy.is_enabled = record is not None and selected and can_copy(record)
        buttons.remove_copies.is_enabled = record is not None and bool(self._copies)
        buttons.remove_run.is_enabled = record is not None and self._can_remove(record)

    def _can_remove(self, record: RunRecord) -> bool:
        """Return whether the run's folder can go: files are there, and no work uses them."""
        return bool(self._files) and can_retrieve(record)

    def _refresh(self) -> None:
        if self._record is not None:
            self.files_wanted.emit(self._record.run.id)

    # a click can come from a button shown before the run's last change, as on the web
    def _retrieve(self) -> None:
        record, files = self._record, self.selected_files
        if record is not None and files and can_retrieve(record):
            self.retrieve_clicked.emit(record.attempt, files)

    def _copy(self) -> None:
        record, files = self._record, self.selected_files
        if record is not None and files and can_copy(record):
            self.copy_clicked.emit(record.run.id, files)

    def _remove_copies(self) -> None:
        record, copies = self._record, self._copies
        if record is None or not copies:
            return
        run_id = record.run.id
        self.confirm.title = self.tr("Remove the copies of {run}?").format(run=run_id)
        self.confirm.text = self.tr(
            "The {count} folders of copies are deleted from your computer, in {folder}."
        ).format(count=len(copies), folder=copies[0].parent)
        self.confirm.accept_text = self.tr("Remove copies")
        self.confirm.ask(lambda: self.remove_copies_clicked.emit(run_id))

    def _remove_run(self) -> None:
        record = self._record
        if record is None or not self._can_remove(record):
            return
        run = StoredRun(ref=record.ref, attempt=record.attempt, computer=record.run.computer)
        left = sum(not row.retrieved for row in self.files.records)
        machine = record.run.request.machine
        self.confirm.title = self.tr("Remove {run} from {machine}?").format(
            run=record.run.id, machine=machine
        )
        text = self.tr(
            "Every file of the run is deleted from {machine}. All of them are retrieved."
        )
        if left and self._folder is None:
            text = self.tr(
                "Every file of the run is deleted from {machine}. "
                "Files not retrieved, lost for good: {count}."
            )
        elif left:
            text = self.tr(
                "Every file of the run is deleted from {machine}. Files that aren't whole "
                "where they were retrieved: {count}. They are lost for good, unless you have "
                "them elsewhere."
            )
        self.confirm.text = text.format(machine=machine, count=left)
        self.confirm.accept_text = self.tr("Remove from the machine")
        self.confirm.ask(lambda: self.remove_run_clicked.emit(run))
