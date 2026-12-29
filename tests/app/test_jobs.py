"""The jobs start each run recorded and in the study first, follow it, and find it after Open.

Each test runs the fake solver of ``examples/`` for real, detached, through ``RunJobs`` and a
main view that no toolkit shows: on this computer, or over the fake ``ssh``.
"""

from __future__ import annotations

import contextlib
import errno
import itertools
import json
import logging
import os
import platform
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional, Union

import attrs
import pytest
from composeui.core.application import Application
from composeui.core.jobs import JobCanceledError
from composeui.core.model import DatabaseVersionError
from composeui.core.services import ServiceError
from composeui.core.view import MainView

from composeui_hpc.app import (
    RetrievalChoice,
    RunChecks,
    RunJobs,
    RunRecordTable,
    removed_from_machine,
)
from composeui_hpc.app import checks as checks_module
from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.app.checks import Round, refuse_changed
from composeui_hpc.app.jobs import (
    LogConnection,
    LogEvent,
    LogGone,
    LogStream,
    LogText,
    can_cancel,
    can_copy,
    can_retry,
    stream_log,
)
from composeui_hpc.app.records import ended_in, note_launch, started_next
from composeui_hpc.runner.bookings import BOOKINGS_FOLDER, BookingError
from composeui_hpc.runner.inputs import KEPT_INPUTS
from composeui_hpc.runner.machines import check_change
from composeui_hpc.runner.model import (
    SSH,
    WSL,
    Attempt,
    ConnectionState,
    EarlierInput,
    ExecutionState,
    InputPaths,
    Local,
    LocalPath,
    Machine,
    Resources,
    Run,
    RunRef,
    RunRequest,
    RunState,
    TransferState,
)
from composeui_hpc.runner.providers import (
    EarlierRunGoneError,
    ObservedRun,
    PlainProvider,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunTakenOverError,
    StoredRun,
    WaitingForCoresError,
)
from composeui_hpc.runner.runfolder import (
    RequestFile,
    RunFolderExistsError,
    create_run_folder,
    run_script,
)
from composeui_hpc.runner.serialization import to_json
from composeui_hpc.runner.transfers import (
    SMALL_TRANSFER_BYTES,
    DestinationMissingError,
    FileList,
    InputsError,
    ListedFile,
    NotEnoughSpaceError,
    build_file_list,
    machine_path,
)
from composeui_hpc.runner.transport import (
    ConnectionFailedError,
    FileDate,
    InputChangedError,
    LocalTransport,
    SSHErrorKind,
    SSHTransport,
    TransportError,
)
from tests.app.runs import (
    DEADLINE_S,
    GATE,
    RECORDS_FILES,
    App,
    CountedChecks,
    plain,
    request,
    update_records,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator, Sequence

    from composeui.core.jobs import Job
    from composeui.core.view import LogType

    from composeui_hpc.app import RunRecord
    from composeui_hpc.runner.locks import FileClaim
    from composeui_hpc.runner.providers import RunResults


ENDED = tuple(state for state in ExecutionState if state.ended)

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)


def _provider(machine: Machine) -> PlainProvider:
    transport = SSHTransport("server") if isinstance(machine.kind, SSH) else LocalTransport()
    return PlainProvider(machine, transport, computer="laptop")


def _workspace(app: App) -> list[Path]:
    """Return the run folders of the workspace: a big input sent stays there for the next runs."""
    workspace = Path(app.machine.workspace.as_posix())
    return [path for path in workspace.iterdir() if path.name != KEPT_INPUTS]


