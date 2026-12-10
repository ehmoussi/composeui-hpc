"""The jobs start each run recorded and in the study first, follow it, and find it after Open.

Each test runs the fake solver of ``examples/`` for real, detached, through ``RunJobs`` and a
main view that no toolkit shows: on this computer, or over the fake ``ssh``.
"""

from __future__ import annotations

import itertools
import os
import shutil
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Union

import pytest
from composeui.core.view import MainView

from composeui_hpc.app import RunJobs
from composeui_hpc.app import jobs as jobs_module
from composeui_hpc.runner.bookings import BOOKINGS_FOLDER, BookingError
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Attempt,
    Command,
    ConnectionState,
    Environment,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    Resources,
    Run,
    RunRequest,
    RunState,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider, RequestRefusedError
from composeui_hpc.runner.runfolder import RequestFile, create_run_folder, run_script
from composeui_hpc.runner.transfers import (
    FileList,
    ListedFile,
    NotEnoughSpaceError,
    build_file_list,
)
from composeui_hpc.runner.transport import ConnectionFailedError, LocalTransport, SSHTransport
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from composeui_hpc.app import RunRecordTable

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
DEADLINE_S = 30
GATE = "release"  # the file in the run folder that lets a held solver end


class App:
    """A main view that no toolkit shows, its ``RunJobs``, and the run IDs of its study."""

    def __init__(self, records: RunRecordTable, machine: Machine) -> None:
        """Start and follow the runs of ``machine`` in ``records``, checked every 50 ms."""
        self.records = records
        self.machine = machine
        self.main_view = MainView()
        self.study: list[str] = []
        self.jobs = RunJobs(
            self.main_view,
            records,
            lambda: [self.machine],
            self.study.append,
            computer="laptop",
            every=0.05,
        )

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)

    def run(self, *solver_args: str, inputs: Union[FileList, None] = None, threads: int = 1) -> str:
        """Start the solver, wait for the start's outcome, and return the run's ID."""
        assert self.jobs.run(request(*solver_args, threads=threads), inputs)
        starting = self.jobs.starting
        self.wait(lambda: not starting.is_running)
        assert starting.error is None, starting.error
        assert starting.result is not None
        return starting.result

    def wait_for(self, run_id: str, *wanted: ExecutionState) -> RunState:
        """Wait until the run's recorded execution state is one of ``wanted``, and return it."""

        def reached() -> bool:
            execution = self.records.get(run_id).execution
            return execution is not None and execution.execution in wanted

        self.wait(reached)
        execution = self.records.get(run_id).execution
        assert execution is not None
        return execution

    def folder(self, run_id: str) -> Path:
        """Return the run's folder: the fake machine shares this file system."""
        return Path(self.records.get(run_id).attempt.folder.as_posix())


def request(*solver_args: str, machine: str = "server", threads: int = 1) -> RunRequest:
    """Return a request of the fake solver with ``solver_args``."""
    return RunRequest(
        machine=machine,
        environment="dev",
        command=Command(sys.executable, (str(SOLVER), *solver_args)),
        input_folder=LocalPath("/home/user/case"),
        resources=Resources(threads=threads),
    )


@pytest.fixture(params=["local"])
def machine(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Machine]:
    """Return the machine, on this computer or over the fake ``ssh``; kill its runs after.

    Its runs are booked among all the cores of this computer, in the test's own bookings.
    """
    monkeypatch.setenv("HOME", str(tmp_path))  # the machine's bookings
    kind: Union[Local, SSH]
    if request.param == "ssh":
        root = request.getfixturevalue("fake_ssh")
        assert isinstance(root, Path)
        kind = SSH(address="server", cores=ALL_CORES)
    else:
        root, kind = tmp_path / "machine", Local()
        root.mkdir()
    workspace = root / "workspace"
    workspace.mkdir()
    yield Machine(
        name="server",
        kind=kind,
        workspace=remote_path(workspace),
        tmpdir=remote_path(root),
        environments=(Environment(name="dev", path=PurePosixPath("/opt/solver")),),
    )
    # the session outlives run.sh: the solver is in it too
    for pid in workspace.glob("*/pid"):
        subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


@pytest.fixture
def app(records: RunRecordTable, machine: Machine) -> Iterator[App]:
    """Return the app; stop its checking tasks after the test."""
    app = App(records, machine)
    yield app
    for task in app.jobs.checks.values():
        task.cancel()
    app.main_view.jobs.wait(DEADLINE_S)


