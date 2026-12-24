"""The views of the transfers ask before a big send, choose the results, and show a run's files.

They run in a main view that no toolkit shows. The files they read are those of the fake
solver, run for real on this computer.
"""

from __future__ import annotations

import logging
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional

import attrs
import pytest
from attrs import Factory
from composeui.core.view import MainView, TextRole, define_view

from composeui_hpc.app.views import (
    RemoteFiles,
    RetrieveDialog,
    RunTable,
    SendDialog,
    confirms_send,
    size_text,
)
from composeui_hpc.runner.model import ExecutionState, RunRef, TransferState
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.transfers import FileList, ListedFile, RemoteFile
from tests.app.runs import DEADLINE_S, GATE, App, request

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.model import Attempt, Machine, RunRequest
    from composeui_hpc.runner.providers import RunResults, StoredRun


@define_view
class TransfersMainView(MainView):
    """The views of the transfers, in a main view."""

    runs: RunTable = Factory(RunTable)
    send: SendDialog = Factory(SendDialog)
    choice: RetrieveDialog = Factory(RetrieveDialog)
    files: RemoteFiles = Factory(RemoteFiles)


@pytest.fixture
def views(records: RunRecordTable, machine: Machine, tmp_path: Path) -> Iterator[App]:
    """Return an app whose main view holds the views of the transfers."""
    study = tmp_path / "study"
    study.mkdir()
    app = App(records, machine, TransfersMainView(), case=study)
    yield app
    app.main_view.jobs.wait(DEADLINE_S)


def _main(app: App) -> TransfersMainView:
    assert isinstance(app.main_view, TransfersMainView)
    return app.main_view


def _choose(app: App) -> str:
    """Run the solver to its end, its results left for the user's choice."""
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    run_id = app.run("--steps", "1")
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    return run_id


def _open_choice(app: App, run_id: str) -> None:
    record = app.records.get(run_id)
    _main(app).choice.choose(record, app.jobs.provider("server"), app.jobs.results_folder(record))


def _refusal(dialog: RetrieveDialog) -> str:
    """Click "Retrieve", and return why the dialog stays open."""
    dialog.accept()
    assert dialog.is_visible
    return dialog.log_view.log_message


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 bytes"),
        (1023, "1023 bytes"),
        (1536, "1.5 KB"),
        (5 * 1024**4, "5.0 TB"),
        (5 * 1024**5, "5120.0 TB"),
    ],
)
def test_a_size_shows_in_the_biggest_unit_below_1024(size: int, text: str) -> None:
    """Bytes stay whole; a bigger unit has one decimal; nothing goes past TB."""
    assert size_text(size) == text


def _inputs(tmp_path: Path, sizes: dict[str, int]) -> FileList:
    return FileList(
        tuple(
            ListedFile(tmp_path / name, PurePosixPath(name), size) for name, size in sizes.items()
        )
    )


def test_a_send_above_the_machine_s_limit_asks_first(machine: Machine, tmp_path: Path) -> None:
    """``send_confirm_mb`` is the limit: a send of that size goes without a word."""
    limit = attrs.evolve(machine, send_confirm_mb=1)

    assert not confirms_send(limit, _inputs(tmp_path, {"mesh": 1024 * 1024}))
    assert confirms_send(limit, _inputs(tmp_path, {"mesh": 1024 * 1024 + 1}))


def test_the_files_unticked_before_a_send_are_left_out_and_the_total_follows(
    views: App, tmp_path: Path
) -> None:
    """The ten biggest files show, ticked; the others always go."""
    sizes = {f"part{index:02}": 1000 + index for index in range(12)}
    files = _inputs(tmp_path, sizes)
    dialog = _main(views).send
    sent: list[tuple[RunRequest, FileList]] = []
    dialog.send_clicked.connect(lambda run, kept: sent.append((run, kept)))
    wanted = request()

    dialog.confirm(wanted, files)
    table = dialog.content.files
    assert dialog.is_visible
    assert [row.name for row in table.records] == [f"part{index:02}" for index in range(11, 1, -1)]
    assert all(row.chosen for row in table.records)
    assert dialog.content.total.text == "11.8 KB to send to server. The biggest files:"
    assert table.edit_cell(0, 0, "False")

    assert dialog.content.total.text == (
        "11.8 KB to send to server, 10.8 KB once the files unticked are left out."
    )
    dialog.accept()
    ((run, kept),) = sent
    assert run is wanted
    assert sorted(str(file.name) for file in kept.files) == sorted(set(sizes) - {"part11"})


