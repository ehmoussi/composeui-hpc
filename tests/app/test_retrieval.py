"""The results of a run come back on their own once it ends, or as the user chooses.

The fake solver runs for real, detached, on this computer or over the fake ``ssh``. The
machine's run folders share this file system, so the test reads and changes them.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional

import attrs
import pytest
from composeui.core.jobs import JobCanceledError
from composeui.core.model import DatabaseVersionError
from composeui.core.view import MainView

from composeui_hpc.app import (
    RetrievalChoice,
    RunJobs,
    RunRecordTable,
    can_retrieve,
    removed_from_machine,
)
from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.app.checks import Round, RunChecks
from composeui_hpc.app.records import ended_in, note_before
from composeui_hpc.runner.model import (
    ExecutionState,
    LocalPath,
    Resources,
    RunState,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider, ProviderError, RequestRefusedError
from composeui_hpc.runner.transfers import DestinationMissingError, build_file_list, sync_files
from composeui_hpc.runner.transport import TransportError
from tests.app.runs import (
    DEADLINE_S,
    GATE,
    App,
    close_records,
    request,
    run_checks,
    update_records,
)
from tests.conftest import posix_only

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator, Sequence

    from composeui.core.jobs import Job, Task
    from composeui.core.view import LogType

    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.locks import FileClaim
    from composeui_hpc.runner.model import Attempt, Machine, RunRef
    from composeui_hpc.runner.providers import Provider, RunResults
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

    def held(jobs: RunJobs, name: str) -> Provider:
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
    assert _names(elsewhere / run_id) == ["log", "result.json"]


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
    assert _names(elsewhere / run_id) == ["log", "result.json"]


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

    The session's next look retrieves it, at Open or a few seconds later.
    """
    run_id = _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=2048)
    _cut(app, run_id)

    app.jobs.follow([run_id])

    app.wait_for_transfer(run_id, TransferState.retrieved)
    destination = app.jobs.results_folder(app.records.get(run_id))
    assert sorted(path.name for path in destination.iterdir()) == ["log", "result.json"]


def test_a_retrieval_during_the_app_s_update_ends_once_the_app_restarts(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    updated_records: Callable[[RunRecordTable], RunRecordTable],
) -> None:
    """The window left open can't say that the files came: the machine keeps its copy.

    The window asks for a restart, and its looks stop: the message, once closed, doesn't come back.
    """
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 0.05)
    with _held(monkeypatch, "retrieve") as entered:
        run_id = app.run("--steps", "1")
        app.wait(entered.is_set)
        folder = app.folder(run_id)
        update_records(app.records)
    app.wait(lambda: not app.main_view.jobs.is_running and not _looks(app))
    assert "Restart the app" in app.main_view.notification.message
    assert (folder / "run" / "log").is_file()

    records = updated_records(app.records)
    assert records.get(run_id).transfer is TransferState.retrieving
    restarted = App(records, app.machine, case=app.case)
    restarted.jobs.follow([run_id])

    restarted.wait(lambda: removed_from_machine(records.get(run_id)))
    assert records.get(run_id).transfer is TransferState.retrieved
    assert _names(_case(app) / "results" / run_id) == ["log", "result.json"]


def test_a_look_that_the_records_refuse_for_a_moment_doesn_t_end_the_looks(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as while another app writes them: only an update of the app ends the looks."""
    looks: list[None] = []

    def locked_once(*_args: object) -> tuple[RunRecord, ...]:
        looks.append(None)
        if len(looks) == 1:
            msg = "database is locked"
            raise sqlite3.OperationalError(msg)
        return ()

    monkeypatch.setattr(jobs_module, "ended_in", locked_once)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 0.05)

    assert app.jobs is not None  # built now: it looks

    app.wait(lambda: len(looks) >= 3)


def _looks(app: App) -> bool:
    """Return whether the session still looks for the ended runs every few seconds."""
    # nothing else tells it: a look that finds nothing changes nothing
    return app.jobs._looking.is_repeating  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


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


def _cut_choice(app: App, run_id: str, files: Sequence[RemoteFile], into: Path) -> None:
    """Choose ``files``, and stop the app before one of them comes; the machine then removes."""
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files, into))
    shutil.rmtree(into / run_id)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    _cut(app, run_id)


def test_a_retrieval_into_another_folder_that_the_app_s_stop_cut_goes_on_there(
    app: App, tmp_path: Path
) -> None:
    """Nothing comes into the study, the run folder can go, and no choice is asked again.

    The results are above the machine's limit.
    """
    run_id = _ended(app, choose=True)
    elsewhere = _new_folder(tmp_path, "elsewhere")
    _cut_choice(app, run_id, _results(app, run_id).files, elsewhere)

    app.jobs.follow([run_id])

    app.wait(lambda: removed_from_machine(app.records.get(run_id)))
    assert _names(elsewhere / run_id) == ["log", "result.json"]
    assert not (_case(app) / "results").exists()
    # the log comes from there, while it is there
    assert app.jobs.log(run_id).retrieved == elsewhere / run_id / "log"
    (elsewhere / run_id / "log").unlink()
    results = app.jobs.results_folder(app.records.get(run_id))
    assert app.jobs.log(run_id).retrieved == results / "log"


def test_a_choice_that_the_app_s_stop_cut_brings_the_files_chosen_alone(
    app: App, tmp_path: Path
) -> None:
    """The user left the other file on the machine: its folder stays."""
    run_id = _ended(app, choose=True)
    elsewhere = _new_folder(tmp_path, "elsewhere")
    log, _ = _results(app, run_id).files
    _cut_choice(app, run_id, [log], elsewhere)

    app.jobs.follow([run_id])

    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    app.main_view.jobs.wait(DEADLINE_S)
    assert _names(elsewhere / run_id) == ["log"]
    assert not removed_from_machine(record)
    assert app.folder(run_id).exists()


def test_two_runs_retrieved_into_one_folder_don_t_mix(app: App, tmp_path: Path) -> None:
    """Both have a ``log``: the second one's would replace the last copy of the first one's."""
    first, second = _ended(app, choose=True), _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    elsewhere = _new_folder(tmp_path, "elsewhere")

    for run_id in (first, second):
        files = _results(app, run_id).files
        _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files, elsewhere))

    assert _names(elsewhere) == sorted([first, second])
    for run_id in (first, second):
        assert _names(elsewhere / run_id) == ["log", "result.json"]
        assert removed_from_machine(app.records.get(run_id))


def test_the_choice_is_recorded_before_the_first_file_comes(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app can stop at any moment, then start in another working directory."""
    run_id = _ended(app, choose=True)
    log, _ = _results(app, run_id).files
    elsewhere = _new_folder(tmp_path, "elsewhere")
    monkeypatch.chdir(tmp_path)
    entered, release = _held_retrievals(monkeypatch)
    try:
        job = app.jobs.retrieve(app.records.get(run_id).attempt, [log], Path("elsewhere"))
        assert entered.wait(DEADLINE_S)
        choice = RetrievalChoice((log.name,), LocalPath(str(elsewhere / run_id)))
        assert app.records.get(run_id).choice == choice
    finally:
        release.set()
    _outcome(app, job)


def test_a_cut_retrieval_whose_chosen_folder_is_gone_says_so(app: App, tmp_path: Path) -> None:
    """The files don't go to the study instead: the user chooses again, and can take it."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    elsewhere = _new_folder(tmp_path, "elsewhere")
    _cut_choice(app, run_id, files, elsewhere)
    elsewhere.rmdir()

    app.jobs.follow([run_id])

    record = app.wait_for_transfer(run_id, TransferState.destination_missing)
    assert record.transfer_reason is not None
    assert str(elsewhere) in record.transfer_reason
    _outcome(app, app.jobs.retrieve(record.attempt, files))
    assert _names(app.jobs.results_folder(record)) == ["log", "result.json"]


def test_a_chosen_folder_that_can_t_be_made_fails_the_retrieval(app: App, tmp_path: Path) -> None:
    """The user reads why, and chooses again: the run doesn't stay ``retrieving``."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    elsewhere = _new_folder(tmp_path, "elsewhere")
    (elsewhere / run_id).write_text("a file with the run's name")

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files, elsewhere))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason is not None
    assert run_id in record.transfer_reason
    _outcome(app, app.jobs.retrieve(record.attempt, files))
    assert app.records.get(run_id).transfer is TransferState.retrieved


