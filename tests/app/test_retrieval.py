"""The results of a run come back on their own once it ends, or as the user chooses.

The fake solver runs for real, detached, on this computer or over the fake ``ssh``. The
machine's run folders share this file system, so the test reads and changes them.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional

import attrs
import pytest
from composeui.core.jobs import JobCanceledError
from composeui.core.view import MainView

from composeui_hpc.app import RunJobs, RunRecordTable, can_retrieve, removed_from_machine
from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.runner.model import ExecutionState, LocalPath, Resources, TransferState
from composeui_hpc.runner.providers import PlainProvider, RequestRefusedError
from composeui_hpc.runner.transfers import DestinationMissingError, build_file_list
from tests.app.runs import DEADLINE_S, GATE, App, close_records, request, run_checks

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from composeui.core.jobs import Job

    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.locks import FileClaim
    from composeui_hpc.runner.model import Attempt, Machine, RunRef
    from composeui_hpc.runner.providers import RunResults
    from composeui_hpc.runner.transfers import RemoteFile

ENDED_TRANSFERS = (
    TransferState.retrieved,
    TransferState.waiting_for_choice,
    TransferState.partly_retrieved,
    TransferState.failed,
    TransferState.destination_missing,
    TransferState.taken_over,
)


def _events(app: App, run_id: str) -> list[str]:
    with app.records.reading() as db:
        rows = db.execute(
            "SELECT value FROM events WHERE run_id = ? AND kind = 'transfer' ORDER BY id",
            (run_id,),
        ).fetchall()
    return [row[0] for row in rows]


def _case(app: App) -> Path:
    assert app.case is not None
    return app.case


def _cut(app: App, run_id: str) -> None:
    """Leave the run ``retrieving``, as an app that stopped during its retrieval does."""
    attempt = app.records.get(run_id).attempt
    app.records.set_transfer(attempt, TransferState.retrieving, datetime.now(timezone.utc))


def _results(app: App, run_id: str) -> RunResults:
    return app.jobs.provider("server").results(app.records.get(run_id).ref)


def _ended(app: App, *solver_args: str, choose: bool = False) -> str:
    """Run the solver to its end; with ``choose``, its results wait for the user's choice."""
    if choose:
        app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    run_id = app.run("--steps", "1", *solver_args)
    app.wait_for(run_id, ExecutionState.completed)
    app.wait_for_transfer(run_id, *ENDED_TRANSFERS)
    return run_id


def _outcome(app: App, job: Optional[Job[Any, Any]]) -> None:
    """Wait for ``job`` to end, and for the main thread to read its outcome."""
    assert job is not None
    ended: list[bool] = []
    job.finished.connect(lambda _: ended.append(True))
    job.failed.connect(lambda _: ended.append(True))
    app.wait(lambda: bool(ended))


@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
def test_an_ended_run_is_retrieved_into_its_own_folder_and_removed_from_the_machine(
    app: App,
) -> None:
    """The run's files come into ``results/<run ID>/``, then its folder leaves the machine.

    Its inputs stay behind: only its working folder comes. The bytes received are reported,
    against the total.
    """
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    progress: list[tuple[str, int, int]] = []
    app.jobs.transfer_progress.connect(lambda run, done, total: progress.append((run, done, total)))
    run_id = app.run("--steps", "2")
    folder = app.folder(run_id)
    app.wait_for(run_id, ExecutionState.completed)

    app.wait(lambda: not folder.exists())
    app.main_view.jobs.wait(DEADLINE_S)  # the last report too

    record = app.records.get(run_id)
    destination = app.jobs.results_folder(record)
    assert destination == _case(app) / "results" / run_id
    assert sorted(path.name for path in destination.iterdir()) == ["log", "result.json"]
    assert "step 2/2" in (destination / "log").read_text()
    assert _events(app, run_id)[3:] == ["waiting_to_retrieve", "retrieving", "retrieved"]
    assert removed_from_machine(record)
    size = sum(path.stat().st_size for path in destination.iterdir())
    assert progress[-1] == (run_id, size, size)


def test_a_run_kept_on_the_machine_stays_there_once_retrieved(app: App) -> None:
    """``keep_on_machine`` keeps the run folder that ``remove_after_retrieval`` would remove.

    A later run can then take its files from it.
    """
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    run_id = app.run("--steps", "1", keep_on_machine=True)
    app.wait_for(run_id, ExecutionState.completed)

    app.wait(lambda: any(name == run_id for name, _ in app.ended))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.retrieved
    assert not removed_from_machine(record)
    assert (app.folder(run_id) / "run" / "result.json").is_file()