def test_a_send_confirmed_without_boxes_sends_every_file(views: App, tmp_path: Path) -> None:
    """No box shows, so no file can be left out; the next confirmation has its boxes again."""
    files = _inputs(tmp_path, {"case": 1000, "mesh": 2048})
    dialog = _main(views).send
    sent: list[FileList] = []
    dialog.send_clicked.connect(lambda _run, kept: sent.append(kept))
    dialog.confirm(request(), files)
    with_boxes = dialog.content.files.headers
    assert dialog.content.files.edit_cell(0, 0, "False")
    dialog.reject()

    dialog.confirm(request(), files, choosable=False)

    table = dialog.content.files
    assert table.headers == ["File", "Size"]
    assert table.rows == [["mesh", "2.0 KB"], ["case", "1000 bytes"]]
    assert table.editable_columns == []
    assert dialog.content.total.text == "3.0 KB to send to server. The biggest files:"
    dialog.accept()
    assert sent == [files]

    dialog.confirm(request(), files)

    assert table.headers == with_boxes == ["Send", "File", "Size"]
    assert table.editable_columns == [0]


def test_the_choice_shows_the_files_not_retrieved_here_and_keeps_those_always_wanted(
    views: App,
) -> None:
    """A file that this computer has is left out; one that ``always`` matches stays ticked.

    "Retrieve" gives the files ticked, and no folder while the run's own one is kept.
    """
    run_id = _choose(views)
    provider = views.jobs.provider("server")
    log, result = provider.results(views.records.get(run_id).ref).files
    log_only = views.jobs.retrieve(views.records.get(run_id).attempt, [log])
    assert log_only is not None
    views.wait(lambda: views.records.get(run_id).transfer is TransferState.retrieved)
    extra = views.folder(run_id) / "run" / "mesh.med"
    extra.write_bytes(b"x" * 2048)
    dialog = _main(views).choice
    clicked: list[tuple[Attempt, tuple[RemoteFile, ...], Optional[Path]]] = []
    dialog.retrieve_clicked.connect(lambda run, chosen, into: clicked.append((run, chosen, into)))

    record = views.records.get(run_id)
    dialog.choose(record, provider, views.jobs.results_folder(record), always=("*.json",))
    assert dialog.content.total.text == "Reading the files…"
    views.wait(lambda: not dialog.reading.is_running)

    table = dialog.content.files
    assert [row.name for row in table.records] == ["mesh.med", "result.json"]
    assert {cell for cell, style in table.cell_styles.items() if not style.is_enabled} == {(1, 0)}
    total = size_text(2048 + result.size)
    assert dialog.content.total.text == f"{total} of {total} ticked."
    assert dialog.content.into.text == str(views.jobs.results_folder(views.records.get(run_id)))
    table.edit_cell(0, 0, "False")
    assert dialog.content.total.text == f"{size_text(result.size)} of {total} ticked."
    dialog.accept()
    assert clicked == [(record.attempt, (result,), None)]


def test_the_choice_always_keeps_the_run_s_log(views: App) -> None:
    """Without a pattern of the app, the log stays ticked: it tells why a run ended so."""
    run_id = _choose(views)
    record = views.records.get(run_id)
    dialog = _main(views).choice

    dialog.choose(record, views.jobs.provider("server"), views.jobs.results_folder(record))
    views.wait(lambda: not dialog.reading.is_running)

    table = dialog.content.files
    assert [row.name for row in table.records] == ["log", "result.json"]
    assert {cell for cell, style in table.cell_styles.items() if not style.is_enabled} == {(0, 0)}