def test_a_cut_choice_whose_file_left_the_machine_fails(app: App, tmp_path: Path) -> None:
    """A cleaning of the machine removed it: the run doesn't show as retrieved without it."""
    run_id = _ended(app, choose=True)
    log, _ = _results(app, run_id).files
    _cut_choice(app, run_id, [log], _new_folder(tmp_path, "elsewhere"))
    (app.folder(run_id) / "run" / "log").unlink()

    app.jobs.follow([run_id])

    record = app.wait_for_transfer(run_id, TransferState.failed)
    assert record.transfer_reason == "These files are no longer on the machine: log"


@pytest.mark.parametrize("cut", [True, False])
def test_an_abandoned_run_keeps_the_choice_that_a_stop_cut_alone(
    app: App, tmp_path: Path, *, cut: bool
) -> None:
    """Followed again, it goes on with that choice. One whose retrieval ended is over."""
    run_id = _ended(app, choose=True)
    elsewhere = _new_folder(tmp_path, "elsewhere")
    files = _results(app, run_id).files
    if not cut:
        elsewhere.rmdir()
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files, elsewhere))
    if cut:
        app.main_view.jobs.cancel()  # the session stops: it would go on with the retrieval
        app.main_view.jobs.wait(DEADLINE_S)
        _cut(app, run_id)

    app.jobs.abandon(run_id)

    assert (app.records.get(run_id).choice is not None) is cut


def test_an_abandon_keeps_the_choice_just_made_in_another_session(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It read the run before that choice: the run isn't abandoned, and its files come there."""
    run_id = _ended(app, choose=True)
    read_before = app.records.attempts(run_id)
    log, _ = _results(app, run_id).files
    _cut_choice(app, run_id, [log], _new_folder(tmp_path, "elsewhere"))
    choice = app.records.get(run_id).choice

    def attempts(_records: RunRecordTable, _run_id: str) -> tuple[RunRecord, ...]:
        return read_before

    monkeypatch.setattr(type(app.records), "attempts", attempts)

    app.jobs.abandon(run_id)

    record = app.records.get(run_id)
    assert record.transfer is TransferState.retrieving
    assert choice is not None
    assert record.choice == choice


def test_a_run_taken_over_forgets_the_choice_made_before(app: App, tmp_path: Path) -> None:
    """Every file comes into the folder given to the takeover, not into the earlier one."""
    run_id = _ended(app, choose=True)
    elsewhere, here = _new_folder(tmp_path, "elsewhere"), _new_folder(tmp_path, "here")
    log, _ = _results(app, run_id).files
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, [log], elsewhere))
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=2048)

    assert _take_over(app, run_id, here) == run_id

    app.wait((here / "results" / run_id / "result.json").is_file)
    assert app.records.get(run_id).choice is None


@pytest.mark.parametrize(
    ("computer", "holder"),
    [("desktop", "The computer desktop"), ("laptop", "Another app on this computer")],
)
def test_a_run_another_computer_or_app_took_over_is_not_retrieved_here(
    app: App, other_records: RunRecordTable, computer: str, holder: str
) -> None:
    """The listing, or the retrieval, finds another holder: the transfer is ``taken_over``."""
    first, second = _ended(app, choose=True), _ended(app, choose=True)
    other = App(other_records, app.machine, computer=computer)
    provider = other.jobs.provider("server")
    for run_id in (first, second):
        provider.take_over(app.records.get(run_id).ref)
    _cut(app, first)

    app.jobs.follow([first])
    _outcome(app, app.jobs.retrieve(app.records.get(second).attempt, _results(app, second).files))

    for run_id in (first, second):
        record = app.wait_for_transfer(run_id, TransferState.taken_over)
        assert record.transfer_reason is not None
        assert record.transfer_reason.startswith(f"{holder} holds the run")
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
    assert not app.jobs.results_folder(record).exists()  # no empty folder is left


def test_a_run_whose_machine_left_the_list_fails_its_retrieval_with_why(app: App) -> None:
    """The machine was removed from ``machines.json`` while the run waited."""
    run_id = _ended(app, choose=True)
    files = _results(app, run_id).files
    app.machine = attrs.evolve(app.machine, name="other")

    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason == "The machine server is no longer in the list of machines."


def test_a_look_leaves_an_ended_run_whose_machine_left_the_list(app: App) -> None:
    """It would show as ``failed`` without a click: the machine can come back to the list."""
    left = _ended(app)
    app.wait_for_transfer(left, TransferState.retrieved)
    app.machine = attrs.evolve(app.machine, name="other")
    left_attempt = app.records.get(left).attempt
    app.records.set_transfer(left_attempt, TransferState.sent, datetime.now(timezone.utc))

    # a look reads the older run first: it has read both once it retrieves this one
    folder = LocalPath(str(_case(app)))
    listed = app.outcome(app.jobs.run(request(machine="other", input_folder=folder)))
    assert isinstance(listed, str)
    app.wait_for_transfer(listed, TransferState.retrieved)

    app.main_view.jobs.wait(DEADLINE_S)
    assert app.records.get(left).transfer is TransferState.sent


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


def _new_folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / name
    folder.mkdir()
    return folder


def _take_over(app: App, run_id: str, folder: Path) -> object:
    """Take the run over into ``folder``, as the Machines screen does; return the outcome."""
    (stored,) = (
        run for run in app.jobs.provider("server").stored_runs().runs if run.attempt.name == run_id
    )
    return app.outcome(app.jobs.take_over(stored, folder))