@pytest.mark.parametrize("results", ["results", "out[1]"])
def test_the_folder_of_the_results_is_never_sent_with_the_next_run(
    records: RunRecordTable, machine: Machine, tmp_path: Path, results: str
) -> None:
    """The results come into the folder that ``RunJobs`` names, and the next run leaves it out.

    ``inputs`` lists the files without it, for the confirmation before a send. ``run`` leaves
    it out of a list that the app builds itself. A folder of the same name deeper in the input
    folder is the user's: it is sent.
    """
    case = tmp_path / "study"
    (case / "mesh" / results).mkdir(parents=True)
    (case / "mesh" / results / "kept.txt").write_text("kept")
    app = App(records, machine, case=case, results=results)
    first = _ended(app)
    assert sorted(path.name for path in (case / results / first).iterdir()) == [
        "log",
        "result.json",
    ]

    listed = app.jobs.inputs(request(input_folder=LocalPath(str(case))))
    run_id = app.run("--steps", "1", inputs=build_file_list(case))

    assert [file.name.as_posix() for file in listed.files] == [f"inputs/mesh/{results}/kept.txt"]
    inputs = app.folder(run_id) / "inputs"
    assert [
        path.relative_to(inputs).as_posix() for path in inputs.rglob("*") if path.is_file()
    ] == [f"mesh/{results}/kept.txt"]


@pytest.mark.parametrize("results", ["", ".", "..", "out/results", "out\\results"])
def test_the_folder_of_the_results_must_be_one_folder_s_name(
    records: RunRecordTable, results: str
) -> None:
    """A path, or a name that isn't a folder's, is refused when ``RunJobs`` is built."""
    with pytest.raises(ValueError, match="must be one folder's name"):
        RunJobs(MainView(), records, run_checks(records, list), lambda _: None, results=results)


def test_a_folder_kept_after_its_retrieval_records_the_files_retrieved(app: App) -> None:
    """Without ``remove_after_retrieval``, the run folder stays, and says what came here."""
    run_id = _ended(app)

    assert app.records.get(run_id).transfer is TransferState.retrieved
    results = _results(app, run_id)
    assert results.retrieved_by("laptop") == {PurePosixPath("log"), PurePosixPath("result.json")}
    assert results.holder == "laptop"


def test_big_results_wait_for_the_user_s_choice_and_stay_until_all_are_retrieved(
    app: App,
) -> None:
    """Above ``retrieve_choose_mb``, nothing comes until the user chooses, with a notification.

    The files not chosen stay on the machine; the folder goes once they come too.
    """
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    run_id = _ended(app, choose=True)

    assert app.records.get(run_id).transfer is TransferState.waiting_for_choice
    notification = app.main_view.notification
    app.wait(lambda: bool(notification.message))
    assert notification.message == f"The run {run_id} ended: choose the files to retrieve."
    log, result = _results(app, run_id).files
    destination = app.jobs.results_folder(app.records.get(run_id))

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, [log]))

    assert app.records.get(run_id).transfer is TransferState.retrieved
    assert [path.name for path in destination.iterdir()] == ["log"]
    assert app.folder(run_id).exists()
    assert not removed_from_machine(app.records.get(run_id))
    assert _results(app, run_id).retrieved_by("laptop") == {log.name}

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, [result]))

    assert sorted(path.name for path in destination.iterdir()) == ["log", "result.json"]
    assert not app.folder(run_id).exists()
    record = app.records.get(run_id)
    assert record.transfer is TransferState.retrieved  # as before: every file is here
    assert removed_from_machine(record)
    assert not can_retrieve(record)