def test_a_choice_with_nothing_ticked_or_no_folder_is_refused_with_why(
    views: App, tmp_path: Path
) -> None:
    """The dialog stays open, and says why; another folder is given with the files."""
    run_id = _choose(views)
    dialog = _main(views).choice
    clicked: list[object] = []
    dialog.retrieve_clicked.connect(lambda run, chosen, into: clicked.append((run, chosen, into)))
    _open_choice(views, run_id)
    views.wait(lambda: not dialog.reading.is_running)
    table = dialog.content.files

    for row in range(len(table.records)):
        table.edit_cell(row, 0, "False")
    nothing = _refusal(dialog)
    table.edit_cell(0, 0, "True")
    dialog.content.into.text = " "
    no_folder = _refusal(dialog)
    elsewhere = tmp_path / "elsewhere"
    dialog.content.into.text = str(elsewhere)
    dialog.accept()

    assert nothing == "- Tick the files to retrieve."
    assert no_folder == "- Choose the folder to retrieve into."
    assert clicked == [(views.records.get(run_id).attempt, dialog.chosen(), elsewhere)]


def test_a_choice_of_a_run_retrieved_whole_says_so(views: App) -> None:
    """Nothing is left to choose: "Retrieve" stays off."""
    run_id = views.run("--steps", "1")
    views.wait_for_transfer(run_id, TransferState.retrieved)
    dialog = _main(views).choice

    _open_choice(views, run_id)
    views.wait(lambda: not dialog.reading.is_running)

    assert dialog.content.files.records == []
    assert dialog.content.total.text == "Every file of the run is retrieved."
    assert not dialog.is_accept_enabled


def test_a_choice_shows_again_the_files_deleted_from_this_computer(views: App) -> None:
    """The machine still says that this computer retrieved them."""
    run_id = views.run("--steps", "1")
    record = views.wait_for_transfer(run_id, TransferState.retrieved)
    (views.jobs.results_folder(record) / "log").unlink()
    dialog = _main(views).choice

    _open_choice(views, run_id)
    views.wait(lambda: not dialog.reading.is_running)

    assert [row.name for row in dialog.content.files.records] == ["log"]
    assert dialog.is_accept_enabled