def _names(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


@pytest.mark.parametrize("deleted", [False, True], ids=["another folder", "deleted"])
def test_a_run_taken_over_brings_its_files_into_the_folder_given_before_its_removal(
    app: App, tmp_path: Path, *, deleted: bool
) -> None:
    """The computer retrieved every file before, into another folder, or deleted them since.

    The machine's ``retrieved`` file still names them all: it alone doesn't let the folder go.
    """
    run_id = _ended(app)
    app.main_view.jobs.wait(DEADLINE_S)
    folder = app.folder(run_id)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    here = _case(app) if deleted else _new_folder(tmp_path, "here")
    if deleted:
        shutil.rmtree(here / "results")

    assert _take_over(app, run_id, here) == run_id

    app.wait(lambda: not folder.exists())
    assert _names(here / "results" / run_id) == ["log", "result.json"]


def test_a_run_folder_stays_while_a_file_of_the_run_isn_t_on_this_computer(
    app: App, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The log came into a folder deleted since; the rest comes into the study's new one.

    The run is ``retrieved``, as the user chose the files, but the machine has the last log.
    """
    run_id = _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    log, result = _results(app, run_id).files
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, [log]))
    app.jobs.relocate(run_id, _new_folder(tmp_path, "here"))
    shutil.rmtree(_case(app))

    with caplog.at_level(logging.INFO):
        _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, [result]))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.retrieved
    assert not removed_from_machine(record)
    assert "is kept: some of its files aren't whole on this computer" in caplog.text
    assert (app.folder(run_id) / "run" / "log").is_file()

    _outcome(app, app.jobs.retrieve(record.attempt, [log], tmp_path / "here"))

    assert (tmp_path / "here" / run_id / "log").is_file()
    assert not app.folder(run_id).exists()  # a file in the folder of this retrieval counts


@pytest.mark.parametrize("refused", [False, True])
def test_the_results_are_on_the_disk_before_their_last_other_copy_goes(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    refused: bool,
) -> None:
    """A power cut keeps them then. A disk that refuses keeps the run folder on the machine."""
    run_id = _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    steps: list[str] = []
    roots: set[Path] = set()
    remove = PlainProvider.remove

    def synced(files: Sequence[tuple[Path, Path]]) -> None:
        steps.extend(sorted(path.name for path, _ in files))
        roots.update(root for _, root in files)
        if refused:
            msg = "Input/output error"
            raise OSError(msg)
        sync_files(files)

    def removed(provider: PlainProvider, ref: RunRef) -> None:
        steps.append("removed")
        remove(provider, ref)

    monkeypatch.setattr(jobs_module, "sync_files", synced)
    monkeypatch.setattr(PlainProvider, "remove", removed)

    files = _results(app, run_id).files
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, files))

    assert steps == ["log", "result.json", *([] if refused else ["removed"])]
    assert roots == {_case(app)}  # the retrieval made the folders between
    assert app.records.get(run_id).transfer is TransferState.retrieved
    assert app.folder(run_id).exists() is refused
    assert ("is kept: Input/output error" in caplog.text) is refused


class _RareLooks:
    """The looks of an app for the ended runs: the next one that no event starts is in an hour."""

    def __init__(self, app: App, monkeypatch: pytest.MonkeyPatch) -> None:
        """Build the app's ``RunJobs``, which must not be built yet."""
        self._app = app
        self._tasks: list[Task[Any, ..., Any]] = []
        task = app.main_view.jobs.task

        def kept(*args: Any, **kwargs: Any) -> Task[Any, ..., Any]:  # noqa: ANN401 (those of task)
            made = task(*args, **kwargs)
            if kwargs.get("debounce") != 0:  # that one waits for the ends of jobs
                self._tasks.append(made)
            return made

        app.checked()  # the service has started: it checks the runs often
        with monkeypatch.context() as patch:
            patch.setattr(jobs_module, "_LOOK_EVERY_S", 3600)
            patch.setattr(app.checks, "every", 3600)
            patch.setattr(app.main_view.jobs, "task", kept)
            assert app.jobs is not None  # built now

    def wait(self) -> None:
        """Wait until the main thread has read what each look found."""
        # the writes so far are told before this job's outcome: they start their look
        self._app.outcome(self._app.main_view.jobs.start(lambda _: None))
        self._app.wait(lambda: not any(task.is_running for task in self._tasks))

    def open_study(self) -> None:
        """Open another study, and wait for the looks that follow.

        A session retrieves the runs of every study.
        """
        self._app.main_view.jobs.drop()
        self._app.jobs.follow([])
        self.wait()


def _run_to_its_end(app: App, transfer: TransferState = TransferState.retrieved) -> str:
    """Run the solver, and wait until its run's transfer is ``transfer``, with rare looks."""
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    app.jobs.follow([run_id])  # which retrieves it: no look may come after the check's write
    app.wait_for_transfer(run_id, transfer)
    app.main_view.jobs.wait(DEADLINE_S)
    return run_id


@pytest.mark.parametrize("opens", [0, 2])
def test_a_run_that_has_ended_is_retrieved_as_soon_as_its_takeover_ends(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opens: int
) -> None:
    """A look during the takeover leaves the run to it.

    An Open meanwhile drops what the session waits for, and so does another one.
    """
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    here = _new_folder(tmp_path, "here")
    (stored,) = app.jobs.provider("server").stored_runs().runs
    with _held(monkeypatch, "states") as entered:
        app.jobs.take_over(stored, here)
        app.wait(entered.is_set)
        looks.wait()
        for _ in range(opens):
            looks.open_study()
        assert app.records.get(run_id).transfer is TransferState.sent

    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert (here / "results" / run_id / "log").is_file()


@pytest.mark.parametrize("opened", ["before", "during"])
def test_another_session_retrieves_a_run_once_the_takeover_of_a_closed_one_ends(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opened: str
) -> None:
    """The takeover keeps the run's claim until its end, which writes nothing."""
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    other_looks = _RareLooks(other, monkeypatch) if opened == "before" else None
    here = _new_folder(tmp_path, "here")
    (stored,) = app.jobs.provider("server").stored_runs().runs
    with _held(monkeypatch, "states") as entered:
        app.jobs.take_over(stored, here)
        app.wait(entered.is_set)
        looks.wait()
        app.main_view.jobs.drop()  # its tab closes: the job goes on
        if other_looks is None:
            other_looks = _RareLooks(other, monkeypatch)
        other_looks.wait()
        assert app.records.get(run_id).transfer is TransferState.sent

    other.wait_for_transfer(run_id, TransferState.retrieved)
    assert (here / "results" / run_id / "log").is_file()


def test_a_takeover_that_begins_as_another_of_the_run_ends_keeps_its_own_end(app: App) -> None:
    """The first releases the run's claims before its end: the second can take them meanwhile."""
    first = app.checks.start_takeover("run")
    second = app.checks.start_takeover("run")

    app.checks.end_takeover("run", first)

    assert first.is_set()
    assert not second.is_set()
    assert app.checks.takeover_of("run") is second
    app.checks.end_takeover("run", second)
    assert app.checks.takeover_of("run") is None


def test_a_canceled_run_is_retrieved_as_soon_as_a_cancel_that_open_drops_ends(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session hears nothing of the end that a dropped job records: it waits for each."""
    looks = _RareLooks(app, monkeypatch)
    first, second = (app.run("--wait-for", f"../{GATE}") for _ in range(2))
    entered = {run_id: threading.Event() for run_id in (first, second)}
    release = {run_id: threading.Event() for run_id in (first, second)}
    cancel = PlainProvider.cancel

    def held(provider: PlainProvider, ref: RunRef) -> None:
        (run_id,) = (run_id for run_id in entered if run_id in str(ref.folder))
        entered[run_id].set()
        assert release[run_id].wait(DEADLINE_S)
        cancel(provider, ref)

    def unread(*_args: object) -> Round:
        msg = "the machine doesn't answer"
        raise TransportError(msg)

    monkeypatch.setattr(PlainProvider, "cancel", held)
    try:
        for run_id in (first, second):
            app.wait_for(run_id, ExecutionState.running)
            app.jobs.cancel(run_id)
            app.wait(entered[run_id].is_set)
        # the check doesn't record the ends first: its write would start a look
        failed = len(app.checks.errors)
        monkeypatch.setattr(RunChecks, "read_states", unread)
        app.wait(lambda: len(app.checks.errors) > failed)
        looks.open_study()
        release[first].set()
        app.wait_for_transfer(first, TransferState.retrieved)
        looks.wait()  # those that this retrieval starts don't see the second end
        assert app.records.get(second).transfer is TransferState.sent
        release[second].set()
        app.wait_for_transfer(second, TransferState.retrieved)
    finally:
        for event in release.values():
            event.set()


def test_an_ended_run_is_retrieved_as_soon_as_a_follow_again_that_open_drops_ends(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session hears nothing of the state that the dropped job records."""
    machine = app.machine
    app.machine = attrs.evolve(machine, retrieve_choose_mb=0)
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app, TransferState.waiting_for_choice)
    app.jobs.abandon(run_id)
    app.machine = machine
    with _held(monkeypatch, "observe") as entered:
        app.jobs.follow_again(run_id)
        app.wait(entered.is_set)
        looks.open_study()

    app.wait_for_transfer(run_id, TransferState.retrieved)


def test_a_retrieval_that_open_drops_starts_again_once_the_connection_has_cut_it(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dropped job doesn't try again: the session does."""
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    attempt = app.records.get(run_id).attempt
    files = _results(app, run_id).files
    retrieve, tries = PlainProvider.retrieve, 0
    entered, release = threading.Event(), threading.Event()

    def cut_once(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 (those of retrieve)
        nonlocal tries
        tries += 1
        if tries == 1:
            entered.set()
            assert release.wait(DEADLINE_S)
            msg = "the connection dropped"
            raise TransportError(msg)
        retrieve(*args, **kwargs)

    monkeypatch.setattr(PlainProvider, "retrieve", cut_once)
    app.jobs.retrieve(attempt, files)
    try:
        app.wait(entered.is_set)
        looks.open_study()
        assert app.records.get(run_id).transfer is TransferState.retrieving
    finally:
        release.set()

    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert tries == 2


class _QuietApp:
    """An app whose looks don't follow ``checks.every``: only their own period finds the run."""

    def __init__(
        self, app: App, records: RunRecordTable, monkeypatch: pytest.MonkeyPatch, *, shares: bool
    ) -> None:
        """Open another page of ``app`` if it ``shares`` its checks, else another window."""
        checks = app.checks if shares else None
        self.app = App(records, app.machine, case=app.case, checks=checks)
        self.app.checked()  # the service has started
        with monkeypatch.context() as patch:
            patch.setattr(self.app.checks, "every", 3600)
            assert self.app.jobs is not None  # built now
        self.app.main_view.jobs.wait(DEADLINE_S)  # its first look is over: only the next can help


def _cut_once(monkeypatch: pytest.MonkeyPatch) -> tuple[threading.Event, threading.Event]:
    """Hold the next retrieval until ``release``, then cut it; ``entered`` says that it began."""
    entered, release = threading.Event(), threading.Event()
    retrieve = PlainProvider.retrieve

    def cut(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401 (those of retrieve)
        if not entered.is_set():
            entered.set()
            assert release.wait(DEADLINE_S)
            msg = "the connection dropped"
            raise TransportError(msg)
        retrieve(*args, **kwargs)

    monkeypatch.setattr(PlainProvider, "retrieve", cut)
    return entered, release


def test_another_page_retrieves_a_run_whose_retrieval_a_closed_page_left(
    app: App, monkeypatch: pytest.MonkeyPatch, new_records: Callable[[], RunRecordTable]
) -> None:
    """The closed page's job frees the run without a write: no signal tells the other page."""
    _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    files = _results(app, run_id).files
    entered, release = _cut_once(monkeypatch)
    try:
        app.jobs.retrieve(app.records.get(run_id).attempt, files)
        app.wait(entered.is_set)
        other = _QuietApp(app, new_records(), monkeypatch, shares=True).app
        app.main_view.jobs.drop()  # its page closes
    finally:
        release.set()

    other.wait_for_transfer(run_id, TransferState.retrieved)


def test_another_window_retrieves_a_run_once_the_takeover_of_a_closed_one_ends(
    app: App,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_records: Callable[[], RunRecordTable],
) -> None:
    """Each window has its own checks: one doesn't know the takeovers of the other."""
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    here = _new_folder(tmp_path, "here")
    (stored,) = app.jobs.provider("server").stored_runs().runs
    with _held(monkeypatch, "states") as entered:
        app.jobs.take_over(stored, here)
        app.wait(entered.is_set)
        looks.wait()
        app.main_view.jobs.drop()  # its window closes
        other = _QuietApp(app, new_records(), monkeypatch, shares=False).app
        assert other.checks.takeover_of(run_id) is None

    other.wait_for_transfer(run_id, TransferState.retrieved)
    assert (here / "results" / run_id / "log").is_file()


def test_a_run_that_another_process_leaves_ended_is_retrieved(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The write of another window comes without ``changed`` here."""
    run_id = _run_to_its_end(app)
    other = _QuietApp(app, app.records, monkeypatch, shares=False).app
    app.main_view.jobs.drop()  # only the other session looks
    changes: list[None] = []
    app.records.changed.connect(lambda: changes.append(None))
    write = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("UPDATE states SET transfer = 'sent'")
db.commit()
"""
    file = str(tmp_path / "runs.sqlite")
    subprocess.run([sys.executable, "-c", write, file], check=True)  # noqa: S603 (this Python)
    assert app.records.get(run_id).transfer is TransferState.sent
    assert not changes

    other.wait_for_transfer(run_id, TransferState.retrieved)


def test_a_run_canceled_during_its_launch_is_retrieved(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its end is recorded while its send still holds the claim, whose release writes nothing."""
    looks = _RareLooks(app, monkeypatch)

    def unread(*_args: object) -> Round:
        msg = "the machine doesn't answer"
        raise TransportError(msg)

    monkeypatch.setattr(RunChecks, "read_states", unread)  # only the cancel reads the end
    # where a send lets its run go: no public name comes between the end and this release
    method = "_end_send"
    release_run = getattr(RunJobs, method)
    recorded, release = threading.Event(), threading.Event()

    def held(*args: Any) -> None:  # noqa: ANN401 (those of _end_send)
        recorded.set()
        assert release.wait(DEADLINE_S)
        release_run(*args)

    monkeypatch.setattr(RunJobs, method, held)
    folder = LocalPath(str(_case(app)))
    try:
        with _held(monkeypatch, "launch") as entered:
            app.jobs.run(request("--wait-for", f"../{GATE}", input_folder=folder))
            app.wait(entered.is_set)
            (run_id,) = app.study
            app.jobs.cancel(run_id)
        app.wait(recorded.is_set)
        looks.wait()
        assert app.records.get(run_id).transfer is TransferState.sent
        other = _QuietApp(app, app.records, monkeypatch, shares=True).app
    finally:
        release.set()

    other.wait_for_transfer(run_id, TransferState.retrieved)


@pytest.mark.parametrize("method", ["retrieve", "remove"])
def test_a_retrieval_that_fails_for_an_unknown_reason_is_not_tried_again_by_itself(
    app: App, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """The next look comes in seconds: it would try, and log the error, for ever.

    An error of the removal comes once the run is ``retrieved``: it stays so.
    """
    if method == "remove":
        app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    tries: list[None] = []

    def broken(*_args: object, **_kwargs: object) -> None:
        tries.append(None)
        msg = "a defect"
        raise RuntimeError(msg)

    monkeypatch.setattr(PlainProvider, method, broken)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 0.05)

    run_id = app.run("--steps", "1")

    end = TransferState.failed if method == "retrieve" else TransferState.retrieved
    app.wait_for_transfer(run_id, end)
    app.main_view.jobs.wait(DEADLINE_S)  # the error of the removal comes after this state
    record = app.records.get(run_id)
    assert record.transfer is end
    assert record.transfer_reason == ("a defect" if method == "retrieve" else None)
    assert len(tries) == 1
    assert app.ended == [(run_id, end)]


@pytest.mark.parametrize("refused", ["start", "end"])
def test_a_run_whose_retrieval_can_t_be_recorded_waits_longer_each_time(
    app: App, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    """The full disk refuses its record: it neither holds up the others, nor fills the log."""
    held = app.run("--steps", "1", "--wait-for", f"../{GATE}")
    app.wait_for(held, ExecutionState.running)
    full = threading.Event()
    full.set()
    # a try that starts on the full disk ends on it: with room again in between, its record would
    # say ``failed``, and the looks would leave the run
    refuses = threading.Event()
    tries: list[float] = []
    note, set_transfer = note_before, RunRecordTable.set_transfer
    results = PlainProvider.results

    def refuse(run_id: str) -> None:
        if run_id == held and refuses.is_set():
            msg = "database or disk is full"
            raise sqlite3.OperationalError(msg)

    def tried(run_id: str) -> None:
        if run_id != held:
            return
        if full.is_set():
            refuses.set()
            tries.append(time.monotonic())
        else:
            refuses.clear()

    def noted(records: RunRecordTable, attempt: Attempt, before: Any) -> None:  # noqa: ANN401 (that of note_before)
        tried(attempt.run_id)
        refuse(attempt.run_id)
        note(records, attempt, before)

    def written(records: RunRecordTable, attempt: Attempt, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401 (those of set_transfer)
        refuse(attempt.run_id)
        set_transfer(records, attempt, *args, **kwargs)

    def listed(provider: PlainProvider, ref: RunRef) -> RunResults:
        tried(ref.folder.name)
        return results(provider, ref)

    if refused == "start":
        monkeypatch.setattr(jobs_module, "note_before", noted)
    else:
        monkeypatch.setattr(RunRecordTable, "set_transfer", written)
        monkeypatch.setattr(PlainProvider, "results", listed)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 0.05)
    monkeypatch.setattr(jobs_module, "_PUT_OFF_MAX_S", 0.4)
    app.main_view.jobs.drop()  # only the other session looks, with the short waits
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    assert other.jobs is not None  # built now

    (app.folder(held) / GATE).touch()
    other.wait(lambda: len(tries) >= 6)
    # the looks come to the first run before this one
    second = other.run("--steps", "1")
    other.wait_for_transfer(second, TransferState.retrieved)

    waits = [after - before for before, after in zip(tries, tries[1:])]
    assert all(wait >= least for wait, least in zip(waits, [0.05, 0.1, 0.2, 0.4, 0.4])), waits
    full.clear()
    other.wait_for_transfer(held, TransferState.retrieved)


@pytest.mark.parametrize(
    ("error", "tried"),
    [
        (sqlite3.OperationalError("database or disk is full"), 2),
        (sqlite3.OperationalError("database is locked"), 1),  # each try waits for a minute
        (DatabaseVersionError("another version updated them"), 1),  # each try would fail
        (RuntimeError("a defect"), 2),
    ],
    ids=["full", "locked", "updated", "defect"],
)
def test_open_goes_on_when_a_retrieval_can_t_start(
    app: App, monkeypatch: pytest.MonkeyPatch, error: Exception, tried: int
) -> None:
    """``follow`` still ends the cut sends and tells the ends. Another Open tries again at once."""
    runs = [_ended(app), _ended(app)]
    app.main_view.jobs.drop()  # as Open does
    for run_id in runs:
        attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
        app.records.set_transfer(attempt, TransferState.sent, datetime.now(timezone.utc))
    tries: list[str] = []

    def refused(_records: RunRecordTable, attempt: Attempt, _before: object) -> None:
        tries.append(attempt.run_id)
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "note_before", refused)
        for opens in (1, 2):
            app.main_view.jobs.drop()
            app.jobs.follow(runs)  # it doesn't raise
            assert tries == runs[:tried] * opens

    for run_id in runs:
        app.wait_for_transfer(run_id, TransferState.retrieved)


@pytest.mark.parametrize("during", [True, False], ids=["a look", "no look"])
@pytest.mark.parametrize("taken", ["here", "in another session"])
def test_a_run_put_off_is_retrieved_as_soon_as_its_takeover_ends(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    new_records: Callable[[], RunRecordTable],
    taken: str,
    *,
    during: bool,
) -> None:
    """The user takes it over again, into the same folder: maybe the disk isn't full any more.

    A short one ends before any look: the session doesn't wait for its end. The session that takes
    the run over can close just after.
    """
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 3600)
    monkeypatch.setattr(jobs_module, "_PUT_OFF_MAX_S", 3600)
    tries: list[None] = []

    def full(*_args: object) -> None:
        tries.append(None)
        msg = "database or disk is full"
        raise sqlite3.OperationalError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "note_before", full)
        attempt = app.records.get(run_id).attempt
        app.records.set_transfer(attempt, TransferState.sent, datetime.now(timezone.utc))
        looks.wait()
    assert tries == [None]
    (stored,) = app.jobs.provider("server").stored_runs().runs
    # nothing hands over the looks of the other session: it retrieves nothing
    other = App(new_records(), app.machine, case=app.case, checks=app.checks)
    taker = app if taken == "here" else other
    if during:
        with _held(monkeypatch, "states") as entered:
            taker.jobs.take_over(stored, _case(app))
            app.wait(entered.is_set)
            app.records.changed.emit()  # a look, as one comes every 2 s in the app
            looks.wait()
            assert app.records.get(run_id).transfer is TransferState.sent
    else:
        taker.jobs.take_over(stored, _case(app))
        deadline = time.monotonic() + DEADLINE_S
        # not ``app.wait``: the main thread would read a look meanwhile
        while app.checks.takeover_of(run_id) is not None:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        app.records.changed.emit()  # the next look comes after its end

    app.wait_for_transfer(run_id, TransferState.retrieved)


def test_the_look_of_an_open_leaves_a_run_that_it_could_not_retrieve(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open tries the run before any look has read it: the first one doesn't try it again."""
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 3600)
    monkeypatch.setattr(jobs_module, "_PUT_OFF_MAX_S", 3600)
    tries: list[None] = []
    opened = threading.Event()

    def full(*_args: object) -> None:
        tries.append(None)
        msg = "database or disk is full"
        raise sqlite3.OperationalError(msg)

    def after_open(
        records: RunRecordTable, transfers: Collection[TransferState]
    ) -> tuple[RunRecord, ...]:
        assert opened.wait(DEADLINE_S)
        return ended_in(records, transfers)

    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "note_before", full)
        patch.setattr(jobs_module, "ended_in", after_open)
        attempt = app.records.get(run_id).attempt
        app.records.set_transfer(attempt, TransferState.sent, datetime.now(timezone.utc))
        app.main_view.jobs.drop()  # as Open does: no look reads this write
        app.jobs.follow([run_id])
        assert tries == [None]
        opened.set()
        looks.wait()
        assert tries == [None]


def test_a_look_forgets_the_wait_of_a_run_whose_input_folder_moved(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The study is on another disk, maybe not a full one."""
    looks = _RareLooks(app, monkeypatch)
    run_id = _run_to_its_end(app)
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 3600)
    monkeypatch.setattr(jobs_module, "_PUT_OFF_MAX_S", 3600)
    tries: list[None] = []

    def full(*_args: object) -> None:
        tries.append(None)
        msg = "database or disk is full"
        raise sqlite3.OperationalError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "note_before", full)
        attempt = app.records.get(run_id).attempt
        app.records.set_transfer(attempt, TransferState.sent, datetime.now(timezone.utc))
        looks.wait()
        app.records.changed.emit()  # the same case: it still waits
        looks.wait()
    assert tries == [None]

    app.jobs.relocate(run_id, _new_folder(tmp_path, "here"))

    app.wait_for_transfer(run_id, TransferState.retrieved)


def test_a_look_forgets_the_wait_of_a_run_that_another_app_retrieved(
    app: App, monkeypatch: pytest.MonkeyPatch, new_records: Callable[[], RunRecordTable]
) -> None:
    """Its next failure is a new one: the old wait, maybe a long one, isn't its own."""
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 0.05)
    run_id = _ended(app)
    attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    app.main_view.jobs.wait(DEADLINE_S)
    # the looks still come every 50 ms: only the wait of a run put off is an hour
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 3600)
    monkeypatch.setattr(jobs_module, "_PUT_OFF_MAX_S", 3600)
    tries: list[None] = []
    written, seen = threading.Event(), threading.Event()

    def full(*_args: object) -> None:
        tries.append(None)
        msg = "database or disk is full"
        raise sqlite3.OperationalError(msg)

    def looked(
        records: RunRecordTable, transfers: Collection[TransferState]
    ) -> tuple[RunRecord, ...]:
        began_after = written.is_set()
        found = ended_in(records, transfers)
        if began_after and found == ():
            seen.set()
        return found

    monkeypatch.setattr(jobs_module, "ended_in", looked)
    other_app = new_records()
    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "note_before", full)
        other_app.set_transfer(attempt, TransferState.sent, datetime.now(timezone.utc))
        app.wait(lambda: bool(tries))
    other_app.set_transfer(attempt, TransferState.retrieved, datetime.now(timezone.utc))
    written.set()
    app.wait(seen.is_set)
    assert tries == [None]

    # such as asked again there, then cut: neither its folder nor its send changed
    other_app.set_transfer(attempt, TransferState.retrieving, datetime.now(timezone.utc))

    app.wait_for_transfer(run_id, TransferState.retrieved)


def test_a_run_folder_stays_when_another_file_has_a_result_s_name_here(
    app: App, tmp_path: Path
) -> None:
    """The computer retrieved the run, and the study's new folder has a copy that was cut.

    The size tells it. The file here stays as it is too: the user can have changed it.
    """
    run_id = _ended(app)
    app.main_view.jobs.wait(DEADLINE_S)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    here = _new_folder(tmp_path, "here")
    shutil.copytree(_case(app) / "results", here / "results")
    log = here / "results" / run_id / "log"
    log.write_text("cut")

    assert _take_over(app, run_id, here) == run_id

    app.main_view.jobs.wait(DEADLINE_S)
    assert app.records.get(run_id).transfer is TransferState.retrieved
    assert (app.folder(run_id) / "run" / "log").is_file()
    assert log.read_text() == "cut"


@posix_only
@pytest.mark.parametrize("one", [True, False], ids=["one file", "two files"])
def test_two_results_that_are_one_file_here_keep_the_run_folder(app: App, *, one: bool) -> None:
    """On Windows and macOS, ``Log`` and ``log`` are one file: the machine alone has both.

    A hard link plays such a system here. Two files let the folder go.
    """
    run_id = _ended(app, choose=True)
    log = app.folder(run_id) / "run" / "log"
    log.with_name("Log").write_bytes(log.read_bytes())
    files = _results(app, run_id).files
    attempt = app.records.get(run_id).attempt
    _outcome(app, app.jobs.retrieve(attempt, files[:-1]))
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    here = app.jobs.results_folder(app.records.get(run_id))
    if one:
        (here / "Log").unlink()
        os.link(here / "log", here / "Log")  # hardlink_to needs Python 3.10

    _outcome(app, app.jobs.retrieve(attempt, files[-1:]))

    assert app.records.get(run_id).transfer is TransferState.retrieved
    assert app.folder(run_id).exists() is one


@pytest.mark.parametrize("held", ["retrieve", "remove"])
def test_a_run_that_another_session_retrieves_keeps_its_folder_until_the_end(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: str
) -> None:
    """Its files would go to the old folder, and the machine's copy would then be removed."""
    run_id = _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    here = _new_folder(tmp_path, "here")
    files = _results(app, run_id).files
    (stored,) = other.jobs.provider("server").stored_runs().runs
    with _held(monkeypatch, held) as entered:
        job = app.jobs.retrieve(app.records.get(run_id).attempt, files)
        assert entered.wait(DEADLINE_S)
        with pytest.raises(RequestRefusedError, match="can't change while"):
            other.jobs.relocate(run_id, here)
        with pytest.raises(RequestRefusedError, match="can't change while"):
            other.jobs.take_over(stored, here)
        assert app.records.get(run_id).run.request.input_folder == str(_case(app))
    _outcome(app, job)

    assert _names(_case(app) / "results" / run_id) == ["log", "result.json"]
    app.wait(lambda: removed_from_machine(app.records.get(run_id)))
    app.main_view.jobs.wait(DEADLINE_S)
    other.jobs.relocate(run_id, here)  # nothing holds the folder any more
    assert app.records.get(run_id).run.request.input_folder == str(here)


def test_a_run_whose_files_another_session_copies_keeps_its_folder_until_the_end(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy goes to the study's folder. No other copy, nor their removal, starts meanwhile."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    here = _new_folder(tmp_path, "here")
    files = _results(app, run_id).files
    (stored,) = other.jobs.provider("server").stored_runs().runs
    with _held(monkeypatch, "copy") as entered:
        copy = app.jobs.copy(run_id, files)
        assert entered.wait(DEADLINE_S)
        with pytest.raises(RequestRefusedError, match="can't change while"):
            other.jobs.relocate(run_id, here)
        with pytest.raises(RequestRefusedError, match="can't change while"):
            other.jobs.take_over(stored, here)
        with pytest.raises(RequestRefusedError, match="can't be removed while"):
            other.jobs.remove_copies(run_id)
        assert other.jobs.copy(run_id, files) is None
    _outcome(app, copy)

    assert len(app.jobs.copies(run_id)) == 1
    other.jobs.relocate(run_id, here)
    assert app.records.get(run_id).run.request.input_folder == str(here)


def test_a_run_that_another_app_of_this_computer_takes_over_leaves_the_first_one(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """Each app has its own records. The files come to the new one, which alone holds the run.

    The first one shows it ``taken_over``, and can take it back.
    """
    run_id = _ended(app, choose=True)
    here = _new_folder(tmp_path, "here")
    machine = attrs.evolve(app.machine, retrieve_choose_mb=2048)
    other = App(other_records, machine, case=here)

    assert _take_over(other, run_id, here) == run_id
    other.wait_for_transfer(run_id, TransferState.retrieved)
    _outcome(app, app.jobs.retrieve(app.records.get(run_id).attempt, _results(app, run_id).files))

    assert _names(here / "results" / run_id) == ["log", "result.json"]
    record = app.records.get(run_id)
    assert record.transfer is TransferState.taken_over
    assert record.transfer_reason is not None
    assert record.transfer_reason.startswith("Another app on this computer holds the run")
    assert not (_case(app) / "results").exists()
    app.machine = machine
    assert _take_over(app, run_id, _case(app)) == run_id
    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert _names(_case(app) / "results" / run_id) == ["log", "result.json"]


def test_no_other_session_uses_the_folder_of_a_run_during_its_takeover(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The takeover gives the run another folder: files would go to the old one."""
    ended = _ended(app, choose=True)
    files = _results(app, ended).files
    going_on = app.run("--wait-for", f"../{GATE}")
    app.wait_for(going_on, ExecutionState.running)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    here = _new_folder(tmp_path, "here")
    stored = {run.attempt.run_id: run for run in app.jobs.provider("server").stored_runs().runs}
    with _held(monkeypatch, "take_over"):
        jobs = [app.jobs.take_over(stored[run_id], here) for run_id in (ended, going_on)]
        assert other.jobs.retrieve(app.records.get(ended).attempt, files) is None
        assert other.jobs.copy(going_on, files) is None
        with pytest.raises(RequestRefusedError, match="can't be removed while"):
            other.jobs.remove_copies(going_on)
        with pytest.raises(RequestRefusedError, match="can't change while"):
            other.jobs.relocate(ended, here)
        with pytest.raises(RequestRefusedError, match="can't change while"):
            other.jobs.take_over(stored[ended], here)
        outcomes: list[object] = []
        for job in jobs:
            job.finished.connect(outcomes.append)
            job.failed.connect(outcomes.append)
    app.wait(lambda: len(outcomes) == len(jobs))
    assert sorted(map(str, outcomes)) == sorted([ended, going_on])

    other.jobs.relocate(going_on, _case(app))  # the takeover let it go
    assert app.records.get(going_on).run.request.input_folder == str(_case(app))


def test_a_takeover_fails_when_the_session_that_sent_the_run_retrieves_it_meanwhile(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run ends as the machine answers: its files go to the old folder, which stays the run's.

    The session that sends a run holds its claim, which doesn't refuse a takeover by itself.
    """
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    attempt = app.records.get(run_id).attempt
    app.main_view.jobs.wait(DEADLINE_S)
    claim = app.records.claim(attempt)  # as the other session does
    assert claim is not None
    take_over = PlainProvider.take_over

    def ended_meanwhile(provider: PlainProvider, ref: RunRef) -> Attempt:
        taken = take_over(provider, ref)
        app.records.observe(attempt, RunState(ExecutionState.completed, datetime.now(timezone.utc)))
        return taken

    monkeypatch.setattr(PlainProvider, "take_over", ended_meanwhile)
    try:
        error = _take_over(app, run_id, _new_folder(tmp_path, "here"))
    finally:
        claim.release()

    assert isinstance(error, RequestRefusedError)
    assert "can't change while" in str(error)
    assert app.records.get(run_id).run.request.input_folder == str(_case(app))


def test_a_run_whose_folder_is_being_removed_keeps_its_place_during_a_copy(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy began in another session before the run ended, and goes to the study's folder."""
    run_id = _ended(app, choose=True)
    app.machine = attrs.evolve(app.machine, remove_after_retrieval=True)
    attempt = app.records.get(run_id).attempt
    here = _new_folder(tmp_path, "here")
    copying = app.records.claim_copies(attempt)
    assert copying is not None
    try:
        with _held(monkeypatch, "remove") as entered:
            job = app.jobs.retrieve(attempt, _results(app, run_id).files)
            assert entered.wait(DEADLINE_S)
            with pytest.raises(RequestRefusedError, match="can't change while"):
                app.jobs.relocate(run_id, here)
            copying.release()
            app.jobs.relocate(run_id, here)
        _outcome(app, job)
    finally:
        copying.release()

    assert app.records.get(run_id).run.request.input_folder == str(here)


def test_the_copies_follow_the_folder_that_another_session_gave_the_run(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It changed just before the claim: the copy, then the removal, use the new folder."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    files = _results(app, run_id).files
    claim_copies = RunRecordTable.claim_copies
    folders = [_new_folder(tmp_path, "first"), _new_folder(tmp_path, "second")]

    def moved_meanwhile(records: RunRecordTable, attempt: Attempt) -> Optional[FileClaim]:
        records.relocate(attempt.run_id, LocalPath(str(folders[0])))
        return claim_copies(records, attempt)

    monkeypatch.setattr(RunRecordTable, "claim_copies", moved_meanwhile)
    _outcome(app, app.jobs.copy(run_id, files))
    first, second = (folder / "results" / run_id / "copies" for folder in folders)
    assert len(_names(first)) == 1

    shutil.copytree(first, second)
    folders.reverse()
    _outcome(app, app.jobs.remove_copies(run_id))

    assert not second.exists()
    assert len(_names(first)) == 1


def test_another_session_copies_nothing_while_the_copies_are_removed(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The removal would delete the folder that the new copy fills."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.wait((app.folder(run_id) / "run" / "log").exists)
    files = _results(app, run_id).files
    _outcome(app, app.jobs.copy(run_id, files))
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    entered, release = threading.Event(), threading.Event()
    rmtree = shutil.rmtree

    def held(path: Path) -> None:
        entered.set()
        assert release.wait(DEADLINE_S)
        rmtree(path)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", held)
        removal = app.jobs.remove_copies(run_id)
        try:
            assert entered.wait(DEADLINE_S)
            assert other.jobs.copy(run_id, files) is None
        finally:
            release.set()
        _outcome(app, removal)

    _outcome(other, other.jobs.copy(run_id, files))
    assert len(app.jobs.copies(run_id)) == 1


@pytest.mark.parametrize("action", ["copy", "remove_copies", "take_over"])
def test_a_job_that_can_t_start_lets_the_run_go(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    """Else every session would refuse the run's folder until the app closes."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.main_view.jobs.wait(DEADLINE_S)
    (stored,) = app.jobs.provider("server").stored_runs().runs
    here = _new_folder(tmp_path, "here")
    clicks: dict[str, Callable[[], object]] = {
        "copy": lambda: app.jobs.copy(run_id, ()),
        "remove_copies": lambda: app.jobs.remove_copies(run_id),
        "take_over": lambda: app.jobs.take_over(stored, here),
    }

    def no_thread(*_args: object) -> None:
        msg = "can't start new thread"
        raise RuntimeError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(type(app.main_view.jobs), "start", no_thread)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            clicks[action]()

    app.jobs.relocate(run_id, here)
    assert app.records.get(run_id).run.request.input_folder == str(here)


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anywhere")
def test_a_result_in_a_folder_that_can_t_be_read_isn_t_known_to_be_there(tmp_path: Path) -> None:
    """It is an answer, not an error, as ``Path.is_file`` gives before Python 3.14."""
    folder = _new_folder(tmp_path, "results")
    (folder / "log").touch()
    assert jobs_module.in_place(folder, PurePosixPath("log"))
    folder.chmod(0)
    try:
        assert not jobs_module.in_place(folder, PurePosixPath("log"))
    finally:
        folder.chmod(0o700)


def _notices(app: App, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Return the list that gets the text of each notification of the app."""
    texts: list[str] = []

    def notify(text: str, _severity: LogType) -> None:
        texts.append(text)

    monkeypatch.setattr(app.main_view, "notify", notify)
    return texts


@pytest.mark.parametrize(
    ("cause", "reason"),
    [
        ("machine gone", "The machine server is no longer in the list of machines."),
        ("run gone", "no longer exists"),
        ("folder gone", "nowhere"),
        ("defect", "a defect"),
    ],
)
def test_a_retrieved_run_stays_so_when_its_files_don_t_come_again(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cause: str, reason: str
) -> None:
    """``failed``, it would hold its machine again, maybe at a new address."""
    run_id = _ended(app)
    before = app.wait_for_transfer(run_id, TransferState.retrieved)
    files = _results(app, run_id).files
    notices = _notices(app, monkeypatch)
    into = tmp_path / "nowhere" if cause == "folder gone" else _new_folder(tmp_path, "chosen")
    if cause == "machine gone":
        app.machine = attrs.evolve(app.machine, name="other")
    elif cause == "run gone":
        shutil.rmtree(app.folder(run_id))
    elif cause == "defect":

        def broken(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError(reason)

        monkeypatch.setattr(PlainProvider, "retrieve", broken)

    job = app.jobs.retrieve(before.attempt, files, into)
    assert job is not None
    errors: list[Exception] = []
    job.failed.connect(errors.append)
    _outcome(app, job)

    assert errors == []  # the app would show it beside the notification
    record = app.records.get(run_id)
    assert record.transfer_reason is not None
    assert reason in record.transfer_reason
    assert attrs.evolve(record, transfer_reason=None) == before  # its choice of files too
    assert app.records.holding("server") == ()
    app.wait(lambda: bool(notices))
    assert notices == [
        f"The files chosen of the run {run_id} didn't all come: {record.transfer_reason}"
    ]


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retrieved_run_stays_so_when_its_machine_never_answers(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Such as at the new address of a machine that moved."""
    run_id = _ended(app)
    before = app.wait_for_transfer(run_id, TransferState.retrieved)
    files = _results(app, run_id).files
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    _outcome(app, app.jobs.retrieve(before.attempt, files, tmp_path))

    record = app.records.get(run_id)
    assert "refused" in (record.transfer_reason or "")
    assert attrs.evolve(record, transfer_reason=None) == before
    assert app.records.holding("server") == ()


def test_a_retrieved_run_keeps_the_choice_whose_files_came_but_weren_t_noted(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The machine refuses its last step: the files are where the user chose, and stay found."""
    run_id = _ended(app)
    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    files = _results(app, run_id).files
    notices = _notices(app, monkeypatch)
    retrieve = PlainProvider.retrieve

    def not_noted(*args: Any, **options: Any) -> None:  # noqa: ANN401 (retrieve's own)
        retrieve(*args, **options)
        msg = "the machine's disk is full"
        raise ProviderError(msg)

    monkeypatch.setattr(PlainProvider, "retrieve", not_noted)

    _outcome(app, app.jobs.retrieve(record.attempt, files, tmp_path))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.retrieved
    assert record.choice is not None
    assert record.choice.into is not None
    assert _names(Path(record.choice.into)) == ["log", "result.json"]
    app.wait(lambda: bool(notices))
    (notice,) = notices
    assert f"the run {run_id} are on this computer" in notice
    assert notice.endswith(": the machine's disk is full")


def test_a_retrieved_run_gets_its_choice_back_after_a_stop_of_the_app(
    app: App, tmp_path: Path
) -> None:
    """The next Open goes on with the choice that the stop cut, and finds no run to retrieve."""
    run_id = _ended(app)
    files = _results(app, run_id).files
    attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    _outcome(app, app.jobs.retrieve(attempt, files, _new_folder(tmp_path, "first")))
    before = app.records.get(run_id)
    _cut_choice(app, run_id, files, _new_folder(tmp_path, "second"))
    shutil.rmtree(app.folder(run_id))

    app.jobs.follow([run_id])

    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    assert "no longer exists" in (record.transfer_reason or "")
    assert record.choice == before.choice
    assert app.records.holding("server") == ()


def test_a_retrieved_run_keeps_the_choice_whose_files_came_before_a_stop(
    app: App, tmp_path: Path
) -> None:
    """The app stops once they are here, before the retrieval ends: the next Open finds them."""
    run_id = _ended(app)
    files = _results(app, run_id).files
    attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    _outcome(app, app.jobs.retrieve(attempt, files, _new_folder(tmp_path, "chosen")))
    choice = app.records.get(run_id).choice
    _cut(app, run_id)
    shutil.rmtree(app.folder(run_id))

    app.jobs.follow([run_id])

    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    assert "no longer exists" in (record.transfer_reason or "")
    assert choice is not None
    assert record.choice == choice


def test_a_retrieved_run_abandoned_during_its_retrieval_keeps_the_new_choice(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Another session abandoned it: followed again, its files come where the user chose."""
    run_id = _ended(app)
    files = _results(app, run_id).files
    attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt

    def abandoned_meanwhile(*_args: Any, **_options: Any) -> None:  # noqa: ANN401 (retrieve's own)
        app.records.set_transfer(attempt, TransferState.abandoned, datetime.now(timezone.utc))
        msg = "no answer"
        raise ProviderError(msg)

    monkeypatch.setattr(PlainProvider, "retrieve", abandoned_meanwhile)

    _outcome(app, app.jobs.retrieve(attempt, files, tmp_path))

    record = app.records.get(run_id)
    assert record.transfer is TransferState.abandoned
    assert record.choice is not None
    assert record.choice.into == LocalPath(str(tmp_path / run_id))


def test_a_run_taken_over_after_its_retrieval_fails_as_a_new_one(app: App, tmp_path: Path) -> None:
    """Its files never came into the folder given: a stop doesn't make it ``retrieved`` there."""
    run_id = _ended(app)
    files = _results(app, run_id).files
    attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    _outcome(app, app.jobs.retrieve(attempt, files))  # notes that the run was retrieved
    taken = _new_folder(tmp_path, "taken")
    assert _take_over(app, run_id, taken) == run_id
    app.wait((taken / "results" / run_id / "result.json").is_file)
    app.main_view.jobs.wait(DEADLINE_S)
    _cut(app, run_id)
    shutil.rmtree(app.folder(run_id))

    app.jobs.follow([run_id])

    app.wait_for_transfer(run_id, TransferState.failed)