def _provider(machine: Machine) -> PlainProvider:
    transport = SSHTransport("server") if isinstance(machine.kind, SSH) else LocalTransport()
    return PlainProvider(machine, transport, computer="laptop")


def _workspace(app: App) -> list[Path]:
    return list(Path(app.machine.workspace.as_posix()).iterdir())


def test_a_run_is_recorded_and_in_the_study_before_anything_is_sent(app: App) -> None:
    """A crash during the send leaves a run that the app knows, and that Open finds again."""
    seen: list[tuple[TransferState, list[Path]]] = []

    def add_to_study(run_id: str) -> None:
        seen.append((app.records.get(run_id).transfer, _workspace(app)))
        app.study.append(run_id)

    app.jobs = RunJobs(app.main_view, app.records, lambda: [app.machine], add_to_study, every=0.05)

    run_id = app.run()

    assert seen == [(TransferState.waiting_to_send, [])]
    assert app.study == [run_id]
    assert app.wait_for(run_id, ExecutionState.completed).exit_code == 0
    app.wait(lambda: "server" not in app.jobs.checks)  # nothing goes on: the checks stop
    record = app.records.get(run_id)
    assert (record.transfer, record.connection) == (TransferState.sent, ConnectionState.connected)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_machine_that_doesn_t_answer_refuses_the_run_and_records_nothing(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No run is made: the app shows the reason, and Test connection helps."""
    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")

    assert app.jobs.run(request())
    app.wait(lambda: not app.jobs.starting.is_running)

    assert isinstance(app.jobs.starting.error, ConnectionFailedError)
    assert app.study == []


def test_a_request_for_a_machine_no_longer_listed_is_refused(app: App) -> None:
    """The machine was removed while the study still named it."""
    assert app.jobs.run(request(machine="removed"))
    app.wait(lambda: not app.jobs.starting.is_running)

    assert isinstance(app.jobs.starting.error, RequestRefusedError)
    assert "removed" in str(app.jobs.starting.error)
    assert app.study == []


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

    assert app.jobs.run(request(), build_file_list(case))
    app.wait(lambda: not app.jobs.starting.is_running)

    assert isinstance(app.jobs.starting.error, ConnectionFailedError)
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
# rm, as the failed send's own removal runs it: its first call on a run folder fails
_RM_FAILS_ONCE = """case "$*" in *{workspace}/*)
  [ -e "{marks}/rm" ] || {{ : > "{marks}/rm"; echo "rm: connection lost" >&2; exit 1; }}
esac
exec {rm} "$@"
"""


def test_a_dropped_send_is_tried_again_from_the_start_and_the_run_starts(
    app: App, tmp_path: Path, on_path: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The drop also cut the failed send's removal: the retry removes the folder first."""
    marks = tmp_path / "marks"
    marks.mkdir()
    tar, rm = shutil.which("tar"), shutil.which("rm")
    assert tar is not None
    assert rm is not None
    on_path("tar", _TAR_FAILS_ONCE.format(marks=marks, tar=tar))
    on_path("rm", _RM_FAILS_ONCE.format(marks=marks, rm=rm, workspace=app.machine.workspace))
    monkeypatch.setattr(jobs_module, "SEND_RETRY_DELAY_S", 0.01)
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.json").write_text("{}")

    assert app.jobs.run(request(), build_file_list(case))
    app.wait(lambda: not app.jobs.starting.is_running)

    assert app.jobs.starting.error is None
    assert {path.name for path in marks.iterdir()} == {"tar", "rm"}  # both failed once
    app.wait_for(app.study[0], ExecutionState.completed)


def test_a_send_refused_by_the_machine_is_failed_at_once(app: App, tmp_path: Path) -> None:
    """Only a dropped connection is tried again: the free space won't grow by itself."""
    (tmp_path / "case.json").write_text("{}")
    huge = ListedFile(tmp_path / "case.json", PurePosixPath("inputs/case.json"), 10**18)

    assert app.jobs.run(request(), FileList((huge,)))
    app.wait(lambda: not app.jobs.starting.is_running)

    assert isinstance(app.jobs.starting.error, NotEnoughSpaceError)
    record = app.records.get(app.study[0])
    assert record.transfer is TransferState.failed
    assert record.transfer_reason is not None
    assert "GB needed" in record.transfer_reason


def test_a_study_that_can_t_add_the_run_fails_it_before_the_send(app: App) -> None:
    """The run would be in no study, so Open would never find it: it is not sent."""

    def full_study(_run_id: str) -> None:
        msg = "the study's database is full"
        raise OSError(msg)

    app.jobs = RunJobs(app.main_view, app.records, lambda: [app.machine], full_study)

    assert app.jobs.run(request())
    app.wait(lambda: not app.jobs.starting.is_running)

    assert isinstance(app.jobs.starting.error, OSError)
    assert _workspace(app) == []


def test_a_run_id_recorded_already_is_drawn_again(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another machine gave the same ID: the second run gets a new one, and both are kept."""
    drawn = iter(["00000000", "00000000", "11111111"])

    def token_hex(_nbytes: int) -> str:
        return next(drawn)

    monkeypatch.setattr("secrets.token_hex", token_hex)
    now = datetime.now(timezone.utc)
    app.jobs = RunJobs(
        app.main_view, app.records, lambda: [app.machine], app.study.append, clock=lambda: now
    )
    first = app.run()

    second = app.run()

    assert first.endswith("-00000000")
    assert second.endswith("-11111111")
    assert app.study == [first, second]


def _with_cores(machine: Machine, cores: tuple[int, ...]) -> Machine:
    """Return ``machine`` with ``cores`` of this computer: its runs wait for them."""
    return Machine(
        name=machine.name,
        kind=Local(cores=cores),
        workspace=machine.workspace,
        tmpdir=machine.tmpdir,
        environments=machine.environments,
    )


def test_a_run_waits_for_its_cores_and_starts_once_they_are_free(app: App) -> None:
    """The checking job launches a waiting run as soon as a run on its cores has ended.

    Until then, each round tries it, and it keeps waiting.
    """
    app.machine = _with_cores(app.machine, (max(os.sched_getaffinity(0)),))
    readings: list[None] = []  # a round reads the machines first, and one runs at a time

    def machines() -> list[Machine]:
        readings.append(None)
        return [app.machine]

    app.jobs = RunJobs(app.main_view, app.records, machines, app.study.append, every=0.05)
    first = app.run("--wait-for", f"../{GATE}")
    app.wait_for(first, ExecutionState.running)

    second = app.run()

    app.wait_for(second, ExecutionState.waiting_for_cores)
    # a round that began after the wait was recorded has ended: it tried the run, cores taken
    begun = len(readings)
    app.wait(lambda: len(readings) >= begun + 2)
    assert app.jobs.checks["server"].error is None
    waiting = app.records.get(second).execution
    assert waiting is not None
    assert waiting.execution is ExecutionState.waiting_for_cores
    (app.folder(first) / GATE).touch()
    app.wait_for(first, ExecutionState.completed)
    app.wait_for(second, ExecutionState.completed)


@pytest.mark.skipif(len(os.sched_getaffinity(0)) < 2, reason="needs two cores")
def test_a_waiting_run_that_can_t_start_holds_no_other_back(app: App) -> None:
    """The run behind it starts once the cores are free; the check tells the other's error."""
    cores = sorted(os.sched_getaffinity(0))[-2:]
    app.machine = _with_cores(app.machine, tuple(cores))
    one_core = _with_cores(app.machine, tuple(cores[:1]))
    read_one_core = threading.Event()

    def machines() -> list[Machine]:
        if app.machine is one_core:
            read_one_core.set()
        return [app.machine]

    start = datetime.now(timezone.utc)
    ticks = itertools.count()

    def clock() -> datetime:  # a second a reading: the runs' IDs sort as they are made
        return start + timedelta(seconds=next(ticks))

    app.jobs = RunJobs(
        app.main_view, app.records, machines, app.study.append, every=0.05, clock=clock
    )
    first = app.run("--wait-for", f"../{GATE}", threads=2)
    app.wait_for(first, ExecutionState.running)
    stuck = app.run(threads=2)
    behind = app.run()
    app.wait_for(behind, ExecutionState.waiting_for_cores)
    # the user takes a core out of the machine: the stuck run can no longer be booked. A
    # round that read the two cores before must end first, or it would launch the stuck run
    app.machine = one_core
    app.wait(read_one_core.is_set)

    (app.folder(first) / GATE).touch()

    app.wait_for(behind, ExecutionState.completed)
    check = app.jobs.checks["server"]
    app.wait(lambda: check.error is not None)
    assert isinstance(check.error, BookingError)
    stuck_state = app.records.get(stuck).execution
    assert stuck_state is not None
    assert stuck_state.execution is ExecutionState.waiting_for_cores


def test_a_launch_that_can_t_book_leaves_the_run_sent_for_the_checking_job(
    app: App, tmp_path: Path
) -> None:
    """The run's inputs are sent: it isn't failed, and the checking job tells the error."""
    (tmp_path / BOOKINGS_FOLDER).mkdir(parents=True)
    (tmp_path / BOOKINGS_FOLDER / "bookings.json").write_text('{"format_version": 2}')

    run_id = app.run()

    check = app.jobs.checks["server"]
    app.wait(lambda: check.error is not None)
    assert isinstance(check.error, BookingError)
    record = app.records.get(run_id)
    assert record.transfer is TransferState.sent
    assert record.execution is not None
    assert record.execution.execution is ExecutionState.waiting_for_cores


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


def _attempt(app: App, run_id: str) -> Attempt:
    return Attempt(
        run_id=run_id, number=1, request=request(), folder=app.machine.workspace / run_id
    )


def _record(app: App, run_id: str, transfer: TransferState) -> Run:
    """Record a run as an app that stopped in ``transfer`` left it, with its folder made."""
    attempt = _attempt(app, run_id)
    run = Run(id=run_id, request=attempt.request, computer="laptop")
    now = datetime.now(timezone.utc)
    app.records.add(run, attempt, now)
    app.records.set_transfer(run_id, transfer, now)
    request_file = RequestFile(attempt=attempt, computer="laptop")
    script = run_script(request_file, app.machine.environments[0], app.machine.tmpdir)
    create_run_folder(_provider(app.machine).transport, request_file, script, timeout=DEADLINE_S)
    return run


def _record_sent(app: App, run_id: str) -> Run:
    """Record a run that is sent, and whose launch the app's stop cut."""
    attempt = _attempt(app, run_id)
    run = Run(id=run_id, request=attempt.request, computer="laptop")
    now = datetime.now(timezone.utc)
    app.records.add(run, attempt, now)
    _provider(app.machine).send(attempt)
    app.records.set_transfer(run_id, TransferState.sent, now)
    return run


@pytest.mark.parametrize("transfer", [TransferState.waiting_to_send, TransferState.sending])
def test_open_fails_a_send_that_the_app_s_stop_cut_and_removes_its_folder(
    app: App, transfer: TransferState
) -> None:
    """The folder was never launched: nothing of it is needed, and the user runs again."""
    run = _record(app, "cut", transfer)

    app.jobs.follow(["cut"])
    app.wait(lambda: app.records.get(run.id).transfer is TransferState.failed)

    assert app.records.get(run.id).transfer_reason == "The app stopped while it sent the run."
    assert _workspace(app) == []


def test_open_during_a_send_leaves_the_send_alone_and_follows_the_run(app: App) -> None:
    """The run is in the study, ``waiting_to_send``: its send goes on, then Open's check reads it.

    Open drops the start's outcome, so only ``follow`` can start the check of its machine, and
    that check must not stop while the run is still sent.
    """
    entered, release = threading.Event(), threading.Event()

    def held_study(run_id: str) -> None:
        app.study.append(run_id)
        entered.set()
        assert release.wait(DEADLINE_S)

    app.jobs = RunJobs(app.main_view, app.records, lambda: [app.machine], held_study, every=0.05)
    assert app.jobs.run(request())
    assert entered.wait(DEADLINE_S)
    try:
        app.main_view.jobs.drop()  # as Open does
        app.jobs.follow(app.study)
        check = app.jobs.checks["server"]
        app.wait(lambda: check.has_result)  # a round has read no run going on
    finally:
        release.set()

    app.wait_for(app.study[0], ExecutionState.completed)
    app.main_view.jobs.wait(DEADLINE_S)
    with app.records.reading() as db:
        rows = db.execute(
            "SELECT value FROM events WHERE run_id = ? AND kind = 'transfer' ORDER BY id",
            (app.study[0],),
        ).fetchall()
    assert [row[0] for row in rows] == ["waiting_to_send", "sending", "sent"]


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
    app.records.observe(ended.id, completed)
    failed = _record(app, "failed", TransferState.failed)

    app.jobs.follow(["colleague-s", "ended", "failed", "sent"])

    app.wait_for(run.id, ExecutionState.completed)
    app.wait(lambda: "server" not in app.jobs.checks)  # nothing goes on: the checks stop
    assert app.records.get(ended.id).execution == completed
    assert not (app.folder(ended.id) / "pid").exists()  # never launched
    assert app.records.get(failed.id).execution is None