def test_a_choice_of_a_run_gone_says_why_and_a_closed_one_stops_reading(
    views: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its folder left the machine: the dialog says so, and "Retrieve" stays off.

    A dialog closed while it reads shows nothing of the read: it is held until then.
    """
    run_id = _choose(views)
    dialog = _main(views).choice
    shutil.rmtree(views.folder(run_id))
    attempt = views.records.get(run_id).attempt
    views.records.set_transfer(attempt, TransferState.taken_over, datetime.now(timezone.utc))

    _open_choice(views, run_id)
    views.wait(lambda: not dialog.reading.is_running)

    assert dialog.content.total.text.startswith("The files couldn't be read: ")
    assert not dialog.is_accept_enabled
    dialog.is_accept_enabled = True  # a click from a button shown before, as on the web
    assert _refusal(dialog) == (
        "- The run can't be retrieved now: another computer or app holds it, or it is gone."
    )
    entered, release = threading.Event(), threading.Event()
    results = PlainProvider.results

    def held(provider: PlainProvider, ref: RunRef) -> RunResults:
        entered.set()
        assert release.wait(DEADLINE_S)
        return results(provider, ref)

    monkeypatch.setattr(PlainProvider, "results", held)
    _open_choice(views, run_id)
    assert entered.wait(DEADLINE_S)
    try:
        dialog.reject()
    finally:
        release.set()
    views.wait(lambda: not dialog.reading.is_running)
    assert dialog.content.total.text == "Reading the files…"


def _files(app: App) -> list[list[str]]:
    """Wait for the files' read; return each row's name and whether it is retrieved."""
    files = _main(app).files
    app.wait(lambda: not files.reading.is_running)
    return [[name, retrieved] for _, name, _, retrieved in files.files.rows]


def _tick(files: RemoteFiles, name: str) -> None:
    """Tick the box of a file, as the user does."""
    (row,) = (row for row, record in enumerate(files.files.records) if record.name == name)
    files.files.edit_cell(row, 0, "True")


def test_the_files_of_a_run_that_goes_on_can_be_copied_not_retrieved(views: App) -> None:
    """Fetch a copy gives the files ticked, and the copies can go; the run itself can't.

    A click from a button shown before the run ended does nothing, once the view has it.
    """
    run_id = views.run("--wait-for", f"../{GATE}")
    views.wait_for(run_id, ExecutionState.running)
    views.wait((views.folder(run_id) / "run" / "log").exists)
    files = _main(views).files
    copied: list[tuple[str, tuple[RemoteFile, ...]]] = []
    removed: list[str] = []
    files.remove_copies_clicked.connect(removed.append)
    files.copy_clicked.connect(lambda run, chosen: copied.append((run, chosen)))
    copy = views.jobs.results_folder(views.records.get(run_id)) / "copies" / "2026-12-10T09-00-00"

    files.read(views.records.get(run_id), views.jobs.provider("server"))
    _files(views)
    assert not files.buttons.remove_copies.is_enabled
    files.read(views.records.get(run_id), views.jobs.provider("server"), [copy])
    assert files.title.text == f"Files of {run_id} on server"
    assert _files(views) == [["log", ""]]
    buttons = files.buttons
    assert not buttons.copy.is_enabled
    _tick(files, "log")

    enabled = (buttons.copy.is_enabled, buttons.retrieve.is_enabled)
    assert enabled == (True, False)
    assert not buttons.remove_run.is_enabled
    buttons.retrieve.clicked.emit()
    buttons.remove_run.clicked.emit()
    assert not files.confirm.is_visible
    buttons.copy.clicked.emit()
    assert [(run, [str(file.name) for file in chosen]) for run, chosen in copied] == [
        (run_id, ["log"])
    ]
    assert buttons.remove_copies.is_enabled
    buttons.remove_copies.clicked.emit()
    files.confirm.accept()
    assert removed == [run_id]
    (views.folder(run_id) / GATE).touch()
    views.wait_for_transfer(run_id, TransferState.retrieved)
    files.read(views.records.get(run_id), views.jobs.provider("server"), [copy])
    buttons.copy.clicked.emit()  # still enabled on a backend that hasn't drawn the change yet
    assert len(copied) == 1


def test_the_files_of_an_ended_run_say_which_came_here_and_the_copies_go_on_demand(
    views: App,
) -> None:
    """Retrieve gives the files ticked; Refresh asks for them again; the copies go once confirmed.

    Read again, the same run keeps its rows and their ticks; another run, or none, empties them.
    """
    run_id = _choose(views)
    provider = views.jobs.provider("server")
    log, result = provider.results(views.records.get(run_id).ref).files
    only_log = views.jobs.retrieve(views.records.get(run_id).attempt, [log])
    assert only_log is not None
    views.wait(lambda: views.records.get(run_id).transfer is TransferState.retrieved)
    files = _main(views).files
    wanted: list[str] = []
    retrieved: list[tuple[Attempt, tuple[RemoteFile, ...]]] = []
    removed: list[str] = []
    files.files_wanted.connect(wanted.append)
    files.retrieve_clicked.connect(lambda run, chosen: retrieved.append((run, chosen)))
    files.remove_copies_clicked.connect(removed.append)
    copies = views.jobs.results_folder(views.records.get(run_id)) / "copies"
    record = views.records.get(run_id)

    files.read(record, provider)
    files.clear()
    views.wait(lambda: not files.reading.is_running)  # its read ends canceled, unseen
    assert not files.notice.is_visible
    files.read(record, provider, [copies / "2026-12-10T09-00-00", copies / "2026-12-10T10-00-00"])
    assert _files(views) == [["log", "Yes"], ["result.json", ""]]
    files.read(record, provider)
    assert files.notice.text == "Reading the files…"
    assert len(files.files.records) == 2
    _files(views)
    files.buttons.refresh.clicked.emit()
    _tick(files, "result.json")
    files.buttons.retrieve.clicked.emit()
    files.read(record, provider, [copies / "2026-12-10T09-00-00"])
    _files(views)
    assert files.selected_files == (result,)
    files.buttons.remove_copies.clicked.emit()

    assert wanted == [run_id]
    assert retrieved == [(record.attempt, (result,))]
    assert files.confirm.title == f"Remove the copies of {run_id}?"
    assert (
        files.confirm.text
        == f"The 1 folders of copies are deleted from your computer, in {copies}."
    )
    files.confirm.accept()
    assert removed == [run_id]
    files.clear()
    assert files.files.records == []
    assert files.title.text == ""
    assert not files.buttons.refresh.is_enabled
    for button in (files.buttons.refresh, files.buttons.retrieve, files.buttons.remove_copies):
        button.clicked.emit()
    assert (wanted, len(retrieved), removed) == ([run_id], 1, [run_id])


@pytest.mark.parametrize(
    ("retrieved", "lost"),
    [
        (1, "Files not retrieved, lost for good: 1."),
        (2, "All of them are retrieved."),
    ],
)
def test_an_ended_run_is_removed_from_its_machine_once_confirmed(
    views: App, retrieved: int, lost: str
) -> None:
    """The question counts the files that would be lost; once the run is gone, nothing is left.

    A click from a button shown before the run was removed asks nothing.
    """
    run_id = _choose(views)
    provider = views.jobs.provider("server")
    results = provider.results(views.records.get(run_id).ref).files
    assert len(results) == 2
    views.outcome(views.jobs.retrieve(views.records.get(run_id).attempt, results[:retrieved]))
    files = _main(views).files
    wanted: list[StoredRun] = []
    files.remove_run_clicked.connect(wanted.append)
    files.read(views.records.get(run_id), provider)
    _files(views)

    files.buttons.remove_run.clicked.emit()
    assert files.confirm.title == f"Remove {run_id} from server?"
    assert files.confirm.text == f"Every file of the run is deleted from server. {lost}"
    files.confirm.reject()
    assert wanted == []
    files.buttons.remove_run.clicked.emit()
    files.confirm.accept()
    views.outcome(views.jobs.remove(wanted))

    assert not views.folder(run_id).exists()
    assert views.records.get(run_id).transfer is TransferState.removed
    files.read(views.records.get(run_id), provider)
    assert not files.reading.is_running  # known from the record: the machine isn't asked
    assert files.notice.text == "The run's folder is no longer on the machine."
    assert _files(views) == []
    assert not files.buttons.remove_run.is_enabled
    files.buttons.remove_run.clicked.emit()
    assert not files.confirm.is_visible


@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "cut"])
def test_the_files_no_longer_whole_on_this_computer_don_t_show_as_retrieved(
    views: App, *, deleted: bool
) -> None:
    """With the run's results folder, the removal's question counts them too."""
    run_id = views.run("--steps", "1")
    record = views.wait_for_transfer(run_id, TransferState.retrieved)
    folder = views.jobs.results_folder(record)
    if deleted:
        (folder / "log").unlink()
    else:
        (folder / "log").write_text("cut")
    files = _main(views).files

    files.read(record, views.jobs.provider("server"), folder=folder)

    assert _files(views) == [["log", ""], ["result.json", "Yes"]]
    files.buttons.remove_run.clicked.emit()
    assert files.confirm.text == (
        "Every file of the run is deleted from server. Files that aren't whole where they "
        "were retrieved: 1. They are lost for good, unless you have them elsewhere."
    )


def test_the_files_retrieved_into_a_chosen_folder_show_as_retrieved(
    views: App, tmp_path: Path
) -> None:
    """The results folder has none of them, and nothing would be lost."""
    run_id = views.run("--steps", "1")
    record = views.wait_for_transfer(run_id, TransferState.retrieved)
    provider = views.jobs.provider("server")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    listed = provider.results(record.ref).files
    views.outcome(views.jobs.retrieve(record.attempt, listed, elsewhere))
    folder = views.jobs.results_folder(record)
    shutil.rmtree(folder)

    _main(views).files.read(views.records.get(run_id), provider, folder=folder)

    assert _files(views) == [["log", "Yes"], ["result.json", "Yes"]]


def test_the_files_of_a_run_gone_from_the_machine_say_so(
    views: App, caplog: pytest.LogCaptureFixture
) -> None:
    """The folder was removed: no row, and a notice. The read is no failed job in the log."""
    run_id = views.run("--steps", "1")
    views.wait_for_transfer(run_id, TransferState.retrieved)
    files = _main(views).files
    files.read(views.records.get(run_id), views.jobs.provider("server"))
    assert _files(views) == [["log", "Yes"], ["result.json", "Yes"]]
    shutil.rmtree(views.folder(run_id))

    files.read(views.records.get(run_id), views.jobs.provider("server"))

    assert _files(views) == []
    assert files.notice.text == "The run's folder is no longer on the machine."
    assert files.notice.role is TextRole.BODY
    assert [entry for entry in caplog.records if entry.levelno >= logging.ERROR] == []


def test_the_files_of_a_run_removed_after_its_retrieval_say_so_without_asking_its_machine(
    views: App, caplog: pytest.LogCaptureFixture
) -> None:
    """The machine removes a run once every file came: the record says so, and no job fails."""
    views.machine = attrs.evolve(views.machine, remove_after_retrieval=True)
    run_id = views.run("--steps", "1")
    views.wait(lambda: views.records.get(run_id).removed_after_retrieval)
    record = views.records.get(run_id)
    files = _main(views).files

    files.read(record, views.jobs.provider("server"))

    assert not files.reading.is_running
    assert record.transfer is TransferState.retrieved
    assert files.files.records == []
    assert files.notice.text == "The run's folder is no longer on the machine."
    buttons = files.buttons
    assert not any(b.is_enabled for b in (buttons.retrieve, buttons.copy, buttons.remove_run))
    assert [entry for entry in caplog.records if entry.levelno >= logging.ERROR] == []


def test_the_files_that_can_t_be_read_say_why_and_a_run_with_none_says_so(views: App) -> None:
    """A folder without its working folder can't be listed; an empty one has no file."""
    run_id = views.run("--steps", "1")
    views.wait_for_transfer(run_id, TransferState.retrieved)
    files = _main(views).files
    working = views.folder(run_id) / "run"
    shutil.rmtree(working)

    files.read(views.records.get(run_id), views.jobs.provider("server"))
    _files(views)
    unreadable = files.notice.text
    working.mkdir()
    files.read(views.records.get(run_id), views.jobs.provider("server"))

    assert _files(views) == []
    assert unreadable.startswith("The files couldn't be read: ")
    assert (files.notice.text, files.notice.role) == ("The run wrote no file.", TextRole.BODY)


def test_retrieve_in_the_table_asks_for_the_choice_of_an_ended_run_only(views: App) -> None:
    """A run that goes on can't be retrieved; the bytes of a transfer show in its row.

    A click from a button shown before the run's last change does nothing.
    """
    going_on = views.run("--wait-for", f"../{GATE}")
    views.wait_for(going_on, ExecutionState.running)
    waiting = _choose(views)
    table = _main(views).runs
    clicked: list[str] = []
    table.retrieve_clicked.connect(clicked.append)
    table.show([views.records.get(going_on), views.records.get(waiting)])
    enabled: list[bool] = []

    for position in range(2):
        table.table.select_at(position)
        enabled.append(table.buttons.retrieve.is_enabled)
        table.buttons.retrieve.clicked.emit()
    table.show_progress(waiting, 40 * 1024, 120 * 1024)
    table.show_progress("of-another-study", 1, 2)

    assert enabled == [False, True]
    assert clicked == [waiting]
    assert table.table.rows(0, 2)[1][1][6] == "Choose the files: 40.0 KB / 120.0 KB"
    (views.folder(going_on) / GATE).touch()
    views.wait_for(going_on, ExecutionState.completed)


# ---------------------------------------------------------------------------------------------
# In the app's language

FRENCH = {
    "bytes": "octets",
    "KB": "Ko",
    "Yes": "Oui",
    "{size} to send to {machine}. The biggest files:": "{size} à envoyer à {machine} :",
    "{size} to send to {machine}, {kept} once the files unticked are left out.": (
        "{size} à envoyer à {machine}, {kept} sans les fichiers décochés."
    ),
    "{size} of {total} ticked.": "{size} cochés sur {total}.",
    "Reading the files…": "Lecture des fichiers…",
    "Tick the files to retrieve.": "Cochez les fichiers à récupérer.",
    "Files of {run} on {machine}": "Fichiers de {run} sur {machine}",
    "The run's folder is no longer on the machine.": "Le dossier du calcul n'existe plus.",
    "Remove the copies of {run}?": "Supprimer les copies de {run} ?",
}


@pytest.fixture
def french(
    views: App, speak_french: Callable[[MainView, Mapping[str, str]], None]
) -> TransfersMainView:
    """Return the main view with a French catalog, back in English."""
    main_view = _main(views)
    speak_french(main_view, FRENCH)
    main_view.set_language("en")
    return main_view


# ComposeUI translates the text that a view holds when the language is set. Text written later
# is the view's to translate: each test writes it in both orders.
both_orders = pytest.mark.parametrize("first", [True, False], ids=["language", "text"])


@both_orders
def test_the_confirmation_of_a_send_shows_in_the_app_s_language(
    french: TransfersMainView,
    tmp_path: Path,
    first: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The total and each size, whether the language is set before or after the dialog opens."""
    if first:
        french.set_language("fr")
    french.send.confirm(request(), _inputs(tmp_path, {"mesh": 2048, "case": 10}))
    french.set_language("fr")

    content = french.send.content
    assert content.total.text == "2.0 Ko à envoyer à server :"
    assert [cells[2] for cells in content.files.rows] == ["2.0 Ko", "10 octets"]
    content.files.edit_cell(0, 0, "False")
    assert content.total.text == (
        "2.0 Ko à envoyer à server, 10 octets sans les fichiers décochés."
    )


def test_the_choice_of_the_results_shows_in_the_app_s_language(
    views: App, french: TransfersMainView
) -> None:
    """The notice while it reads, the total, and why "Retrieve" is refused."""
    french.set_language("fr")
    run_id = _choose(views)
    dialog = french.choice

    _open_choice(views, run_id)
    assert dialog.content.total.text == "Lecture des fichiers…"
    views.wait(lambda: not dialog.reading.is_running)
    for row in range(len(dialog.content.files.records)):
        dialog.content.files.edit_cell(row, 0, "False")

    assert dialog.content.total.text.startswith("0 octets cochés sur ")
    assert _refusal(dialog) == "- Cochez les fichiers à récupérer."


@both_orders
def test_the_files_of_a_run_show_in_the_app_s_language(
    views: App,
    french: TransfersMainView,
    tmp_path: Path,
    first: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The title, the rows, the question before the copies go, and the notice of a run gone."""
    if first:
        french.set_language("fr")
    run_id = views.run("--steps", "1")
    views.wait_for_transfer(run_id, TransferState.retrieved)
    files = french.files
    record, provider = views.records.get(run_id), views.jobs.provider("server")
    files.read(record, provider, [tmp_path / "copies" / "2026-12-10T09-00-00"])
    _files(views)
    french.set_language("fr")

    assert files.title.text == f"Fichiers de {run_id} sur server"
    rows = files.files.rows
    assert [cells[1] for cells in rows] == ["log", "result.json"]
    assert all(cells[2].endswith(" octets") and cells[3] == "Oui" for cells in rows)
    files.buttons.remove_copies.clicked.emit()
    assert files.confirm.title == f"Supprimer les copies de {run_id} ?"
    shutil.rmtree(views.folder(run_id))
    files.read(record, provider)
    _files(views)
    assert files.notice.text == "Le dossier du calcul n'existe plus."