def test_a_retry_right_after_the_choice_of_files_is_accepted(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The choice is recorded as it is made, not when the retrieval's thread begins.

    Retry asks for the choice of files first, then the resources: the user can confirm them
    before the retrieval's thread runs.
    """
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for(run_id, ExecutionState.failed)
    app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    entered, release = threading.Event(), threading.Event()
    provider = RunJobs.provider

    def held(jobs: RunJobs, name: str) -> PlainProvider:
        # the retrieval's thread asks for the provider first: it waits before it records
        if threading.current_thread() is not threading.main_thread() and not entered.is_set():
            entered.set()
            assert release.wait(DEADLINE_S)
        return provider(jobs, name)

    monkeypatch.setattr(RunJobs, "provider", held)
    try:
        job = app.jobs.retrieve(app.records.get(run_id).attempt, _results(app, run_id).files)
        assert entered.wait(DEADLINE_S)

        assert app.records.get(run_id).transfer is TransferState.waiting_to_retrieve
        retried = app.jobs.retry(run_id, Resources())
        assert retried is not None
        # heard from now: the retry can end before the retrieval
        outcome: list[object] = []
        retried.finished.connect(outcome.append)
        retried.failed.connect(outcome.append)
    finally:
        release.set()
    _outcome(app, job)
    app.wait(lambda: bool(outcome))
    assert outcome == [run_id]

    first, second = app.records.attempts(run_id)
    assert first.transfer is TransferState.retrieved
    assert second.attempt.number == 2


def test_results_whose_input_folder_is_gone_are_retrieved_into_another_folder(
    app: App, tmp_path: Path
) -> None:
    """Nothing comes while the folder is gone; "Retrieve into…" picks another one."""
    shutil.rmtree(_case(app))
    run_id = _ended(app)
    record = app.records.get(run_id)
    assert record.transfer is TransferState.destination_missing
    assert record.transfer_reason == f"The input folder of the run no longer exists: {_case(app)}"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    _outcome(
        app,
        app.jobs.retrieve(app.records.get(run_id).attempt, _results(app, run_id).files, elsewhere),
    )

    assert app.records.get(run_id).transfer is TransferState.retrieved
    assert sorted(path.name for path in elsewhere.iterdir()) == ["log", "result.json"]


def test_a_retrieval_asked_while_the_app_hears_of_the_last_one_starts(
    app: App, tmp_path: Path
) -> None:
    """The run shows its folder gone: "Retrieve into…" starts while the app reads that state.

    The app then hears of each state in order: the call for the next one waits for the first.
    """
    shutil.rmtree(_case(app))
    entered, release = threading.Event(), threading.Event()
    calls: list[tuple[str, TransferState]] = []

    def held(record: RunRecord) -> None:
        calls.append(("in", record.transfer))
        if record.transfer is TransferState.destination_missing:
            entered.set()
            assert release.wait(DEADLINE_S)
        calls.append(("out", record.transfer))

    app.on_ended = held
    run_id = app.run("--steps", "1")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        app.wait(entered.is_set)  # the check starts the retrieval from the main thread
        attempt = app.records.get(run_id).attempt
        job = app.jobs.retrieve(attempt, _results(app, run_id).files, elsewhere)
        assert job is not None
        app.wait_for_transfer(run_id, TransferState.retrieved)  # its call waits for the first
    finally:
        release.set()
    _outcome(app, job)  # the job ends once the app has heard of its state

    assert calls == [
        ("in", TransferState.destination_missing),
        ("out", TransferState.destination_missing),
        ("in", TransferState.retrieved),
        ("out", TransferState.retrieved),
    ]
    assert sorted(path.name for path in elsewhere.iterdir()) == ["log", "result.json"]


def test_a_run_whose_folder_is_being_removed_is_free_but_not_retrieved_again(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every file is here: the run shows ``retrieved`` while its folder goes from the machine.

    It takes another folder at once, but a new retrieval says why it is refused. The app hears
    of the removal too.
    """
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    entered, release = threading.Event(), threading.Event()
    remove = PlainProvider.remove

    def held(provider: PlainProvider, ref: RunRef) -> None:
        entered.set()
        assert release.wait(DEADLINE_S)
        remove(provider, ref)

    monkeypatch.setattr(PlainProvider, "remove", held)
    heard: list[RunRecord] = []
    app.on_ended = heard.append
    run_id = app.run("--steps", "1")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        app.wait(entered.is_set)
        record = app.records.get(run_id)
        assert record.transfer is TransferState.retrieved
        assert not removed_from_machine(record)
        with pytest.raises(RequestRefusedError, match="folder is being removed"):
            app.jobs.retrieve(record.attempt, _results(app, run_id).files)
        app.jobs.relocate(run_id, elsewhere)
    finally:
        release.set()

    app.wait(lambda: bool(heard))
    assert [removed_from_machine(record) for record in heard] == [True]
    assert removed_from_machine(app.records.get(run_id))
    assert app.records.get(run_id).run.request.input_folder == str(elsewhere)


def test_a_retrieval_ended_since_the_check_read_it_isn_t_started_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The records read showed the run ``retrieving``; its retrieval ended since.

    The retrieval that would start without the user reads the record again: none starts, and
    the run stays as its retrieval left it.
    """
    shutil.rmtree(_case(app))
    run_id = _ended(app)
    name = app.records.get(run_id).attempt.name
    assert app.records.get(run_id).transfer is TransferState.destination_missing
    ended = RunRecordTable.ended

    def read_before(records: RunRecordTable, machine: str) -> tuple[RunRecord, ...]:
        return tuple(
            attrs.evolve(record, transfer=TransferState.retrieving)
            if record.attempt.name == name
            else record
            for record in ended(records, machine)
        )

    monkeypatch.setattr(RunRecordTable, "ended", read_before)
    started: list[str] = []
    start = app.main_view.jobs.start

    def counted(work: Callable[..., Any], *args: object, **kwargs: object) -> Job[Any, Any]:
        started.append(getattr(work, "__name__", ""))  # a bound method of RunJobs
        return start(work, *args, **kwargs)

    monkeypatch.setattr(app.main_view.jobs, "start", counted)

    app.jobs.follow([run_id])  # it retrieves the ended runs on the main thread, at once

    assert "_retrieve" not in started
    assert app.records.get(run_id).transfer is TransferState.destination_missing


def test_a_run_whose_study_moved_goes_on_from_the_study_s_new_folder(
    app: App, tmp_path: Path
) -> None:
    """Its results, its copies and those of its next attempt are in the new folder.

    The old folder isn't made again.
    """
    run_id = app.run("--wait-for", f"../{GATE}", "--exit-code", "3")
    app.wait_for(run_id, ExecutionState.running)
    old, moved = _case(app), tmp_path / "archive"
    old.rename(moved)
    (app.folder(run_id) / GATE).touch()
    app.wait_for_transfer(run_id, TransferState.destination_missing)

    def relocated() -> bool:
        try:
            app.jobs.relocate(run_id, moved)
        except RequestRefusedError:  # the retrieval's job ends after it wrote its state
            return False
        return True

    app.wait(relocated)
    record = app.records.get(run_id)
    _outcome(app, app.jobs.retrieve(record.attempt, _results(app, run_id).files))

    assert app.records.get(run_id).transfer is TransferState.retrieved
    results = moved / "results" / run_id
    assert (results / "log").is_file()
    copy = results / "copies" / "2026-12-10T09-00-00"
    copy.mkdir(parents=True)
    assert app.jobs.copies(run_id) == (copy,)
    retried = app.jobs.retry(run_id, Resources())
    assert app.outcome(retried) == run_id
    app.wait(lambda: app.records.get(run_id).attempt.number == 2)
    (app.folder(run_id) / GATE).touch()
    second = app.wait_for_transfer(run_id, TransferState.retrieved)
    assert Path(second.attempt.request.input_folder) == moved
    assert (moved / "results" / f"{run_id}.2" / "log").is_file()
    assert not old.exists()


@contextlib.contextmanager
def _held(monkeypatch: pytest.MonkeyPatch, method: str) -> Generator[threading.Event]:
    """Hold each call of the provider's ``method`` until the end; the event says one came."""
    entered, release = threading.Event(), threading.Event()
    original = getattr(PlainProvider, method)

    def held(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 (any method of the provider)
        entered.set()
        assert release.wait(DEADLINE_S)
        return original(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(PlainProvider, method, held)
        try:
            yield entered
        finally:
            release.set()


def test_the_input_folder_of_a_run_can_t_change_while_a_job_holds_the_old_one(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A launch, a copy, a retrieval and a retry refuse it, before their state is recorded."""
    moved = tmp_path / "archive"
    moved.mkdir()

    def refused(run_id: str) -> None:
        with pytest.raises(RequestRefusedError, match="sent, retrieved, copied"):
            app.jobs.relocate(run_id, moved)
        assert app.records.get(run_id).run.request.input_folder == str(_case(app))

    started = request(
        "--wait-for", f"../{GATE}", "--exit-code", "3", input_folder=LocalPath(str(_case(app)))
    )
    with _held(monkeypatch, "launch") as entered:
        job = app.jobs.run(started)
        app.wait(entered.is_set)
        (run_id,) = app.study
        assert app.records.get(run_id).transfer is TransferState.sent
        refused(run_id)
    app.outcome(job)
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    files = _results(app, run_id).files
    with _held(monkeypatch, "copy") as entered:
        copy = app.jobs.copy(run_id, files)
        app.wait(entered.is_set)
        refused(run_id)
    _outcome(app, copy)
    with _held(monkeypatch, "results") as entered:
        (app.folder(run_id) / GATE).touch()
        app.wait(entered.is_set)
        assert app.records.get(run_id).transfer is TransferState.sent
        refused(run_id)
    app.wait(lambda: bool(app.ended))
    with _held(monkeypatch, "check") as entered:
        retried = app.jobs.retry(run_id, Resources())
        app.wait(entered.is_set)
        refused(run_id)
    assert app.outcome(retried) == run_id


def test_a_run_s_new_input_folder_must_exist_and_the_run_be_recorded(
    app: App, tmp_path: Path
) -> None:
    """A folder mistyped is refused at once, not found missing at the next retrieval."""
    run_id = _ended(app)

    with pytest.raises(DestinationMissingError, match="nowhere"):
        app.jobs.relocate(run_id, tmp_path / "nowhere")
    with pytest.raises(KeyError):
        app.jobs.relocate("never-recorded", tmp_path)

    assert app.records.get(run_id).run.request.input_folder == str(_case(app))


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retrieval_that_the_machine_never_answers_fails_then_can_be_tried_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After its retries, the transfer fails with the reason; the run stays completed."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason is not None
    assert "refused" in record.transfer_reason
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.completed
    assert _events(app, run_id)[-3:] == ["waiting_to_retrieve", "retrieving", "failed"]
    monkeypatch.delenv("FAKE_SSH_FAIL")

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    assert app.records.get(run_id).transfer is TransferState.retrieved
    # waiting for the user's choice isn't an end: the files aren't here
    assert app.ended == [(run_id, TransferState.failed), (run_id, TransferState.retrieved)]


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retrieval_canceled_while_it_waits_to_try_again_stays_as_it_was(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app closes during a retry: the run stays ``retrieving``, for the next Open."""
    # the app's only ``RunJobs``: another one can read ``waiting_for_choice`` before this one
    # releases the run's claim, and refuse the retrieval
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append, retry_delay=3600)
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    job = app.jobs.retrieve(app.records.get(run_id).attempt, files)
    assert job is not None
    errors: list[Exception] = []
    job.failed.connect(errors.append)
    app.wait_for_transfer(run_id, TransferState.retrieving)

    job.cancel()
    app.wait(lambda: bool(errors))

    assert isinstance(errors[0], JobCanceledError)
    assert app.records.get(run_id).transfer is TransferState.retrieving


def test_a_run_whose_retrieval_the_app_s_stop_cut_is_retrieved_again(app: App) -> None:
    """A run left ``retrieving`` is listed again, and what isn't here yet comes.

    The session's next look retrieves it, at Open or every ``every`` seconds.
    """
    run_id = _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=2048)
    _cut(app, run_id)

    app.jobs.follow([run_id])

    app.wait_for_transfer(run_id, TransferState.retrieved)
    destination = app.jobs.results_folder(app.records.get(run_id))
    assert sorted(path.name for path in destination.iterdir()) == ["log", "result.json"]


def test_a_retrieval_that_the_app_s_stop_cut_goes_on_into_the_study_s_new_folder(
    app: App, tmp_path: Path, new_records: Callable[[], RunRecordTable]
) -> None:
    """The app opens the study's copy: no job holds the old folder, which still exists."""
    run_id = _ended(app, choose=True)
    app.main_view.jobs.cancel()
    app.main_view.jobs.wait(DEADLINE_S)
    close_records(app.records)  # the session closes
    machine = attrs.evolve(app.machine, retrieve_choose_mb=2048)
    opened = App(new_records(), machine)
    _cut(opened, run_id)
    moved = tmp_path / "archive"
    shutil.copytree(_case(app), moved)

    opened.jobs.relocate(run_id, moved)
    opened.jobs.follow([run_id])

    opened.wait_for_transfer(run_id, TransferState.retrieved)
    assert (moved / "results" / run_id / "log").is_file()
    assert not (_case(app) / "results").exists()


def test_a_run_another_computer_took_over_is_not_retrieved_here(
    app: App, other_records: RunRecordTable
) -> None:
    """The listing, or the retrieval, finds another holder: the transfer is ``taken_over``."""
    first, second = _ended(app, choose=True), _ended(app, choose=True)
    desktop = App(other_records, app.machine, computer="desktop")
    provider = desktop.jobs.provider("server")
    for run_id in (first, second):
        provider.take_over(app.records.get(run_id).ref)
    _cut(app, first)

    app.jobs.follow([first])
    _outcome(app, app.jobs.retrieve(app.records.get(second).attempt, _results(app, second).files))

    for run_id in (first, second):
        record = app.wait_for_transfer(run_id, TransferState.taken_over)
        assert record.transfer_reason is not None
        assert "desktop" in record.transfer_reason
    assert not (_case(app) / "results").exists()


def test_a_run_folder_gone_before_its_retrieval_fails_it_with_why(app: App) -> None:
    """Another app removed the folder: the remote copy is gone, and the record says so."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    shutil.rmtree(app.folder(run_id))

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason is not None
    assert "no longer exists" in record.transfer_reason


def test_a_run_whose_machine_left_the_list_fails_its_retrieval_with_why(app: App) -> None:
    """The machine was removed from ``machines.json`` while the run waited."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    app.machine = attrs.evolve(app.machine, name="other")

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason == "The machine server is no longer in the list of machines."


def test_a_folder_that_can_t_be_proven_ours_is_kept_after_its_retrieval(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    """Its ``request.json`` is gone: the removal refuses, and the run stays retrieved."""
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    (app.folder(run_id) / "request.json").unlink()

    with caplog.at_level(logging.WARNING):
        _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    assert app.records.get(run_id).transfer is TransferState.retrieved
    assert app.folder(run_id).exists()
    assert f"The run folder {app.records.get(run_id).ref.folder} is kept" in caplog.text


def test_a_run_retrieved_before_is_retrieved_again_from_open_with_nothing_to_receive(
    app: App,
) -> None:
    """Every file came already: the run is ``retrieved`` at once, and nothing is received."""
    run_id = _ended(app)
    app.main_view.jobs.wait(DEADLINE_S)  # its retrieval's job too, and its last report
    progress: list[str] = []
    app.jobs.transfer_progress.connect(lambda run, _done, _total: progress.append(run))
    _cut(app, run_id)

    app.jobs.follow([run_id])

    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert progress == []


def test_retrieve_refuses_a_run_that_goes_on_and_waits_for_its_own_retrieval(app: App) -> None:
    """A second retrieval of a run gives ``None`` while the first goes on."""
    going_on = app.run("--wait-for", f"../{GATE}")
    app.wait_for(going_on, ExecutionState.running)
    with pytest.raises(RequestRefusedError, match="can't be retrieved"):
        app.jobs.retrieve(app.records.get(going_on).attempt, [])
    (app.folder(going_on) / GATE).touch()
    app.wait_for(going_on, ExecutionState.completed)
    app.wait_for_transfer(going_on, TransferState.retrieved)
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files

    first = app.jobs.retrieve(app.records.get(run_id).attempt, files)
    second = app.jobs.retrieve(app.records.get(run_id).attempt, files)

    assert second is None
    _outcome(app, first)
    assert app.records.get(run_id).transfer is TransferState.retrieved


def _held_retrievals(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """Make the next retrieval wait for ``release``; ``entered`` says that it has begun."""
    entered, release = threading.Event(), threading.Event()
    retrieve = PlainProvider.retrieve

    def held(
        provider: PlainProvider,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        if not entered.is_set():
            entered.set()
            assert release.wait(DEADLINE_S)
        retrieve(provider, ref, files, destination, progress=progress)

    monkeypatch.setattr(PlainProvider, "retrieve", held)
    return entered, release


def test_big_transfers_to_one_machine_wait_for_each_other_in_order(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second waits, with its place, while the first is received; then it comes."""
    monkeypatch.setattr(jobs_module, "SMALL_TRANSFER_BYTES", 0)
    first, second = _ended(app, choose=True), _ended(app, choose=True)
    entered, release = _held_retrievals(monkeypatch)
    try:
        first_job = app.jobs.retrieve(app.records.get(first).attempt, _results(app, first).files)
        assert entered.wait(DEADLINE_S)
        second_job = app.jobs.retrieve(app.records.get(second).attempt, _results(app, second).files)
        app.wait(lambda: app.records.get(second).transfer_reason is not None)

        record = app.records.get(second)
        assert record.transfer is TransferState.waiting_to_retrieve
        assert record.transfer_reason == "1 transfers to this machine before it"
        assert app.records.get(first).transfer is TransferState.retrieving
    finally:
        release.set()
    _outcome(app, first_job)
    _outcome(app, second_job)

    assert app.records.get(second).transfer is TransferState.retrieved


def test_a_copy_of_a_run_that_goes_on_lands_in_a_folder_of_its_own(app: App) -> None:
    """The copy isn't a retrieval: the run still goes on, and nothing is recorded as retrieved.

    The copies' folders are removed on demand, and nothing else of ``copies/``.
    """
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    files = _results(app, run_id).files
    with pytest.raises(RequestRefusedError, match="can't be retrieved"):
        app.jobs.retrieve(app.records.get(run_id).attempt, files)
    copies: list[Path] = []

    job = app.jobs.copy(run_id, files)
    assert app.jobs.copy(run_id, files) is None  # one copy at a time
    assert job is not None
    job.finished.connect(copies.append)
    app.wait(lambda: bool(copies))

    (copy,) = copies
    assert copy.parent == app.jobs.results_folder(app.records.get(run_id)) / "copies"
    assert [path.name for path in copy.iterdir()] == ["log"]
    assert app.jobs.copies(run_id) == (copy,)
    assert _results(app, run_id).retrieved == ()
    mine = copy.parent / "mine"
    mine.mkdir()

    _outcome(app, app.jobs.remove_copies(run_id))

    assert list(copy.parent.iterdir()) == [mine]
    mine.rmdir()
    _outcome(app, app.jobs.remove_copies(run_id))
    assert not copy.parent.exists()
    assert app.jobs.copies(run_id) == ()
    _outcome(app, app.jobs.remove_copies(run_id))  # nothing left: nothing to do
    (app.folder(run_id) / GATE).touch()
    app.wait_for(run_id, ExecutionState.completed)
    with pytest.raises(RequestRefusedError, match="can't be copied"):
        app.jobs.copy(run_id, files)


def test_a_copy_and_the_removal_of_the_copies_never_overlap(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal would delete the folder that the copy fills: the second one is refused."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    files = _results(app, run_id).files
    entered, release = threading.Event(), threading.Event()
    copy, rmtree = PlainProvider.copy, shutil.rmtree

    def held_copy(
        provider: PlainProvider,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        entered.set()
        assert release.wait(DEADLINE_S)
        copy(provider, ref, files, destination, progress=progress)

    def held_removal(path: Path) -> None:
        entered.set()
        assert release.wait(DEADLINE_S)
        rmtree(path)

    monkeypatch.setattr(PlainProvider, "copy", held_copy)
    job = app.jobs.copy(run_id, files)
    try:
        assert entered.wait(DEADLINE_S)
        with pytest.raises(RequestRefusedError, match="can't be removed while"):
            app.jobs.remove_copies(run_id)
    finally:
        release.set()
    _outcome(app, job)
    (copied,) = app.jobs.copies(run_id)
    assert [path.name for path in copied.iterdir()] == ["log"]

    entered.clear()
    release.clear()
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", held_removal)
        removal = app.jobs.remove_copies(run_id)
        try:
            assert entered.wait(DEADLINE_S)
            assert app.jobs.copy(run_id, files) is None
            with pytest.raises(RequestRefusedError, match="can't be removed while"):
                app.jobs.remove_copies(run_id)
        finally:
            release.set()
        _outcome(app, removal)

    assert app.jobs.copies(run_id) == ()
    _outcome(app, app.jobs.copy(run_id, files))
    assert len(app.jobs.copies(run_id)) == 1  # the run's copies are free again


@pytest.mark.parametrize("moved", ["retrieved", "copied"])
def test_a_big_transfer_reports_its_first_and_last_bytes_and_few_between(
    app: App, monkeypatch: pytest.MonkeyPatch, moved: str
) -> None:
    """A report per block would keep the main thread busy. The last one always comes."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    size = 4 * 1024 * 1024  # many blocks
    (app.folder(run_id) / "run" / "field.bin").write_bytes(b"x" * size)
    # no time for a second report: those left are the first and the last
    monkeypatch.setattr(jobs_module, "_SHOW_EVERY_S", float("inf"))
    progress: list[tuple[int, int]] = []
    app.jobs.transfer_progress.connect(lambda _run, done, total: progress.append((done, total)))

    if moved == "copied":
        _outcome(app, app.jobs.copy(run_id, _results(app, run_id).files))
    else:
        (app.folder(run_id) / GATE).touch()
        app.wait_for_transfer(run_id, TransferState.retrieved)
        app.main_view.jobs.wait(DEADLINE_S)  # the record comes before the last report

    (first, total), last = progress
    assert 0 < first < size <= total  # the log may still be empty
    assert last == (total, total)


def test_a_canceled_run_is_retrieved_too(app: App) -> None:
    """Its log says how far it went: it comes once the cancel has ended the run."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)

    _outcome(app, app.jobs.cancel(run_id))

    app.wait_for_transfer(run_id, TransferState.retrieved)
    destination = app.jobs.results_folder(app.records.get(run_id))
    assert (destination / "log").exists()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_results_that_the_machine_can_t_list_fail_the_retrieval_after_its_retries(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing comes before the transfer: without it, nothing is received."""
    run_id = _ended(app, choose=True)
    _cut(app, run_id)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    app.jobs.follow([run_id])

    record = app.wait_for_transfer(run_id, TransferState.failed)
    assert record.transfer_reason is not None
    assert "refused" in record.transfer_reason
    assert not app.jobs.results_folder(record).exists()


def test_results_that_can_t_land_in_their_folder_say_why(app: App, tmp_path: Path) -> None:
    """A folder gone, or a folder in a result's place: nothing comes, and the files stay there."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    destination = app.jobs.results_folder(app.records.get(run_id))
    (destination / "log").mkdir(parents=True)

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files, tmp_path / "nowhere"))
    missing = app.records.get(run_id)
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))
    taken = app.records.get(run_id)

    assert missing.transfer is TransferState.destination_missing
    assert missing.transfer_reason is not None
    assert "nowhere" in missing.transfer_reason
    assert taken.transfer is TransferState.failed
    assert taken.transfer_reason is not None
    assert "takes the place of the result log" in taken.transfer_reason
    assert [path.name for path in destination.iterdir()] == ["log"]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere")
def test_results_whose_move_into_place_fails_are_partly_retrieved(app: App) -> None:
    """A folder that this computer can't write in stops the move: the files before it stay."""
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    app.wait_for_transfer(run_id, *ENDED_TRANSFERS)
    nested = app.folder(run_id) / "run" / "fields" / "u.vtu"
    nested.parent.mkdir()
    nested.write_text("u")
    files = tuple(sorted(_results(app, run_id).files, key=lambda file: str(file.name)))
    destination = app.jobs.results_folder(app.records.get(run_id))
    locked = destination / "fields"
    locked.mkdir()
    locked.chmod(0o500)
    try:
        _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))
    finally:
        locked.chmod(0o700)

    record = app.records.get(run_id)
    assert record.transfer is TransferState.partly_retrieved
    assert record.transfer_reason is not None
    assert "fields/u.vtu" in record.transfer_reason


def test_a_run_retrieved_here_can_t_be_abandoned_and_another_session_s_abandon_stays(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session refuses while it retrieves the run; another session abandons it.

    The retrieval's end then leaves the run abandoned: the records are shared.
    """
    run_id = _ended(app, choose=True)
    entered, release = _held_retrievals(monkeypatch)
    try:
        job = app.jobs.retrieve(app.records.get(run_id).attempt, _results(app, run_id).files)
        assert entered.wait(DEADLINE_S)
        with pytest.raises(RequestRefusedError, match="while it is sent or retrieved"):
            app.jobs.abandon(run_id)
        App(app.records, app.machine, app.main_view, checks=app.checks).jobs.abandon(run_id)
    finally:
        release.set()
    _outcome(app, job)

    assert app.records.get(run_id).transfer is TransferState.abandoned


def test_a_run_that_another_session_retrieves_isn_t_retrieved_again_from_its_open(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session retrieves the run; another session opens the study meanwhile.

    The records are shared: the other session sees the run ``retrieving``, and leaves it to the
    session that retrieves it. The run is received once, and its state goes from ``retrieving``
    to ``retrieved`` only.
    """
    run_id = _ended(app, choose=True)
    # the other session would retrieve it whole, without the user's choice
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=2048)
    entered, release = _held_retrievals(monkeypatch)
    received: list[str] = []
    retrieve = PlainProvider.retrieve

    def counted(
        provider: PlainProvider,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        received.append(ref.folder.name)
        retrieve(provider, ref, files, destination, progress=progress)

    monkeypatch.setattr(PlainProvider, "retrieve", counted)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    try:
        job = app.jobs.retrieve(app.records.get(run_id).attempt, _results(app, run_id).files)
        assert entered.wait(DEADLINE_S)
        assert app.records.get(run_id).transfer is TransferState.retrieving
        before = len(_events(app, run_id))

        other.jobs.follow([run_id])
        other.main_view.jobs.wait(DEADLINE_S)  # each job that its Open started has ended
    finally:
        release.set()
    _outcome(app, job)

    assert len(received) == 1
    assert _events(app, run_id)[before:] == ["retrieved"]


def test_a_run_that_another_session_removes_once_retrieved_isn_t_retrieved_from_here(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session has retrieved the run, and removes its folder; the user of another chooses files.

    The records are shared: the other session sees the run ``retrieved``, which "Retrieve
    into…" allows. Its retrieval doesn't start while the folder is being removed, and is refused
    once it is: the run stays ``retrieved``.
    """
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    entered, release = threading.Event(), threading.Event()
    remove = PlainProvider.remove

    def held(provider: PlainProvider, ref: RunRef) -> None:
        entered.set()
        assert release.wait(DEADLINE_S)
        remove(provider, ref)

    monkeypatch.setattr(PlainProvider, "remove", held)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    try:
        job = app.jobs.retrieve(app.records.get(run_id).attempt, files)
        assert entered.wait(DEADLINE_S)
        assert app.records.get(run_id).transfer is TransferState.retrieved

        assert other.jobs.retrieve(app.records.get(run_id).attempt, files) is None
    finally:
        release.set()
    _outcome(app, job)

    with pytest.raises(RequestRefusedError, match="can't be retrieved"):
        other.jobs.retrieve(app.records.get(run_id).attempt, files)
    record = app.records.get(run_id)
    assert record.transfer is TransferState.retrieved
    assert removed_from_machine(record)


def test_a_choice_of_files_whose_folder_another_session_removed_meanwhile_is_refused(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user chose files of a run ``retrieved``; another session removed its folder since.

    The record is read again once the claim is taken: the retrieval is refused, and the run
    stays ``retrieved``.
    """
    run_id = _ended(app)
    files = _results(app, run_id).files
    claim = RunRecordTable.claim

    def removed_meanwhile(records: RunRecordTable, claimed: Attempt) -> Optional[FileClaim]:
        records.set_removed_after_retrieval(claimed)
        return claim(records, claimed)

    monkeypatch.setattr(RunRecordTable, "claim", removed_meanwhile)
    with pytest.raises(RequestRefusedError, match="can't be retrieved"):
        app.jobs.retrieve(app.records.get(run_id).attempt, files)

    assert app.records.get(run_id).transfer is TransferState.retrieved


def test_a_retrieval_that_open_drops_calls_the_app_when_it_ends(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open drops the job, not the transfer: its end is the app's to know, from the job."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    entered, release = _held_retrievals(monkeypatch)
    app.jobs.retrieve(app.records.get(run_id).attempt, files)
    assert entered.wait(DEADLINE_S)

    app.main_view.jobs.drop()  # as Open does
    app.jobs.follow([run_id])
    release.set()

    app.wait(lambda: bool(app.ended))
    assert app.ended == [(run_id, TransferState.retrieved)]