def test_an_app_that_runs_no_service_of_its_checks_logs_why(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    """An app that doesn't pass the checks' service to ``run(services=[...])`` logs why."""
    checks = CountedChecks(app.records, lambda: [app.machine], computer="laptop", remote_log=None)
    # an app that ComposeUI built, as ``run`` builds it, without the service
    main_view = Application(build_main_view=MainView).main_view
    forgot = App(app.records, app.machine, main_view, checks=checks)

    def refused() -> list[BaseException]:
        return [
            record.exc_info[1]
            for record in caplog.records
            if isinstance(record.exc_info, tuple) and isinstance(record.exc_info[1], ServiceError)
        ]

    with caplog.at_level(logging.ERROR):
        forgot.jobs = RunJobs(main_view, app.records, checks, forgot.study.append)
        forgot.wait(lambda: bool(refused()))

    assert "`run(services=[...])`" in str(refused()[0])


def test_a_run_is_recorded_and_in_the_study_before_anything_is_sent(app: App) -> None:
    """A crash during the send leaves a run that the app knows, and that Open finds again."""
    seen: list[tuple[TransferState, list[Path]]] = []

    def add_to_study(run_id: str) -> None:
        seen.append((app.records.get(run_id).transfer, _workspace(app)))
        app.study.append(run_id)

    app.jobs = RunJobs(app.main_view, app.records, app.checks, add_to_study)

    run_id = app.run()

    assert seen == [(TransferState.waiting_to_send, [])]
    assert app.study == [run_id]
    assert app.wait_for(run_id, ExecutionState.completed).exit_code == 0
    app.wait_unchecked("server")  # nothing goes on: the checks stop
    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    assert record.connection is ConnectionState.connected


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_machine_that_doesn_t_answer_refuses_the_run_and_records_nothing(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No run is made: the app shows the reason, and Test connection helps."""
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, ConnectionFailedError)
    assert app.study == []


def test_a_request_for_a_machine_no_longer_listed_is_refused(app: App) -> None:
    """The machine was removed while the study still named it."""
    error = app.outcome(app.jobs.run(request(machine="removed")))

    assert isinstance(error, RequestRefusedError)
    assert "removed" in str(error)
    assert app.study == []


def test_a_run_continues_an_earlier_one_from_its_files_on_the_machine(app: App) -> None:
    """The later run reads the earlier run's file, copied on the machine; nothing is sent."""
    first = app.run("--steps", "1")
    app.wait_for(first, ExecutionState.completed)
    earlier = EarlierInput(app.records.get(first).attempt.folder, PurePosixPath("result.json"))

    second = app.run(f"../earlier/{first}/result.json", earlier_inputs=(earlier,))

    app.wait_for(second, ExecutionState.completed)
    assert "1 steps" in (app.folder(second) / "run" / "log").read_text()


def test_an_input_from_an_earlier_run_that_is_gone_refuses_the_run_and_records_nothing(
    app: App,
) -> None:
    """The check runs before the record: the app can send the file as an input instead."""
    first = app.run("--steps", "1")
    app.wait_for(first, ExecutionState.completed)
    folder = app.records.get(first).attempt.folder
    shutil.rmtree(app.folder(first))
    started = attrs.evolve(
        request(), earlier_inputs=(EarlierInput(folder, PurePosixPath("result.json")),)
    )

    error = app.outcome(app.jobs.run(started))

    assert isinstance(error, EarlierRunGoneError)
    assert app.study == [first]


def test_a_retry_whose_earlier_run_is_gone_is_refused_before_its_attempt_is_recorded(
    app: App,
) -> None:
    """The retry copies again from the earlier run: once it is gone, no attempt is made."""
    first = app.run("--steps", "1")
    app.wait_for(first, ExecutionState.completed)
    earlier = EarlierInput(app.records.get(first).attempt.folder, PurePosixPath("result.json"))
    second = app.run(
        "--exit-code", "3", f"../earlier/{first}/result.json", earlier_inputs=(earlier,)
    )
    app.wait_for(second, ExecutionState.failed)
    shutil.rmtree(app.folder(first))

    error = app.outcome(app.jobs.retry(second, Resources()))

    assert isinstance(error, EarlierRunGoneError)
    assert [record.attempt.number for record in app.records.attempts(second)] == [1]


def test_a_retry_that_another_session_starts_at_the_same_time_is_refused_here(
    app: App,
) -> None:
    """Both would make the attempt 2: the one that claims it first sends it, the other says why.

    The test holds the attempt's claim, as the other session would.
    """
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for(run_id, ExecutionState.failed)
    claim = app.records.claim(attrs.evolve(app.records.get(run_id).attempt, number=2))
    assert claim is not None
    try:
        error = app.outcome(app.jobs.retry(run_id, Resources()))
    finally:
        claim.release()

    assert isinstance(error, RequestRefusedError)
    assert str(error) == (f"Another session or app on this computer is sending the run {run_id}.2.")
    assert [record.attempt.number for record in app.records.attempts(run_id)] == [1]


def test_a_retry_that_another_session_has_just_started_is_refused_here_without_its_call(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other session recorded the attempt 2, and its send failed, during this one's checks.

    Its claim is free: this retry is refused as the attempt is recorded, and the app hears of
    the attempt from the other session only.
    """
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: bool(app.ended))  # its retrieval and its call have ended
    ended = list(app.ended)
    claim = RunRecordTable.claim

    def started_meanwhile(records: RunRecordTable, claimed: Attempt) -> Optional[FileClaim]:
        if claimed.number == 2 and records.get(run_id).attempt.number == 1:
            now = datetime.now(timezone.utc)
            records.add_attempt(claimed, now)
            records.set_transfer(claimed, TransferState.failed, now)
        return claim(records, claimed)

    monkeypatch.setattr(RunRecordTable, "claim", started_meanwhile)
    error = app.outcome(app.jobs.retry(run_id, Resources()))
    app.main_view.jobs.wait(DEADLINE_S)

    assert isinstance(error, RequestRefusedError)
    assert str(error) == (
        f"Another session or app on this computer has just started the run {run_id}.2."
    )
    assert app.ended == ended


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_send_dropped_each_time_is_failed_with_no_folder_left(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After its retries from the start, the run is failed with the reason, and nothing is left."""
    case = tmp_path / "case"
    case.mkdir()
    (case / "mesh.med").write_bytes(b"\x01" * 2_000_000)
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
    # the folder's creation sends a few kB: the drop comes while sending the mesh
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=1000000")

    error = app.outcome(app.jobs.run(request(), build_file_list(case)))

    assert isinstance(error, ConnectionFailedError)
    (run_id,) = app.study
    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason is not None
    assert "ssh failed" in record.transfer_reason
    assert record.execution is None
    assert _workspace(app) == []


# tar, as the send runs it: its first call fails, as a dropped connection does
_TAR_FAILS_ONCE = """if [ "$1" = -C ] && [ ! -e "{marks}/tar" ]; then
  : > "{marks}/tar"; cat > /dev/null; echo "tar: connection lost" >&2; exit 2
fi
exec {tar} "$@"
"""
# mv, as a removal runs it to hide the run folder: the failed send's own one fails
_MV_FAILS_ONCE = """case "$*" in *.removing-*)
  [ -e "{marks}/mv" ] || {{ : > "{marks}/mv"; echo "mv: connection lost" >&2; exit 1; }}
esac
exec {mv} "$@"
"""


def test_a_dropped_send_is_tried_again_from_the_start_and_the_run_starts(
    app: App, tmp_path: Path, on_path: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop also cut the failed send's removal: the retry removes the folder first.

    The app's files are sent again with the inputs.
    """
    marks = tmp_path / "marks"
    marks.mkdir()
    tar, mv = shutil.which("tar"), shutil.which("mv")
    assert tar is not None
    assert mv is not None
    on_path("tar", _TAR_FAILS_ONCE.format(marks=marks, tar=tar))
    on_path("mv", _MV_FAILS_ONCE.format(marks=marks, mv=mv))
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.json").write_text("{}")
    app.jobs = RunJobs(
        app.main_view,
        app.records,
        app.checks,
        app.study.append,
        run_files=lambda _attempt: {"app.json": b'{"steps": 2}'},
    )

    error = app.outcome(app.jobs.run(request("app.json"), build_file_list(case)))

    assert error == app.study[0]
    assert {path.name for path in marks.iterdir()} == {"tar", "mv"}  # both failed
    app.wait_for(app.study[0], ExecutionState.completed)
    assert "step 2/2" in (app.folder(app.study[0]) / "run" / "log").read_text()


def test_a_send_refused_by_the_machine_is_failed_at_once(app: App, tmp_path: Path) -> None:
    """Only a dropped connection is tried again: the free space won't grow by itself."""
    (tmp_path / "case.json").write_text("{}")
    huge = ListedFile(
        tmp_path / "case.json", PurePosixPath("inputs/case.json"), 10**18, FileDate(10**18, 0)
    )

    error = app.outcome(app.jobs.run(request(), FileList((huge,))))

    assert isinstance(error, NotEnoughSpaceError)
    record = app.records.get(app.study[0])
    assert record.transfer is TransferState.failed
    assert record.transfer_reason is not None
    assert "GB needed" in record.transfer_reason
    assert app.ended == [(record.attempt.name, TransferState.failed)]


def test_a_run_whose_send_failed_is_free_while_the_app_hears_of_it(
    app: App, tmp_path: Path
) -> None:
    """The retry shows ``failed``: a new input folder and Retry work while the app hears of it.

    The send writes its last state and lets the run go in one step, then calls the app.
    """
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait(lambda: len(app.ended) == 1)
    (tmp_path / "case.json").write_text("{}")
    huge = ListedFile(
        tmp_path / "case.json", PurePosixPath("inputs/case.json"), 10**18, FileDate(10**18, 0)
    )
    entered, release = threading.Event(), threading.Event()

    def held(record: RunRecord) -> None:
        if record.transfer is TransferState.failed:
            entered.set()
            assert release.wait(DEADLINE_S)

    app.on_ended = held
    job = app.jobs.retry(run_id, Resources(), FileList((huge,)))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    try:
        app.wait(entered.is_set)
        assert app.records.get(run_id).transfer is TransferState.failed
        app.jobs.relocate(run_id, elsewhere)
        retried = app.jobs.retry(run_id, Resources())
        assert retried is not None
        outcome: list[object] = []
        retried.finished.connect(outcome.append)
        retried.failed.connect(outcome.append)
    finally:
        release.set()

    assert isinstance(app.outcome(job), NotEnoughSpaceError)
    app.wait(lambda: bool(outcome))
    assert outcome == [run_id]
    third = app.wait_for_transfer(run_id, TransferState.retrieved)
    assert third.attempt.request.input_folder == str(elsewhere)
    app.wait(lambda: len(app.ended) == 3)  # the call comes after the state
    assert app.ended[1:] == [
        (f"{run_id}.2", TransferState.failed),
        (f"{run_id}.3", TransferState.retrieved),
    ]


def test_a_study_that_can_t_add_the_run_fails_it_before_the_send(app: App) -> None:
    """The run would be in no study, so Open would never find it: it is not sent."""

    def full_study(_run_id: str) -> None:
        msg = "the study's database is full"
        raise OSError(msg)

    app.jobs = RunJobs(app.main_view, app.records, app.checks, full_study)

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, OSError)
    assert _workspace(app) == []


def test_a_run_id_recorded_already_is_drawn_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another machine gave the same ID: the second run gets a new one, and both are kept.

    The claim that the second run took on the ID drawn first is let go: the first run's own
    retrieval takes it.
    """
    drawn = iter(["00000000", "00000000", "11111111"])

    def token_hex(_nbytes: int) -> str:
        return next(drawn)

    monkeypatch.setattr("secrets.token_hex", token_hex)
    now = datetime.now(timezone.utc)
    app.checks.clock = lambda: now
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    first = app.run()

    second = app.run()

    assert first.endswith("-00000000")
    assert second.endswith("-11111111")
    assert app.study == [first, second]
    app.wait_for_transfer(first, TransferState.retrieved)


def _with_cores(machine: Machine, cores: tuple[int, ...]) -> Machine:
    """Return ``machine`` with ``cores`` of this computer: its runs wait for them."""
    return Machine(
        name=machine.name,
        kind=Local(cores=cores),
        workspace=machine.workspace,
        tmpdir=machine.tmpdir,
        environments=machine.environments,
        remove_after_retrieval=machine.remove_after_retrieval,
    )


def test_a_run_waits_for_its_cores_and_starts_once_they_are_free(app: App) -> None:
    """The checking job launches a waiting run as soon as a run on its cores has ended.

    Until then, each round tries it, and it keeps waiting.
    """
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)

    second = app.run()

    app.wait_for(second, ExecutionState.waiting_for_cores)
    # a round that began after the wait was recorded has ended: it tried the run, cores taken.
    # The machine's rounds come one at a time, so the second one from now began after it
    begun = len(app.checks.rounds)
    app.wait(lambda: len(app.checks.rounds) >= begun + 2)
    assert all(each.refusal is None for each in app.checks.rounds)
    assert app.checks.errors == ()
    waiting = app.records.get(second).execution
    assert waiting is not None
    assert waiting.execution is ExecutionState.waiting_for_cores
    (app.folder(first) / GATE).touch()
    app.wait_for(first, ExecutionState.completed)
    app.wait_for(second, ExecutionState.completed)


#: another app on this computer, which records a launched run in the records' file, then stops
_OTHER_APP = """
import sys
from datetime import datetime, timezone
from pathlib import Path

from composeui.core.sqlitemodel import DatabaseModel, shared

from composeui_hpc.app import RunRecords
from composeui_hpc.runner.model import Attempt, ExecutionState, Run, RunState, TransferState
from composeui_hpc.runner.serialization import from_json


class Model(DatabaseModel):
    runs = shared(RunRecords, location=Path(sys.argv[1]))


model = Model()
records = model.runs.records
attempt = from_json(sys.stdin.read(), Attempt)
now = datetime.now(timezone.utc)
records.add(Run(id=attempt.run_id, request=attempt.request, computer="laptop"), attempt, now)
records.set_transfer(attempt, TransferState.sent, now)
records.observe(attempt, RunState(ExecutionState.unknown, now))
model.close()
"""


def test_a_run_that_another_app_launched_is_checked_without_a_change_here(app: App) -> None:
    """Another app on this computer writes the records' file, and stops: nothing tells it here.

    The service looks at the records every ``every`` seconds, and reads the run to its end.
    """
    attempt = _attempt(app, "elsewhere")
    provider = _provider(app.machine)
    provider.send(attempt)
    provider.launch(attempt)

    subprocess.run(  # noqa: S603 (this Python, on the test's own script)
        [sys.executable, "-c", _OTHER_APP, str(RECORDS_FILES[app.records])],
        input=to_json(attempt),
        text=True,
        check=True,
        timeout=DEADLINE_S,
    )

    assert app.wait_for("elsewhere", ExecutionState.completed).exit_code == 0


# the job's thread raises the error again, once ComposeUI has ended the task's repeat
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_round_s_programming_error_doesn_t_stop_the_checks_of_its_machine(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ComposeUI ends the repeat of a job that raises such an error, without ``finished``.

    The service's next look checks the machine again, and reads the run to its end.
    """
    read_states = RunChecks.read_states
    broken = threading.Event()

    def once_broken(
        checks: RunChecks,
        records: RunRecordTable,
        machine: str,
        taken_over: Callable[[Attempt], None],
    ) -> Round:
        if not broken.is_set():
            broken.set()
            msg = "a bug of the provider"
            raise TypeError(msg)
        return read_states(checks, records, machine, taken_over)

    monkeypatch.setattr(RunChecks, "read_states", once_broken)

    run_id = app.run()

    assert app.wait_for(run_id, ExecutionState.completed).exit_code == 0
    assert [type(error) for error in app.checks.errors] == [TypeError]


def test_the_checks_stop_once_a_newer_app_updated_the_records(
    app: App,
    caplog: pytest.LogCaptureFixture,
    updated_records: Callable[[RunRecordTable], RunRecordTable],
) -> None:
    """The log says it once, not at each check, and the run goes on: the new app reads its end."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    folder = app.folder(run_id)

    try:
        update_records(app.records)
        _wait_for_the_stop(app, app.checks)
        assert _stops_said(caplog) == 1
        restarted = App(updated_records(app.records), app.machine)
        restarted.wait_checked("server")
    finally:
        (folder / GATE).touch()
    assert restarted.wait_for(run_id, ExecutionState.completed).exit_code == 0


def test_the_checks_stop_on_updated_records_also_when_no_run_goes_on(
    app: App, caplog: pytest.LogCaptureFixture
) -> None:
    """No machine is checked then: only the service's look at the records can find the update."""
    assert app.checked() == frozenset()

    update_records(app.records)

    _wait_for_the_stop(app, app.checks)
    assert _stops_said(caplog) == 1


def test_the_log_says_once_that_the_checks_of_two_machines_stop(
    app: App, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Both machines are read during the update: each of the two reads fails."""
    release = threading.Event()
    reading: set[str] = set()
    read_states = RunChecks.read_states

    def held(
        checks: RunChecks,
        records: RunRecordTable,
        machine: str,
        taken_over: Callable[[Attempt], None],
    ) -> Round:
        reading.add(machine)
        assert release.wait(DEADLINE_S)
        return read_states(checks, records, machine, taken_over)

    monkeypatch.setattr(RunChecks, "read_states", held)
    machines = [app.machine, attrs.evolve(app.machine, name="other")]
    monkeypatch.setattr(app.checks, "machines", lambda: machines)
    now = datetime.now(timezone.utc)
    try:
        for machine in machines:
            attempt = _attempt(app, f"on-{machine.name}")
            attempt = attrs.evolve(attempt, request=request(machine=machine.name))
            run = Run(id=attempt.run_id, request=attempt.request, computer="laptop")
            app.records.add(run, attempt, now)
            app.records.set_transfer(attempt, TransferState.sent, now)
            app.records.observe(attempt, RunState(ExecutionState.unknown, now))
        app.wait(lambda: reading == {"server", "other"})
        update_records(app.records)
    finally:
        release.set()

    _wait_for_the_stop(app, app.checks)
    assert len(app.checks.errors) == 2
    assert _stops_said(caplog) == 1


def _stops_said(caplog: pytest.LogCaptureFixture) -> int:
    """Return how many times the log says that the service stops its checks."""
    messages = [record.getMessage() for record in caplog.records]
    return sum("no longer checks the runs" in message for message in messages)


def _wait_for_the_stop(app: App, checks: RunChecks) -> None:
    """Wait until the service of ``checks`` looks at nothing, its last rounds over."""
    deadline = time.monotonic() + DEADLINE_S
    while app.outcome(app.main_view.jobs.start(_still_checks, checks)):
        assert time.monotonic() < deadline, "the service still checks"


def _still_checks(job: Job[bool, None], checks: RunChecks) -> bool:
    return checks.service.call(
        job,
        lambda checker: (
            checker._looking.is_repeating  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            or any(
                task.is_repeating or task.is_running
                for task in checker._tasks.values()  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]
            )
        ),
    )


def test_a_run_started_next_is_launched_first_also_when_moved_during_a_read(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round that frees the cores reads the line once it has written the states.

    A run that doesn't wait for its cores can't start next.
    """
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.checks.clock = clock
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    runs = [first]
    try:
        second = app.run("--wait-for", f"../{GATE}")
        third = app.run("--wait-for", f"../{GATE}")
        runs += [second, third]
        app.wait_for(second, ExecutionState.waiting_for_cores)
        app.wait_for(third, ExecutionState.waiting_for_cores)
        with pytest.raises(RequestRefusedError, match="doesn't wait for its cores"):
            app.jobs.start_next(first)
        with pytest.raises(KeyError):
            app.jobs.start_next("never-recorded")
        # the first run ends during a read of the states, and the user starts the third run next
        # before that read returns: no round before it can find the first run's core free
        observe = PlainProvider.observe
        moved: list[None] = []

        def read(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
            if moved:
                return observe(provider, refs)
            (app.folder(first) / GATE).touch()
            deadline = time.monotonic() + DEADLINE_S
            while (app.folder(first) / "state").read_text().strip() != "ended":
                assert time.monotonic() < deadline, "the first run didn't end"
                time.sleep(0.01)
            found = observe(provider, refs)
            # from the checking job's thread: its record's write is all that it does
            app.jobs.start_next(third)
            moved.append(None)
            return found

        monkeypatch.setattr(PlainProvider, "observe", read)

        app.wait_for(third, ExecutionState.running)
        waiting = app.records.get(second).execution
        assert waiting is not None
        assert waiting.execution is ExecutionState.waiting_for_cores
    finally:
        for run_id in runs:  # each held run ends, also when an assertion fails
            (app.folder(run_id) / GATE).touch()
    for run_id in runs:
        app.wait_for(run_id, ExecutionState.completed)


def _end(app: App, run_id: str) -> None:
    """End a held run, and wait until its ``exit_code`` is written: its cores are then free."""
    (app.folder(run_id) / GATE).touch()
    deadline = time.monotonic() + DEADLINE_S
    while not (app.folder(run_id) / "exit_code").exists():
        assert time.monotonic() < deadline, f"{run_id} didn't end"
        time.sleep(0.01)


def test_cores_freed_during_a_round_go_to_the_run_ahead_not_to_one_behind(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run started next waits; the run ahead of it in the line ends: the other still waits.

    The round that found the run ahead waiting doesn't give the freed core to the run behind
    it: the next round launches the run ahead.
    """
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.checks.clock = clock
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    runs = [first]
    try:
        second = app.run("--wait-for", f"../{GATE}")
        third = app.run("--wait-for", f"../{GATE}")
        runs += [second, third]
        app.wait_for(second, ExecutionState.waiting_for_cores)
        app.wait_for(third, ExecutionState.waiting_for_cores)
        app.jobs.start_next(third)
        # the first run ends once a round has found the third waiting, before it tries the second
        launch = PlainProvider.launch
        ended: list[None] = []

        def launched(provider: PlainProvider, attempt: Attempt) -> RunRef:
            try:
                return launch(provider, attempt)
            except WaitingForCoresError:
                if attempt.run_id == third and not ended:
                    _end(app, first)
                    ended.append(None)
                raise

        monkeypatch.setattr(PlainProvider, "launch", launched)

        app.wait_for(third, ExecutionState.running)
        assert ended
        waiting = app.records.get(second).execution
        assert waiting is not None
        assert waiting.execution is ExecutionState.waiting_for_cores
    finally:
        for run_id in runs:  # each held run ends, also when an assertion fails
            (app.folder(run_id) / GATE).touch()
    for run_id in runs:
        app.wait_for(run_id, ExecutionState.completed)


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_small_run_that_passes_a_waiting_one_uses_up_the_cores_free_at_its_wait(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run behind it doesn't take the core of a run that ends later in the same round."""
    app.machine = _with_cores(app.machine, tuple(sorted(os.sched_getaffinity(0))[-2:]))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.checks.clock = clock
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    held = [app.run("--wait-for", f"../{GATE}") for _ in range(2)]
    for run_id in held:
        app.wait_for(run_id, ExecutionState.running)
    runs = list(held)
    try:
        big = app.run("--wait-for", f"../{GATE}", threads=2)
        small = app.run("--wait-for", f"../{GATE}")
        last = app.run("--wait-for", f"../{GATE}")
        runs += [big, small, last]
        for run_id in (big, small, last):
            app.wait_for(run_id, ExecutionState.waiting_for_cores)
        # a round is counted by its read. The second held run ends once small is launched
        observe, launch = PlainProvider.observe, PlainProvider.launch
        rounds: list[None] = []
        ended_in: list[int] = []
        last_tried_in: list[int] = []

        def read(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
            rounds.append(None)
            return observe(provider, refs)

        def launched(provider: PlainProvider, attempt: Attempt) -> RunRef:
            if attempt.run_id == last:
                last_tried_in.append(len(rounds))
            ref = launch(provider, attempt)
            if attempt.run_id == small and not ended_in:
                _end(app, held[1])
                ended_in.append(len(rounds))
            return ref

        monkeypatch.setattr(PlainProvider, "observe", read)
        monkeypatch.setattr(PlainProvider, "launch", launched)
        # one core frees up: big waits for two, and small takes it
        (app.folder(held[0]) / GATE).touch()

        app.wait_for(last, ExecutionState.running)
        assert ended_in
        assert ended_in[0] not in last_tried_in
        waiting = app.records.get(big).execution
        assert waiting is not None
        assert waiting.execution is ExecutionState.waiting_for_cores
    finally:
        for run_id in runs:  # each held run ends, also when an assertion fails
            (app.folder(run_id) / GATE).touch()
    for run_id in runs:
        app.wait_for(run_id, ExecutionState.completed)


def _wait_for_a_round(app: App) -> None:
    """Wait for the end of a round of the checks that starts after this call."""
    asked = len(app.checks.rounds)  # one can go on: the second to end starts after it
    app.wait(lambda: len(app.checks.rounds) >= asked + 2)


@pytest.fixture
def two_cores(app: App) -> tuple[int, int]:
    """Give the machine two cores, and the runs a clock that sorts them as they are made."""
    one, other = sorted(os.sched_getaffinity(0))[-2:]
    app.machine = _with_cores(app.machine, (one, other))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()
    app.checks.clock = lambda: start + timedelta(seconds=next(ticks))
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    return one, other


@pytest.fixture
def held_runs(app: App) -> Iterator[list[str]]:
    """Give the list of the test's runs: each held one ends, also when an assertion fails."""
    runs: list[str] = []
    yield runs
    for run_id in runs:
        (app.folder(run_id) / GATE).touch()
    for run_id in runs:
        app.wait_for(run_id, ExecutionState.completed)


def _execution(app: App, run_id: str) -> ExecutionState:
    execution = app.records.get(run_id).execution
    assert execution is not None
    return execution.execution


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
@pytest.mark.parametrize("names_its_cores", [False, True])
def test_the_cores_are_kept_for_the_run_started_next_until_another_one_is(
    app: App,
    two_cores: tuple[int, int],
    held_runs: list[str],
    names_its_cores: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Neither a run that waits behind it nor one started since takes the core that frees up.

    Once the user starts a small run next, the cores are no longer kept for the big one: the other
    small run passes it too. The big run may use both cores, whether it names them or not.
    """

    def run(threads: int = 1, allowed_cores: Optional[tuple[int, ...]] = None) -> str:
        run_id = app.run("--wait-for", f"../{GATE}", threads=threads, allowed_cores=allowed_cores)
        held_runs.append(run_id)
        return run_id

    first, second = run(), run()
    for run_id in (first, second):
        app.wait_for(run_id, ExecutionState.running)
    big = run(threads=2, allowed_cores=two_cores if names_its_cores else None)
    behind = run()
    for run_id in (big, behind):
        app.wait_for(run_id, ExecutionState.waiting_for_cores)
    app.jobs.start_next(big)
    _wait_for_a_round(app)  # a round under way at the click goes on with what it read

    _end(app, first)
    since = run()
    assert _execution(app, since) is ExecutionState.waiting_for_cores
    _wait_for_a_round(app)

    waiting = [_execution(app, run_id) for run_id in (big, behind, since)]
    assert waiting == [ExecutionState.waiting_for_cores] * 3

    app.jobs.start_next(since)
    app.wait_for(since, ExecutionState.running)
    _end(app, second)
    app.wait_for(behind, ExecutionState.running)
    assert _execution(app, big) is ExecutionState.waiting_for_cores


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
@pytest.mark.usefixtures("two_cores")
def test_another_run_started_next_as_a_round_reads_the_line_lets_no_small_run_pass(
    app: App, held_runs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round has read the run started next, and not the line: it goes on as before the click.

    Two runs take both cores each: the first one is started next, then the other one.
    """
    held_runs.extend(
        app.run("--wait-for", f"../{GATE}", threads=threads) for threads in (1, 1, 2, 2, 1)
    )
    first, second, big, other, small = held_runs
    for run_id in (first, second):
        app.wait_for(run_id, ExecutionState.running)
    for run_id in (big, other, small):
        app.wait_for(run_id, ExecutionState.waiting_for_cores)
    app.jobs.start_next(big)
    clicked: list[None] = []

    def read(records: RunRecordTable, machine: str) -> Optional[RunRecord]:
        found = started_next(records, machine)
        if not clicked and found is not None and found.run.id == big:
            _end(app, first)
            app.jobs.start_next(other)  # from the round's thread: its record's write is all it does
            clicked.append(None)
        return found

    monkeypatch.setattr(checks_module, "started_next", read)

    app.wait(lambda: bool(clicked))
    _wait_for_a_round(app)
    assert _execution(app, small) is ExecutionState.waiting_for_cores


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_run_takes_the_cores_that_the_one_started_next_may_not_use(
    app: App, two_cores: tuple[int, int], held_runs: list[str]
) -> None:
    """The run started next waits for the first core: a run behind it starts on the second."""
    one, _ = two_cores
    first = app.run("--wait-for", f"../{GATE}", allowed_cores=(one,))
    held_runs.append(first)
    app.wait_for(first, ExecutionState.running)
    ahead = app.run("--wait-for", f"../{GATE}", allowed_cores=(one,))
    held_runs.append(ahead)
    app.wait_for(ahead, ExecutionState.waiting_for_cores)
    app.jobs.start_next(ahead)

    behind = app.run("--wait-for", f"../{GATE}")
    held_runs.append(behind)

    app.wait_for(behind, ExecutionState.running)
    assert _execution(app, ahead) is ExecutionState.waiting_for_cores


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
@pytest.mark.usefixtures("two_cores")
def test_a_run_started_next_that_cant_start_keeps_no_core(
    app: App, held_runs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its last launch failed, such as on a full disk: a run sent since starts without a check.

    Once it can start, and only lacks its cores, they are kept for it from the first check.
    """
    first = app.run("--wait-for", f"../{GATE}")
    held_runs.append(first)
    app.wait_for(first, ExecutionState.running)
    big = app.run("--wait-for", f"../{GATE}", threads=2)
    held_runs.append(big)
    app.wait_for(big, ExecutionState.waiting_for_cores)
    launch = PlainProvider.launch

    def refused(provider: PlainProvider, attempt: Attempt) -> RunRef:
        if attempt.run_id == big:
            msg = "No space left on device"
            raise ProviderError(msg)
        return launch(provider, attempt)

    held = threading.Event()

    def reads_nothing(*_args: object) -> Round:
        held.set()
        return Round(going_on=1)

    with monkeypatch.context() as patch:
        patch.setattr(PlainProvider, "launch", refused)
        app.jobs.start_next(big)
        app.wait(lambda: app.records.cannot_start_yet(app.machine.name).get(big) is not None)
        # a machine's rounds come one at a time: once one reads nothing, none launches a run
        patch.setattr(CountedChecks, "read_states", reads_nothing)
        app.wait(held.is_set)

        since = app.run("--wait-for", f"../{GATE}")
        held_runs.append(since)

        assert (app.folder(since) / "pid").exists()
        behind = app.run("--wait-for", f"../{GATE}")
        held_runs.append(behind)
        assert _execution(app, behind) is ExecutionState.waiting_for_cores
        _end(app, first)

    _wait_for_a_round(app)
    assert app.records.cannot_start_yet(app.machine.name) == {big: None, behind: None}


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_run_behind_a_waiting_one_starts_on_other_allowed_cores(app: App) -> None:
    """The run ahead waits for its allowed core; the run behind starts on its own, free one."""
    one, other = sorted(os.sched_getaffinity(0))[-2:]
    app.machine = _with_cores(app.machine, (one, other))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.checks.clock = clock
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    held = [app.run("--wait-for", f"../{GATE}", allowed_cores=(core,)) for core in (one, other)]
    runs = list(held)
    try:
        for run_id in held:
            app.wait_for(run_id, ExecutionState.running)
        ahead = app.run("--wait-for", f"../{GATE}", allowed_cores=(one,))
        behind = app.run("--wait-for", f"../{GATE}", allowed_cores=(other,))
        runs += [ahead, behind]
        app.wait_for(behind, ExecutionState.waiting_for_cores)

        _end(app, held[1])

        app.wait_for(behind, ExecutionState.running)
        waiting = app.records.get(ahead).execution
        assert waiting is not None
        assert waiting.execution is ExecutionState.waiting_for_cores
    finally:
        for run_id in runs:  # each held run ends, also when an assertion fails
            (app.folder(run_id) / GATE).touch()
    for run_id in runs:
        app.wait_for(run_id, ExecutionState.completed)


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
@pytest.mark.parametrize(
    ("ahead_allows", "behind_allows", "behind_starts"),
    [((), (0,), False), ((0,), (0, 1), True)],
    ids=["the room isn't allowed to the run behind", "the run behind is booked in the room"],
)
def test_a_run_behind_takes_no_core_freed_during_the_round_of_the_run_ahead(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    ahead_allows: tuple[int, ...],
    behind_allows: tuple[int, ...],
    behind_starts: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Two cores are held; the second frees up, and the run ahead waits with it free: the room.

    The first core frees up during that round, after the run ahead was refused: it goes to the
    run ahead, at the next round. The run behind takes the second core, if it may use it, or
    waits. Allowed cores are indexes of the two cores; none for the run ahead takes both.
    """
    cores = sorted(os.sched_getaffinity(0))[-2:]
    one, other = cores
    app.machine = _with_cores(app.machine, (one, other))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.checks.clock = clock
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    held = [app.run("--wait-for", f"../{GATE}", allowed_cores=(core,)) for core in (one, other)]
    runs = list(held)
    try:
        for run_id in held:
            app.wait_for(run_id, ExecutionState.running)
        ahead = app.run(
            "--wait-for",
            f"../{GATE}",
            threads=1 if ahead_allows else 2,
            allowed_cores=tuple(cores[index] for index in ahead_allows) or None,
        )
        behind = app.run(
            "--wait-for", f"../{GATE}", allowed_cores=tuple(cores[index] for index in behind_allows)
        )
        runs += [ahead, behind]
        app.wait_for(behind, ExecutionState.waiting_for_cores)
        # the first core frees up once a round has found the run ahead waiting
        launch = PlainProvider.launch
        ended: list[None] = []

        def launched(provider: PlainProvider, attempt: Attempt) -> RunRef:
            try:
                return launch(provider, attempt)
            except WaitingForCoresError as error:
                if attempt.run_id == ahead and error.free == (other,) and not ended:
                    _end(app, held[0])
                    ended.append(None)
                raise

        monkeypatch.setattr(PlainProvider, "launch", launched)
        _end(app, held[1])

        app.wait_for(ahead, ExecutionState.running)
        assert ended
        if behind_starts:
            assert app.wait_for(behind, ExecutionState.running).cores == str(other)
        else:
            waiting = app.records.get(behind).execution
            assert waiting is not None
            assert waiting.execution is ExecutionState.waiting_for_cores
    finally:
        for run_id in runs:  # each held run ends, also when an assertion fails
            (app.folder(run_id) / GATE).touch()
    for run_id in runs:
        app.wait_for(run_id, ExecutionState.completed)


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_waiting_run_that_can_t_start_holds_no_other_back(app: App) -> None:
    """The run behind it starts once the cores are free; the check and the run tell the error."""
    cores = sorted(os.sched_getaffinity(0))[-2:]
    app.machine = _with_cores(app.machine, tuple(cores))
    one_core = _with_cores(app.machine, tuple(cores[:1]))
    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.checks.clock = clock
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    first = app.run("--wait-for", f"../{GATE}", threads=2)
    app.wait_for(first, ExecutionState.running)
    stuck = app.run(threads=2)
    behind = app.run()
    app.wait_for(behind, ExecutionState.waiting_for_cores)
    # the user takes a core out of the machine: the stuck run can no longer be booked. A
    # round that read the two cores before must end first, or it would launch the stuck run:
    # the machine's rounds come one at a time, so the second one after this started after it
    app.machine = one_core
    before = len(app.checks.rounds)
    app.wait(lambda: len(app.checks.rounds) >= before + 2)

    (app.folder(first) / GATE).touch()

    app.wait_for(behind, ExecutionState.completed)
    app.wait(lambda: any(each.refusal is not None for each in app.checks.rounds))
    refusal = next(each.refusal for each in app.checks.rounds if each.refusal is not None)
    assert isinstance(refusal, BookingError)
    stuck_state = app.records.get(stuck).execution
    assert stuck_state is not None
    assert stuck_state.execution is ExecutionState.waiting_for_cores
    assert stuck_state.reason == str(refusal)


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_waiting_run_says_why_it_can_t_start_until_only_its_cores_are_missing(app: App) -> None:
    """The reason comes with a try that fails, and goes once the run only waits for its cores."""
    cores = tuple(sorted(os.sched_getaffinity(0))[-2:])
    app.machine = two_cores = _with_cores(app.machine, cores)

    def reason(run_id: str) -> Optional[str]:
        state = app.records.get(run_id).execution
        assert state is not None
        return state.reason

    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run(threads=2)
    app.wait_for(second, ExecutionState.waiting_for_cores)
    # the user takes a core out of the machine: the second run can't be booked
    app.machine = _with_cores(app.machine, cores[:1])
    app.wait(lambda: reason(second) is not None)
    assert "takes 2 cores, and the machine has 1" in str(reason(second))

    app.machine = two_cores

    app.wait(lambda: reason(second) is None)
    app.wait_for(second, ExecutionState.waiting_for_cores)
    (app.folder(first) / GATE).touch()
    app.wait_for(second, ExecutionState.completed)


def _waiting_after_a_failed_launch(
    app: App, records: RunRecordTable, run_id: str, asked: Optional[RunRequest] = None
) -> Attempt:
    """Send a run and record it in ``records``, whose last launch failed on a full disk."""
    attempt = attrs.evolve(_attempt(app, run_id), request=asked or request())
    _provider(app.machine).send(attempt)
    now = datetime.now(timezone.utc)
    records.add(Run(id=run_id, request=attempt.request, computer="laptop"), attempt, now)
    records.set_transfer(attempt, TransferState.sent, now)
    records.observe(attempt, RunState(ExecutionState.waiting_for_cores, now))
    note_launch(records, attempt, "the disk is full")
    return attempt


def _reason(records: RunRecordTable, attempt: Attempt) -> Optional[str]:
    state = records.get(attempt.run_id).execution
    assert state is not None
    assert state.execution is ExecutionState.waiting_for_cores
    return state.reason


def test_a_run_behind_a_waiting_one_no_longer_gives_the_reason_of_its_failed_launch(
    app: App, other_records: RunRecordTable
) -> None:
    """The disk has space again, and another run holds the core: neither says that it is full.

    The run behind isn't tried while the first waits. One round is called, without a service.
    """
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    checks = CountedChecks(other_records, lambda: [app.machine], computer="laptop", remote_log=None)
    provider = _provider(app.machine)
    holder = attrs.evolve(_attempt(app, "holder"), request=request("--wait-for", f"../{GATE}"))
    provider.start(holder)
    waiting = [_waiting_after_a_failed_launch(app, other_records, name) for name in ("r1", "r2")]

    checks.read_states(other_records, app.machine.name, lambda _: None)

    assert [_reason(other_records, attempt) for attempt in waiting] == [None, None]
    (Path(holder.folder.as_posix()) / GATE).touch()
    ref = RunRef(app.machine.name, holder.folder)
    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_run_that_can_t_start_behind_a_waiting_one_is_tried_again_and_says_why(
    app: App, other_records: RunRecordTable
) -> None:
    """Its failed start holds no core: it still fits in the free one, at each round.

    A run holds one of the two cores, and the run ahead waits for both.
    """
    cores = tuple(sorted(os.sched_getaffinity(0))[-2:])
    app.machine = _with_cores(app.machine, cores)
    checks = CountedChecks(other_records, lambda: [app.machine], computer="laptop", remote_log=None)
    provider = _provider(app.machine)
    holder = attrs.evolve(_attempt(app, "holder"), request=request("--wait-for", f"../{GATE}"))
    provider.start(holder)
    _waiting_after_a_failed_launch(app, other_records, "r1", request(threads=2))
    behind = _waiting_after_a_failed_launch(app, other_records, "r2")
    (Path(behind.folder.as_posix()) / "pid.tmp").symlink_to("/dev/full")

    for _ in range(2):
        checks.read_states(other_records, app.machine.name, lambda _: None)
        assert "is the disk full?" in str(_reason(other_records, behind))

    (Path(holder.folder.as_posix()) / GATE).touch()
    ref = RunRef(app.machine.name, holder.folder)
    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed


def test_a_connection_that_drops_during_a_try_keeps_why_the_run_can_t_start(
    app: App, other_records: RunRecordTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dropped try says nothing of the run: its last failed launch still does."""
    checks = CountedChecks(other_records, lambda: [app.machine], computer="laptop", remote_log=None)
    attempt = _waiting_after_a_failed_launch(app, other_records, "r1")
    before = _reason(other_records, attempt)
    dropped = ConnectionFailedError(SSHErrorKind.connection_lost, "the connection dropped")

    def drop(_self: PlainProvider, _attempt: Attempt) -> RunRef:
        raise dropped

    monkeypatch.setattr(PlainProvider, "launch", drop)
    with pytest.raises(ConnectionFailedError, match="the connection dropped"):
        checks.read_states(other_records, app.machine.name, lambda _: None)

    assert before is not None
    assert _reason(other_records, attempt) == before


def test_a_run_that_another_app_starts_during_the_round_doesn_t_say_that_it_can_t_start(
    app: App, other_records: RunRecordTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round read it waiting: its launch is refused, as the run has started, not failed."""
    checks = CountedChecks(other_records, lambda: [app.machine], computer="laptop", remote_log=None)
    provider = _provider(app.machine)
    attempt = _waiting_after_a_failed_launch(app, other_records, "r1")
    observe = PlainProvider.observe

    def then_started(self: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        runs = observe(self, refs)
        provider.launch(attempt)
        return runs

    with monkeypatch.context() as patch:
        patch.setattr(PlainProvider, "observe", then_started)
        checked = checks.read_states(other_records, app.machine.name, lambda _: None)

    assert isinstance(checked.refusal, BookingError)
    assert _reason(other_records, attempt) is None
    ref = RunRef(app.machine.name, attempt.folder)
    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed


def test_a_launch_that_can_t_book_leaves_the_run_sent_for_the_checking_job(
    app: App, tmp_path: Path
) -> None:
    """The run's inputs are sent: it isn't failed, and the checking job tells the error."""
    (tmp_path / BOOKINGS_FOLDER).mkdir(parents=True)
    (tmp_path / BOOKINGS_FOLDER / "bookings.json").write_text('{"format_version": 2}')

    run_id = app.run()

    app.wait(lambda: any(each.refusal is not None for each in app.checks.rounds))
    refusal = next(each.refusal for each in app.checks.rounds if each.refusal is not None)
    assert isinstance(refusal, BookingError)
    record = app.records.get(run_id)
    assert record.transfer is TransferState.sent
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.waiting_for_cores
    assert record.execution.reason == str(refusal)


def _renamed(machine: Machine) -> Machine:
    """Take the machine out of the list, as a removal outside the app."""
    return attrs.evolve(machine, name="renamed")


def _out_of_reach(machine: Machine) -> Machine:
    """Make a machine that this computer can't reach, as the local machine on Windows."""
    return attrs.evolve(machine, kind=WSL(address="ubuntu", cores=(0,)))


@pytest.mark.parametrize("change", [_renamed, _out_of_reach])
def test_a_machine_that_can_t_be_reached_during_a_run_is_a_lost_connection(
    app: App, change: Callable[[Machine], Machine]
) -> None:
    """A machine out of the list or out of reach can't be read: its runs show it, unchanged."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    machine = app.machine

    app.machine = change(machine)
    app.wait(lambda: app.records.get(run_id).connection is ConnectionState.lost)
    lost = app.records.get(run_id).execution
    app.machine = machine
    app.wait(lambda: app.records.get(run_id).connection is ConnectionState.connected)

    assert lost is not None
    assert lost.execution is ExecutionState.running
    (app.folder(run_id) / GATE).touch()
    app.wait_for(run_id, ExecutionState.completed)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_lost_connection_leaves_the_execution_state_and_comes_back(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dropped connection is a connection state, never a failed run."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)

    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    app.wait(lambda: app.records.get(run_id).connection is ConnectionState.lost)
    lost = app.records.get(run_id).execution
    monkeypatch.delenv("FAKE_SSH_FAIL")
    app.wait(lambda: app.records.get(run_id).connection is ConnectionState.connected)

    assert lost is not None
    assert lost.execution is ExecutionState.running
    (app.folder(run_id) / GATE).touch()
    app.wait_for(run_id, ExecutionState.completed)


def _attempt(app: App, run_id: str, *arguments: str) -> Attempt:
    return Attempt(
        run_id=run_id, number=1, request=request(*arguments), folder=app.machine.workspace / run_id
    )


def _record(app: App, run_id: str, transfer: TransferState) -> Run:
    """Record a run as an app that stopped in ``transfer`` left it, with its folder made."""
    attempt = _attempt(app, run_id)
    run = Run(id=run_id, request=attempt.request, computer="laptop")
    now = datetime.now(timezone.utc)
    app.records.add(run, attempt, now)
    app.records.set_transfer(attempt, transfer, now)
    request_file = RequestFile(attempt=attempt, computer="laptop")
    script = run_script(request_file, app.machine.environments[0], app.machine.tmpdir)
    create_run_folder(_provider(app.machine).transport, request_file, script, timeout=DEADLINE_S)
    return run


def _record_sent(app: App, run_id: str, *arguments: str) -> Run:
    """Record a run that is sent, and whose launch the app's stop cut."""
    attempt = _attempt(app, run_id, *arguments)
    run = Run(id=run_id, request=attempt.request, computer="laptop")
    now = datetime.now(timezone.utc)
    app.records.add(run, attempt, now)
    _provider(app.machine).send(attempt)
    app.records.set_transfer(attempt, TransferState.sent, now)
    return run


@pytest.mark.parametrize("transfer", [TransferState.waiting_to_send, TransferState.sending])
def test_open_fails_a_send_that_the_app_s_stop_cut_and_removes_its_folder(
    app: App, transfer: TransferState
) -> None:
    """The folder was never launched: nothing of it is needed, and the user runs again."""
    run = _record(app, "cut", transfer)

    app.jobs.follow(["cut"])
    app.wait(lambda: bool(app.ended))

    assert app.records.get(run.id).transfer_reason == "The app stopped while it sent the run."
    assert _workspace(app) == []
    assert app.ended == [("cut", TransferState.failed)]
    app.main_view.jobs.wait(DEADLINE_S)
    claim = app.records.claim(app.records.get(run.id).attempt)  # Open let it go
    assert claim is not None
    claim.release()


def test_open_during_a_send_leaves_the_send_alone_and_follows_the_run(app: App) -> None:
    """The run is in the study, ``waiting_to_send``: its send goes on, then the check reads it.

    Open drops the start's outcome: the service's check reads the run once it is launched.
    """
    entered, release = threading.Event(), threading.Event()

    def held_study(run_id: str) -> None:
        app.study.append(run_id)
        entered.set()
        assert release.wait(DEADLINE_S)

    app.jobs = RunJobs(app.main_view, app.records, app.checks, held_study)
    app.jobs.run(request())
    assert entered.wait(DEADLINE_S)
    try:
        app.main_view.jobs.drop()  # as Open does
        app.jobs.follow(app.study)
    finally:
        release.set()

    app.wait_for(app.study[0], ExecutionState.completed)
    app.main_view.jobs.wait(DEADLINE_S)
    with app.records.reading() as db:
        rows = db.execute(
            "SELECT value FROM events WHERE run_id = ? AND kind = 'transfer' ORDER BY id",
            (app.study[0],),
        ).fetchall()
    assert [row[0] for row in rows][:3] == ["waiting_to_send", "sending", "sent"]


def test_open_in_another_session_leaves_a_send_that_goes_on_alone(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session sends the run; another session opens the study while its bytes pass.

    The records are shared: the other session sees the run ``sending``, and leaves it to the
    session that sends it. The run is sent, launched, and ends.
    """
    held = HeldSend(monkeypatch, "while")
    app.jobs.run(request(), mesh)
    try:
        assert held.arrived.wait(DEADLINE_S)
        run_id = held.sent[0]
        assert app.records.get(run_id).transfer is TransferState.sending

        other = App(app.records, app.machine, case=app.case, checks=app.checks)
        other.jobs.follow([run_id])
        other.main_view.jobs.wait(DEADLINE_S)  # each job that its Open started has ended
    finally:
        held.release.set()

    assert app.wait_for(run_id, *ENDED).execution is ExecutionState.completed
    with app.records.reading() as db:
        rows = db.execute(
            "SELECT value FROM events WHERE run_id = ? AND kind = 'transfer' ORDER BY id",
            (run_id,),
        ).fetchall()
    assert [row[0] for row in rows][:3] == ["waiting_to_send", "sending", "sent"]


def test_open_leaves_a_sent_run_to_the_app_that_launches_it(app: App) -> None:
    """Another app on this computer has sent the run, and launches it: it holds its claim.

    Open doesn't make its state unknown: the app that launches it writes the state it reads.
    The test holds the attempt's claim, as the other app would.
    """
    run = _record_sent(app, "sent")
    claim = app.records.claim(app.records.get(run.id).attempt)
    assert claim is not None
    try:
        app.jobs.follow([run.id])

        assert app.records.get(run.id).execution is None
        app.main_view.jobs.wait(DEADLINE_S)  # each job that Open started has ended
        assert app.records.get(run.id).execution is None
    finally:
        claim.release()


def test_open_leaves_a_launch_that_ended_as_it_read_it(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open read the run ``sent``; the other app's launch ended before Open claimed it.

    Once claimed, the record says ``running``: Open doesn't make its state unknown.
    """
    run = _record_sent(app, "sent")
    claim = RunRecordTable.claim

    def launched_meanwhile(records: RunRecordTable, claimed: Attempt) -> Optional[FileClaim]:
        state = RunState(ExecutionState.running, datetime.now(timezone.utc))
        records.observe(claimed, state)
        return claim(records, claimed)

    monkeypatch.setattr(RunRecordTable, "claim", launched_meanwhile)
    app.jobs.follow([run.id])
    execution = app.records.get(run.id).execution
    app.main_view.jobs.wait(DEADLINE_S)  # each job that Open started has ended

    assert execution is not None
    assert execution.execution is ExecutionState.running
    monkeypatch.undo()
    free = app.records.claim(app.records.get(run.id).attempt)  # Open released it
    assert free is not None
    free.release()


def test_open_leaves_a_send_that_ended_as_it_read_it(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open read the run ``sending``; the other session's send ended before Open claimed it.

    Once claimed, the record says ``sent``: the run isn't failed, and its folder stays.
    """
    run = _record(app, "cut", TransferState.sending)
    claim = RunRecordTable.claim

    def sent_meanwhile(records: RunRecordTable, claimed: Attempt) -> Optional[FileClaim]:
        records.set_transfer(claimed, TransferState.sent, datetime.now(timezone.utc))
        return claim(records, claimed)

    monkeypatch.setattr(RunRecordTable, "claim", sent_meanwhile)
    app.jobs.follow([run.id])
    app.main_view.jobs.wait(DEADLINE_S)  # each job that Open started has ended

    assert app.records.get(run.id).transfer is TransferState.sent
    assert app.folder(run.id).exists()


@pytest.mark.parametrize("start", ["run", "retry"])
def test_open_right_after_an_attempt_is_recorded_leaves_its_send_alone(
    app: App, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    """The attempt is recorded ``waiting_to_send``, and its send hasn't begun: Open waits for it.

    This app marks the attempt as its own before it records it, so that Open never fails it.
    """
    run_id = ""
    if start == "retry":
        run_id = app.run("--steps", "1", "--exit-code", "3")
        app.wait_for_transfer(run_id, TransferState.retrieved)
    entered, release = threading.Event(), threading.Event()
    recorded: list[Attempt] = []
    add, add_attempt = RunRecordTable.add, RunRecordTable.add_attempt

    def held(attempt: Attempt) -> None:
        recorded.append(attempt)
        entered.set()
        assert release.wait(DEADLINE_S)

    def held_add(records: RunRecordTable, run: Run, attempt: Attempt, at: datetime) -> None:
        add(records, run, attempt, at)
        held(attempt)

    def held_add_attempt(records: RunRecordTable, attempt: Attempt, at: datetime) -> None:
        add_attempt(records, attempt, at)
        held(attempt)

    monkeypatch.setattr(RunRecordTable, "add", held_add)
    monkeypatch.setattr(RunRecordTable, "add_attempt", held_add_attempt)
    if start == "run":
        job: Optional[Job[str, int]] = app.jobs.run(request("--steps", "1"))
    else:
        job = app.jobs.retry(run_id, Resources(threads=2))
    assert entered.wait(DEADLINE_S)
    attempt = recorded[0]
    try:
        app.jobs.follow([attempt.run_id])
    finally:
        release.set()

    assert app.outcome(job) == attempt.run_id
    app.wait_for(attempt.run_id, *ENDED)
    with app.records.reading() as db:
        rows = db.execute(
            "SELECT value FROM events WHERE run_id = ? AND number = ? AND kind = 'transfer'"
            " ORDER BY id",
            (attempt.run_id, attempt.number),
        ).fetchall()
    assert [row[0] for row in rows][:3] == ["waiting_to_send", "sending", "sent"]


def test_open_keeps_a_cut_folder_that_nothing_proves_ours(app: App) -> None:
    """Without ``request.json``, the folder may not be ComposeUI HPC's: the reason says so."""
    run = _record(app, "cut", TransferState.sending)
    (app.folder(run.id) / "request.json").unlink()

    app.jobs.follow(["cut"])
    app.wait(lambda: app.records.get(run.id).transfer is TransferState.failed)

    reason = app.records.get(run.id).transfer_reason
    assert reason is not None
    assert "folder on the machine is kept" in reason
    assert app.folder(run.id).exists()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_open_leaves_a_cut_send_as_it_is_while_its_machine_doesn_t_answer(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing proves the folder gone: the next Open tries again."""
    run = _record(app, "cut", TransferState.sending)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    app.jobs.follow(["cut"])
    app.main_view.jobs.wait(DEADLINE_S)

    assert app.records.get(run.id).transfer is TransferState.sending
    assert app.folder(run.id).exists()


def test_open_follows_the_study_s_runs_and_launches_a_sent_one(app: App) -> None:
    """A run sent, whose launch the app's stop cut, starts once Open reads it waiting.

    An ID that this computer never recorded, such as a colleague's, a run that has ended, and
    a run whose send failed are left alone.
    """
    run = _record_sent(app, "sent")
    ended = _record_sent(app, "ended")
    completed = RunState(ExecutionState.completed, datetime.now(timezone.utc), exit_code=0)
    app.records.observe(app.records.get(ended.id).attempt, completed)
    failed = _record(app, "failed", TransferState.failed)

    app.jobs.follow(["colleague-s", "ended", "failed", "sent"])

    app.wait_for(run.id, ExecutionState.completed)
    app.wait_unchecked("server")  # nothing goes on: the checks stop
    assert app.records.get(ended.id).execution == completed
    assert not (app.folder(ended.id) / "pid").exists()  # never launched
    assert app.records.get(failed.id).execution is None


def test_cancel_stops_a_running_run_and_records_its_end(app: App) -> None:
    """The cancel returns once the run has ended: its end is recorded, and no cancel is left."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)

    job = app.jobs.cancel(run_id)

    assert job is not None
    assert app.wait_for(run_id, *ENDED).execution is ExecutionState.canceled
    with pytest.raises(RequestRefusedError, match="can't be canceled"):
        app.jobs.cancel(run_id)


def test_a_cancel_whose_end_can_t_be_read_leaves_it_to_the_checks(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cancel doesn't fail, and a later check records the run's end once it can be read."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    exit_code = app.folder(run_id) / "exit_code"
    written: list[str] = []
    held, release = threading.Event(), threading.Event()
    cancel, read_states = PlainProvider.cancel, CountedChecks.read_states

    def damaging_cancel(provider: PlainProvider, ref: RunRef) -> None:
        cancel(provider, ref)
        written.append(exit_code.read_text())
        exit_code.write_text("x\ty\n")

    def held_round(
        checks: CountedChecks,
        records: RunRecordTable,
        machine: str,
        taken_over: Callable[[Attempt], None],
    ) -> Round:
        held.set()
        assert release.wait(DEADLINE_S)
        return read_states(checks, records, machine, taken_over)

    monkeypatch.setattr(PlainProvider, "cancel", damaging_cancel)
    monkeypatch.setattr(CountedChecks, "read_states", held_round)
    try:
        app.wait(held.is_set)  # no round reads the end before it is damaged

        assert app.outcome(app.jobs.cancel(run_id)) is None

        execution = app.records.get(run_id).execution
        assert execution is not None
        assert execution.execution is ExecutionState.running
        exit_code.write_text(written[0])
    finally:
        release.set()
    assert app.wait_for(run_id, *ENDED).execution is ExecutionState.canceled


def test_a_second_cancel_does_nothing_while_the_first_goes_on(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second click on Cancel starts no second cancel of the run; once it's over, one can."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    arrived, release = threading.Event(), threading.Event()
    cancel = PlainProvider.cancel

    def held_cancel(provider: PlainProvider, ref: RunRef) -> None:
        arrived.set()
        assert release.wait(DEADLINE_S)
        cancel(provider, ref)

    monkeypatch.setattr(PlainProvider, "cancel", held_cancel)
    try:
        assert app.jobs.cancel(run_id) is not None
        app.wait(arrived.is_set)

        assert app.jobs.cancel(run_id) is None
    finally:
        release.set()
    assert app.wait_for(run_id, *ENDED).execution is ExecutionState.canceled


# ---------------------------------------------------------------------------------------------
# Several sends at once, and a cancel during a send


class HeldSend:
    """Holds the send of a run at one step, until ``release``; the other sends go on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
        """Hold the first send ``before`` it begins, ``while`` its bytes pass, or ``after`` it."""
        self.arrived, self.release = threading.Event(), threading.Event()
        self.sent: list[str] = []  # the runs whose send began, in their order
        self.moved = 0  # the bytes of the first one's stream when it last moved
        self._step = step
        self._send = PlainProvider.send
        held = self

        def send(
            provider: PlainProvider,
            attempt: Attempt,
            inputs: Union[FileList, None],
            progress: Callable[[int], None],
            files: object,
        ) -> None:
            held.sent.append(attempt.run_id)
            assert files is None
            first = len(held.sent) == 1

            def moved(done: int) -> None:
                if first:
                    held.moved = done
                if first and step == "while":
                    held.hold()
                progress(done)

            if first and step == "before":
                held.hold()
            held._send(provider, attempt, inputs, moved)
            if first and step == "after":
                held.hold()

        monkeypatch.setattr(PlainProvider, "send", send)

    def hold(self) -> None:
        """Say that the step is reached, and wait for the test."""
        self.arrived.set()
        assert self.release.wait(DEADLINE_S)


@pytest.fixture
def mesh(tmp_path: Path) -> FileList:
    """Return inputs bigger than a small transfer: their send waits for the others."""
    case = tmp_path / "big"
    case.mkdir()
    (case / "mesh.med").write_bytes(b"\x01" * (SMALL_TRANSFER_BYTES + 1))
    return build_file_list(case)


def _added(app: App, count: int) -> str:
    """Wait until ``count`` runs are in the study; return the last one."""
    app.wait(lambda: len(app.study) == count)
    return app.study[-1]


def test_a_send_during_the_app_s_update_is_not_launched_and_fails_once_the_app_restarts(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    updated_records: Callable[[RunRecordTable], RunRecordTable],
) -> None:
    """The window left open can't record its launch: the new app ends the send, for a Retry."""
    held = HeldSend(monkeypatch, "after")
    job = app.jobs.run(request())
    assert held.arrived.wait(DEADLINE_S)
    try:
        run_id = _added(app, 1)
        folder = app.folder(run_id)
        update_records(app.records)
    finally:
        held.release.set()

    assert isinstance(app.outcome(job), DatabaseVersionError)
    assert folder.is_dir()
    assert not (folder / "launched").exists()

    restarted = App(updated_records(app.records), app.machine)
    restarted.jobs.follow([run_id])
    record = restarted.wait_for_transfer(run_id, TransferState.failed)
    assert can_retry(record)
    assert not folder.exists()


def test_a_run_started_during_a_send_waits_for_it_and_a_small_one_doesn_t(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each run is recorded and in the study at once; each job gives its own run."""
    held = HeldSend(monkeypatch, "before")
    first = app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    try:
        second = app.jobs.run(request(), mesh)
        second_id = _added(app, 2)
        app.wait(lambda: app.records.get(second_id).transfer_reason is not None)

        small = app.run()
        app.wait_for(small, ExecutionState.completed)

        waiting = app.records.get(second_id)
        assert waiting.transfer is TransferState.waiting_to_send
        assert waiting.transfer_reason == "1 sends to this machine before it"
    finally:
        held.release.set()
    first_id = app.outcome(first)
    assert app.outcome(second) == second_id

    assert held.sent == [first_id, small, second_id]
    for run_id in (held.sent[0], second_id):
        app.wait_for(run_id, ExecutionState.completed)


def test_a_run_waiting_in_the_line_is_sent_with_the_case_it_was_started_with(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user changes the case for the next run meanwhile: the files held don't follow."""
    folder = mesh.files[0].path.parent
    case = folder / "case.json"
    case.write_text('{"steps": 1}')
    held = HeldSend(monkeypatch, "before")
    first = app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    try:
        second = app.jobs.run(request(), build_file_list(folder).holding([case]))
        second_id = _added(app, 2)
        app.wait(lambda: app.records.get(second_id).transfer_reason is not None)
        case.write_text('{"steps": 2}')
    finally:
        held.release.set()
    app.outcome(first)

    assert app.outcome(second) == second_id

    assert (app.folder(second_id) / "inputs" / "case.json").read_text() == '{"steps": 1}'


@pytest.mark.parametrize("again", [False, True], ids=["run", "retry"])
def test_a_run_whose_input_changed_in_the_line_is_failed_not_sent(
    app: App,
    mesh: FileList,
    monkeypatch: pytest.MonkeyPatch,
    again: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The reason names the file, and its folder is removed: Retry sends the file as it is."""
    earlier = ""
    if again:
        earlier = app.run("--exit-code", "3")
        app.wait_for_transfer(earlier, TransferState.retrieved)
        app.study.clear()
    held = HeldSend(monkeypatch, "before")
    first = app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    try:
        if again:
            second, second_id = app.jobs.retry(earlier, Resources(), mesh), earlier
        else:
            second, second_id = app.jobs.run(request(), mesh), _added(app, 2)
        app.wait(
            lambda: (
                app.records.get(second_id).transfer is TransferState.waiting_to_send
                and app.records.get(second_id).transfer_reason is not None
            )
        )
        with mesh.files[0].path.open("ab") as file:
            file.write(b"more")
    finally:
        held.release.set()
    app.outcome(first)

    assert isinstance(app.outcome(second), InputChangedError)

    record = app.records.get(second_id)
    assert record.transfer is TransferState.failed
    assert "mesh.med was changed or removed" in str(record.transfer_reason)
    assert held.sent.count(second_id) == 1  # not tried again, as a drop is
    assert not app.folder(second_id).exists()
    _retried(app, second_id, Resources(), build_file_list(mesh.files[0].path.parent))


def test_a_run_whose_input_is_gone_is_refused_before_it_is_recorded(
    app: App, mesh: FileList
) -> None:
    """Such as removed while the user read the list of a big send."""
    mesh.files[0].path.unlink()

    assert isinstance(app.outcome(app.jobs.run(request(), mesh)), InputsError)

    assert app.study == []


def test_the_bytes_of_a_send_are_reported_with_its_run(app: App, mesh: FileList) -> None:
    """As a retrieval's: the run table shows them, up to the total."""
    progress: list[tuple[str, int, int]] = []

    def report(run_id: str, done: int, total: int) -> None:
        if total == mesh.total:  # its results come back after
            progress.append((run_id, done, total))

    app.jobs.transfer_progress.connect(report)

    run_id = app.run(inputs=mesh)

    assert progress[-1] == (run_id, mesh.total, mesh.total)
    assert progress == sorted(progress)


def test_a_run_can_take_its_own_function_that_adds_it_to_the_study(app: App) -> None:
    """Such as one that keeps the app's data of the run, by its ID, before the send."""
    named: list[str] = []

    run_id = app.outcome(app.jobs.run(request(), add_to_study=named.append))

    assert named == [run_id]
    assert app.study == []


def test_a_run_canceled_while_it_waits_to_be_sent_is_never_sent(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It leaves the line, and the run being sent goes on. The app is told, and can retry it."""
    held = HeldSend(monkeypatch, "before")
    first = app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    try:
        second = app.jobs.run(request(), mesh)
        second_id = _added(app, 2)
        app.wait(lambda: app.records.get(second_id).transfer_reason is not None)

        assert app.jobs.cancel(second_id) is None

        assert app.outcome(second) == second_id  # the user asked for it: no error
        canceled = app.records.get(second_id)
        assert (canceled.transfer, canceled.transfer_reason) == (TransferState.send_canceled, None)
        assert app.ended == [(second_id, TransferState.send_canceled)]
    finally:
        held.release.set()
    first_id = app.outcome(first)
    assert held.sent == [first_id]
    with pytest.raises(RequestRefusedError, match="can't be canceled"):
        app.jobs.cancel(second_id)

    _retried(app, second_id, Resources())
    assert app.wait_for(second_id, *ENDED).execution is ExecutionState.completed


@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
@pytest.mark.parametrize("step", ["before", "while", "after"])
def test_a_cancel_during_the_send_stops_it_and_removes_the_run_folder(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """Until the launch, nothing of the run stays on the machine, and it never starts."""
    held = HeldSend(monkeypatch, step)
    job = app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    run_id = app.study[0]
    try:
        assert can_cancel(app.records.get(run_id))
        assert app.jobs.cancel(run_id) is None
        assert app.jobs.cancel(run_id) is None  # a second click changes nothing
    finally:
        held.release.set()

    assert app.outcome(job) == run_id
    record = app.records.get(run_id)
    assert (record.transfer, record.execution) == (TransferState.send_canceled, None)
    assert record.transfer_reason is None
    assert _workspace(app) == []
    assert app.ended == [(run_id, TransferState.send_canceled)]
    assert app.records.holding("server") == ()
    assert (held.moved < mesh.total) is (step != "after")  # stopped, not sent to its end


def test_a_run_canceled_before_its_send_begins_is_never_sent(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A small one doesn't wait in the line: the cancel is read before its first try."""
    held = HeldSend(monkeypatch, "before")
    entered, release = threading.Event(), threading.Event()

    def add_to_study(run_id: str) -> None:
        app.study.append(run_id)
        entered.set()
        assert release.wait(DEADLINE_S)

    job = app.jobs.run(request(), add_to_study=add_to_study)
    assert entered.wait(DEADLINE_S)
    try:
        app.jobs.cancel(app.study[0])
    finally:
        release.set()

    assert app.outcome(job) == app.study[0]
    assert app.records.get(app.study[0]).transfer is TransferState.send_canceled
    assert held.sent == []


def test_an_error_of_the_app_is_told_also_when_the_run_was_canceled(app: App) -> None:
    """The cancel didn't cause it: the run is failed, with the app's error."""

    def add_to_study(run_id: str) -> None:
        app.jobs.cancel(run_id)
        msg = "the study's database is full"
        raise OSError(msg)

    error = app.outcome(app.jobs.run(request(), add_to_study=add_to_study))

    assert isinstance(error, OSError)
    ((_, transfer),) = app.ended
    assert transfer is TransferState.failed


def test_a_run_is_sent_while_big_results_come_back(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sends have a line of their own: a run doesn't wait for another one's results."""
    monkeypatch.setattr(jobs_module, "SMALL_TRANSFER_BYTES", 0)  # every transfer waits in line
    arrived, release = threading.Event(), threading.Event()
    retrieve = PlainProvider.retrieve

    def held_retrieve(provider: PlainProvider, *args: Any, **kwargs: Any) -> None:  # noqa: ANN401 (retrieve's own)
        arrived.set()
        release.wait()  # no deadline: at its end, a run that waits in line would be sent
        retrieve(provider, *args, **kwargs)

    monkeypatch.setattr(PlainProvider, "retrieve", held_retrieve)
    try:
        first = app.run()
        app.wait(arrived.is_set)
        second = app.run(inputs=mesh)

        assert app.records.get(first).transfer is TransferState.retrieving
        assert app.records.get(second).execution is not None
    finally:
        release.set()
    for run_id in (first, second):
        app.wait_for_transfer(run_id, TransferState.retrieved)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_canceled_send_says_that_its_folder_may_stay_on_a_machine_that_doesn_t_answer(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is canceled all the same: the user removes the folder from the Machines screen."""
    held = HeldSend(monkeypatch, "after")
    job = app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    run_id = app.study[0]
    app.jobs.cancel(run_id)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    held.release.set()

    assert app.outcome(job) == run_id
    record = app.records.get(run_id)
    assert record.transfer is TransferState.send_canceled
    assert record.transfer_reason is not None
    assert record.transfer_reason.startswith("Its folder may still be on the machine: ")
    assert not removed_from_machine(record)  # nobody knows


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_cancel_between_two_tries_of_a_send_ends_it_at_once(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The wait before the next try is cut: without it, the run would stay for an hour."""
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 3600.0)
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=1000000")
    dropped = threading.Event()
    send = PlainProvider.send

    def drops(provider: PlainProvider, *args: Any) -> None:  # noqa: ANN401 (send's own)
        try:
            send(provider, *args)
        finally:
            dropped.set()

    monkeypatch.setattr(PlainProvider, "send", drops)
    job = app.jobs.run(request(), mesh)
    assert dropped.wait(DEADLINE_S)

    assert app.jobs.cancel(app.study[0]) is None

    assert app.outcome(job) == app.study[0]
    assert app.records.get(app.study[0]).transfer is TransferState.send_canceled


@pytest.mark.parametrize("answers", [True, False])
def test_a_cancel_that_crosses_the_launch_cancels_the_run_on_its_machine(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    answers: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The job that launched it cancels it. If it can't, the run is followed, and it says so."""
    arrived, release = threading.Event(), threading.Event()
    launch, cancel = PlainProvider.launch, PlainProvider.cancel

    def launched(provider: PlainProvider, attempt: Attempt) -> RunRef:
        ref = launch(provider, attempt)
        arrived.set()
        assert release.wait(DEADLINE_S)
        return ref

    def no_answer(_provider: PlainProvider, _ref: RunRef) -> None:
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    monkeypatch.setattr(PlainProvider, "launch", launched)
    if not answers:
        monkeypatch.setattr(PlainProvider, "cancel", no_answer)
    job = app.jobs.run(request("--wait-for", f"../{GATE}"))
    assert arrived.wait(DEADLINE_S)
    run_id = app.study[0]
    try:
        assert app.jobs.cancel(run_id) is None
    finally:
        release.set()

    outcome = app.outcome(job)
    if answers:
        assert outcome == run_id
        assert app.wait_for(run_id, *ENDED).execution is ExecutionState.canceled
    else:
        assert isinstance(outcome, ConnectionFailedError)
        app.wait_for(run_id, ExecutionState.running)  # its machine is checked
        monkeypatch.setattr(PlainProvider, "cancel", cancel)
        assert app.jobs.cancel(run_id) is not None
        app.wait_for(run_id, ExecutionState.canceled)


def test_a_cancel_during_the_launch_reaches_the_machine_when_a_newer_app_updated_the_records(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    updated_records: Callable[[RunRecordTable], RunRecordTable],
) -> None:
    """The window left open can't record the launch, nor the cancel: the new app reads its end."""
    arrived, release = threading.Event(), threading.Event()
    launch = PlainProvider.launch

    def launched(provider: PlainProvider, attempt: Attempt) -> RunRef:
        ref = launch(provider, attempt)
        arrived.set()
        assert release.wait(DEADLINE_S)
        return ref

    monkeypatch.setattr(PlainProvider, "launch", launched)
    job = app.jobs.run(request("--wait-for", f"../{GATE}"))
    assert arrived.wait(DEADLINE_S)
    run_id = app.study[0]
    folder = app.folder(run_id)
    try:
        assert app.jobs.cancel(run_id) is None
        update_records(app.records)
    finally:
        release.set()

    assert isinstance(app.outcome(job), DatabaseVersionError)
    assert (folder / "exit_code").exists()
    restarted = App(updated_records(app.records), app.machine)
    restarted.jobs.follow([run_id])
    assert restarted.wait_for(run_id, *ENDED).execution is ExecutionState.canceled


def test_a_run_that_another_session_sends_can_t_be_canceled_here(app: App) -> None:
    """Only the job that sends it can stop its send; so is a send that the app's stop cut."""
    run = _record(app, "elsewhere", TransferState.sending)

    with pytest.raises(RequestRefusedError, match="another session of the app sends it"):
        app.jobs.cancel(run.id)

    assert app.records.get(run.id).transfer is TransferState.sending


def test_open_fails_a_run_that_waits_to_be_sent_and_leaves_the_send_that_goes_on(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its job is dropped with the study. The record says why, and a retry sends it."""
    held = HeldSend(monkeypatch, "before")
    app.jobs.run(request(), mesh)
    assert held.arrived.wait(DEADLINE_S)
    try:
        app.jobs.run(request(), mesh)
        second_id = _added(app, 2)
        app.wait(lambda: app.records.get(second_id).transfer_reason is not None)

        app.main_view.jobs.drop()  # as Open does

        app.wait(lambda: bool(app.ended))
        second = app.records.get(second_id)
        assert second.transfer is TransferState.failed
        assert second.transfer_reason == (
            "The app stopped, or opened another study, before it sent the run."
        )
        app.jobs.follow(app.study)
    finally:
        held.release.set()

    assert app.wait_for(app.study[0], *ENDED).execution is ExecutionState.completed
    assert held.sent == [app.study[0]]


def test_open_during_the_checks_of_a_run_records_nothing(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The study that asked for the run is gone: the run would come into another one."""
    arrived, release = threading.Event(), threading.Event()
    check = PlainProvider.check

    def held_check(provider: PlainProvider, checked: RunRequest) -> None:
        arrived.set()
        assert release.wait(DEADLINE_S)
        check(provider, checked)

    monkeypatch.setattr(PlainProvider, "check", held_check)
    app.jobs.run(request())
    assert arrived.wait(DEADLINE_S)
    ended = threading.Event()

    app.main_view.jobs.drop()  # as Open does
    release.set()
    app.main_view.jobs.after_workers(ended.set)

    assert ended.wait(DEADLINE_S)
    assert app.study == []
    assert _workspace(app) == []


def test_a_second_retry_does_nothing_while_the_first_is_started(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two would make the same attempt. Once the first is over, its run can be tried again."""
    run_id = app.run("--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    arrived, release = threading.Event(), threading.Event()
    check = PlainProvider.check

    def held_check(provider: PlainProvider, checked: RunRequest) -> None:
        arrived.set()
        assert release.wait(DEADLINE_S)
        check(provider, checked)

    monkeypatch.setattr(PlainProvider, "check", held_check)
    first = app.jobs.retry(run_id, Resources())
    assert arrived.wait(DEADLINE_S)
    try:
        assert len(app.records.attempts(run_id)) == 1  # the next attempt isn't recorded yet
        assert app.jobs.retry(run_id, Resources()) is None
    finally:
        release.set()
    assert app.outcome(first) == run_id
    app.wait_for_transfer(run_id, TransferState.retrieved)

    _retried(app, run_id, Resources())

    assert [record.attempt.number for record in app.records.attempts(run_id)] == [1, 2, 3]


_CANCEL = [
    # (execution, transfer, can be canceled, can be copied)
    (None, TransferState.waiting_to_send, True, False),
    (None, TransferState.sending, True, False),
    (None, TransferState.sent, True, False),  # its launch goes on, or was cut
    (None, TransferState.failed, False, False),
    (None, TransferState.send_canceled, False, False),
    (None, TransferState.abandoned, False, False),
    (ExecutionState.running, TransferState.sent, True, True),
    (ExecutionState.running, TransferState.abandoned, False, False),
    (ExecutionState.running, TransferState.taken_over, False, False),
    (ExecutionState.completed, TransferState.sent, False, False),
]


@pytest.mark.parametrize(("execution", "transfer", "cancels", "copies"), _CANCEL)
def test_a_run_can_be_canceled_from_its_record_to_its_end_and_copied_once_it_goes_on(
    records: RunRecordTable,
    execution: Union[ExecutionState, None],
    transfer: TransferState,
    cancels: bool,  # noqa: FBT001 (pytest parameter)
    copies: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """A run being sent has no file to copy yet."""
    attempt = Attempt(run_id="run-1", number=1, request=request(), folder=PurePosixPath("/w/run-1"))
    now = datetime.now(timezone.utc)
    records.add(Run(id="run-1", request=attempt.request, computer="laptop"), attempt, now)
    if execution is not None:
        records.observe(attempt, RunState(execution, now))
    records.set_transfer(attempt, transfer, now)

    record = records.get("run-1")
    assert (can_cancel(record), can_copy(record)) == (cancels, copies)


class Log:
    """A job that streams a run's log, and what it reported."""

    def __init__(self, app: App, stream: LogStream) -> None:
        """Start streaming ``stream`` in a job of ``app``."""
        self.events: list[LogEvent] = []
        self.outcome: list[Union[Exception, None]] = []
        job = app.main_view.jobs.start(stream_log, stream)
        job.progress.connect(self._report)
        job.finished.connect(self._finished)
        job.failed.connect(self._failed)

    @property
    def text(self) -> str:
        """Return the log's text that came."""
        return "".join(event.text for event in self.events if isinstance(event, LogText))

    @property
    def connections(self) -> list[ConnectionState]:
        """Return the connection states that came, in order."""
        return [event.state for event in self.events if isinstance(event, LogConnection)]

    def _report(self, event: LogEvent) -> None:
        self.events.append(event)

    def _finished(self, _result: None) -> None:
        self.outcome.append(None)

    def _failed(self, error: Exception) -> None:
        self.outcome.append(error)


def _log_file(app: App, run_id: str) -> str:
    return (app.folder(run_id) / "run" / "log").read_bytes().decode()


def _quick(stream: LogStream) -> LogStream:
    return attrs.evolve(stream, retry_delay=0.01)


def _count_tries(monkeypatch: pytest.MonkeyPatch) -> list[RunRef]:
    """Return a list that grows by the run of each try of a log stream, as it starts."""
    tries: list[RunRef] = []
    follow_log = PlainProvider.follow_log

    def counted(provider: PlainProvider, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        tries.append(ref)
        return follow_log(provider, ref, offset)

    monkeypatch.setattr(PlainProvider, "follow_log", counted)
    return tries


@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
def test_the_log_comes_whole_as_it_is_written_until_the_run_ends(app: App) -> None:
    """The stream reads the log while the run writes it, and ends with the run."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    log = Log(app, app.jobs.log(run_id))
    app.wait(lambda: "waiting for" in log.text)

    (app.folder(run_id) / GATE).touch()
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, run_id)
    assert "done, exit code 0" in log.text
    assert log.connections == []


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_dropped_log_stream_goes_on_from_the_byte_it_reached(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each try reads 64 bytes, then drops: the text comes whole, once, its characters whole.

    The run has ended: the rest of its log is read at once, without waiting.
    """
    run_id = app.run("--steps", "10")
    app.wait_for(run_id, ExecutionState.completed)
    # more than the line of the run's state, which comes through the same ssh
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=64")

    log = Log(app, app.jobs.log(run_id))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    expected = _log_file(app, run_id)
    assert len(expected.encode()) > 3 * 64
    assert "·" in expected  # two bytes in UTF-8: a drop may cut it
    assert log.text == expected
    assert log.connections == []


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_the_log_stream_says_it_reconnects_and_goes_on(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the machine doesn't answer, the stream says so once; then the log comes, whole."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    tries = _count_tries(monkeypatch)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    log = Log(app, _quick(app.jobs.log(run_id)))
    # the third try starts once two have failed, each with its state read
    app.wait(lambda: len(tries) >= 3)
    assert log.connections == [ConnectionState.reconnecting]
    assert log.text == ""

    monkeypatch.delenv("FAKE_SSH_FAIL")
    app.wait(lambda: "waiting for" in log.text)
    (app.folder(run_id) / GATE).touch()
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.connections == [ConnectionState.reconnecting, ConnectionState.connected]
    assert log.text == _log_file(app, run_id)


@pytest.mark.parametrize(
    ("arguments", "state"),
    [
        (("--wait-for", f"../{GATE}"), ExecutionState.running),
        ((), ExecutionState.completed),
    ],
)
def test_a_log_that_can_t_be_followed_fails_with_its_errors(
    app: App,
    on_path: Callable[[str, str], None],
    arguments: tuple[str, ...],
    state: ExecutionState,
) -> None:
    """The machine answers: the stream gives up after its tries, and the run stays as it is.

    The log of an ended run isn't shown as if it were empty.
    """
    run_id = app.run(*arguments)
    app.wait_for(run_id, state)
    on_path("tail", "echo 'tail: broken' >&2; exit 1\n")

    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(log.outcome))

    (error,) = log.outcome
    assert isinstance(error, ProviderError)
    assert "tail: broken" in str(error)
    assert app.records.get(run_id).execution == app.wait_for(run_id, state)


def _streams_first(monkeypatch: pytest.MonkeyPatch, *scripts: str) -> list[RunRef]:
    """Make the first tries of a log stream run ``scripts``, a try each, then follow the log.

    Return a list that grows by the run of each try that follows it.
    """
    left = list(scripts)
    followed: list[RunRef] = []
    follow_log = PlainProvider.follow_log

    def follow(provider: PlainProvider, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        if left:
            return ("sh", "-c", left.pop(0))
        followed.append(ref)
        return follow_log(provider, ref, offset)

    monkeypatch.setattr(PlainProvider, "follow_log", follow)
    return followed


def _log_start(app: App, run_id: str) -> str:
    """Return a script that sends the first bytes of the run's log, then drops."""
    return f"head -c 20 {shlex.quote(str(app.folder(run_id) / 'run' / 'log'))}; exit 255"


def test_the_log_of_an_ended_run_comes_whole_after_two_drops_in_a_row(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second drop, once the state says ended, brings nothing: the rest is still asked for."""
    run_id = app.run()
    app.wait_for(run_id, ExecutionState.completed)
    _streams_first(monkeypatch, _log_start(app, run_id), "exit 255")

    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, run_id)


def test_new_text_ends_a_row_of_failures(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """The stream may fail as many times again, and its drop after the text isn't one of them."""
    run_id = app.run()
    app.wait_for(run_id, ExecutionState.completed)
    failures = ["exit 255"] * (jobs_module.LOG_FAILURES - 1)
    _streams_first(monkeypatch, *failures, _log_start(app, run_id), *failures)

    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, run_id)


def test_the_log_of_an_ended_run_gives_up_after_its_tries(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each failure in a row counts, the first one after new text too."""
    run_id = app.run()
    app.wait_for(run_id, ExecutionState.completed)
    failures = ["exit 255"] * jobs_module.LOG_FAILURES
    followed = _streams_first(monkeypatch, _log_start(app, run_id), *failures)

    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(log.outcome))

    (error,) = log.outcome
    assert isinstance(error, ProviderError)
    assert followed == []


def test_a_waiting_run_s_log_outlives_failures_that_are_not_in_a_row(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run can wait all night: a try that reaches the machine ends the row of failures."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run()
    app.wait_for(second, ExecutionState.waiting_for_cores)
    monkeypatch.setattr(jobs_module, "LOG_RETRY_MAX_S", 0.05)
    followed = _streams_first(monkeypatch, "exit 255", "exit 0", "exit 255", "exit 0", "exit 255")

    log = Log(app, _quick(app.jobs.log(second)))
    app.wait(lambda: bool(followed or log.outcome))
    (app.folder(first) / GATE).touch()
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, second)


def test_a_quiet_run_s_log_outlives_drops_hours_apart(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stream that lasted had reached the log: its drop is no failure, even with no new text."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    monkeypatch.setattr(jobs_module, "LOG_FOLLOWED_S", 0.0)  # each stream has lasted
    followed = _streams_first(monkeypatch, *["exit 255"] * jobs_module.LOG_FAILURES)

    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(followed or log.outcome))
    (app.folder(run_id) / GATE).touch()
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, run_id)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_failures_before_and_after_an_outage_are_not_in_a_row(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine stops answering between them, for a night perhaps."""
    run_id = app.run()
    app.wait_for(run_id, ExecutionState.completed)
    tries: list[RunRef] = []
    follow_log = PlainProvider.follow_log

    def follow(provider: PlainProvider, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        tries.append(ref)
        if len(tries) == jobs_module.LOG_FAILURES:  # one more would be too many
            monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
        elif len(tries) == jobs_module.LOG_FAILURES + 1:
            monkeypatch.delenv("FAKE_SSH_FAIL")
        elif len(tries) > jobs_module.LOG_FAILURES + 1:
            return follow_log(provider, ref, offset)
        return ("sh", "-c", "exit 255")

    monkeypatch.setattr(PlainProvider, "follow_log", follow)
    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.connections == [ConnectionState.reconnecting, ConnectionState.connected]
    assert log.text == _log_file(app, run_id)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_log_found_gone_after_a_reconnection_says_so_last(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The view hides its notice at ``connected``: ``LogGone`` comes after it, and stays."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    stream = attrs.evolve(_quick(app.jobs.log(run_id)), retrieved=None)
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    removed = app.folder(run_id).with_name("removed")
    follow_log = PlainProvider.follow_log

    def follow(provider: PlainProvider, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        if removed.exists():  # the machine answers again from this try, before any state read
            monkeypatch.delenv("FAKE_SSH_FAIL", raising=False)
        return follow_log(provider, ref, offset)

    monkeypatch.setattr(PlainProvider, "follow_log", follow)
    log = Log(app, stream)
    app.wait(lambda: bool(log.events))
    (app.folder(run_id) / GATE).touch()
    _wait_for_file(app.folder(run_id) / "exit_code")
    app.folder(run_id).rename(removed)
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.events == [
        LogConnection(ConnectionState.reconnecting),
        LogConnection(ConnectionState.connected),
        LogGone(stream.ref),
    ]


def test_the_log_of_a_waiting_run_comes_once_it_starts(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run waiting for its cores has no log yet: the stream waits, never gives up."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run()
    app.wait_for(second, ExecutionState.waiting_for_cores)
    tries = _count_tries(monkeypatch)
    # the delay doubles at each try: held short, the log comes soon after the run starts
    monkeypatch.setattr(jobs_module, "LOG_RETRY_MAX_S", 0.05)
    log = Log(app, _quick(app.jobs.log(second)))
    # more tries than a stream that fails may make
    app.wait(lambda: len(tries) > jobs_module.LOG_FAILURES)
    assert log.outcome == []

    (app.folder(first) / GATE).touch()
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, second)


def _wait_for_file(path: Path) -> None:
    """Wait, outside the main thread, until ``path`` exists."""
    deadline = time.monotonic() + DEADLINE_S
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} didn't come"
        time.sleep(0.01)


def test_the_log_of_a_run_that_starts_and_ends_between_two_reads_comes_whole(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stream finds no log; the run starts and ends before its state is read: it is read."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run()
    app.wait_for(second, ExecutionState.waiting_for_cores)
    streams: list[threading.Thread] = []
    follow_log, states = PlainProvider.follow_log, PlainProvider.states

    def follow(provider: PlainProvider, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        streams.append(threading.current_thread())
        return follow_log(provider, ref, offset)

    def read(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, RunState]:
        # the stream's state, read once its try found no log: the run starts and ends first
        if streams and threading.current_thread() is streams[0] and len(streams) == 1:
            (app.folder(first) / GATE).touch()
            _wait_for_file(app.folder(second) / "exit_code")
        return states(provider, refs)

    monkeypatch.setattr(PlainProvider, "follow_log", follow)
    monkeypatch.setattr(PlainProvider, "states", read)
    log = Log(app, _quick(app.jobs.log(second)))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.text == _log_file(app, second)


@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
def test_the_log_of_a_run_whose_folder_is_gone_comes_from_its_retrieved_copy(app: App) -> None:
    """Removed after its retrieval, the folder holds no more log: its copy here is read.

    Its state, read after, is ``unknown``: only the stream's end says that nothing comes.
    """
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    app.wait_for_transfer(run_id, TransferState.retrieved)
    shutil.rmtree(app.folder(run_id))

    log = Log(app, _quick(app.jobs.log(run_id)))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    copy = app.jobs.results_folder(app.records.get(run_id)) / "log"
    assert log.text == copy.read_bytes().decode()
    assert "done, exit code 0" in log.text


def test_the_log_of_a_run_canceled_before_it_started_is_empty(app: App) -> None:
    """Such a run has no log, and never will: the stream ends at once."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run()
    app.wait_for(second, ExecutionState.waiting_for_cores)
    assert app.jobs.cancel(second) is not None
    app.wait_for(second, ExecutionState.canceled)

    log = Log(app, _quick(app.jobs.log(second)))
    app.wait(lambda: bool(log.outcome))

    assert log.outcome == [None]
    assert log.events == []
    (app.folder(first) / GATE).touch()


# ---------------------------------------------------------------------------------------------
# The runs stored on the machine: remove, take over


_T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


def _stored(app: App) -> dict[str, StoredRun]:
    """Return the runs stored on the app's machine, by run ID, as the Machines screen reads them."""
    return {run.attempt.run_id: run for run in app.jobs.provider("server").stored_runs().runs}


def test_a_run_removed_before_a_check_reads_its_end_is_over(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its folder is gone: nothing checks it any more, and its machine can change."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    going_on = _stored(app)[run_id]
    observe = PlainProvider.observe
    _no_check_reads(app, monkeypatch)
    (app.folder(run_id) / GATE).touch()
    app.wait((app.folder(run_id) / "exit_code").exists)

    assert app.outcome(app.jobs.remove([going_on])) is None

    monkeypatch.setattr(PlainProvider, "observe", observe)
    app.wait_unchecked("server")
    record = app.records.get(run_id)
    assert record.transfer is TransferState.removed
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.running  # the last one read
    assert app.records.holding("server") == ()
    assert not can_cancel(record)


def test_a_removed_run_keeps_the_end_that_the_machines_screen_read(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No check had read it: the run shows how it ended, and can be tried again."""
    run_id = app.run("--wait-for", f"../{GATE}", "--exit-code", "3")
    app.wait_for(run_id, ExecutionState.running)
    going_on, ref = _stored(app)[run_id], app.records.get(run_id).ref
    provider = app.jobs.provider("server")
    observe = PlainProvider.observe
    _no_check_reads(app, monkeypatch)
    (app.folder(run_id) / GATE).touch()
    app.wait((app.folder(run_id) / "exit_code").exists)
    ended = attrs.evolve(going_on, state=observe(plain(provider), [ref])[ref].state)

    assert app.outcome(app.jobs.remove([ended])) is None

    record = app.records.get(run_id)
    assert record.transfer is TransferState.removed
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.failed
    assert can_retry(record)


def test_a_window_whose_records_a_newer_app_updated_removes_no_run(app: App) -> None:
    """It couldn't record the removal: the new app would still look for the folder."""
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    stored, folder = _stored(app)[run_id], app.folder(run_id)
    update_records(app.records)

    outcome = app.outcome(app.jobs.remove([stored]))

    assert isinstance(outcome, DatabaseVersionError)
    assert (folder / "run" / "log").is_file()


def test_a_removed_run_leaves_the_machine_and_no_longer_holds_it(app: App) -> None:
    """Its folder is gone, its record says ``removed``, and the machine can change again."""
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    assert app.records.holding("server") == (run_id,)  # ended, but not retrieved

    outcome = app.outcome(app.jobs.remove([_stored(app)[run_id]]))

    assert outcome is None
    assert not app.folder(run_id).exists()
    assert app.records.get(run_id).transfer is TransferState.removed
    assert app.records.holding("server") == ()


def test_a_remove_ends_though_a_file_is_written_by_its_path_meanwhile(
    app: App, on_path: Callable[[str, str], None]
) -> None:
    """A file written by the folder's path while rm empties it doesn't stop the removal.

    Such as run.sh's last state, or the lock that another command opens.
    """
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    folder = app.folder(run_id)
    real_rm = shutil.which("rm")
    # rm empties the folder, the late write comes by the folder's path, then rm takes the folder
    on_path(
        "rm",
        f"""{real_rm} -rf -- "$3"/*
touch {folder}/lock 2>/dev/null
rmdir -- "$3"
""",
    )

    outcome = app.outcome(app.jobs.remove([_stored(app)[run_id]]))

    assert outcome is None
    assert not folder.exists()
    assert list(folder.parent.glob(".removing-*")) == []


def test_a_remove_leaves_a_run_that_goes_on_and_removes_the_others(app: App) -> None:
    """The refusal of one run fails the job once the others are removed."""
    going_on = app.run("--wait-for", f"../{GATE}")
    ended = app.run("--steps", "1")
    app.wait_for(going_on, ExecutionState.running)
    app.wait_for(ended, ExecutionState.completed)
    stored = _stored(app)

    outcome = app.outcome(app.jobs.remove([stored[going_on], stored[ended]]))

    assert isinstance(outcome, ProviderError)
    assert "cancel it first" in str(outcome)
    assert app.folder(going_on).exists()
    assert app.records.get(going_on).transfer is TransferState.sent
    assert not app.folder(ended).exists()
    (app.folder(going_on) / GATE).touch()


@pytest.mark.parametrize("change", ["deleted", "cut", "unread", "unread after a choice"])
def test_a_retrieved_run_whose_results_are_no_longer_here_stays_on_its_machine(
    app: App, tmp_path: Path, change: str
) -> None:
    """The others are removed, and the job names it: the machine has its last copy.

    A ``retrieved`` file that can't be read tells nothing of what came here.
    """
    app.case = tmp_path
    lost, kept = app.run("--steps", "1"), app.run("--steps", "1")
    app.wait_for_transfer(lost, TransferState.retrieved)
    app.wait_for_transfer(kept, TransferState.retrieved)
    log = app.jobs.results_folder(app.records.get(lost)) / "log"
    if change == "deleted":
        log.unlink()
    elif change == "cut":
        log.write_text("cut")
    else:
        if change == "unread after a choice":  # which tells nothing of the other file
            record = app.records.get(lost)
            listed = app.jobs.provider("server").results(record.ref).files
            app.outcome(app.jobs.retrieve(record.attempt, listed[:1]))
        (app.folder(lost) / "retrieved").write_text("{")
    stored = _stored(app)

    outcome = app.outcome(app.jobs.remove_retrieved([stored[lost], stored[kept]]))

    assert isinstance(outcome, RequestRefusedError)
    assert f"{lost}: Results retrieved from it are no longer whole" in str(outcome)
    assert kept not in str(outcome)
    assert app.folder(lost).exists()
    assert app.records.get(lost).transfer is TransferState.retrieved
    assert app.records.get(kept).transfer is TransferState.removed


def test_a_retrieved_run_is_removed_with_its_results_in_a_chosen_folder_or_its_own_gone(
    app: App, tmp_path: Path
) -> None:
    """The user chose the folder of the first one; nothing is left to lose of the second."""
    app.case = tmp_path
    chosen, gone = app.run("--steps", "1"), app.run("--steps", "1")
    app.wait_for_transfer(gone, TransferState.retrieved)
    record = app.wait_for_transfer(chosen, TransferState.retrieved)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    files = app.jobs.provider("server").results(record.ref).files
    app.outcome(app.jobs.retrieve(record.attempt, files, elsewhere))
    shutil.rmtree(app.jobs.results_folder(record))
    stored = _stored(app)
    shutil.rmtree(app.folder(gone))

    assert app.outcome(app.jobs.remove_retrieved([stored[chosen], stored[gone]])) is None

    assert not app.folder(chosen).exists()
    assert app.records.get(chosen).transfer is TransferState.removed
    assert app.records.get(gone).transfer is TransferState.removed


def test_the_files_left_on_the_machine_don_t_keep_a_retrieved_run(app: App, tmp_path: Path) -> None:
    """The user chose the log alone: "Remove all retrieved" says that the rest goes.

    A first choice of all the files failed before any came: it left nothing here to look for.
    """
    app.case = tmp_path
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    run_id = app.run("--steps", "1")
    record = app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    files = app.jobs.provider("server").results(record.ref).files
    in_the_way = app.jobs.results_folder(record) / "result.json"
    in_the_way.mkdir(parents=True)
    app.outcome(app.jobs.retrieve(record.attempt, files))
    assert app.records.get(run_id).transfer is TransferState.failed
    shutil.rmtree(in_the_way)
    app.outcome(app.jobs.retrieve(record.attempt, files[:1]))

    assert app.outcome(app.jobs.remove_retrieved([_stored(app)[run_id]])) is None

    assert not app.folder(run_id).exists()


@pytest.mark.parametrize("again", [False, True], ids=["last choice", "earlier choice"])
def test_a_chosen_file_that_the_machine_didn_t_note_keeps_the_run(
    app: App, tmp_path: Path, *, again: bool
) -> None:
    """Its disk was full: the file came, then went from here. The machine has its last copy."""
    app.case = tmp_path
    app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    run_id = app.run("--steps", "1")
    record = app.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    log, result = app.jobs.provider("server").results(record.ref).files
    app.outcome(app.jobs.retrieve(record.attempt, [log]))
    noted = (app.folder(run_id) / "retrieved").read_text()
    app.outcome(app.jobs.retrieve(record.attempt, [result]))
    (app.folder(run_id) / "retrieved").write_text(noted)
    if again:
        app.outcome(app.jobs.retrieve(record.attempt, [log]))
    (app.jobs.results_folder(record) / "result.json").unlink()

    outcome = app.outcome(app.jobs.remove_retrieved([_stored(app)[run_id]]))

    assert isinstance(outcome, RequestRefusedError)
    assert app.folder(run_id).exists()


@pytest.mark.parametrize("claimed", [True, False], ids=["another session", "not retrieved"])
def test_a_run_whose_files_are_asked_again_isn_t_removed_as_retrieved(
    app: App, tmp_path: Path, *, claimed: bool
) -> None:
    """The user clicked before: a file still to come would go with the folder.

    The job names each run that stays, whatever the reason.
    """
    app.case = tmp_path
    asked, lost = app.run("--steps", "1"), app.run("--steps", "1")
    record = app.wait_for_transfer(asked, TransferState.retrieved)
    shutil.rmtree(app.jobs.results_folder(app.wait_for_transfer(lost, TransferState.retrieved)))
    app.main_view.jobs.wait(DEADLINE_S)
    stored = _stored(app)
    claim = app.records.claim(record.attempt) if claimed else None
    if not claimed:
        app.records.set_transfer(record.attempt, TransferState.waiting_for_choice, _T0)
    try:
        outcome = app.outcome(app.jobs.remove_retrieved([stored[asked], stored[lost]]))
    finally:
        if claim is not None:
            claim.release()

    assert isinstance(outcome, RequestRefusedError)
    reason = (
        "It is being retrieved, or removed." if claimed else "Its results aren't all retrieved."
    )
    assert f"{asked}: {reason}" in str(outcome)
    assert f"{lost}: Results retrieved from it are no longer whole" in str(outcome)
    assert app.folder(asked).exists()


def test_a_run_whose_workspace_moved_is_looked_at_where_it_is(app: App, tmp_path: Path) -> None:
    """The folder recorded is gone: the one to remove has the last copy of the results."""
    app.case = tmp_path
    run_id = app.run("--steps", "1")
    record = app.wait_for_transfer(run_id, TransferState.retrieved)
    stored = _stored(app)[run_id]
    moved = app.folder(run_id).rename(tmp_path / "moved")
    (app.jobs.results_folder(record) / "log").unlink()
    there = RunRef(machine=stored.ref.machine, folder=PurePosixPath(moved.as_posix()))

    outcome = app.outcome(app.jobs.remove_retrieved([attrs.evolve(stored, ref=there)]))

    assert isinstance(outcome, RequestRefusedError)
    assert moved.exists()


def test_a_run_removed_since_the_click_is_no_run_that_stays(app: App, tmp_path: Path) -> None:
    """Another session removed it first: nothing is left to say."""
    app.case = tmp_path
    run_id = app.run("--steps", "1")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    stored = [_stored(app)[run_id]]
    assert app.outcome(app.jobs.remove(stored)) is None

    assert app.outcome(app.jobs.remove_retrieved(stored)) is None


def test_a_disk_that_refuses_keeps_the_run_and_the_others_are_removed(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The results could still be lost here: the machine keeps their copy."""
    app.case = tmp_path
    refused, kept = app.run("--steps", "1"), app.run("--steps", "1")
    app.wait_for_transfer(refused, TransferState.retrieved)
    app.wait_for_transfer(kept, TransferState.retrieved)
    stored = _stored(app)

    def synced(files: Sequence[tuple[Path, Path]]) -> None:
        if any(refused in path.parts for path, _ in files):
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(jobs_module, "sync_files", synced)
    outcome = app.outcome(app.jobs.remove_retrieved([stored[refused], stored[kept]]))

    assert isinstance(outcome, RequestRefusedError)
    assert f"{refused}: [Errno {errno.EIO}] Input/output error" in str(outcome)
    assert app.folder(refused).exists()
    assert not app.folder(kept).exists()


def test_a_run_forgotten_since_the_click_stays_on_its_machine(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """No record says where its files came: it isn't removed as retrieved."""
    elsewhere = App(other_records, app.machine, case=tmp_path)
    run_id = elsewhere.run("--steps", "1")
    elsewhere.wait_for_transfer(run_id, TransferState.retrieved)

    outcome = app.outcome(app.jobs.remove_retrieved([_stored(app)[run_id]]))

    assert isinstance(outcome, RequestRefusedError)
    assert elsewhere.folder(run_id).exists()


def test_a_run_removed_through_another_path_of_its_folder_is_recorded_so(
    app: App, tmp_path: Path
) -> None:
    """The computer that sent a run taken over here can name the workspace through a link."""
    run_id = app.run("--steps", "1")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    stored = _stored(app)[run_id]
    link = tmp_path / "link"
    link.symlink_to(app.folder(run_id).parent)
    there = RunRef(machine=stored.ref.machine, folder=PurePosixPath(str(link / run_id)))

    assert app.outcome(app.jobs.remove([attrs.evolve(stored, ref=there)])) is None

    assert app.records.get(run_id).transfer is TransferState.removed


def test_a_removed_run_recorded_elsewhere_leaves_the_records_here_alone(
    app: App, other_records: RunRecordTable
) -> None:
    """Another app of this computer, with records of its own, started the runs.

    Only a record of the same run, on the same machine, gets ``removed``: a run of another
    machine can have the same ID.
    """
    elsewhere = App(other_records, app.machine, computer="laptop")
    not_here, same_id = elsewhere.run("--steps", "1"), elsewhere.run("--steps", "1")
    elsewhere.wait_for(not_here, ExecutionState.completed)
    elsewhere.wait_for(same_id, ExecutionState.completed)
    cluster = request("--steps", "1", machine="cluster")
    attempt = Attempt(run_id=same_id, number=1, request=cluster, folder=PurePosixPath("/w"))
    app.records.add(Run(id=same_id, request=cluster, computer="laptop"), attempt, _T0)
    stored = _stored(app)

    outcome = app.outcome(app.jobs.remove([stored[not_here], stored[same_id]]))

    assert outcome is None
    assert not elsewhere.folder(not_here).exists()
    assert not elsewhere.folder(same_id).exists()
    assert app.records.get(same_id).transfer is TransferState.waiting_to_send


def test_a_run_taken_over_is_recorded_here_held_and_followed_to_its_end(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """It joins the study, with the computer that started it; this app's check reads its end."""
    started_elsewhere = App(other_records, app.machine, computer="desktop")
    run_id = started_elsewhere.run("--wait-for", f"../{GATE}")
    started_elsewhere.wait_for(run_id, ExecutionState.running)

    outcome = app.outcome(app.jobs.take_over(_stored(app)[run_id], tmp_path))

    assert outcome == run_id
    assert app.study == [run_id]
    record = app.records.get(run_id)
    assert (record.run.computer, record.transfer) == ("desktop", TransferState.sent)
    assert _stored(app)[run_id].holder == "laptop"
    app.wait_checked("server")
    (app.folder(run_id) / GATE).touch()
    assert app.wait_for(run_id, *ENDED).execution is ExecutionState.completed


def test_a_run_taken_back_keeps_its_record(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """The computer that started the run takes it back: its record stays, held here again."""
    assert app.case is not None
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)
    first = app.wait_for_transfer(run_id, TransferState.retrieved)
    elsewhere = App(other_records, app.machine, computer="desktop")
    elsewhere.outcome(elsewhere.jobs.take_over(_stored(elsewhere)[run_id], tmp_path))

    outcome = app.outcome(app.jobs.take_over(_stored(app)[run_id], app.case))

    assert outcome == run_id
    # sent again, then nothing more to retrieve: retrieved again
    assert app.wait_for_transfer(run_id, TransferState.retrieved) == first
    assert _stored(app)[run_id].holder == "laptop"


#: another computer that took a run over, or another app of this one, and how a message names it
OTHER_HOLDERS = pytest.mark.parametrize(
    ("computer", "holder"),
    [("desktop", "The computer desktop"), ("laptop", "Another app on this computer")],
    ids=["computer", "app"],
)


def _take_elsewhere(app: App, run_id: str, computer: str = "desktop") -> None:
    """Make another app hold the run, on ``computer``, without following it there."""
    transport = plain(app.jobs.provider("server")).transport
    other = PlainProvider(app.machine, transport, computer=computer, app="other")
    other.take_over(app.records.get(run_id).ref)


@pytest.mark.parametrize("named", [True, False], ids=["named", "machine's own name"])
@pytest.mark.parametrize(
    ("second_read", "expected"),
    [
        ("held here", TransferState.sent),
        ("folder gone", TransferState.taken_over),
        ("no answer", TransferState.taken_over),
        ("taken over here", TransferState.taken_over),
    ],
)
def test_a_run_that_another_app_took_back_during_a_check_is_still_followed(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    second_read: str,
    expected: TransferState,
    *,
    named: bool,
) -> None:
    """The check read the desktop as the holder, before the other app here took the run back.

    It reads the holder again. A takeover by a session of this app records the run itself.
    """
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    observe = PlainProvider.observe
    _no_check_reads(app, monkeypatch)
    record = app.records.get(run_id)
    if not named:
        app.checks.computer = None
        (app.folder(run_id) / "holder").write_text(f"{platform.node()}\n")
    no_answer = PlainProvider.observe

    def reads(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        if threading.current_thread() is not threading.main_thread() or second_read == "no answer":
            return no_answer(provider, refs)
        if second_read == "taken over here":
            app.checks.start_takeover(run_id)
        read = observe(provider, refs)
        if second_read == "folder gone":
            gone = RunState(ExecutionState.unknown, datetime.now(timezone.utc))
            return {ref: ObservedRun(state=gone, holder=None) for ref in read}
        return read

    monkeypatch.setattr(PlainProvider, "observe", reads)

    app.checks.taken_over(
        app.records,
        record.attempt,
        RunTakenOverError(record.ref, "desktop"),
        app.checks.takeovers(),
    )

    assert app.records.get(run_id).transfer is expected
    (app.folder(run_id) / GATE).touch()


@OTHER_HOLDERS
def test_a_run_taken_over_while_it_goes_on_is_let_go_at_the_next_check(
    app: App, computer: str, holder: str
) -> None:
    """It is ``taken_over`` before it ends, and the app is told at Open; the run goes on.

    The service of the checks writes it: it has no session's function to call.
    """
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)

    _take_elsewhere(app, run_id, computer)

    record = app.wait_for_transfer(run_id, TransferState.taken_over)
    assert record.transfer_reason is not None
    assert record.transfer_reason.startswith(f"{holder} holds the run")
    app.wait_unchecked("server")
    assert app.ended == []
    app.jobs.follow([run_id])
    app.wait(lambda: bool(app.ended))
    assert app.ended == [(run_id, TransferState.taken_over)]
    assert app.records.get(run_id).execution == record.execution
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.running
    assert not (app.folder(run_id) / "exit_code").exists()
    (app.folder(run_id) / GATE).touch()


@pytest.mark.parametrize("retry", [False, True], ids=["first attempt", "retry"])
@pytest.mark.parametrize(
    ("failure", "tries"),
    [
        (ConnectionFailedError(SSHErrorKind.refused, "refused"), 3),
        (ConnectionFailedError(SSHErrorKind.refused, "refused"), 0),
        (ProviderError("The run folder couldn't be marked sent"), 3),
        (JobCanceledError(), 3),
    ],
    ids=["dropped", "dropped at the last try", "refused by the machine", "app stopped"],
)
def test_a_run_taken_over_during_its_send_is_no_failure_here(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    retry: bool,  # noqa: FBT001 (pytest parameter)
    failure: Exception,
    tries: int,
) -> None:
    """The laptop sleeps before it hears that its run is sent: the desktop's run goes on.

    It says who holds the run, and offers no second attempt beside it.
    """
    earlier = app.run("--steps", "1", "--exit-code", "3") if retry else None
    if earlier is not None:
        app.wait_for_transfer(earlier, TransferState.retrieved)
        app.wait(lambda: len(app.ended) == 1)
        app.ended.clear()
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
    monkeypatch.setattr(jobs_module, "SEND_RETRIES", tries)
    send = PlainProvider.send
    sent: list[str] = []

    def loses_the_answer(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        sent.append(attempt.name)
        _take_elsewhere(app, attempt.run_id)
        raise failure

    monkeypatch.setattr(PlainProvider, "send", loses_the_answer)
    start = app.jobs.run(request()) if earlier is None else app.jobs.retry(earlier, Resources())

    error = app.outcome(start)

    assert isinstance(error, RunTakenOverError)
    record = app.records.get(app.study[0])
    assert sent == [record.attempt.name]
    assert (record.transfer, record.execution) == (TransferState.taken_over, None)
    assert record.transfer_reason is not None
    assert "The computer desktop holds the run" in record.transfer_reason
    assert not can_retry(record)
    assert Path(record.ref.folder).is_dir()
    assert app.ended == [(record.attempt.name, TransferState.taken_over)]


def _busy(_provider: PlainProvider, ref: RunRef) -> None:
    """Remove nothing: another app holds the run folder's lock, such as for a retrieval."""
    raise RunBusyError(ref)


def test_a_run_taken_over_is_no_failure_while_its_holder_retrieves_it(
    app: App, on_path: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The desktop holds the run folder's lock: the holder is read all the same.

    So it is when the run's files can't be listed, as when it removes one at that moment.
    """
    on_path("find", 'echo "find: No such file or directory" >&2; exit 1')
    send = PlainProvider.send

    def drops(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        _take_elsewhere(app, attempt.run_id)
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    monkeypatch.setattr(PlainProvider, "send", drops)
    monkeypatch.setattr(PlainProvider, "remove_failed_send", _busy)
    monkeypatch.setattr(jobs_module, "SEND_RETRIES", 0)

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, RunTakenOverError)
    assert error.holder == "desktop"
    assert app.records.get(app.study[0]).transfer is TransferState.taken_over


def test_a_canceled_send_says_that_its_folder_stays_while_another_app_holds_its_lock(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is still held here: it isn't taken over."""
    held = HeldSend(monkeypatch, "after")
    job = app.jobs.run(request())
    assert held.arrived.wait(DEADLINE_S)
    run_id = app.study[0]
    monkeypatch.setattr(PlainProvider, "remove_failed_send", _busy)
    try:
        app.jobs.cancel(run_id)
    finally:
        held.release.set()

    assert app.outcome(job) == run_id
    record = app.records.get(run_id)
    assert record.transfer is TransferState.send_canceled
    assert record.transfer_reason is not None
    assert record.transfer_reason.startswith("Its folder may still be on the machine: ")


def test_a_stop_between_two_tries_leaves_a_run_taken_over_to_its_holder(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another study opens as the send waits for its next try: the desktop's run is no failure."""
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 3600.0)
    send = PlainProvider.send
    failed = threading.Event()

    def drops(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        _take_elsewhere(app, attempt.run_id)
        failed.set()
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    monkeypatch.setattr(PlainProvider, "send", drops)
    job = app.jobs.run(request())
    assert failed.wait(DEADLINE_S)

    job.cancel()  # as Open does

    app.wait(lambda: bool(app.ended))
    assert app.ended == [(app.study[0], TransferState.taken_over)]
    assert app.folder(app.study[0]).is_dir()


def test_a_run_that_another_session_takes_back_during_its_send_stays_here(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send read the desktop as the holder just before: that answer comes too late."""
    send, remove = PlainProvider.send, PlainProvider.remove_failed_send

    def drops(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        _take_elsewhere(app, attempt.run_id)
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    def answers_late(provider: PlainProvider, ref: RunRef) -> None:
        try:
            remove(provider, ref)
        finally:  # the other session's takeover, on the machine then in the records
            taken = provider.take_over(ref)
            app.records.set_transfer(taken, TransferState.sent, datetime.now(timezone.utc))

    monkeypatch.setattr(PlainProvider, "send", drops)
    monkeypatch.setattr(PlainProvider, "remove_failed_send", answers_late)
    monkeypatch.setattr(jobs_module, "SEND_RETRIES", 0)

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, RunTakenOverError)
    assert app.records.get(app.study[0]).transfer is TransferState.sent


def _takes_back_then_drops(
    app: App, monkeypatch: pytest.MonkeyPatch, *, removes: bool = False
) -> list[Attempt]:
    """Make the first try of a send drop, once another session took the run back here.

    The desktop had taken it over meanwhile. The run is sent, and waits to be launched, or the
    session ``removes`` it. Return the attempt of each try.
    """
    send = PlainProvider.send
    tries: list[Attempt] = []

    def drops(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        tries.append(attempt)
        send(provider, attempt, *args)
        _take_elsewhere(app, attempt.run_id)
        app.records.set_transfer(
            provider.take_over(app.records.get(attempt.run_id).ref),
            TransferState.sent,
            datetime.now(timezone.utc),
        )
        if removes:
            provider.remove(app.records.get(attempt.run_id).ref)
            app.records.set_transfer(attempt, TransferState.removed, datetime.now(timezone.utc))
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    monkeypatch.setattr(PlainProvider, "send", drops)
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
    return tries


@pytest.mark.parametrize("retries", [0, 3])
def test_a_send_that_fails_leaves_a_run_that_another_session_took_back(
    app: App, monkeypatch: pytest.MonkeyPatch, retries: int
) -> None:
    """The run and its folder are that session's: it is no failure, and isn't sent again."""
    tries = _takes_back_then_drops(app, monkeypatch)
    monkeypatch.setattr(jobs_module, "SEND_RETRIES", retries)

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, ConnectionFailedError)
    assert len(tries) == 1
    record = app.records.get(app.study[0])
    assert (record.transfer, record.transfer_reason) == (TransferState.sent, None)
    assert app.folder(app.study[0]).is_dir()


def test_a_send_that_fails_leaves_a_run_that_another_session_removed(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user removed it there: it is no failure, and isn't sent again."""
    tries = _takes_back_then_drops(app, monkeypatch, removes=True)

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, ConnectionFailedError)
    assert len(tries) == 1
    record = app.records.get(app.study[0])
    assert (record.transfer, record.transfer_reason) == (TransferState.removed, None)
    assert not app.folder(app.study[0]).exists()


def test_the_cancel_of_a_send_leaves_a_run_that_another_session_took_back(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user cancels it again, now on its machine: the first cancel says so."""
    _takes_back_then_drops(app, monkeypatch)
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 3600.0)
    job = app.jobs.run(request())
    app.wait(
        lambda: bool(app.study) and app.records.get(app.study[0]).transfer is TransferState.sent
    )

    assert app.jobs.cancel(app.study[0]) is None

    error = app.outcome(job)
    assert isinstance(error, RequestRefusedError)
    assert "cancel it once more" in str(error)
    assert app.records.get(app.study[0]).transfer is TransferState.sent
    assert app.folder(app.study[0]).is_dir()


def test_the_cancel_of_a_send_ends_quietly_once_another_session_removed_the_run(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run is gone: there is nothing left to cancel once more."""
    _takes_back_then_drops(app, monkeypatch, removes=True)
    remove = PlainProvider.remove
    clicks: list[RunRef] = []

    def canceled_first(provider: PlainProvider, ref: RunRef) -> None:
        if not clicks:
            clicks.append(ref)
            app.jobs.cancel(app.study[0])
        remove(provider, ref)

    monkeypatch.setattr(PlainProvider, "remove", canceled_first)

    assert app.outcome(app.jobs.run(request())) == app.study[0]

    assert len(clicks) == 1
    assert app.records.get(app.study[0]).transfer is TransferState.removed


def test_a_cancel_during_the_bytes_leaves_the_folder_that_another_session_took_back(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send that stops removes its folder itself, before the app reads the records."""
    held = HeldSend(monkeypatch, "while")
    job = app.jobs.run(request(), mesh)
    try:
        assert held.arrived.wait(DEADLINE_S)
        run_id = held.sent[0]
        _take_elsewhere(app, run_id)
        taken = app.jobs.provider("server").take_over(app.records.get(run_id).ref)
        app.records.set_transfer(taken, TransferState.sent, datetime.now(timezone.utc))
        assert app.jobs.cancel(run_id) is None
    finally:
        held.release.set()

    error = app.outcome(job)

    assert isinstance(error, RequestRefusedError)
    assert "cancel it once more" in str(error)
    assert app.records.get(run_id).transfer is TransferState.sent
    assert app.folder(run_id).is_dir()


def test_a_cancel_after_the_last_bytes_leaves_a_run_that_another_session_took_back(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send succeeds, but the run is that session's, which can have launched it."""
    send = PlainProvider.send
    arrived, release = threading.Event(), threading.Event()

    def ends_late(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        _take_elsewhere(app, attempt.run_id)
        taken = provider.take_over(app.records.get(attempt.run_id).ref)
        app.records.set_transfer(taken, TransferState.sent, datetime.now(timezone.utc))
        arrived.set()
        assert release.wait(DEADLINE_S)

    monkeypatch.setattr(PlainProvider, "send", ends_late)
    job = app.jobs.run(request())
    try:
        assert arrived.wait(DEADLINE_S)
        run_id = _added(app, 1)
        assert app.jobs.cancel(run_id) is None
    finally:
        release.set()

    error = app.outcome(job)

    assert isinstance(error, RequestRefusedError)
    assert "cancel it once more" in str(error)
    assert app.records.get(run_id).transfer is TransferState.sent
    assert app.folder(run_id).is_dir()


def test_a_run_canceled_and_removed_elsewhere_during_its_send_is_not_sent_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its computer slept between two tries. It would compute the run beside its next attempt."""
    send = PlainProvider.send
    transport = plain(app.jobs.provider("server")).transport
    desktop = PlainProvider(app.machine, transport, computer="desktop")
    tries: list[Attempt] = []

    def drops(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        tries.append(attempt)
        if len(tries) == 1:
            send(provider, attempt, *args)
            raise ConnectionFailedError(SSHErrorKind.refused, "refused")
        ref = app.records.get(attempt.run_id).ref
        desktop.take_over(ref)
        desktop.cancel(ref)
        desktop.remove(ref)
        send(provider, attempt, *args)

    def dropped(_provider: PlainProvider, _ref: RunRef) -> None:
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    monkeypatch.setattr(PlainProvider, "send", drops)
    monkeypatch.setattr(PlainProvider, "remove_failed_send", dropped)
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)

    error = app.outcome(app.jobs.run(request()))

    assert "canceled or removed: it isn't sent again" in str(error)
    assert len(tries) == 2
    record = app.records.get(app.study[0])
    assert (record.transfer, record.transfer_reason) == (TransferState.failed, str(error))
    assert not app.folder(app.study[0]).exists()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_send_that_fails_keeps_its_reason_when_the_machine_stops_answering(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nobody can say who holds the run then: the user reads why the send failed."""
    send = PlainProvider.send

    def fails(provider: PlainProvider, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, *args)
        monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
        msg = "The run folder couldn't be marked sent"
        raise ProviderError(msg)

    monkeypatch.setattr(PlainProvider, "send", fails)

    error = app.outcome(app.jobs.run(request()))

    assert str(error) == "The run folder couldn't be marked sent"
    record = app.records.get(app.study[0])
    assert (record.transfer, record.transfer_reason) == (TransferState.failed, str(error))


def _fails_out_of_reach(
    monkeypatch: pytest.MonkeyPatch, meanwhile: Callable[[Attempt], None]
) -> None:
    """Make each send fail once all is sent, then the machine not answer.

    ``meanwhile`` is called with the attempt before the machine stops to answer.
    """
    send = PlainProvider.send

    def fails(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        meanwhile(attempt)
        monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
        msg = "The run folder couldn't be marked sent"
        raise ProviderError(msg)

    monkeypatch.setattr(PlainProvider, "send", fails)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retry_starts_nothing_beside_a_run_that_another_computer_took_over(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send couldn't tell: the machine didn't answer. The retry asks it who holds the run."""
    with monkeypatch.context() as patch:
        _fails_out_of_reach(patch, lambda attempt: _take_elsewhere(app, attempt.run_id))
        app.outcome(app.jobs.run(request()))
    run_id = app.study[0]
    assert app.records.get(run_id).transfer is TransferState.failed

    error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))

    assert isinstance(error, RunTakenOverError)
    assert error.holder == "desktop"
    record = app.records.get(run_id)
    assert (record.attempt.number, record.transfer) == (1, TransferState.taken_over)
    assert app.ended == [(run_id, TransferState.failed), (run_id, TransferState.taken_over)]
    assert app.folder(run_id).is_dir()
    assert not app.folder(run_id).with_name(f"{run_id}.2").exists()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retry_refused_as_another_session_takes_the_run_back_leaves_it_here(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry read the desktop as the holder just before: that answer comes too late."""
    with monkeypatch.context() as patch:
        _fails_out_of_reach(patch, lambda attempt: _take_elsewhere(app, attempt.run_id))
        app.outcome(app.jobs.run(request()))
    run_id = app.study[0]
    remove = PlainProvider.remove_failed_send

    def answers_late(provider: PlainProvider, ref: RunRef) -> None:
        try:
            remove(provider, ref)
        finally:  # the other session's takeover, on the machine then in the records
            taken = provider.take_over(ref)
            app.records.set_transfer(taken, TransferState.sent, datetime.now(timezone.utc))

    monkeypatch.setattr(PlainProvider, "remove_failed_send", answers_late)

    error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))

    assert isinstance(error, RunTakenOverError)
    assert app.records.get(run_id).transfer is TransferState.sent
    assert app.ended == [(run_id, TransferState.failed)]  # not told that it left


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
@pytest.mark.parametrize("whole", [True, False], ids=["whole", "without its request"])
def test_a_retry_removes_the_folder_that_the_failed_send_left(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    whole: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """No other computer can then take it over and launch it beside the retry.

    A folder without ``request.json`` stays: no computer can take it over.
    """

    def cut(attempt: Attempt) -> None:
        if not whole:
            (app.folder(attempt.run_id) / "request.json").unlink()

    with monkeypatch.context() as patch:
        _fails_out_of_reach(patch, cut)
        app.outcome(app.jobs.run(request()))
    run_id = app.study[0]
    left = app.folder(run_id)
    assert left.is_dir()
    send = PlainProvider.send
    there: list[bool] = []  # as the next attempt is sent

    def looks(provider: PlainProvider, *args: Any) -> None:  # noqa: ANN401 (send's own)
        there.append(left.is_dir())
        send(provider, *args)

    monkeypatch.setattr(PlainProvider, "send", looks)

    assert app.outcome(app.jobs.retry(run_id, Resources(threads=2))) == run_id

    app.wait_for(run_id, ExecutionState.completed)
    assert app.records.get(run_id).attempt.number == 2
    assert there == [not whole]


def test_a_retry_that_finds_its_own_folder_is_failed_and_can_be_tried_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop also cut the removal of its first try: the folder isn't another computer's."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    send = PlainProvider.send
    sends: list[str] = []

    def drops_once(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        send(provider, attempt, *args)
        sends.append(attempt.name)
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    def dropped(*_args: object) -> None:
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    with monkeypatch.context() as patch:
        patch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
        patch.setattr(PlainProvider, "send", drops_once)
        patch.setattr(PlainProvider, "remove_failed_send", dropped)
        error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))

    assert isinstance(error, RunFolderExistsError)
    assert sends == [f"{run_id}.2"]
    record = app.records.get(run_id)
    assert (record.attempt.number, record.transfer) == (2, TransferState.failed)
    left = app.folder(run_id)
    assert app.outcome(app.jobs.retry(run_id, Resources(threads=2))) == run_id
    assert app.records.get(run_id).attempt.number == 3
    assert not left.exists()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retry_keeps_the_results_of_a_run_that_came_back(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The desktop computed the run, and this computer took it back, without its records.

    Such as from another app: here, the send still shows ``failed``.
    """
    transport = plain(app.jobs.provider("server")).transport
    with monkeypatch.context() as patch:
        _fails_out_of_reach(patch, lambda attempt: _take_elsewhere(app, attempt.run_id))
        app.outcome(app.jobs.run(request("--steps", "1")))
    run_id = app.study[0]
    record = app.records.get(run_id)
    desktop = PlainProvider(app.machine, transport, computer="desktop")
    desktop.launch(record.attempt)
    desktop.wait(record.ref, poll=0.05, timeout=DEADLINE_S)
    app.jobs.provider("server").take_over(record.ref)

    error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))

    assert isinstance(error, ProviderError)
    assert "was launched or taken over: take it over" in str(error)
    assert "step 1/1" in (app.folder(run_id) / "run" / "log").read_text()
    assert app.records.get(run_id).attempt.number == 1


@pytest.mark.parametrize("transfer", [TransferState.failed, TransferState.sending])
def test_a_run_taken_back_that_the_study_refuses_is_no_failed_send(
    app: App, tmp_path: Path, transfer: TransferState
) -> None:
    """It is this computer's from then on: neither Retry nor Open takes it for a failed send."""
    attempt = _attempt(app, "20260101-000000-00000000")
    app.records.add(
        Run(id=attempt.run_id, request=attempt.request, computer="laptop"),
        attempt,
        datetime.now(timezone.utc),
    )
    app.records.set_transfer(attempt, transfer, datetime.now(timezone.utc))
    app.jobs.provider("server").send(attempt)
    _take_elsewhere(app, attempt.run_id)

    app.outcome(
        app.jobs.take_over(_stored(app)[attempt.run_id], tmp_path, add_to_study=_full_study)
    )

    record = app.records.get(attempt.run_id)
    assert (record.transfer, can_retry(record)) == (TransferState.sent, False)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_retry_waits_while_the_folder_that_the_failed_send_left_is_in_use(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run may go on there: no attempt starts beside it, and a later click tries again."""
    with monkeypatch.context() as patch:
        _fails_out_of_reach(patch, lambda _attempt: None)
        app.outcome(app.jobs.run(request()))
    run_id = app.study[0]
    with monkeypatch.context() as patch:
        patch.setattr(PlainProvider, "remove_failed_send", _busy)

        error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))

    assert isinstance(error, RunBusyError)
    record = app.records.get(run_id)
    assert (record.attempt.number, record.transfer) == (1, TransferState.failed)
    assert not app.folder(run_id).with_name(f"{run_id}.2").exists()
    assert app.outcome(app.jobs.retry(run_id, Resources(threads=2))) == run_id


@pytest.mark.parametrize("busy", [False, True], ids=["free", "locked by its holder"])
def test_the_cancel_of_a_send_leaves_a_run_taken_over_to_its_holder(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    busy: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The desktop took the run over before the cancel removed its folder: the cancel fails."""
    if busy:
        monkeypatch.setattr(PlainProvider, "remove_failed_send", _busy)
    held = HeldSend(monkeypatch, "after")
    job = app.jobs.run(request())
    assert held.arrived.wait(DEADLINE_S)
    run_id = app.study[0]
    try:
        app.jobs.cancel(run_id)
        _take_elsewhere(app, run_id)
    finally:
        held.release.set()

    assert isinstance(app.outcome(job), RunTakenOverError)
    record = app.records.get(run_id)
    assert (record.transfer, record.execution) == (TransferState.taken_over, None)
    assert app.folder(run_id).is_dir()
    assert app.ended == [(run_id, TransferState.taken_over)]


@pytest.mark.parametrize("busy", [False, True], ids=["free", "locked by its holder"])
def test_open_leaves_a_cut_send_that_another_computer_took_over_to_it(
    app: App,
    monkeypatch: pytest.MonkeyPatch,
    busy: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The app stopped during the send: at Open, the run is the desktop's, not a failed one."""
    if busy:
        monkeypatch.setattr(PlainProvider, "remove_failed_send", _busy)
    run = _record(app, "cut", TransferState.sending)
    _take_elsewhere(app, run.id)

    app.jobs.follow([run.id])
    app.wait(lambda: bool(app.ended))

    record = app.records.get(run.id)
    assert record.transfer is TransferState.taken_over
    assert record.transfer_reason is not None
    assert "The computer desktop holds the run" in record.transfer_reason
    assert app.folder(run.id).is_dir()


def test_a_run_taken_back_while_open_ends_its_cut_send_stays_here(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Open read the desktop as the holder just before: that answer comes too late."""
    run = _record(app, "cut", TransferState.sending)
    _take_elsewhere(app, run.id)
    refused, release = threading.Event(), threading.Event()
    remove = PlainProvider.remove_failed_send

    def answers_late(provider: PlainProvider, ref: RunRef) -> None:
        try:
            remove(provider, ref)
        finally:
            refused.set()
            assert release.wait(DEADLINE_S)

    monkeypatch.setattr(PlainProvider, "remove_failed_send", answers_late)
    app.jobs.follow([run.id])
    try:
        assert refused.wait(DEADLINE_S)
        assert app.outcome(app.jobs.take_over(_stored(app)[run.id], tmp_path)) == run.id
    finally:
        release.set()
    app.main_view.jobs.wait(DEADLINE_S)

    assert app.records.get(run.id).transfer is TransferState.sent
    assert (app.folder(run.id) / "holder").read_text() == f"{app.checks.computer}\n"


def test_an_attempt_made_elsewhere_and_taken_over_keeps_its_own_resources(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry from here failed before it found the desktop's: its resources were never sent."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    first = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    desktop = PlainProvider(
        app.machine, plain(app.jobs.provider("server")).transport, computer="desktop"
    )
    theirs = desktop.next_attempt(first, Resources(threads=2))
    desktop.send(theirs)

    def drops(*_args: object) -> None:
        raise ConnectionFailedError(SSHErrorKind.refused, "refused")

    monkeypatch.setattr(jobs_module, "SEND_RETRIES", 0)
    monkeypatch.setattr(PlainProvider, "send", drops)
    error = app.outcome(app.jobs.retry(run_id, Resources(threads=1)))
    assert isinstance(error, RunTakenOverError)

    (stored,) = (
        run
        for run in app.jobs.provider("server").stored_runs().runs
        if run.attempt.name == theirs.name
    )
    assert app.outcome(app.jobs.take_over(stored, tmp_path)) == run_id

    record = app.records.attempt(run_id, 2)
    assert record.attempt.request.resources == Resources(threads=2)
    assert record.transfer is TransferState.sent


def test_a_run_whose_state_can_t_be_read_keeps_its_last_one(app: App) -> None:
    """A damaged file leaves only its run out of the round: the other's end is recorded."""
    damaged, other = (app.run("--wait-for", f"../{GATE}") for _ in range(2))
    app.wait_for(damaged, ExecutionState.running)
    app.wait_for(other, ExecutionState.running)
    exit_code = app.folder(damaged) / "exit_code"
    exit_code.write_text("not a code\n")

    (app.folder(other) / GATE).touch()
    app.wait_for(other, ExecutionState.completed)

    record = app.records.get(damaged)
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.running
    assert (record.transfer, record.connection) == (TransferState.sent, ConnectionState.connected)
    exit_code.unlink()
    (app.folder(damaged) / GATE).touch()
    app.wait_for(damaged, ExecutionState.completed)


def test_a_waiting_run_taken_over_isn_t_launched_here(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round that finds it held elsewhere finds its core free too: the launch isn't ours."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run()
    app.wait_for(second, ExecutionState.waiting_for_cores)
    observe = PlainProvider.observe
    taken: list[None] = []

    def taken_before_read(
        provider: PlainProvider, refs: Sequence[RunRef]
    ) -> dict[RunRef, ObservedRun]:
        if not taken:
            _end(app, first)
            _take_elsewhere(app, second)
            taken.append(None)
        return observe(provider, refs)

    monkeypatch.setattr(PlainProvider, "observe", taken_before_read)

    record = app.wait_for_transfer(second, TransferState.taken_over)
    app.wait_unchecked("server")

    assert record.execution is not None
    assert record.execution.execution is ExecutionState.waiting_for_cores
    assert not (app.folder(second) / "launched").exists()


def _no_check_reads(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every read of the states fail, as when the machine doesn't answer.

    Return once a round has failed: the round that read before goes on no more. The machine's
    rounds come one at a time.
    """

    def fail(_provider: PlainProvider, _refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        msg = "the machine doesn't answer"
        raise TransportError(msg)

    failed = len(app.checks.errors)
    monkeypatch.setattr(PlainProvider, "observe", fail)
    app.wait(lambda: len(app.checks.errors) > failed)


def test_the_cancel_of_a_run_taken_over_fails_and_leaves_it_to_its_holder(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user clicks Cancel before a check sees the takeover: the run goes on to its end."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    _no_check_reads(app, monkeypatch)  # no check reads the new holder first
    _take_elsewhere(app, run_id)

    outcome = app.outcome(app.jobs.cancel(run_id))

    assert isinstance(outcome, RunTakenOverError)
    assert outcome.holder == "desktop"
    assert app.records.get(run_id).transfer is TransferState.taken_over
    assert app.ended == [(run_id, TransferState.taken_over)]
    (app.folder(run_id) / GATE).touch()
    _wait_for_file(app.folder(run_id) / "exit_code")
    assert (app.folder(run_id) / "exit_code").read_text().strip() == "0"


def test_a_holder_read_before_the_run_is_taken_back_changes_nothing(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check read ``desktop``, then this computer took the run back: it is still followed."""
    assert app.case is not None
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    observe = PlainProvider.observe
    read, taken_back = threading.Event(), threading.Event()

    def slow(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        if read.is_set():
            return observe(provider, refs)
        _take_elsewhere(app, run_id)
        found = observe(provider, refs)
        read.set()
        assert taken_back.wait(DEADLINE_S)
        return found

    monkeypatch.setattr(PlainProvider, "observe", slow)
    app.wait(read.is_set)
    try:
        assert app.outcome(app.jobs.take_over(_stored(app)[run_id], app.case)) == run_id
    finally:
        taken_back.set()
    (app.folder(run_id) / GATE).touch()

    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: bool(app.ended))
    assert app.ended == [(run_id, TransferState.retrieved)]


def test_a_holder_read_while_the_run_is_taken_back_changes_nothing(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check reads ``desktop`` during the takeover, which hasn't reached the machine yet."""
    assert app.case is not None
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    stored = _stored(app)[run_id]
    observe, take_over = PlainProvider.observe, PlainProvider.take_over
    rounds: list[None] = []

    def counted(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        rounds.append(None)
        return observe(provider, refs)

    def after_two_rounds(provider: PlainProvider, ref: RunRef) -> Attempt:
        if provider.computer == "laptop":
            take_over(PlainProvider(provider.machine, provider.transport, computer="desktop"), ref)
            # the third round from here starts once the second, which read "desktop", has ended
            before, deadline = len(rounds), time.monotonic() + DEADLINE_S
            while len(rounds) < before + 3:
                assert time.monotonic() < deadline, "the checks stopped"
                time.sleep(0.01)
        return take_over(provider, ref)

    monkeypatch.setattr(PlainProvider, "observe", counted)
    monkeypatch.setattr(PlainProvider, "take_over", after_two_rounds)

    assert app.outcome(app.jobs.take_over(stored, app.case)) == run_id

    (app.folder(run_id) / GATE).touch()
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: bool(app.ended))
    assert app.ended == [(run_id, TransferState.retrieved)]


def test_a_run_taken_over_whose_state_can_t_be_read_is_left_to_the_check(
    app: App, other_records: RunRecordTable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that fails after the take over records ``unknown``: the checking task reads it."""
    started_elsewhere = App(other_records, app.machine, computer="desktop")
    run_id = started_elsewhere.run("--steps", "1")
    started_elsewhere.wait_for(run_id, ExecutionState.completed)
    stored = _stored(app)[run_id]
    states = PlainProvider.states
    failed: list[None] = []

    def fails_once(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, RunState]:
        if not failed:
            failed.append(None)
            raise ConnectionFailedError(SSHErrorKind.connection_lost, "Connection reset by peer")
        return states(provider, refs)

    monkeypatch.setattr(PlainProvider, "states", fails_once)

    outcome = app.outcome(app.jobs.take_over(stored, tmp_path))

    assert outcome == run_id
    assert app.study == [run_id]
    assert app.wait_for(run_id, *ENDED).execution is ExecutionState.completed


def _ended_elsewhere(app: App, records: RunRecordTable, case: Path) -> str:
    """Run the solver to its end from a computer whose study is ``case``; nothing is retrieved."""
    case.mkdir()
    machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    desktop = App(records, machine, computer="desktop", case=case)
    run_id = desktop.run("--steps", "1")
    desktop.wait_for_transfer(run_id, TransferState.waiting_for_choice)
    return run_id


def test_an_ended_run_taken_over_is_retrieved_into_the_folder_given(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """The folder of its request, another computer's, gets nothing, even when it exists here."""
    old, here = tmp_path / "desktop", tmp_path / "here"
    run_id = _ended_elsewhere(app, other_records, old)
    here.mkdir()
    seen: list[tuple[str, str, list[tuple[str, TransferState]]]] = []

    def add_to_study(added: str) -> None:
        folder = app.records.get(added).run.request.input_folder
        seen.append((added, folder, list(app.ended)))

    job = app.jobs.take_over(_stored(app)[run_id], here, add_to_study=add_to_study)

    assert app.outcome(job) == run_id
    app.wait(lambda: bool(app.ended))
    assert app.ended == [(run_id, TransferState.retrieved)]
    assert seen == [(run_id, str(here), [])]
    assert app.study == []  # the call's function takes the place of the app's
    assert (here / "results" / run_id / "log").is_file()
    assert list(old.iterdir()) == []


def test_nothing_of_a_run_is_retrieved_until_its_takeover_has_added_it(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine's check reads the end of the run taken back meanwhile, also after an Open.

    The session's looks leave it until the takeover ends, then retrieve the run. The run's other
    actions, which would use its old folder, are refused.
    """
    monkeypatch.setattr(jobs_module, "_LOOK_EVERY_S", 0.05)  # the test waits for two looks
    here = tmp_path / "here"
    here.mkdir()
    run_id = app.run("--wait-for", f"../{GATE}", "--exit-code", "3")
    app.wait_for(run_id, ExecutionState.running)
    # no check reads the run until the takeover starts: it would find it taken over first.
    # The test reads it, on the main thread
    observe, unread = PlainProvider.observe, threading.Event()

    def held(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        if not unread.is_set() and threading.current_thread() is not threading.main_thread():
            msg = "the machine doesn't answer"
            raise TransportError(msg)
        return observe(provider, refs)

    failed = len(app.checks.errors)
    monkeypatch.setattr(PlainProvider, "observe", held)
    app.wait(lambda: len(app.checks.errors) > failed)  # the round that read before has ended
    PlainProvider(app.machine, LocalTransport(), computer="desktop").take_over(
        app.records.get(run_id).ref
    )
    stored = _stored(app)[run_id]
    entered, release = threading.Event(), threading.Event()

    def add_to_study(_run_id: str) -> None:
        entered.set()
        assert release.wait(DEADLINE_S)

    app.jobs.take_over(stored, here, add_to_study=add_to_study)
    unread.set()
    try:
        app.wait(entered.is_set)
        assert app.jobs.copy(run_id, ()) is None
        with pytest.raises(RequestRefusedError, match="taken over"):
            app.jobs.relocate(run_id, tmp_path)
        with pytest.raises(RequestRefusedError, match="taken over"):
            app.jobs.take_over(stored, here)
        (app.folder(run_id) / GATE).touch()
        app.wait_for(run_id, ExecutionState.failed)
        with pytest.raises(RequestRefusedError, match="taken over"):
            app.jobs.retry(run_id, Resources())
        app.main_view.jobs.drop()  # as Open does: the takeover goes on, its outcome is lost
        looks: list[None] = []

        def looked(
            records: RunRecordTable, transfers: Collection[TransferState]
        ) -> tuple[RunRecord, ...]:
            looks.append(None)
            return ended_in(records, transfers)

        monkeypatch.setattr(jobs_module, "ended_in", looked)
        app.jobs.follow([run_id])  # which tries to retrieve the run that has ended
        app.wait_unchecked("server")  # the check has read its end
        # the session's looks for the ended runs find it then, and leave it to the takeover:
        # each look is counted as it starts, so those from now began after the end
        begun = len(looks)
        app.wait(lambda: len(looks) >= begun + 2)
        assert app.ended == []
        assert not (here / "results").exists()
    finally:
        release.set()

    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert (here / "results" / run_id / "log").is_file()


def _full_study(_run_id: str) -> None:
    msg = "the study's database is full"
    raise OSError(msg)


def test_a_takeover_that_can_t_add_the_run_retrieves_nothing_and_can_be_made_again(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """The results would come for a run that the app doesn't know."""
    run_id = _ended_elsewhere(app, other_records, tmp_path / "desktop")
    stored = _stored(app)[run_id]
    here = tmp_path / "here"
    here.mkdir()

    error = app.outcome(app.jobs.take_over(stored, here, add_to_study=_full_study))

    assert isinstance(error, OSError)
    record = app.records.get(run_id)
    assert (record.transfer, record.execution) == (TransferState.sent, None)
    assert app.outcome(app.jobs.take_over(stored, here)) == run_id
    app.wait_for_transfer(run_id, TransferState.retrieved)
    assert app.study == [run_id]


def test_open_goes_on_with_a_takeover_that_the_app_s_stop_cut(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """It isn't a send that was cut: the run's folder stays on the machine, to be retrieved."""
    run_id = _ended_elsewhere(app, other_records, tmp_path / "desktop")
    here = tmp_path / "here"
    here.mkdir()
    # it leaves the records as a stop in the app's function does
    app.outcome(app.jobs.take_over(_stored(app)[run_id], here, add_to_study=_full_study))

    app.jobs.follow([run_id])

    app.wait(lambda: bool(app.ended))
    assert app.ended == [(run_id, TransferState.retrieved)]
    assert (here / "results" / run_id / "log").is_file()


def test_a_takeover_into_a_folder_that_doesn_t_exist_is_refused_at_once(
    app: App, other_records: RunRecordTable, tmp_path: Path
) -> None:
    """The other computer still holds the run, and nothing is recorded here."""
    run_id = _ended_elsewhere(app, other_records, tmp_path / "desktop")

    with pytest.raises(DestinationMissingError, match="nowhere"):
        app.jobs.take_over(_stored(app)[run_id], tmp_path / "nowhere")

    assert _stored(app)[run_id].holder == "desktop"
    assert app.records.attempts(run_id) == ()


# ---------------------------------------------------------------------------------------------
# Retry: the next attempt of a run


def _retried(
    app: App, run_id: str, resources: Resources, inputs: Union[FileList, None] = None
) -> None:
    """Start the run's next attempt, and wait for its start's outcome."""
    error = app.outcome(app.jobs.retry(run_id, resources, inputs))
    assert error == run_id, error


@pytest.mark.parametrize("machine", ["local", "ssh"], indirect=True)
def test_a_retry_runs_the_same_run_again_with_new_resources_in_folders_of_its_own(
    app: App,
) -> None:
    """The run keeps its ID and its row; its first attempt keeps its end and its results.

    The input folder is sent again as it is now, without the results that came into it.
    """
    assert app.case is not None
    (app.case / "case.json").write_text("{}")
    run_id = app.run("--steps", "1", "--exit-code", "3")
    first = app.wait_for_transfer(run_id, TransferState.retrieved)
    (app.case / "case.json").write_text('{"fixed": true}')

    _retried(app, run_id, Resources(threads=2), build_file_list(app.case))
    second = app.wait_for_transfer(run_id, TransferState.retrieved)

    assert second.attempt == Attempt(
        run_id=run_id,
        number=2,
        request=attrs.evolve(first.attempt.request, resources=Resources(threads=2)),
        folder=first.attempt.folder.with_name(f"{run_id}.2"),
    )
    assert app.records.attempts(run_id) == (first, second)
    assert Path(first.ref.folder).is_dir()  # it computed: its files stay on the machine too
    assert "fake solver · 2 threads" in (app.jobs.results_folder(second) / "log").read_text()
    assert "1 threads" in (app.jobs.results_folder(first) / "log").read_text()
    assert app.study == [run_id]
    sent = app.folder(run_id) / "inputs"
    assert sorted(path.name for path in sent.iterdir()) == ["case.json"]
    assert (sent / "case.json").read_text() == '{"fixed": true}'


def test_each_attempt_is_sent_with_the_app_s_files_made_for_it(app: App) -> None:
    """``run_files`` gets each attempt, the retry's included, and names its inputs' paths.

    The results folder is among the recorded run's exclusions: ``machine_path`` leaves it out,
    as the send does.
    """
    case = app.case
    assert case is not None
    (case / "mesh.med").write_bytes(b"mesh")
    seen: list[Attempt] = []

    def run_files(attempt: Attempt) -> dict[str, bytes]:
        seen.append(attempt)
        settings = {"steps": 1, "exit_code": 3 if attempt.number == 1 else 0}
        paths = {
            "working": str(attempt.working_folder),
            "mesh": str(machine_path(attempt, case / "mesh.med")),
            "earlier": str(machine_path(attempt, case / "results")),
        }
        return {
            "case.json": json.dumps(settings).encode(),
            "paths.json": json.dumps(paths).encode(),
        }

    app.jobs = RunJobs(
        app.main_view, app.records, app.checks, app.study.append, run_files=run_files
    )
    run_id = app.run("case.json", inputs=build_file_list(case))
    first = app.wait_for_transfer(run_id, TransferState.retrieved)

    _retried(app, run_id, Resources(threads=2), build_file_list(case))
    second = app.wait_for_transfer(run_id, TransferState.retrieved)

    assert seen == [first.attempt, second.attempt]
    assert first.run.request.exclusions == ("results/*",)
    assert first.execution is not None
    assert second.execution is not None
    assert (first.execution.exit_code, second.execution.exit_code) == (3, 0)
    paths = json.loads((app.jobs.results_folder(second) / "paths.json").read_text())
    assert paths == {
        "working": str(second.attempt.folder / "run"),
        "mesh": str(second.attempt.folder / "inputs" / "mesh.med"),
        "earlier": "None",
    }
    assert Path(paths["mesh"]).read_bytes() == b"mesh"  # the fake machine shares this disk


def test_a_run_whose_app_s_files_can_t_be_made_is_failed_before_its_send(app: App) -> None:
    """The record says why, and nothing is made on the machine."""

    def run_files(attempt: Attempt) -> dict[str, bytes]:
        msg = f"The export of {attempt.run_id} can't be written."
        raise OSError(msg)

    app.jobs = RunJobs(
        app.main_view, app.records, app.checks, app.study.append, run_files=run_files
    )

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, OSError)
    (run_id,) = app.study
    record = app.records.get(run_id)
    assert record.transfer is TransferState.failed
    assert record.transfer_reason == f"The export of {run_id} can't be written."
    assert _workspace(app) == []


def test_a_retry_is_refused_for_a_run_that_goes_on_or_completed(app: App) -> None:
    """Retry corrects a run that failed: one that goes on is canceled first."""
    completed = app.run("--steps", "1")
    going_on = app.run("--wait-for", f"../{GATE}")
    app.wait_for(completed, ExecutionState.completed)
    app.wait_for(going_on, ExecutionState.running)

    for run_id in (completed, going_on):
        with pytest.raises(RequestRefusedError, match="can't be tried again"):
            app.jobs.retry(run_id, Resources(threads=2))

    assert [len(app.records.attempts(run_id)) for run_id in (completed, going_on)] == [1, 1]
    (app.folder(going_on) / GATE).touch()


def test_a_retry_whose_run_changed_since_the_click_is_refused_in_its_job(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The job checks the run again: it may have changed since ``retry`` checked it."""
    run_id = app.run("--steps", "1")
    app.wait_for(run_id, ExecutionState.completed)

    at_the_click = [True]  # the run had failed; the job reads it completed

    def answer(record: RunRecord) -> bool:
        return at_the_click.pop() if at_the_click else can_retry(record)

    monkeypatch.setattr(jobs_module, "can_retry", answer)
    retried = app.jobs.retry(run_id, Resources(threads=2))
    error = app.outcome(retried)

    assert isinstance(error, RequestRefusedError)
    assert len(app.records.attempts(run_id)) == 1


_RETRY = [
    # ended without success, whatever its results became
    (ExecutionState.out_of_memory, TransferState.retrieved, True),
    (ExecutionState.timeout, TransferState.retrieving, True),
    (ExecutionState.failed, TransferState.failed, True),
    (ExecutionState.machine_stopped, TransferState.sent, True),
    (ExecutionState.canceled, TransferState.removed, True),
    # its send failed or was canceled: nothing started
    (None, TransferState.failed, True),
    (None, TransferState.send_canceled, True),
    # it completed, goes on, is being sent, another computer holds it, or a choice waits
    (ExecutionState.completed, TransferState.retrieved, False),
    (ExecutionState.running, TransferState.sent, False),
    (None, TransferState.sending, False),
    (None, TransferState.taken_over, False),
    (ExecutionState.failed, TransferState.taken_over, False),
    (ExecutionState.failed, TransferState.waiting_for_choice, False),
]


@pytest.mark.parametrize(("execution", "transfer", "retries"), _RETRY)
def test_a_run_can_be_tried_again_once_it_ended_without_success_here(
    records: RunRecordTable,
    execution: Union[ExecutionState, None],
    transfer: TransferState,
    retries: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Only the computer that holds the run tries it again, once no choice of its files waits.

    A run whose send failed is tried again too: nothing of it started.
    """
    attempt = Attempt(run_id="run-1", number=1, request=request(), folder=PurePosixPath("/w/run-1"))
    now = datetime.now(timezone.utc)
    records.add(Run(id="run-1", request=attempt.request, computer="laptop"), attempt, now)
    if execution is not None:
        records.observe(attempt, RunState(execution, now))
    records.set_transfer(attempt, transfer, now)

    assert can_retry(records.get("run-1")) is retries


@pytest.mark.parametrize("computer", ["desktop", "laptop"])
def test_an_attempt_that_another_computer_started_first_is_forgotten_here(
    app: App, computer: str
) -> None:
    """Its folder on the machine is theirs, and left alone: take it over to follow it.

    So is one that this computer holds, such as from an app with other records.
    """
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    theirs = app.folder(run_id).with_name(f"{run_id}.2")
    maker = PlainProvider(
        app.machine, plain(app.jobs.provider("server")).transport, computer=computer
    )
    maker.send(maker.next_attempt(app.records.get(run_id).attempt, Resources(threads=2)))

    error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))

    assert isinstance(error, RequestRefusedError)
    assert str(error).startswith(f"Another computer started the attempt 2 of the run {run_id}.")
    assert [record.attempt.number for record in app.records.attempts(run_id)] == [1]
    assert (theirs / "request.json").exists()


@pytest.mark.parametrize("left", [TransferState.sent, TransferState.abandoned])
@pytest.mark.parametrize("when", ["before its turn", "as its folder is made"])
def test_a_retry_leaves_its_attempt_that_another_session_took_over_first(
    app: App, monkeypatch: pytest.MonkeyPatch, when: str, left: TransferState
) -> None:
    """The desktop made the attempt while this retry waited in line: that session follows it."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    here = app.jobs.provider("server")
    desktop = PlainProvider(app.machine, plain(here).transport, computer="desktop")
    send = PlainProvider.send
    add_attempt = RunRecordTable.add_attempt

    def made_elsewhere(attempt: Attempt) -> None:
        send(desktop, attempt)
        taken = here.take_over(app.records.attempt(run_id, 2).ref)
        app.records.set_transfer(taken, left, datetime.now(timezone.utc))

    def adds(records: RunRecordTable, attempt: Attempt, at: datetime) -> None:
        add_attempt(records, attempt, at)
        made_elsewhere(attempt)

    def sends(provider: PlainProvider, attempt: Attempt, *args: Any) -> None:  # noqa: ANN401 (send's own)
        if when == "as its folder is made":
            made_elsewhere(attempt)
        tries.append(attempt)
        send(provider, attempt, *args)

    tries: list[Attempt] = []
    monkeypatch.setattr(PlainProvider, "send", sends)
    if when == "before its turn":
        monkeypatch.setattr(RunRecordTable, "add_attempt", adds)

    error = app.outcome(app.jobs.retry(run_id, Resources()))

    assert isinstance(error, RequestRefusedError)
    assert "another session here follows it" in str(error)
    # nothing is sent for an attempt that another session follows
    assert len(tries) == (0 if (when, left) == ("before its turn", TransferState.sent) else 1)
    record = app.records.get(run_id)
    assert (record.attempt.number, record.transfer) == (2, left)
    assert app.folder(run_id).with_name(f"{run_id}.2").is_dir()


@pytest.mark.parametrize("whole", [True, False])
def test_a_retry_removes_the_folder_that_an_earlier_attempt_left(app: App, *, whole: bool) -> None:
    """Version 0.1.0 left it there: the machine would refuse each new attempt beside it.

    One that isn't ``whole`` stays, without its ``request.json``: no attempt is refused beside it.
    """
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    provider = app.jobs.provider("server")
    now = datetime.now(timezone.utc)
    left = provider.next_attempt(app.records.get(run_id).attempt, Resources())
    provider.send(left)  # its send failed as the machine stopped answering
    if not whole:
        (Path(left.folder.as_posix()) / "request.json").unlink()
    app.records.add_attempt(left, now)
    app.records.set_transfer(left, TransferState.failed, now)
    third = provider.next_attempt(left, Resources())
    app.records.add_attempt(third, now)
    app.records.observe(third, RunState(ExecutionState.failed, now))
    app.records.set_transfer(third, TransferState.retrieved, now)

    _retried(app, run_id, Resources())

    assert Path(left.folder.as_posix()).exists() is not whole
    assert app.records.get(run_id).attempt.number == 4


def test_an_earlier_attempt_is_retrieved_again_and_its_log_read_apart(app: App) -> None:
    """Its bytes don't show in the run's row: the row shows the last attempt."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    first = app.wait_for_transfer(run_id, TransferState.retrieved)
    _retried(app, run_id, Resources(threads=2))
    app.wait_for_transfer(run_id, TransferState.retrieved)
    app.main_view.jobs.wait(DEADLINE_S)  # the last report of the second attempt's bytes too
    results = app.jobs.results_folder(first)
    shutil.rmtree(results)
    app.records.set_transfer(first.attempt, TransferState.failed, datetime.now(timezone.utc))
    progress: list[tuple[str, int, int]] = []

    def report(run: str, done: int, total: int) -> None:
        progress.append((run, done, total))

    app.jobs.transfer_progress.connect(report)
    files = app.jobs.provider("server").results(first.ref).files

    job = app.jobs.retrieve(first.attempt, files)
    assert job is not None
    app.outcome(job)

    assert app.records.attempt(run_id, 1).transfer is TransferState.retrieved
    assert app.records.get(run_id).attempt.number == 2
    assert progress == []
    log = Log(app, _quick(app.jobs.log(run_id, 1)))
    app.wait(lambda: bool(log.outcome))
    assert log.text == (results / "log").read_text()
    assert "1 threads" in log.text


def test_an_attempt_whose_send_failed_is_tried_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry that the machine refuses leaves the run free to try again, as a third attempt."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    send = PlainProvider.send

    def full(*_args: object, **_kwargs: object) -> None:
        where = "on the machine"
        raise NotEnoughSpaceError(where, 2 * 2**30, 2**30)

    monkeypatch.setattr(PlainProvider, "send", full)
    error = app.outcome(app.jobs.retry(run_id, Resources(threads=2)))
    assert isinstance(error, NotEnoughSpaceError)
    monkeypatch.setattr(PlainProvider, "send", send)

    _retried(app, run_id, Resources(threads=2))
    third = app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: len(app.ended) == 3)

    assert app.ended == [
        (run_id, TransferState.retrieved),
        (f"{run_id}.2", TransferState.failed),
        (f"{run_id}.3", TransferState.retrieved),
    ]
    assert third.attempt.folder.name == f"{run_id}.3"
    assert [record.transfer for record in app.records.attempts(run_id)] == [
        TransferState.retrieved,
        TransferState.failed,
        TransferState.retrieved,
    ]


def test_an_abandoned_run_lets_its_machine_go_and_is_followed_again_once_it_answers(
    app: App,
) -> None:
    """The machine left the list: the run is lost, and holds the machine until abandoned.

    Abandoned, it keeps its last state, isn't checked nor canceled, and its folder stays.
    Followed again, it is checked to its end, then retrieved.
    """
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    machine = app.machine
    app.machine = _renamed(machine)
    app.wait(lambda: app.records.get(run_id).connection is ConnectionState.lost)
    assert app.records.holding("server") == (run_id,)

    app.jobs.abandon(run_id)

    record = app.records.get(run_id)
    assert record.transfer is TransferState.abandoned
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.running
    assert app.records.holding("server") == ()
    with pytest.raises(RequestRefusedError, match="can't be canceled"):
        app.jobs.cancel(run_id)
    with pytest.raises(RequestRefusedError, match="no longer holds its machine"):
        app.jobs.abandon(run_id)
    app.wait_unchecked("server")
    assert app.folder(run_id).exists()

    app.machine = machine
    assert app.outcome(app.jobs.follow_again(run_id)) == run_id

    assert app.records.get(run_id).transfer is TransferState.sent
    app.wait_checked("server")
    (app.folder(run_id) / GATE).touch()
    app.wait_for(run_id, ExecutionState.completed)
    app.wait_for_transfer(run_id, TransferState.retrieved)


def test_a_takeover_is_recorded_at_once_for_the_other_apps(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The desktop made the attempt, and a retry from here records it as being sent.

    The retry finds the folder made as the takeover is recorded: it can't forget the attempt in
    the middle, nor can another app record the run first.
    """
    run_id = app.run("--steps", "1", "--exit-code", "3")
    app.wait_for_transfer(run_id, TransferState.retrieved)
    here = app.jobs.provider("server")
    desktop = PlainProvider(app.machine, plain(here).transport, computer="desktop")
    second = here.next_attempt(app.records.get(run_id).attempt, Resources())
    desktop.send(second)
    app.records.add_attempt(second, datetime.now(timezone.utc))
    stored = next(run for run in here.stored_runs().runs if run.attempt.number == 2)
    add, add_attempt = RunRecordTable.add, RunRecordTable.add_attempt
    refused: list[str] = []

    def another_writes() -> None:
        with contextlib.closing(
            sqlite3.connect(str(RECORDS_FILES[app.records]), timeout=0)
        ) as other:
            try:
                other.execute("DELETE FROM attempts WHERE number = 2")
            except sqlite3.OperationalError as error:
                refused.append(str(error))

    def adds_run(records: RunRecordTable, run: Run, attempt: Attempt, at: datetime) -> None:
        another_writes()
        add(records, run, attempt, at)

    def adds(records: RunRecordTable, attempt: Attempt, at: datetime) -> None:
        try:
            add_attempt(records, attempt, at)
        finally:
            another_writes()

    monkeypatch.setattr(RunRecordTable, "add", adds_run)
    monkeypatch.setattr(RunRecordTable, "add_attempt", adds)
    assert app.case is not None

    assert app.outcome(app.jobs.take_over(stored, app.case)) == run_id

    assert refused == ["database is locked"] * 2
    record = app.records.get(run_id)
    assert (record.attempt.number, record.transfer) == (2, TransferState.sent)


def test_a_cut_send_of_no_study_leaves_its_machine_once_taken_over(app: App) -> None:
    """No Open ends it: the user takes the run over, cancels it, then removes it."""
    _record(app, "cut", TransferState.sending)
    assert app.records.holding("server") == ("cut",)
    assert app.case is not None

    app.outcome(app.jobs.take_over(_stored(app)["cut"], app.case))
    canceling = app.jobs.cancel("cut")
    assert canceling is not None
    app.outcome(canceling)
    app.outcome(app.jobs.remove([_stored(app)["cut"]]))

    assert app.records.get("cut").transfer is TransferState.removed
    assert not app.folder("cut").exists()
    assert app.records.holding("server") == ()


def test_open_ends_a_cut_send_whose_claim_a_machines_screen_holds_for_an_instant(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The screen only looks whether the send goes on: Open tries the claim again."""
    _record(app, "cut", TransferState.sending)
    claim = RunRecordTable.claim
    tries: list[Attempt] = []

    def held_once(records: RunRecordTable, attempt: Attempt) -> FileClaim | None:
        tries.append(attempt)
        return None if len(tries) == 1 else claim(records, attempt)

    monkeypatch.setattr(RunRecordTable, "claim", held_once)

    app.jobs.follow(["cut"])

    app.wait_for_transfer("cut", TransferState.failed)


def test_open_ends_the_cut_sends_beside_an_attempt_that_a_retry_forgets(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retry found that another computer had made the attempt, as Open claimed it."""
    _record(app, "retried", TransferState.failed)
    first = app.records.get("retried").attempt
    second = app.jobs.provider("server").next_attempt(first, Resources())
    app.records.add_attempt(second, datetime.now(timezone.utc))
    _record(app, "cut", TransferState.sending)
    claim = RunRecordTable.claim

    def forgotten_first(records: RunRecordTable, attempt: Attempt) -> FileClaim | None:
        if attempt == second:
            records.forget(attempt)
        return claim(records, attempt)

    monkeypatch.setattr(RunRecordTable, "claim", forgotten_first)

    app.jobs.follow(["retried", "cut"])

    app.wait_for_transfer("cut", TransferState.failed)


def test_a_run_sent_whole_as_the_app_stopped_starts_once_followed_again(app: App) -> None:
    """Nothing of its send is left to do: Open would launch it too."""
    run = _record_sent(app, "whole", "--steps", "1")
    app.jobs.abandon(run.id)

    assert app.outcome(app.jobs.follow_again(run.id)) == run.id

    app.wait_for(run.id, ExecutionState.completed)


def test_a_run_taken_over_as_the_app_stopped_is_followed_again_after_an_abandon(app: App) -> None:
    """Another session took it over before its launch: its folder is no failed send's."""
    _record(app, "taken", TransferState.sending)
    app.jobs.provider("server").take_over(app.records.get("taken").ref)
    app.jobs.abandon("taken")

    assert app.outcome(app.jobs.follow_again("taken")) == "taken"

    assert app.records.get("taken").transfer is TransferState.sent
    assert app.folder("taken").exists()


@pytest.mark.parametrize("click", ["follow again", "open"])
def test_a_run_without_a_state_stays_as_it_is_while_another_app_holds_its_lock(
    app: App, monkeypatch: pytest.MonkeyPatch, click: str
) -> None:
    """Such as for a retrieval: ``failed``, it would hide a run that computes or has ended."""
    _record(app, "busy", TransferState.sending)
    remove = PlainProvider.remove_failed_send

    def busy(provider: PlainProvider, ref: RunRef) -> None:
        if ref.folder.name == "busy":
            raise RunBusyError(ref)
        remove(provider, ref)

    monkeypatch.setattr(PlainProvider, "remove_failed_send", busy)
    before = TransferState.sending
    if click == "open":
        _record(app, "cut", TransferState.sending)
        app.jobs.follow(["busy", "cut"])
        app.wait_for_transfer("cut", TransferState.failed)  # Open goes on with the others
    else:
        app.jobs.abandon("busy")
        before = TransferState.abandoned
        assert isinstance(app.outcome(app.jobs.follow_again("busy")), RunBusyError)

    assert app.records.get("busy").transfer is before


@pytest.mark.parametrize(("slept", "tries"), [(timedelta(hours=23), 2), (timedelta(hours=25), 1)])
def test_a_send_that_began_more_than_a_day_ago_is_not_tried_again(
    app: App, monkeypatch: pytest.MonkeyPatch, slept: timedelta, tries: int
) -> None:
    """The computer slept: the machine can have forgotten that the run was removed meanwhile."""
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
    monkeypatch.setattr(jobs_module, "SEND_RETRIES", 1)
    now = [datetime.now(timezone.utc)]
    app.checks.clock = lambda: now[0]
    app.jobs = RunJobs(app.main_view, app.records, app.checks, app.study.append)
    sends: list[Attempt] = []

    def drops(_provider: PlainProvider, attempt: Attempt, *_args: object) -> None:
        sends.append(attempt)
        now[0] += slept
        raise ConnectionFailedError(SSHErrorKind.refused, "the connection dropped")

    monkeypatch.setattr(PlainProvider, "send", drops)

    error = app.outcome(app.jobs.run(request()))

    assert len(sends) == tries
    record = app.records.get(sends[0].run_id)
    assert record.transfer is TransferState.failed
    assert ("began more than a day ago" in str(error)) == (tries == 1)
    assert "the connection dropped" in str(record.transfer_reason)
    assert can_retry(record)


def test_a_run_launched_as_the_app_stopped_is_followed_again_after_an_abandon(
    app: App, on_path: Callable[[str, str], None]
) -> None:
    """Its record has no state: it isn't a cut send, and its folder says that it runs.

    Its files can't be listed, as when the run removes one at that moment.
    """
    run = _record_sent(app, "launched", "--wait-for", f"../{GATE}")
    attempt = app.records.get(run.id).attempt
    app.jobs.provider("server").launch(attempt)
    app.jobs.abandon(run.id)
    on_path(
        "find",
        '[ -e "$PWD/find-works" ] && exec /usr/bin/find "$@"\n'
        'echo "find: No such file or directory" >&2; exit 1',
    )

    assert app.outcome(app.jobs.follow_again(run.id)) == run.id

    record = app.records.get(run.id)
    assert (record.transfer, record.transfer_reason) == (TransferState.sent, None)
    assert record.execution is not None
    (app.folder(run.id) / GATE).touch()
    app.wait_for(run.id, ExecutionState.completed)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_cut_send_stays_abandoned_when_its_machine_doesn_t_answer(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Followed again, it would be ``sending`` with no send, and hold its machine."""
    _record(app, "cut", TransferState.sending)
    app.jobs.abandon("cut")
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    assert isinstance(app.outcome(app.jobs.follow_again("cut")), TransportError)

    assert app.records.get("cut").transfer is TransferState.abandoned


def test_a_run_whose_send_ends_just_as_it_is_followed_again_stays_in_the_line(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The click read it without a state: ended as a cut send, its folder would be removed."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    held = HeldSend(monkeypatch, "while")
    job = app.jobs.run(request(), mesh)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    claim = RunRecordTable.claim

    def claims_once_sent(records: RunRecordTable, attempt: Attempt) -> Union[FileClaim, None]:
        held.release.set()
        deadline = time.monotonic() + DEADLINE_S
        while (taken := claim(records, attempt)) is None and time.monotonic() < deadline:
            time.sleep(0.01)
        return taken

    try:
        assert held.arrived.wait(DEADLINE_S)
        run_id = held.sent[0]
        other.jobs.abandon(run_id)
        monkeypatch.setattr(RunRecordTable, "claim", claims_once_sent)

        assert other.outcome(other.jobs.follow_again(run_id)) == run_id
    finally:
        held.release.set()
    assert app.outcome(job) == run_id

    record = app.records.get(run_id)
    assert record.transfer is TransferState.sent
    assert app.folder(run_id).is_dir()
    other.jobs.follow([run_id])
    (app.folder(first) / GATE).touch()
    app.wait_for(run_id, ExecutionState.completed)


def test_a_run_abandoned_while_another_session_sends_it_is_followed_again_once_sent(
    app: App, mesh: FileList, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Followed again too early, it would stay ``sending``: Open would remove it as it waits."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    held = HeldSend(monkeypatch, "while")
    job = app.jobs.run(request(), mesh)
    other = App(app.records, app.machine, case=app.case, checks=app.checks)
    try:
        assert held.arrived.wait(DEADLINE_S)
        run_id = held.sent[0]
        other.jobs.abandon(run_id)

        error = other.outcome(other.jobs.follow_again(run_id))

        assert isinstance(error, RequestRefusedError)
        assert "follow it again once its send has ended" in str(error)
        assert app.records.get(run_id).transfer is TransferState.abandoned
    finally:
        held.release.set()
    assert app.outcome(job) == run_id

    assert other.outcome(other.jobs.follow_again(run_id)) == run_id

    other.jobs.follow([run_id])
    app.wait_for(run_id, ExecutionState.waiting_for_cores)
    assert app.records.get(run_id).transfer is TransferState.sent
    (app.folder(first) / GATE).touch()
    app.wait_for(run_id, ExecutionState.completed)


def test_a_run_is_abandoned_with_each_attempt_that_holds_its_machine(app: App) -> None:
    """An earlier attempt whose results aren't all here holds the machine too."""
    _record(app, "two", TransferState.partly_retrieved)
    first = _attempt(app, "two")
    app.records.observe(first, RunState(ExecutionState.failed, _T0))
    second = attrs.evolve(first, number=2, folder=first.folder.with_name("two.2"))
    app.records.add_attempt(second, _T0)
    app.records.set_transfer(second, TransferState.sent, _T0)
    app.records.observe(second, RunState(ExecutionState.running, _T0))

    app.jobs.abandon("two")

    states = [record.transfer for record in app.records.attempts("two")]
    assert states == [TransferState.abandoned, TransferState.abandoned]
    assert app.records.holding("server") == ()


def test_a_run_that_holds_nothing_or_isn_t_abandoned_is_refused(app: App) -> None:
    """Abandon wants a run that holds its machine, Follow again one abandoned."""
    run_id = app.run("--steps", "1")
    app.wait_for_transfer(run_id, TransferState.retrieved)

    with pytest.raises(RequestRefusedError, match="no longer holds its machine"):
        app.jobs.abandon(run_id)
    with pytest.raises(RequestRefusedError, match="isn't abandoned"):
        app.jobs.follow_again(run_id)
    with pytest.raises(KeyError):
        app.jobs.abandon("nowhere")
    with pytest.raises(KeyError):
        app.jobs.follow_again("nowhere")


def test_a_run_can_t_be_abandoned_while_this_app_sends_it(app: App) -> None:
    """Its send ends first: the send's own writes would follow the run again."""
    entered, release = threading.Event(), threading.Event()

    def held_study(run_id: str) -> None:
        app.study.append(run_id)
        entered.set()
        assert release.wait(DEADLINE_S)

    app.jobs = RunJobs(app.main_view, app.records, app.checks, held_study)
    app.jobs.run(request())
    assert entered.wait(DEADLINE_S)
    try:
        with pytest.raises(RequestRefusedError, match="while it is sent or retrieved"):
            app.jobs.abandon(app.study[0])
    finally:
        release.set()

    app.wait_for(app.study[0], ExecutionState.completed)
    assert app.records.get(app.study[0]).transfer is not TransferState.abandoned


def _abandoned(app: App, run_id: str, execution: ExecutionState) -> None:
    """Record a run, its folder made, that the user abandoned in ``execution``.

    It is abandoned before its state is written: one that has ended would be retrieved first.
    """
    _record(app, run_id, TransferState.abandoned)
    app.records.observe(_attempt(app, run_id), RunState(execution, _T0))


def test_open_neither_checks_nor_retrieves_an_abandoned_run(app: App) -> None:
    """The user stopped following it: it stays as it was."""
    _abandoned(app, "running", ExecutionState.running)
    _abandoned(app, "ended", ExecutionState.completed)

    app.jobs.follow(["running", "ended"])
    app.main_view.jobs.wait(DEADLINE_S)

    assert "server" not in app.checked()  # once the service has read the records
    assert app.checks.rounds == ()

    assert [app.records.get(run_id).transfer for run_id in ("running", "ended")] == [
        TransferState.abandoned,
        TransferState.abandoned,
    ]


def test_a_run_abandoned_between_the_read_and_the_launch_isn_t_launched(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The round that read the run waiting leaves it as it is, once the user abandoned it."""
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)
    second = app.run()
    app.wait_for(second, ExecutionState.waiting_for_cores)
    read, launch = PlainProvider.observe, PlainProvider.launch
    abandoned = threading.Event()
    tried_after: list[str] = []

    def abandoned_after_read(provider: PlainProvider, refs: Sequence[RunRef]) -> Any:  # noqa: ANN401 (the provider's own result)
        runs = read(provider, refs)
        if not abandoned.is_set():
            # the user abandons the waiting run between this round's read and its launch
            app.records.set_transfer(
                _attempt_of(app, second), TransferState.abandoned, datetime.now(timezone.utc)
            )
            abandoned.set()
        return runs

    def tried(provider: PlainProvider, attempt: Attempt) -> None:
        if abandoned.is_set():
            tried_after.append(attempt.run_id)
        launch(provider, attempt)

    monkeypatch.setattr(PlainProvider, "observe", abandoned_after_read)
    monkeypatch.setattr(PlainProvider, "launch", tried)
    app.wait(abandoned.is_set)
    (app.folder(first) / GATE).touch()
    app.wait_for(first, ExecutionState.completed)
    app.wait_unchecked("server")

    assert second not in tried_after
    assert app.records.get(second).transfer is TransferState.abandoned
    assert not (app.folder(second) / "pid").exists()


def _attempt_of(app: App, run_id: str) -> Attempt:
    return app.records.get(run_id).attempt


@OTHER_HOLDERS
def test_a_run_taken_over_while_abandoned_isn_t_followed_again(
    app: App, other_records: RunRecordTable, tmp_path: Path, computer: str, holder: str
) -> None:
    """Another computer or app holds it now: it is ``taken_over`` here."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    app.jobs.abandon(run_id)
    elsewhere = App(other_records, app.machine, computer=computer)
    assert elsewhere.outcome(elsewhere.jobs.take_over(_stored(app)[run_id], tmp_path)) == run_id

    assert app.outcome(app.jobs.follow_again(run_id)) == run_id

    record = app.records.get(run_id)
    assert record.transfer is TransferState.taken_over
    assert record.transfer_reason is not None
    assert record.transfer_reason.startswith(f"{holder} holds the run")
    assert app.ended == [(run_id, TransferState.taken_over)]
    (app.folder(run_id) / GATE).touch()
    elsewhere.main_view.jobs.cancel()
    elsewhere.main_view.jobs.wait(DEADLINE_S)


def test_a_run_abandoned_during_the_read_that_finds_it_taken_over_stays_abandoned(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user's choice came first: the check never writes ``taken_over`` over it."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    observe = PlainProvider.observe
    abandoned = threading.Event()

    def abandoned_after_read(
        provider: PlainProvider, refs: Sequence[RunRef]
    ) -> dict[RunRef, ObservedRun]:
        _take_elsewhere(app, run_id)
        found = observe(provider, refs)
        app.records.set_transfer(
            _attempt_of(app, run_id), TransferState.abandoned, datetime.now(timezone.utc)
        )
        abandoned.set()
        return found

    monkeypatch.setattr(PlainProvider, "observe", abandoned_after_read)
    app.wait(abandoned.is_set)
    app.wait_unchecked("server")

    assert app.records.get(run_id).transfer is TransferState.abandoned
    (app.folder(run_id) / GATE).touch()


def test_a_run_whose_folder_is_gone_stays_abandoned(app: App) -> None:
    """Follow again fails with why: nothing of the run is left to follow."""
    _abandoned(app, "gone", ExecutionState.running)
    shutil.rmtree(app.folder("gone"))

    outcome = app.outcome(app.jobs.follow_again("gone"))

    assert isinstance(outcome, RemoteCopyGoneError)
    assert app.records.get("gone").transfer is TransferState.abandoned


def test_a_cut_send_abandoned_then_followed_again_ends_as_open_ends_it(app: App) -> None:
    """Its run.sh never started: it is ``failed``, and its folder removed."""
    _record(app, "cut", TransferState.sending)
    app.jobs.abandon("cut")
    assert app.records.holding("server") == ()

    assert app.outcome(app.jobs.follow_again("cut")) == "cut"

    record = app.records.get("cut")
    assert record.transfer is TransferState.failed
    assert record.transfer_reason == "The app stopped while it sent the run."
    assert _workspace(app) == []


def test_a_cut_send_whose_folder_can_t_be_removed_is_failed_once_followed_again(app: App) -> None:
    """Cut before its request.json, it has no run: ``sent``, it would seem to start for ever."""
    _record(app, "cut", TransferState.sending)
    (app.folder("cut") / "request.json").unlink()
    app.jobs.abandon("cut")

    assert app.outcome(app.jobs.follow_again("cut")) == "cut"

    record = app.records.get("cut")
    assert (record.transfer, record.execution) == (TransferState.failed, None)
    assert "Its folder on the machine is kept" in str(record.transfer_reason)


def test_a_run_followed_again_with_one_folder_gone_stays_abandoned_whole(app: App) -> None:
    """Each folder is read before any state is written: no attempt is followed alone."""
    _abandoned(app, "two", ExecutionState.failed)
    first = _attempt(app, "two")
    second = attrs.evolve(first, number=2, folder=first.folder.with_name("two.2"))
    app.records.add_attempt(second, _T0)
    app.records.set_transfer(second, TransferState.abandoned, _T0)
    app.records.observe(second, RunState(ExecutionState.running, _T0))

    outcome = app.outcome(app.jobs.follow_again("two"))

    assert isinstance(outcome, RemoteCopyGoneError)
    states = [record.transfer for record in app.records.attempts("two")]
    assert states == [TransferState.abandoned, TransferState.abandoned]


def test_a_run_abandoned_in_another_session_during_its_send_stays_abandoned(app: App) -> None:
    """That session's ``RunJobs`` doesn't send it: the send's writes leave it as it is."""
    entered, release = threading.Event(), threading.Event()

    def held_study(run_id: str) -> None:
        app.study.append(run_id)
        entered.set()
        assert release.wait(DEADLINE_S)

    app.jobs = RunJobs(app.main_view, app.records, app.checks, held_study)
    job = app.jobs.run(request())
    assert entered.wait(DEADLINE_S)
    other_session = App(app.records, app.machine, app.main_view, checks=app.checks)
    try:
        other_session.jobs.abandon(app.study[0])
    finally:
        release.set()
    assert app.outcome(job) == app.study[0]

    assert app.records.get(app.study[0]).transfer is TransferState.abandoned


def test_the_inputs_of_a_request_that_names_its_paths_are_those_paths(app: App) -> None:
    """The rest of the input folder isn't sent, nor read: a broken link there refuses nothing."""
    assert app.case is not None
    (app.case / "export").write_text("e")
    (app.case / "results").mkdir()
    (app.case / "broken").symlink_to(app.case / "nothing")
    named = attrs.evolve(
        request(input_folder=LocalPath(str(app.case))),
        input_paths=InputPaths((PurePosixPath("export"),)),
    )

    assert [file.name for file in app.jobs.inputs(named).files] == [PurePosixPath("inputs/export")]


_FINAL = (
    TransferState.retrieved,
    TransferState.partly_retrieved,
    TransferState.failed,
    TransferState.send_canceled,
    TransferState.destination_missing,
    TransferState.taken_over,
)


def test_open_calls_the_app_again_for_each_attempt_whose_transfer_has_ended(app: App) -> None:
    """Such as one that ended while the app was closed; not one the user removed or abandoned.

    An exception that the app raises is logged: the other attempts get their calls.
    """
    others = (TransferState.removed, TransferState.abandoned, TransferState.waiting_for_choice)
    for transfer in (*_FINAL, *others):
        _record(app, transfer.value, transfer)
        app.records.observe(_attempt(app, transfer.value), RunState(ExecutionState.completed, _T0))
    called: list[str] = []

    def ended(record: RunRecord) -> None:
        called.append(record.attempt.name)
        if record.transfer is TransferState.retrieved:
            msg = "the study is read-only"
            raise OSError(msg)

    app.jobs = RunJobs(
        app.main_view, app.records, app.checks, app.study.append, transfer_ended=ended
    )

    app.jobs.follow([transfer.value for transfer in (*_FINAL, *others)])
    app.wait(lambda: len(called) == len(_FINAL))
    app.main_view.jobs.wait(DEADLINE_S)

    assert sorted(called) == sorted(transfer.value for transfer in _FINAL)


def test_a_canceled_job_doesn_t_call_the_app(app: App) -> None:
    """Such as when the app closes: the next Open calls it again."""
    for transfer in _FINAL[:2]:
        _record(app, transfer.value, transfer)
    called: list[str] = []
    first = threading.Event()
    go_on = threading.Event()

    def ended(record: RunRecord) -> None:
        called.append(record.attempt.name)
        first.set()
        go_on.wait(DEADLINE_S)

    app.jobs = RunJobs(
        app.main_view, app.records, app.checks, app.study.append, transfer_ended=ended
    )
    app.jobs.follow([transfer.value for transfer in _FINAL[:2]])
    assert first.wait(DEADLINE_S)

    app.main_view.jobs.cancel()
    go_on.set()
    app.main_view.jobs.wait(DEADLINE_S)

    assert len(called) == 1


def test_a_record_that_can_t_be_read_for_the_call_leaves_the_job_s_own_error(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The send's refusal is the job's outcome, not a read of the record that fails after it.

    Neither the read before its folder is removed, nor the one for ``transfer_ended``.
    """
    (tmp_path / "case.json").write_text("{}")
    huge = ListedFile(
        tmp_path / "case.json", PurePosixPath("inputs/case.json"), 10**18, FileDate(10**18, 0)
    )

    def locked(*_args: object) -> RunRecord:
        msg = "database is locked"
        raise sqlite3.OperationalError(msg)

    monkeypatch.setattr(app.records, "attempt", locked)
    error = app.outcome(app.jobs.run(request(), FileList((huge,))))

    assert isinstance(error, NotEnoughSpaceError)
    assert app.ended == []


def test_an_app_keeps_its_name_while_it_runs_when_its_records_move(
    machine: Machine, tmp_path: Path
) -> None:
    """The sessions open keep their file: the runs that they took over must stay theirs."""
    location = tmp_path / "first.sqlite"
    checks = RunChecks(lambda: location, lambda: [machine], computer="laptop")
    name = plain(checks.provider("server")).app
    restarted = RunChecks(location, lambda: [machine], computer="laptop")
    location = tmp_path / "second.sqlite"

    assert name is not None
    assert (
        plain(restarted.provider("server")).app == name
    )  # else its own runs would be another app's
    assert plain(checks.provider("server")).app == name
    later = RunChecks(location, lambda: [machine], computer="laptop")
    assert plain(later.provider("server")).app != name


def _workspace_moved(machine: Machine) -> Machine:
    return attrs.evolve(machine, workspace=machine.workspace.with_name("elsewhere"))


def _as_if_removed(machine: Machine) -> Machine:
    return attrs.evolve(machine, name="renamed")


def _edited_before(
    monkeypatch: pytest.MonkeyPatch,
    app: App,
    write: str,
    edit: Callable[[Machine], Machine] = _workspace_moved,
) -> list[Machine]:
    """Edit the app's machine once, just before the records' ``write`` that holds it.

    The app allows it: no run holds the machine yet. For ``set_transfer``, it is the first one to
    ``sent``. Return the machine as it was, once edited.
    """
    real = getattr(RunRecordTable, write)
    edited: list[Machine] = []

    def edit_first(records: RunRecordTable, *args: Any, **options: Any) -> None:  # noqa: ANN401 (the method's own)
        if not edited and (write != "set_transfer" or args[1] is TransferState.sent):
            old = app.machine
            check_change(old, edit(old), records.holding(old.name))
            edited.append(old)
            app.machine = edit(old)
        real(records, *args, **options)

    monkeypatch.setattr(RunRecordTable, write, edit_first)
    return edited


def _transfers(app: App, attempt: Attempt) -> list[str]:
    """Return the transfer states that the attempt had, in order."""
    with app.records.reading() as db:
        rows = db.execute(
            "SELECT value FROM events WHERE run_id = ? AND number = ? AND kind = 'transfer'"
            " ORDER BY id",
            (attempt.run_id, attempt.number),
        ).fetchall()
    return [row[0] for row in rows]


MOVED = "The machine server was changed or removed meanwhile. Check its settings, then try again."


def _of_another_kind(machine: Machine) -> Machine:
    return attrs.evolve(machine, kind=WSL(address="Ubuntu", cores=(0,)))


@pytest.mark.parametrize(
    "edit",
    [_workspace_moved, _of_another_kind, _as_if_removed],
    ids=["moved", "another kind", "removed"],
)
def test_a_run_whose_machine_changes_as_it_starts_is_refused(
    app: App, monkeypatch: pytest.MonkeyPatch, edit: Callable[[Machine], Machine]
) -> None:
    """Sent to the machine as it was, the app would lose it."""
    edited = _edited_before(monkeypatch, app, "add", edit)

    error = app.outcome(app.jobs.run(request()))

    assert isinstance(error, RequestRefusedError)
    assert str(error) == MOVED
    assert app.study == []
    assert app.ended == []
    assert app.records.holding("server") == ()  # it can be edited back
    with app.records.reading() as db:
        assert db.execute("SELECT id FROM runs").fetchall() == []
    (app.machine,) = edited
    assert _workspace(app) == []
    app.wait_for(app.run("--steps", "1"), ExecutionState.completed)


def test_a_run_starts_on_a_machine_whose_other_settings_change(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They apply to the runs that start later: this one is still found."""
    edited = _edited_before(
        monkeypatch, app, "add", lambda old: attrs.evolve(old, send_confirm_mb=1)
    )

    app.wait_for(app.run("--steps", "1"), ExecutionState.completed)

    assert len(edited) == 1


def test_a_retry_whose_machine_changes_as_it_starts_is_refused(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The attempt before stays the run's last one, and can be tried again."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    before = app.wait_for_transfer(run_id, TransferState.retrieved)
    app.wait(lambda: bool(app.ended))
    edited = _edited_before(monkeypatch, app, "add_attempt")

    error = app.outcome(app.jobs.retry(run_id, Resources(threads=1)))

    assert str(error) == MOVED
    assert app.records.get(run_id) == before
    assert app.ended == [(run_id, TransferState.retrieved)]
    (app.machine,) = edited
    assert [folder.name for folder in _workspace(app)] == [run_id]
    assert app.outcome(app.jobs.retry(run_id, Resources(threads=1))) == run_id
    second = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    assert second.number == 2
    assert _transfers(app, second).count("waiting_to_send") == 1  # nothing of the refused one


def test_a_takeover_whose_machine_changes_meanwhile_is_refused(
    app: App, other_records: RunRecordTable, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing of the run is recorded here; once the machine is back, it is taken over again."""
    run_id = _ended_elsewhere(app, other_records, tmp_path / "desktop")
    here = tmp_path / "here"
    here.mkdir()
    stored = _stored(app)[run_id]
    edited = _edited_before(monkeypatch, app, "add")

    error = app.outcome(app.jobs.take_over(stored, here))

    assert str(error) == MOVED
    assert app.study == []
    assert app.records.attempts(run_id) == ()
    (app.machine,) = edited
    assert app.outcome(app.jobs.take_over(_stored(app)[run_id], here)) == run_id
    app.wait_for_transfer(run_id, TransferState.retrieved)


@pytest.mark.parametrize("known", ["ended", "never read", "another request"])
def test_a_run_taken_back_as_its_machine_changes_keeps_its_record(
    app: App, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, known: str
) -> None:
    """Its state, its input folder and its choice of files are those of before the takeover."""
    now = datetime.now(timezone.utc)
    if known == "never read":
        run_id = _record(app, "whole", TransferState.sending).id
        attempt = app.records.get(run_id).attempt
    else:
        run_id = app.run("--steps", "1", "--exit-code", "3")
        attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    if known == "another request":
        # asked here and never sent; another computer made the attempt with one thread
        # and names the workspace by another path
        link = tmp_path / "link"
        link.symlink_to(app.machine.workspace)
        laptop = app.jobs.provider("server")
        linked = attrs.evolve(app.machine, workspace=PurePosixPath(link))
        desktop = PlainProvider(linked, plain(laptop).transport, computer="desktop")
        made = desktop.next_attempt(attempt, Resources(threads=1))
        attempt = laptop.next_attempt(attempt, Resources(threads=2))
        app.records.add_attempt(attempt, now)
        desktop.send(made)
    _take_elsewhere(app, run_id)
    app.records.set_transfer(attempt, TransferState.taken_over, now, reason="The desktop holds it.")
    app.records.set_choice(attempt, RetrievalChoice((PurePosixPath("log"),), None))
    before = app.records.attempts(run_id)
    here = tmp_path / "here"
    here.mkdir()
    stored = _stored_attempt(app, attempt)
    # an attempt recorded again holds the machine from then on, before it is ``sent``
    write = "add_attempt" if known == "another request" else "set_transfer"
    edited = _edited_before(monkeypatch, app, write)

    error = app.outcome(app.jobs.take_over(stored, here))

    assert str(error) == MOVED
    assert app.records.attempts(run_id) == before
    assert app.records.holding("server") == ()
    (app.machine,) = edited
    assert app.outcome(app.jobs.take_over(stored, here)) == run_id
    assert app.records.get(run_id).run.request.input_folder == LocalPath(str(here))


def _stored_attempt(app: App, attempt: Attempt) -> StoredRun:
    """Return the run of ``attempt`` stored on the app's machine."""
    (stored,) = (
        run
        for run in app.jobs.provider("server").stored_runs().runs
        if run.ref.folder.name == attempt.folder.name
    )
    return stored


def test_a_run_followed_again_as_its_machine_changes_stays_abandoned(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Found where the machine was, it would be checked where the machine is now."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    folder = app.folder(run_id)
    app.jobs.abandon(run_id)
    app.wait_unchecked("server")
    edited = _edited_before(monkeypatch, app, "set_transfer")

    error = app.outcome(app.jobs.follow_again(run_id))

    assert str(error) == MOVED
    assert app.records.get(run_id).transfer is TransferState.abandoned
    (app.machine,) = edited
    assert app.outcome(app.jobs.follow_again(run_id)) == run_id
    (folder / GATE).touch()
    app.wait_for_transfer(run_id, TransferState.retrieved)


def _removed_once_read(monkeypatch: pytest.MonkeyPatch, app: App) -> None:
    """Remove the app's machine from its list just after its folders are read."""
    observe, old = PlainProvider.observe, app.machine

    def then_removed(provider: PlainProvider, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        found = observe(provider, refs)
        check_change(old, None, app.records.holding("server"))
        app.machine = _as_if_removed(old)
        return found

    monkeypatch.setattr(PlainProvider, "observe", then_removed)


def test_a_launched_run_never_read_stays_abandoned_when_its_machine_changes(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine as it is now doesn't have the folder: it would pass for a failed send."""
    run_id = "launched"
    attempt = _attempt(app, run_id, "--steps", "1")
    run = Run(id=run_id, request=attempt.request, computer="laptop")
    app.records.add(run, attempt, datetime.now(timezone.utc))
    app.jobs.provider("server").send(attempt)
    app.jobs.provider("server").launch(attempt)
    app.jobs.abandon(run_id)
    before, old = app.records.get(run_id), app.machine

    with monkeypatch.context() as patch:
        _removed_once_read(patch, app)
        error = app.outcome(app.jobs.follow_again(run_id))

    assert str(error) == MOVED
    assert app.records.get(run_id) == before
    app.machine = old
    assert app.outcome(app.jobs.follow_again(run_id)) == run_id
    app.wait_for(run_id, ExecutionState.completed)


def test_a_cut_send_ends_also_when_its_machine_changes(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its folder is removed from the machine as it was: nothing is left to follow."""
    _record(app, "cut", TransferState.sending)
    app.jobs.abandon("cut")
    _removed_once_read(monkeypatch, app)

    error = app.outcome(app.jobs.follow_again("cut"))

    assert str(error) == MOVED
    assert app.records.get("cut").transfer is TransferState.failed
    assert _workspace(app) == []
    assert app.ended == [("cut", TransferState.failed)]


def test_an_attempt_held_elsewhere_stays_so_when_the_machine_changes(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the attempts that this computer would follow are abandoned again."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    first = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    app.outcome(app.jobs.retry(run_id, Resources(threads=1)))
    second = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    app.wait(lambda: len(app.ended) == 2)
    app.ended.clear()
    _take_elsewhere(app, run_id)  # its last attempt
    for attempt in (first, second):
        app.records.set_transfer(attempt, TransferState.abandoned, datetime.now(timezone.utc))
    _edited_before(monkeypatch, app, "set_transfer")

    error = app.outcome(app.jobs.follow_again(run_id))

    assert str(error) == MOVED
    assert [record.transfer for record in app.records.attempts(run_id)] == [
        TransferState.abandoned,
        TransferState.taken_over,
    ]
    assert app.ended == [(second.name, TransferState.taken_over)]


def test_a_run_read_back_here_as_its_machine_changes_stays_taken_over(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check read it held here again, by another window, on the machine as it was."""
    run_id = app.run("--wait-for", f"../{GATE}")
    app.wait_for(run_id, ExecutionState.running)
    folder = app.folder(run_id)
    laptop = app.jobs.provider("server")
    record = app.records.get(run_id)
    observe = PlainProvider.observe
    reads: list[None] = []

    def taken_back_at_the_second(
        provider: PlainProvider, refs: Sequence[RunRef]
    ) -> dict[RunRef, ObservedRun]:
        reads.append(None)
        if len(reads) == 1:
            _take_elsewhere(app, run_id)
        elif len(reads) == 2:
            laptop.take_over(record.ref)
        return observe(provider, refs)

    edited = _edited_before(monkeypatch, app, "set_transfer")
    monkeypatch.setattr(PlainProvider, "observe", taken_back_at_the_second)
    app.wait(lambda: bool(edited))
    app.wait_unchecked("server")

    assert _transfers(app, record.attempt)[-3:] == ["taken_over", "sent", "taken_over"]
    assert "desktop" in (app.records.get(run_id).transfer_reason or "")
    assert app.records.holding("server") == ()
    (folder / GATE).touch()


@pytest.mark.parametrize("end", ["run folder gone", "input folder gone", "choice to make"])
def test_a_retrieval_without_files_leaves_a_run_that_another_computer_holds(
    app: App, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    """In another state, the run would hold its machine again."""
    if end == "choice to make":
        app.machine = attrs.evolve(app.machine, retrieve_choose_mb=0)
    notices: list[str] = []

    def notify(text: str, _severity: LogType) -> None:
        notices.append(text)

    monkeypatch.setattr(app.main_view, "notify", notify)
    reason = "The desktop holds it."
    results = PlainProvider.results

    def taken_meanwhile(provider: PlainProvider, ref: RunRef) -> RunResults:
        (record,) = app.records.attempts(ref.folder.name)
        app.records.set_transfer(
            record.attempt, TransferState.taken_over, datetime.now(timezone.utc), reason=reason
        )
        if end == "run folder gone":
            raise RemoteCopyGoneError(ref)
        if end == "input folder gone":
            assert app.case is not None
            shutil.rmtree(app.case)
        return results(provider, ref)

    monkeypatch.setattr(PlainProvider, "results", taken_meanwhile)

    run_id = app.run("--steps", "1")
    app.wait(lambda: bool(app.ended))

    record = app.records.get(run_id)
    assert (record.transfer, record.transfer_reason) == (TransferState.taken_over, reason)
    app.main_view.jobs.wait(DEADLINE_S)  # each notification has come
    assert not any("choose the files" in notice for notice in notices)


def test_a_run_whose_retrieval_fails_on_the_moved_machine_stays_abandoned(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session retrieves an ended run as soon as it is ``sent``, before the machine is read."""
    run_id = app.run("--steps", "1", "--exit-code", "3")
    attempt = app.wait_for_transfer(run_id, TransferState.retrieved).attempt
    app.records.set_transfer(attempt, TransferState.abandoned, datetime.now(timezone.utc))
    _edited_before(monkeypatch, app, "set_transfer", _of_another_kind)

    def after_the_retrieval(checks: RunChecks, provider: PlainProvider) -> None:
        deadline = time.monotonic() + DEADLINE_S
        while app.records.get(run_id).transfer is not TransferState.failed:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        refuse_changed(checks, provider)

    monkeypatch.setattr("composeui_hpc.app.jobs.refuse_changed", after_the_retrieval)

    error = app.outcome(app.jobs.follow_again(run_id))

    assert str(error) == MOVED
    assert app.records.get(run_id).transfer is TransferState.abandoned
    assert app.records.holding("server") == ()


@pytest.mark.parametrize("click", ["open", "abandon"])
def test_an_attempt_that_a_refused_takeover_forgets_stops_no_other_session(
    app: App, monkeypatch: pytest.MonkeyPatch, click: str
) -> None:
    """Another session read the attempt ``sent`` just before."""
    _record(app, "whole", TransferState.failed)
    first = app.records.get("whole").attempt
    taken = app.jobs.provider("server").next_attempt(first, Resources())
    now = datetime.now(timezone.utc)
    app.records.add_attempt(taken, now)
    app.records.set_transfer(taken, TransferState.sent, now)
    attempts = RunRecordTable.attempts

    def forgotten_once_read(records: RunRecordTable, run_id: str) -> tuple[RunRecord, ...]:
        found = attempts(records, run_id)
        if len(found) == 2:
            records.forget(taken)
        return found

    monkeypatch.setattr(RunRecordTable, "attempts", forgotten_once_read)

    if click == "open":
        app.jobs.follow(["whole"])
    else:
        app.jobs.abandon("whole")

    assert app.records.get("whole").attempt == first
