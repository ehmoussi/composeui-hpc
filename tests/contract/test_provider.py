"""The provider contract: start, follow, states, cancel and finding a run again, on each provider.

Each test runs the fake solver of ``examples/`` for real, detached, on the local machine and
over the fake ``ssh``.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from composeui_hpc.runner import runfolder
from composeui_hpc.runner.bookings import (
    BOOKINGS_FOLDER,
    Booked,
    Booking,
    BookingError,
    CoreCount,
    book_cores,
)
from composeui_hpc.runner.bookings_remote import LAUNCH_GRACE_S
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Attempt,
    Command,
    EarlierInput,
    Environment,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    MemoryCap,
    Resources,
    RunRef,
    RunRequest,
    RunState,
)
from composeui_hpc.runner.providers import (
    LOG_GONE,
    EarlierRunGoneError,
    PlainProvider,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunTakenOverError,
    StoredRun,
    StoredRuns,
    StoredSizes,
    UnreadableFolder,
    WaitingForCoresError,
    plain,
)
from composeui_hpc.runner.providers.plain import remove_failed_send
from composeui_hpc.runner.runfolder import (
    EXIT_CANCELED_BEFORE_START,
    NEVER_SENT,
    NEVER_SENT_DAYS,
    FolderState,
    RequestFile,
    Retrieval,
    RunFolderError,
    RunFolderExistsError,
    create_run_folder,
    earlier_path,
    run_script,
)
from composeui_hpc.runner.serialization import (
    NewerFormatError,
    UnreadableError,
    from_versioned_json,
    to_json,
    to_versioned_json,
)
from composeui_hpc.runner.transfers import (
    FileList,
    ListedFile,
    NotEnoughSpaceError,
    PartlyRetrievedError,
    RemoteFile,
    build_file_list,
    list_results,
)
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    ConnectionFailedError,
    LocalTransport,
    SSHErrorKind,
    SSHTransport,
    TransferError,
)
from composeui_hpc.runner.watch_remote import TERM_SENDING, TERM_SENT
from tests.conftest import CAPS_MEMORY, has_waiter, kill_starting, remote_path

if sys.platform == "linux":
    import fcntl

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Sequence
    from concurrent.futures import Future

    from composeui_hpc.runner.transport import Completed, Transport

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
OBSERVED_AT = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
DEADLINE_S = 30
GATE = "release"  # the file in the run folder that lets a held solver end


_HOLDING_KILL = (
    "kill() { "
    'if [ "$1" = -0 ] && [ -e ../hold_reaped ] && ! command kill -0 "$2" 2>/dev/null; then '
    ": > ../holding_reaped; "
    "while [ -e ../hold_reaped ]; do sleep 0.02; done; "
    "fi; "
    'command kill "$@"; }'
)


def _transport(machine: Machine) -> Transport:
    kind = machine.kind
    return SSHTransport(kind.address) if isinstance(kind, SSH) else LocalTransport()


@pytest.fixture(params=["local", "ssh"])
def provider(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PlainProvider]:
    """Return a provider of each kind; kill the session of each run it started, after the test.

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
    machine = Machine(
        name="server",
        kind=kind,
        workspace=remote_path(workspace),
        tmpdir=remote_path(root),
        environments=(
            Environment(name="dev", path=PurePosixPath("/opt/solver")),
            # a setup line that blocks, as a slow module load: run.sh's trap waits for its end
            Environment(
                name="slow setup",
                path=PurePosixPath("/opt/solver"),
                setup=("touch ../in_setup; sleep 600",),
            ),
            # each kill of run.sh, its trap's included, written to the run folder's "kills"
            Environment(
                name="kill logged",
                path=PurePosixPath("/opt/solver"),
                setup=('kill() { echo "kill $*" >> ../kills; command kill "$@"; }',),
            ),
            # run.sh's check that its child is gone, held while the run folder's "hold_reaped"
            # exists: the command has ended, and run.sh has not reached chpc_finish
            Environment(
                name="reap held",
                path=PurePosixPath("/opt/solver"),
                setup=(_HOLDING_KILL,),
            ),
        ),
    )
    yield PlainProvider(
        machine,
        _transport(machine),
        computer="laptop",
        cancel_grace=1,
        clock=lambda: OBSERVED_AT,
    )
    # the session outlives run.sh: the solver is in it too
    for pid in workspace.glob("*/pid"):
        subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


def _attempt(
    provider: PlainProvider, *solver_args: str, run_id: str = "run-1", environment: str = "dev"
) -> Attempt:
    request = RunRequest(
        machine="server",
        environment=environment,
        command=Command(sys.executable, (str(SOLVER), *solver_args)),
        input_folder=LocalPath("/home/user/case"),
    )
    return Attempt(
        run_id=run_id, number=1, request=request, folder=provider.machine.workspace / run_id
    )


def _start(provider: PlainProvider, *solver_args: str, run_id: str = "run-1") -> RunRef:
    return provider.start(_attempt(provider, *solver_args, run_id=run_id))


def _start_held(provider: PlainProvider, *solver_args: str) -> RunRef:
    """Start a solver that runs until the test creates ``GATE``, and wait until it waits."""
    ref = _start(provider, "--wait-for", f"../{GATE}", *solver_args)
    _wait_for_log(ref, "waiting for")
    return ref


def _make_folder(provider: PlainProvider, *solver_args: str, run_id: str = "run-1") -> RunRef:
    """Make a run folder as ``start`` does, without starting ``run.sh``.

    It holds the ``cores`` file that the run's booking writes, with one core of this computer.
    """
    attempt = _attempt(provider, *solver_args, run_id=run_id)
    request_file = RequestFile(attempt=attempt, computer="laptop")
    script = run_script(request_file, provider.machine.environments[0], provider.machine.tmpdir)
    create_run_folder(provider.transport, request_file, script, timeout=DEADLINE_S)
    _folder(RunRef("server", attempt.folder)).joinpath("cores").write_text(
        f"{min(os.sched_getaffinity(0))}\n"
    )
    return RunRef("server", attempt.folder)


def _folder(ref: RunRef) -> Path:
    return Path(ref.folder.as_posix())  # the fake machine shares this file system


def _wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not path.exists():
        if time.monotonic() > deadline:
            msg = f"{path} never appeared"
            raise AssertionError(msg)
        time.sleep(0.02)


def _wait_for_gone(path: Path) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while path.exists():
        if time.monotonic() > deadline:
            msg = f"{path} never went away"
            raise AssertionError(msg)
        time.sleep(0.02)


def _wait_for_log(ref: RunRef, text: str) -> None:
    log = _folder(ref) / "run" / "log"
    deadline = time.monotonic() + DEADLINE_S
    while not (log.exists() and text in log.read_text(encoding="utf-8")):
        if time.monotonic() > deadline:
            msg = f"{text!r} never reached the log of {ref.folder}"
            raise AssertionError(msg)
        time.sleep(0.02)


def _booked(ref: RunRef) -> str:
    """Return the cores that the run's booking wrote for ``run.sh``."""
    return (_folder(ref) / "cores").read_text().strip()


def _wait_for_state(provider: PlainProvider, ref: RunRef, *wanted: ExecutionState) -> RunState:
    """Wait until the run is in one of ``wanted``, and its folder has written all of it.

    ``run.sh`` writes ``exit_code``, then ``state``: a read between the two has the end, and
    the native state before it. A later read would differ.
    """
    deadline = time.monotonic() + DEADLINE_S
    while True:
        state = provider.states([ref]).get(ref)
        if (
            state is not None
            and state.execution in wanted
            and (state.exit_code is None or state.native == FolderState.ended.value)
        ):
            return state
        if time.monotonic() > deadline:
            msg = f"{ref.folder} never reached {wanted}; last seen: {state}"
            raise AssertionError(msg)
        time.sleep(0.02)


def _read_stream(argv: tuple[str, ...]) -> bytes:
    completed = subprocess.run(argv, capture_output=True, timeout=DEADLINE_S, check=True)  # noqa: S603 (the provider's argv)
    return completed.stdout


def _session_alive(ref: RunRef) -> bool:
    pid = (_folder(ref) / "pid").read_text().strip()
    return subprocess.run(["pgrep", "-s", pid], capture_output=True, check=False).returncode == 0  # noqa: S603, S607


# ---------------------------------------------------------------------------------------------
# Start and follow


def test_a_run_s_log_is_followed_live_until_it_ends(provider: PlainProvider) -> None:
    """The stream follows the log while the run goes on, and ends with the run."""
    ref = _start_held(provider)
    stream = subprocess.Popen(provider.follow_log(ref), stdout=subprocess.PIPE)  # noqa: S603 (the provider's argv)
    try:
        assert stream.stdout is not None
        first = stream.stdout.readline()
        assert first.decode().startswith("fake solver")  # read while the run is held
        (_folder(ref) / GATE).touch()
        rest = stream.stdout.read()  # to the end of the stream: the run's end
    finally:
        stream.kill()
        stream.wait()

    assert first + rest == (_folder(ref) / "run" / "log").read_bytes()
    assert rest.decode().splitlines()[-1] == "done, exit code 0"
    assert provider.states([ref]) == {
        ref: RunState(
            ExecutionState.completed, OBSERVED_AT, native="ended", exit_code=0, cores=_booked(ref)
        )
    }


def test_the_log_of_a_run_from_another_boot_is_not_followed(provider: PlainProvider) -> None:
    """After a reboot, the run's pid may be another process's: the stream ends at once."""
    ref = _start_held(provider)  # alive: its pid stands for a process of the new boot
    (_folder(ref) / "boot_id").write_text("another boot\n")

    assert _read_stream(provider.follow_log(ref)) == (_folder(ref) / "run" / "log").read_bytes()


@pytest.mark.parametrize("offset", ["start", "after the first line", "end"])
def test_the_log_resumes_from_a_byte_offset(provider: PlainProvider, offset: str) -> None:
    """The offset counts bytes: the first line holds a two-byte character, ``·``."""
    ref = _start(provider)
    _wait_for_state(provider, ref, ExecutionState.completed)
    log = (_folder(ref) / "run" / "log").read_bytes()
    first_line = len(log.splitlines(keepends=True)[0])
    assert first_line > len(log.decode().splitlines(keepends=True)[0])  # the case is reached
    n = {"start": 0, "after the first line": first_line, "end": len(log)}[offset]

    assert _read_stream(provider.follow_log(ref, n)) == log[n:]


@contextlib.contextmanager
def _log_awaited(
    provider: PlainProvider, tmp_path: Path, on_path: Callable[[str, str], None]
) -> Generator[tuple[RunRef, subprocess.Popen[bytes]], None, None]:
    """Hold ``run.sh`` between its ``pid`` and its log, with a stream that has found no log.

    ``run.sh`` goes on once the test creates ``GATE`` in ``tmp_path``.
    """
    sleep, held, waits = shutil.which("sleep"), tmp_path / "held", tmp_path / "waits"
    on_path(
        "sync",
        f'case "$*" in *"/pid "*) : > "{held}"\n'
        f'while [ ! -e "{tmp_path / GATE}" ]; do {sleep} 0.02; done;; esac\n'
        f'exec {shutil.which("sync")} "$@"\n',
    )
    ref = _start(provider)  # it returns once pid is there
    session = (_folder(ref) / "pid").read_text().strip()
    try:
        _wait_for_file(held)
        assert not (_folder(ref) / "run" / "log").exists()
        # the stream's waits for the log, apart from the 1 s of its watcher
        on_path("sleep", f'[ "$1" = 1 ] || : > "{waits}"\nexec {sleep} "$@"\n')
        errors = tmp_path / "errors"
        with errors.open("wb") as file:
            stream = subprocess.Popen(  # noqa: S603 (the provider's argv)
                provider.follow_log(ref),
                stdout=subprocess.PIPE,
                stderr=file,
                start_new_session=True,
            )
        try:
            deadline = time.monotonic() + DEADLINE_S
            # a tail that looks for the log too early writes an error
            while not (waits.exists() or errors.stat().st_size):
                assert time.monotonic() < deadline, "the stream never looked for the log"
                time.sleep(0.02)
            yield ref, stream
        finally:
            # its whole group: over the fake ssh, the script is a child of the process
            with contextlib.suppress(ProcessLookupError):
                os.killpg(stream.pid, signal.SIGKILL)
            stream.wait()
            assert stream.stdout is not None
            stream.stdout.close()
    finally:
        _kill_session(session)


def _kill_session(session: str) -> None:
    subprocess.run(["pkill", "-KILL", "-s", session], check=False)  # noqa: S603, S607


def test_a_log_that_comes_after_its_stream_is_followed_whole(
    provider: PlainProvider, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """On a slow disk, ``run.sh`` makes its log well after its ``pid``: the stream waits for it."""
    with _log_awaited(provider, tmp_path, on_path) as (ref, stream):
        (tmp_path / GATE).touch()
        followed, _ = stream.communicate(timeout=DEADLINE_S)

        assert followed == (_folder(ref) / "run" / "log").read_bytes()
        assert followed.decode().splitlines()[-1] == "done, exit code 0"
        assert stream.returncode == 0


@pytest.mark.parametrize(("removed", "code"), [(False, 0), (True, LOG_GONE)])
def test_a_stream_that_waits_for_the_log_ends_with_run_sh(
    provider: PlainProvider,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    removed: bool,  # noqa: FBT001 (pytest parameter)
    code: int,
) -> None:
    """``run.sh`` killed before it makes its log leaves nothing to read, in a folder or none."""
    with _log_awaited(provider, tmp_path, on_path) as (ref, stream):
        session = (_folder(ref) / "pid").read_text().strip()
        if removed:  # first: the stream looks for the folder once run.sh is gone
            _folder(ref).rename(tmp_path / "removed")
        _kill_session(session)
        followed, _ = stream.communicate(timeout=DEADLINE_S)

        assert (followed, stream.returncode) == (b"", code)


def test_the_log_of_a_run_without_its_pid_is_empty(provider: PlainProvider) -> None:
    """A full disk can take ``boot_id`` and refuse ``pid``: the run has not started."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    _refuse_its_pid(provider, attempt)
    assert (_folder(ref) / "boot_id").exists()  # the case is reached

    assert _read_stream(provider.follow_log(ref)) == b""


def test_a_log_without_its_run_s_pid_fails_its_stream(provider: PlainProvider) -> None:
    """A ``run.sh`` of version 0.1.0 runs on without its ``pid``: nothing tells the log's end."""
    ref = _make_folder(provider)
    (_folder(ref) / "boot_id").write_text(Path(_BOOT_ID).read_text())
    (_folder(ref) / "run" / "log").write_text("step 1\n")

    completed = subprocess.run(  # noqa: S603 (the provider's argv)
        provider.follow_log(ref), capture_output=True, timeout=DEADLINE_S, check=False
    )

    assert completed.returncode == 1


@pytest.mark.skipif(sys.platform == "linux" and os.geteuid() == 0, reason="root reads anywhere")
def test_a_log_that_can_t_be_read_fails_its_stream(provider: PlainProvider) -> None:
    """The stream's error isn't taken for an empty log."""
    ref = _start(provider)
    _wait_for_state(provider, ref, ExecutionState.completed)
    (_folder(ref) / "run" / "log").chmod(0)

    completed = subprocess.run(  # noqa: S603 (the provider's argv)
        provider.follow_log(ref), capture_output=True, timeout=DEADLINE_S, check=False
    )

    assert completed.returncode == 1
    assert b"run/log" in completed.stderr


def test_a_new_attempt_is_the_first_of_a_new_run_in_the_workspace(
    provider: PlainProvider,
) -> None:
    """Its run ID comes from the provider's clock; two runs of one second get two IDs."""
    request = _attempt(provider).request

    first = provider.new_attempt(request)
    second = provider.new_attempt(request)

    assert first.number == 1
    assert first.request == request
    assert first.run_id.startswith(f"{OBSERVED_AT:%Y%m%d-%H%M%S}-")
    assert first.folder == provider.machine.workspace / first.run_id
    assert second.run_id != first.run_id
    labelled = provider.new_attempt(attrs.evolve(request, label="beam"))
    assert labelled.run_id.startswith(f"beam-{OBSERVED_AT:%Y%m%d-%H%M%S}-")


@pytest.mark.parametrize(
    ("solver_args", "execution", "exit_code"),
    [((), ExecutionState.completed, 0), (("--exit-code", "3"), ExecutionState.failed, 3)],
)
def test_wait_returns_the_state_once_the_run_has_ended(
    provider: PlainProvider,
    solver_args: tuple[str, ...],
    execution: ExecutionState,
    exit_code: int,
) -> None:
    """The first state that no longer changes, the exit code with it."""
    attempt = provider.new_attempt(_attempt(provider, "--step-time", "0.1", *solver_args).request)
    ref = provider.start(attempt)

    state = provider.wait(ref, poll=0.02, timeout=DEADLINE_S)

    assert state.execution is execution
    assert state.exit_code == exit_code


def test_wait_gives_up_after_its_timeout_and_the_run_goes_on(provider: PlainProvider) -> None:
    """The error names the last state seen; the run is left running."""
    ref = _start_held(provider)
    try:
        with pytest.raises(TimeoutError, match="Last state seen: running"):
            provider.wait(ref, poll=0.02, timeout=0.1)
        assert _session_alive(ref)
    finally:
        (_folder(ref) / GATE).touch()
    assert provider.wait(ref, poll=0.02, timeout=DEADLINE_S).execution is ExecutionState.completed


def test_wait_for_a_run_folder_gone_gives_unknown_at_once(provider: PlainProvider) -> None:
    """A removed run never ends: ``wait`` says so rather than wait for ever."""
    gone = RunRef("server", provider.machine.workspace / "gone")

    assert provider.wait(gone, timeout=DEADLINE_S).execution is ExecutionState.unknown


def test_request_json_names_the_computer_that_started_the_run(provider: PlainProvider) -> None:
    """Another computer that finds the run reads who started it, and the attempt."""
    attempt = _attempt(provider)

    provider.start(attempt)

    request_json = (_folder(RunRef("server", attempt.folder)) / "request.json").read_text()
    assert from_versioned_json(request_json, RequestFile) == RequestFile(attempt, "laptop")


def test_a_failed_command_gives_its_exit_code(provider: PlainProvider) -> None:
    """A command that exits with 3 is ``failed``, with its code and a reason that says it."""
    ref = _start(provider, "--exit-code", "3")

    state = _wait_for_state(provider, ref, ExecutionState.failed)

    assert state.exit_code == 3
    assert state.reason is not None
    assert "3" in state.reason


def test_the_script_of_an_attempt_is_the_run_sh_that_send_writes(provider: PlainProvider) -> None:
    """``script`` shows the script before the send, and runs nothing on the machine."""
    attempt = _attempt(provider, "--steps", "1")

    script = provider.script(attempt)

    assert not _folder(RunRef("server", attempt.folder)).exists()
    provider.send(attempt)
    assert (_folder(RunRef("server", attempt.folder)) / "run.sh").read_text() == script


def test_a_refused_request_makes_no_run_folder(provider: PlainProvider) -> None:
    """``send`` checks the request before anything reaches the machine."""
    attempt = _attempt(provider)
    attempt = Attempt(
        run_id=attempt.run_id,
        number=1,
        request=RunRequest(
            machine="server",
            environment="missing",
            command=attempt.request.command,
            input_folder=attempt.request.input_folder,
        ),
        folder=attempt.folder,
    )

    with pytest.raises(RequestRefusedError, match="missing"):
        provider.send(attempt)

    assert not _folder(RunRef("server", attempt.folder)).exists()


def test_on_windows_only_this_computer_refuses_its_runs(provider: PlainProvider) -> None:
    """Runs here need Linux: on Windows, a request for the local machine is refused, unsent.

    A server reached from Windows takes it.
    """
    on_windows = PlainProvider(provider.machine, provider.transport, windows=True)
    attempt = _attempt(provider)
    folder = _folder(RunRef("server", attempt.folder))

    if isinstance(provider.machine.kind, Local):
        with pytest.raises(RequestRefusedError, match="Runs on this computer need Linux"):
            on_windows.send(attempt)
        assert not folder.exists()
    else:
        on_windows.send(attempt)
        assert (folder / "run.sh").exists()


def test_the_inputs_are_sent_and_the_results_retrieved(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The command reads its case from inputs/, and its results come back into the study."""
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.json").write_text('{"steps": 2}')
    inputs = build_file_list(case)
    sent: list[int] = []
    ref = provider.start(
        _attempt(provider, "../inputs/case.json"), inputs=inputs, progress=sent.append
    )
    _wait_for_state(provider, ref, ExecutionState.completed)
    study = tmp_path / "study"
    study.mkdir()

    results = provider.results(ref)
    provider.retrieve(ref, results.files, study)

    assert sent
    assert sent[-1] >= inputs.total
    # the inputs stay behind: only what the command wrote comes
    assert [file.name for file in results.files] == [
        PurePosixPath("log"),
        PurePosixPath("result.json"),
    ]
    assert results.files == list_results(provider.transport, ref.folder, timeout=DEADLINE_S)
    assert (results.holder, results.retrieved, results.problem) == (provider.computer, (), None)
    assert provider.results(ref).retrieved == (
        Retrieval(provider.computer, OBSERVED_AT, tuple(file.name for file in results.files)),
    )
    assert json.loads((study / "result.json").read_text())["steps"] == 2
    assert "step 2/2" in (study / "log").read_text()


def test_the_app_s_files_are_beside_the_command_and_come_back_with_the_results(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The command reads the app's case file in its working folder, for the account only."""
    files = {"case.json": b'{"steps": 2}', "settings/mesh.txt": b"fine"}
    attempt = _attempt(provider, "case.json")
    ref = provider.start(attempt, files=files)
    _wait_for_state(provider, ref, ExecutionState.completed)
    working = Path(attempt.working_folder.as_posix())

    results = provider.results(ref)
    provider.retrieve(ref, results.files, tmp_path)

    assert stat.S_IMODE((working / "settings").stat().st_mode) == 0o700
    assert stat.S_IMODE((working / "settings" / "mesh.txt").stat().st_mode) == 0o600
    assert [file.name for file in results.files] == [
        PurePosixPath("case.json"),
        PurePosixPath("log"),
        PurePosixPath("result.json"),
        PurePosixPath("settings/mesh.txt"),
    ]
    assert (tmp_path / "settings" / "mesh.txt").read_bytes() == b"fine"
    assert json.loads((tmp_path / "result.json").read_text())["steps"] == 2


@pytest.mark.parametrize("provider", ["local"], indirect=True)
@pytest.mark.parametrize(
    "names",
    [
        ("",),
        ("/etc/x",),
        ("../x",),
        ("a/../../x",),
        ("log",),
        ("log/x",),
        ("log\0x",),
        ("a\\b",),
        ("a", "./a"),
        ("a/b", "a"),
    ],
)
def test_an_app_s_file_outside_the_working_folder_is_refused_before_the_send(
    provider: PlainProvider, names: tuple[str, ...]
) -> None:
    """No path leaves ``run/`` or takes the log's place, and none is given twice.

    Nor is a file the folder of another: ``tar`` would fail on the machine, after the folder.
    """
    with pytest.raises(ValueError, match="app's file"):
        provider.send(_attempt(provider), files=dict.fromkeys(names, b""))

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_inputs_bigger_than_the_free_space_make_no_run_folder(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The refusal gives both sizes, before anything is made on the machine."""
    (tmp_path / "case.json").write_text("{}")
    inputs = FileList(
        (ListedFile(tmp_path / "case.json", PurePosixPath("inputs/case.json"), 10**18),)
    )

    with pytest.raises(NotEnoughSpaceError, match="GB needed"):
        provider.send(_attempt(provider), inputs=inputs)

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


@pytest.mark.parametrize("provider", ["ssh"], indirect=True)
def test_a_send_that_fails_removes_the_run_folder(
    provider: PlainProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry starts again from the start: no half-sent folder is left on the machine."""
    case = tmp_path / "case"
    case.mkdir()
    (case / "mesh.med").write_bytes(b"\x01" * 2_000_000)
    # the folder's creation sends a few kB: the drop comes while sending the mesh
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=1000000")

    with pytest.raises(ConnectionFailedError):
        provider.send(_attempt(provider), inputs=build_file_list(case))

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_the_folder_of_a_failed_send_is_removed_also_when_a_file_comes_meanwhile(
    provider: PlainProvider, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """The ``tar`` of a lost connection can write during the removal: it is tried again."""
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.json").write_text("{}")
    tar, rm = shutil.which("tar"), shutil.which("rm")
    cut, mark = tmp_path / "cut", tmp_path / "failed"
    assert tar is not None
    assert rm is not None
    # the stream of the inputs is cut, then the first removal finds a new file
    on_path(
        "tar", f'[ "$1" != -C ] || {{ cat > /dev/null; : > "{cut}"; exit 2; }}\nexec {tar} "$@"\n'
    )
    on_path(
        "rm",
        f'if [ -e "{cut}" ] && [ ! -e "{mark}" ]; then\n'
        f'  : > "{mark}"; echo "Directory not empty" >&2; exit 1\n'
        f'fi\nexec {rm} "$@"\n',
    )

    with pytest.raises(TransferError):
        provider.send(_attempt(provider), inputs=build_file_list(case))

    assert mark.exists()
    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


@pytest.mark.parametrize("case", ["launched", "waiting", "taken back"])
def test_a_send_that_fails_keeps_a_run_that_was_taken_over(
    provider: PlainProvider, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The laptop sleeps before it hears that its run is sent, and the desktop takes the run over.

    Back, the laptop takes its send for a failed one. The run is the desktop's, with its results,
    or another session's of the laptop, which took it back and follows it.
    """
    launched = case == "launched"
    attempt = _attempt(provider, "--wait-for", f"../{GATE}")
    ref = RunRef(provider.machine.name, attempt.folder)
    desktop = _other(provider, "desktop")
    back = _other(provider, provider.computer)
    follower = back if case == "taken back" else desktop
    run = provider.transport.run
    sessions: list[str] = []  # the fixture doesn't find a run whose folder is gone

    def lose_the_answer(
        command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        completed = run(command, timeout=timeout, stdin=stdin)
        if (_folder(ref) / "state").exists():  # the machine has just marked the run sent
            monkeypatch.setattr(provider.transport, "run", run)  # it is back
            taken = desktop.take_over(ref)
            if case == "taken back":
                back.take_over(ref)
            if launched:
                desktop.launch(taken)
                sessions.append((_folder(ref) / "pid").read_text().strip())
            raise CommandTimeoutError(command, timeout)
        return completed

    monkeypatch.setattr(provider.transport, "run", lose_the_answer)
    try:
        with pytest.raises(CommandTimeoutError):
            provider.send(attempt)

        assert _folder(ref).exists()
        if not launched:
            follower.launch(attempt)
        (_folder(ref) / GATE).touch()
        _wait_for_state(follower, ref, ExecutionState.completed)
        assert follower.results(ref).holder == follower.computer
    finally:
        for session in sessions:
            subprocess.run(["pkill", "-KILL", "-s", session], check=False)  # noqa: S603, S607


def test_a_send_that_fails_keeps_a_run_that_was_computed_and_came_back(
    provider: PlainProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The desktop took the run over and computed it; another app here took it back."""
    attempt = _attempt(provider, "--steps", "1")
    ref = RunRef(provider.machine.name, attempt.folder)
    desktop = _other(provider, "desktop")
    run = provider.transport.run

    def lose_the_answer(
        command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        completed = run(command, timeout=timeout, stdin=stdin)
        if (_folder(ref) / "state").exists():  # the machine has just marked the run sent
            monkeypatch.setattr(provider.transport, "run", run)  # it is back
            desktop.launch(desktop.take_over(ref))
            _wait_for_state(desktop, ref, ExecutionState.completed)
            _other(provider, provider.computer).take_over(ref)
            raise CommandTimeoutError(command, timeout)
        return completed

    monkeypatch.setattr(provider.transport, "run", lose_the_answer)
    with pytest.raises(CommandTimeoutError):
        provider.send(attempt)

    assert "step 1/1" in (_folder(ref) / "run" / "log").read_text()
    provider.remove(ref)  # what the user asks still removes it
    assert not _folder(ref).exists()


def _in_workspace(provider: PlainProvider, workspace: PurePosixPath) -> PlainProvider:
    """Return the provider of the same machine with another workspace."""
    machine = attrs.evolve(provider.machine, workspace=workspace)
    return PlainProvider(machine, provider.transport, computer="laptop", cancel_grace=1)


def test_the_first_start_makes_a_missing_workspace_for_the_account_only(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """A new machine needs no ``mkdir`` before its first run, inputs and free space included."""
    workspace = provider.machine.workspace / "new" / "runs"
    fresh = _in_workspace(provider, workspace)
    case = tmp_path / "case"
    case.mkdir()
    (case / "case.json").write_text('{"steps": 1}')

    ref = fresh.start(_attempt(fresh, "../inputs/case.json"), inputs=build_file_list(case))
    try:
        _wait_for_state(fresh, ref, ExecutionState.completed)
    finally:
        fresh.cancel(ref)

    assert stat.S_IMODE(Path(workspace.as_posix()).stat().st_mode) == 0o700


def test_a_workspace_that_can_t_be_made_is_an_error_that_names_it(provider: PlainProvider) -> None:
    """A file where the workspace should be: the error names the workspace, nothing is made."""
    blocker = Path(provider.machine.workspace.as_posix()) / "file"
    blocker.write_text("")
    fresh = _in_workspace(provider, provider.machine.workspace / "file" / "runs")

    with pytest.raises(ProviderError, match=r"The workspace .*/file/runs couldn't be made"):
        fresh.send(_attempt(fresh))

    assert blocker.is_file()


# mv: refuses to move a run folder's state file into place, as a full disk would
_FULL_MV = """for file do :; done
[ "$(basename "$file")" != state ] || { echo "mv: No space left on device" >&2; exit 1; }
exec /bin/mv "$@"
"""

# flock: refuses to make its lock file, as a full disk would
_FULL_FLOCK = """for file do [ "$(basename "$file")" != lock ] || [ -e "$file" ] || {{
  echo "flock: No space left on device" >&2; exit 66; }}
done
exec {flock} "$@"
"""


def test_a_run_folder_that_can_t_be_marked_sent_is_removed(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """The inputs are sent but ``state`` can't say so: no half-made folder is left behind.

    Its removal needs no new file: the folder has its lock from the start.
    """
    flock = shutil.which("flock")
    assert flock is not None
    on_path("mv", _FULL_MV)
    on_path("flock", _FULL_FLOCK.format(flock=flock))

    with pytest.raises(ProviderError, match="couldn't be marked sent: mv: No space left"):
        provider.send(_attempt(provider))

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_a_run_sent_waits_unlaunched_until_launch_starts_it(provider: PlainProvider) -> None:
    """``send`` books and starts nothing: the app decides when the run starts."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)

    provider.send(attempt)

    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    assert not (_folder(ref) / "cores").exists()
    assert provider.launch(attempt) == ref
    _wait_for_state(provider, ref, ExecutionState.completed)


def _pinned(provider: PlainProvider, cores: tuple[int, ...]) -> PlainProvider:
    """Return the provider of the same machine with a core list: its runs are booked."""
    machine = attrs.evolve(provider.machine, kind=attrs.evolve(provider.machine.kind, cores=cores))
    return PlainProvider(machine, provider.transport, computer="laptop", cancel_grace=1)


def test_a_run_runs_on_its_booked_cores_and_the_next_waits_for_them(
    provider: PlainProvider,
) -> None:
    """The second run is sent, and waits; it starts once the first has ended and freed its core."""
    core = max(os.sched_getaffinity(0))
    pinned = _pinned(provider, (core,))
    first = pinned.start(_attempt(pinned, "--wait-for", f"../{GATE}", run_id="first"))
    _wait_for_log(first, "waiting for")
    second = _attempt(pinned, run_id="second")

    with pytest.raises(WaitingForCoresError) as raised:
        pinned.start(second)

    assert raised.value.free == ()
    waiting = raised.value.ref
    assert pinned.states([waiting])[waiting].execution is ExecutionState.waiting_for_cores
    (_folder(first) / GATE).touch()
    _wait_for_state(pinned, first, ExecutionState.completed)
    ref = pinned.launch(second)
    _wait_for_state(pinned, ref, ExecutionState.completed)
    for run in (first, ref):
        assert (_folder(run) / "run" / "log").read_text().splitlines()[0].endswith(f"cores {core}")


def test_a_slow_start_keeps_its_core_from_another_computer(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """A booking old enough to be stale, whose ``run.sh`` is still starting, isn't given again.

    The start of the first run is held before its ``pid``, and its booking aged: another launch
    waits for it to end, then finds the core taken.
    """
    core = max(os.sched_getaffinity(0))
    pinned = _pinned(provider, (core,))
    first = _attempt(pinned, "--wait-for", f"../{GATE}", run_id="first")
    pinned.send(first)
    second = _attempt(pinned, run_id="second")
    pinned.send(second)
    folder = _folder(RunRef("server", first.folder))
    with ThreadPoolExecutor(max_workers=2) as pool:
        with (folder / "lock").open("a") as lock:  # run.sh writes its pid under this lock
            fcntl.flock(lock, fcntl.LOCK_EX)
            starting = pool.submit(pinned.launch, first)
            _wait_for_file(folder / "launched")
            bookings = next(tmp_path.rglob("bookings.json"))
            data = json.loads(bookings.read_text())
            data["bookings"][0]["booked_at"] -= LAUNCH_GRACE_S + 60
            bookings.write_text(json.dumps(data))
            launching = pool.submit(pinned.launch, second)
            _wait_for_a_waiter(bookings.with_name("bookings.lock"), launching)
            assert not launching.done()  # it waits for the first one's start
            assert not (folder / "pid").exists()  # the first is held until here
        ref = starting.result(DEADLINE_S)
        with pytest.raises(WaitingForCoresError):
            launching.result(DEADLINE_S)

    assert pinned.states([ref])[ref].execution is ExecutionState.running


def _wait_for_a_waiter(lock: Path, launching: Future[RunRef]) -> None:
    """Wait until ``launching`` waits for ``lock``, or has ended."""
    deadline = time.monotonic() + DEADLINE_S
    while not launching.done() and not has_waiter(lock):
        if time.monotonic() > deadline:
            msg = f"the second launch never waited for {lock}"
            raise AssertionError(msg)
        time.sleep(0.02)


def _book_alone(provider: PlainProvider, folder: PurePosixPath, core: int) -> Booking:
    """Book ``core`` for the run in ``folder``, without starting it."""
    return book_cores(
        provider.transport,
        folder,
        1,
        (core,),
        computer="laptop",
        timeout=DEADLINE_S,
        then=("true",),
    )


def test_a_run_booked_and_never_launched_waits_and_starts_on_its_cores(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """A launch that booked, then never started ``run.sh``, leaves the run waiting, not starting.

    That is the folder that a launch cut on the machine between the two leaves, or an older
    version's dropped connection: ``sent``, with a ``cores`` file and no ``launched``.
    """
    core = max(os.sched_getaffinity(0))
    pinned = _pinned(provider, (core,))
    other = tmp_path / "other-run"  # another app's run, booked and starting
    other.mkdir()
    _book_alone(pinned, remote_path(other), core)
    attempt = _attempt(pinned, run_id="dropped")
    with pytest.raises(WaitingForCoresError):
        pinned.start(attempt)
    shutil.rmtree(other)  # its folder is gone: its booking is stale
    booking = _book_alone(pinned, attempt.folder, core)
    assert isinstance(booking, Booked)
    assert booking.cores == (core,)
    ref = RunRef("server", attempt.folder)

    waiting = pinned.states([ref])[ref]
    assert waiting.execution is ExecutionState.waiting_for_cores
    assert waiting.cores is None  # its launch can still book others

    pinned.launch(attempt)
    assert _wait_for_state(pinned, ref, ExecutionState.completed).cores == str(core)
    assert (_folder(ref) / "run" / "log").read_text().splitlines()[0].endswith(f"cores {core}")


def test_a_run_that_has_started_is_never_launched_again(provider: PlainProvider) -> None:
    """A second launch would run the command twice: its booking refuses it."""
    attempt = _attempt(provider, "--wait-for", f"../{GATE}")
    provider.start(attempt)

    with pytest.raises(BookingError, match="started already"):
        provider.launch(attempt)


def _refuse_its_pid(provider: PlainProvider, attempt: Attempt) -> Path:
    """Launch ``attempt`` on a disk that refuses its ``pid``, as a full one; return what does."""
    provider.send(attempt)
    full = Path(attempt.folder.as_posix()) / "pid.tmp"
    full.symlink_to("/dev/full")
    with pytest.raises(
        ProviderError, match=r"run\.sh couldn't write its pid: is the disk full\?\Z"
    ):
        provider.launch(attempt)
    return full


def test_a_run_that_can_t_write_its_pid_waits_and_runs_once_the_disk_has_space(
    provider: PlainProvider,
) -> None:
    """Its command never started: the app can launch it again, as any run that waits."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    full = _refuse_its_pid(provider, attempt)
    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    assert provider.free_cores().free == provider.free_cores().total  # it holds no core

    full.unlink()
    provider.launch(attempt)

    _wait_for_state(provider, ref, ExecutionState.completed)
    log = (_folder(ref) / "run" / "log").read_text()
    assert log.count(" cores ") == 1  # the solver's first line, once


def test_a_run_that_can_t_write_its_pid_can_be_canceled(provider: PlainProvider) -> None:
    """A run whose start was refused doesn't have to wait for the disk: it can be canceled."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    _refuse_its_pid(provider, attempt)

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled


def test_a_run_bigger_than_all_the_cores_is_refused_before_its_folder_is_made(
    provider: PlainProvider,
) -> None:
    """With ``ALL_CORES``, ``check`` can't count the cores: ``start`` counts them on the machine.

    It refuses the run before it makes the run folder and sends the inputs.
    """
    count = len(os.sched_getaffinity(0))
    request = attrs.evolve(_attempt(provider).request, resources=Resources(threads=count + 1))
    attempt = attrs.evolve(_attempt(provider), request=request)
    provider.check(request)  # nothing to count the cores with

    with pytest.raises(RequestRefusedError, match=rf"takes {count + 1} cores.*has {count}\."):
        provider.start(attempt)

    assert not _folder(RunRef("server", attempt.folder)).exists()


def test_allowed_cores_off_the_machine_are_refused_before_the_run_folder_is_made(
    provider: PlainProvider,
) -> None:
    """With ``ALL_CORES``, ``start`` reads the cores that the account may use on the machine."""
    cores = sorted(os.sched_getaffinity(0))  # the fake machine's processes are this test's
    off = max(cores) + 1
    resources = Resources(allowed_cores=(cores[0], off))
    request = attrs.evolve(_attempt(provider).request, resources=resources)
    attempt = attrs.evolve(_attempt(provider), request=request)
    provider.check(request)  # nothing to read the cores with

    with pytest.raises(RequestRefusedError, match=rf"allowed cores {off} aren't cores"):
        provider.start(attempt)

    assert not _folder(RunRef("server", attempt.folder)).exists()


def test_the_cores_are_read_in_any_language_before_the_run_folder_is_made(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """``taskset``'s own text is read in English: a translation without ": " can't stop a run."""
    on_path(
        "taskset",
        # as util-linux's zh_CN translation: a full-width colon, no ": " before the list
        '[ "$LC_ALL" = C ] && echo "pid $2\'s current affinity list: 0" '
        '|| echo "pid $2 的当前亲和力列表\uff1a0"\n',
    )
    request = attrs.evolve(_attempt(provider).request, resources=Resources(threads=2))
    attempt = attrs.evolve(_attempt(provider), request=request)

    # the count reached the refusal: the cores were read
    with pytest.raises(RequestRefusedError, match=r"takes 2 cores.*has 1\."):
        provider.start(attempt)

    assert not _folder(RunRef("server", attempt.folder)).exists()


def test_a_run_runs_on_its_allowed_cores(provider: PlainProvider) -> None:
    """The booking chooses among them, past the lower cores that are free."""
    core = max(os.sched_getaffinity(0))
    resources = Resources(allowed_cores=(core,))
    attempt = _attempt(provider)
    attempt = attrs.evolve(attempt, request=attrs.evolve(attempt.request, resources=resources))

    ref = provider.start(attempt)

    assert _wait_for_state(provider, ref, ExecutionState.completed).cores == str(core)
    assert (_folder(ref) / "run" / "log").read_text().splitlines()[0].endswith(f"cores {core}")


@pytest.mark.parametrize(
    ("systemd_run", "memory_cap"),
    [
        (CAPS_MEMORY, MemoryCap.systemd),
        ("exit 1\n", MemoryCap.uncapped),
    ],
)
def test_a_run_s_memory_cap_is_read_with_its_state(
    provider: PlainProvider,
    on_path: Callable[[str, str], None],
    systemd_run: str,
    memory_cap: MemoryCap,
) -> None:
    """The run ends whether or not ``systemd-run --user`` works; its state says if it was capped."""
    on_path("systemd-run", systemd_run)
    attempt = _attempt(provider)
    resources = Resources(memory_mb=1024)
    attempt = attrs.evolve(attempt, request=attrs.evolve(attempt.request, resources=resources))

    ref = provider.start(attempt)

    assert _wait_for_state(provider, ref, ExecutionState.completed).memory_cap is memory_cap


def test_a_run_is_capped_in_the_machine_s_memory_cgroup(
    provider: PlainProvider, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """The provider gives ``run.sh`` the machine's cgroup: a plain folder stands in for it."""
    on_path("rmdir", "exit 0\n")  # keeps the cgroup's files, to read them
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()
    machine = attrs.evolve(provider.machine, memory_cgroup=remote_path(cgroups))
    capped = PlainProvider(machine, provider.transport, computer="laptop", cancel_grace=1)
    attempt = _attempt(capped)
    resources = Resources(memory_mb=1024)
    attempt = attrs.evolve(attempt, request=attrs.evolve(attempt.request, resources=resources))

    ref = capped.start(attempt)

    state = _wait_for_state(capped, ref, ExecutionState.completed)
    assert state.memory_cap is MemoryCap.cgroup
    assert (cgroups / "chpc-run-1-1" / "memory.max").read_text() == "1024M\n"


def test_the_removal_of_a_run_removes_the_cgroup_that_run_sh_left(
    provider: PlainProvider, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """A ``run.sh`` killed before its end leaves its cgroup: the run folder's removal takes it.

    The first ``rmdir`` keeps the cgroup, as for a killed ``run.sh``; the second removes it
    with its files, as the kernel does.
    """
    on_path("rmdir", "exit 0\n")
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()
    machine = attrs.evolve(provider.machine, memory_cgroup=remote_path(cgroups))
    capped = PlainProvider(machine, provider.transport, computer="laptop", cancel_grace=1)
    attempt = _attempt(capped)
    resources = Resources(memory_mb=1024)
    attempt = attrs.evolve(attempt, request=attrs.evolve(attempt.request, resources=resources))
    ref = capped.start(attempt)
    _wait_for_state(capped, ref, ExecutionState.completed)
    left = cgroups / "chpc-run-1-1"
    assert left.is_dir()
    on_path("rmdir", '[ "$1" != -- ] || shift\nrm -r -- "$1"\n')

    capped.remove(ref)

    assert not left.exists()
    assert not Path(ref.folder.as_posix()).exists()


def test_a_run_without_a_memory_limit_has_no_memory_cap(provider: PlainProvider) -> None:
    """No cap asked: ``run.sh`` doesn't try ``systemd-run``, and records nothing."""
    ref = _start(provider)

    assert _wait_for_state(provider, ref, ExecutionState.completed).memory_cap is None


def test_the_cores_and_the_free_ones_are_counted_on_the_machine(provider: PlainProvider) -> None:
    """``cores`` counts what the booking counts; ``free_cores`` leaves out a held run's core.

    A core list is counted without a command.
    """
    count = len(os.sched_getaffinity(0))  # the fake machine's processes are this test's

    assert provider.cores() == count
    assert provider.free_cores() == CoreCount(count, count)
    _start_held(provider)
    assert provider.free_cores() == CoreCount(count, count - 1)
    assert _pinned(provider, (0, 1, 2)).cores() == 3


def test_cores_that_can_t_be_counted_are_a_provider_error(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Without ``nproc``'s count, ``cores`` raises rather than guess."""
    on_path("nproc", "exit 1\n")

    with pytest.raises(ProviderError, match="cores of server couldn't be counted"):
        provider.cores()


def test_a_run_that_doesn_t_start_is_reported(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Without a working ``setsid``, ``run.sh`` never starts: ``launch`` says so.

    The run waits, and runs once ``setsid`` works: nothing can start it from the first launch.
    """
    can_start = Path(provider.machine.workspace.as_posix()).parent / "can-start"
    on_path("setsid", f'[ -e "{can_start}" ] || exit 1\nexec {shutil.which("setsid")} "$@"\n')
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)

    with pytest.raises(ProviderError, match=r"run\.sh ended without its pid: are setsid"):
        provider.launch(attempt)

    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    assert provider.free_cores().free == provider.free_cores().total  # it holds no core
    can_start.touch()
    provider.launch(attempt)
    _wait_for_state(provider, ref, ExecutionState.completed)


def test_a_run_that_ends_as_the_launch_looks_at_it_has_started(
    provider: PlainProvider, on_path: Callable[[str, str], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run.sh`` writes its ``pid`` and ends just after the launch looked for the ``pid``.

    The test's ``kill`` holds the launch there: it lets ``run.sh`` start, and waits for its end.
    """
    go = Path(provider.machine.workspace.as_posix()).parent / "go"
    on_path(
        "setsid",
        f'while [ ! -e "{go}" ]; do sleep 0.05; done\nexec {shutil.which("setsid")} "$@"\n',
    )
    held = (
        f'kill() {{ : > "{go}"; while command kill "$@"; do sleep 0.05; done; '
        'echo looked > "$d/looked"; return 1; }\n'
    )
    monkeypatch.setattr(plain, "_LAUNCH", held + vars(plain)["_LAUNCH"])
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)

    provider.launch(attempt)

    assert (_folder(ref) / "looked").exists()
    assert provider.states([ref])[ref].execution is ExecutionState.completed


def test_a_run_folder_that_takes_no_new_file_keeps_the_run_waiting(
    provider: PlainProvider,
) -> None:
    """``launched`` can't be made: the run hasn't started, says why, and holds no core."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    refused = _folder(ref) / "launched"
    refused.symlink_to("/nonexistent/launched")  # noclobber refuses it, and it doesn't exist

    with pytest.raises(ProviderError, match="takes no new file: is the disk full"):
        provider.launch(attempt)

    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    assert provider.free_cores().free == provider.free_cores().total
    refused.unlink()
    provider.launch(attempt)
    _wait_for_state(provider, ref, ExecutionState.completed)


def test_a_run_sent_by_version_0_1_0_that_ends_without_its_pid_is_never_launched_twice(
    provider: PlainProvider,
) -> None:
    """Its ``run.sh`` runs the command even without a ``pid``: another launch would run it again."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    (_folder(ref) / "run.sh").write_text('echo ran >> "${0%/*}/ran"  # as /opt/launched/solver\n')

    with pytest.raises(ProviderError, match="ended without its pid"):
        provider.launch(attempt)
    with pytest.raises(BookingError, match="started already"):
        provider.launch(attempt)

    assert (_folder(ref) / "ran").read_text() == "ran\n"


def test_a_run_slow_to_start_is_never_launched_twice(provider: PlainProvider) -> None:
    """The launch stops waiting for a ``run.sh`` that goes on: it may still start, and does."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    timeout, provider.timeout = provider.timeout, 2
    with (_folder(ref) / "lock").open("a") as lock:  # run.sh writes its pid under it
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ProviderError, match=r"run\.sh hasn't started yet"):
            provider.launch(attempt)
        provider.timeout = timeout
        assert provider.states([ref])[ref].execution is ExecutionState.submitting
        with pytest.raises(BookingError, match="started already"):
            provider.launch(attempt)

    _wait_for_state(provider, ref, ExecutionState.completed)


def test_why_a_run_can_t_start_is_read_on_every_computer_until_the_next_launch(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Its folder keeps the reason, in a file as long as before: a full disk takes it.

    A launch that finds only the cores taken leaves no reason.
    """
    core = max(os.sched_getaffinity(0))
    provider = _pinned(provider, (core,))
    other = PlainProvider(provider.machine, provider.transport, computer="desk")
    can_start = Path(provider.machine.workspace.as_posix()).parent / "can-start"
    on_path("setsid", f'[ -e "{can_start}" ] || exit 1\nexec {shutil.which("setsid")} "$@"\n')
    folder = provider.machine.workspace / "run-2"
    attempt = attrs.evolve(_attempt(provider), run_id="run-2", folder=folder)
    ref = RunRef(provider.machine.name, folder)
    provider.send(attempt)
    file = _folder(ref) / "cannot_start"
    before = file.stat()
    assert provider.states([ref])[ref].reason is None

    with pytest.raises(ProviderError) as refused:
        provider.launch(attempt)

    reason = other.states([ref])[ref].reason
    assert reason == "run.sh ended without its pid: are setsid and nohup installed?"
    assert str(refused.value).endswith(reason)
    after = file.stat()
    assert (after.st_ino, after.st_size) == (before.st_ino, before.st_size)

    can_start.touch()
    holder = _start_held(provider)
    with pytest.raises(WaitingForCoresError):
        provider.launch(attempt)
    state = other.states([ref])[ref]
    assert (state.execution, state.reason) == (ExecutionState.waiting_for_cores, None)
    provider.cancel(holder)


def test_a_long_reason_is_cut_to_the_size_of_its_file(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Also with line ends of another system, or characters of several bytes."""
    on_path(
        "python3",
        "printf 'first\\r\\nsecond!%s' \"$(printf '\\303\\251%.0s' $(seq 999))\" >&2; exit 1\n",
    )
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)

    with pytest.raises(BookingError):
        provider.launch(attempt)

    text = "first second!"  # an odd length: the cut comes in the middle of a character
    count = (1024 - len(text)) // len("é".encode())
    assert provider.states([ref])[ref].reason == text + "é" * count
    assert (_folder(ref) / "cannot_start").stat().st_size == 1024


def test_a_launch_waits_for_a_reader_of_its_lock(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``states`` can hold the lock of ``launched`` for a moment: the run starts all the same."""
    attempt = _attempt(provider)
    real, held = shutil.which("flock"), tmp_path / "held"
    reader = f'exec 7< /proc/self/fd/8; {real} -s 7; touch "{held}"; sleep 0.5'
    on_path(
        "flock",
        f'case "$*" in *" 8") [ -e "{held}" ] || {{\n'
        f"( {reader} ) 9>&- >/dev/null 2>&1 &\n"
        f'while [ ! -e "{held}" ]; do sleep 0.02; done; }};; esac\nexec {real} "$@"\n',
    )
    provider.send(attempt)

    ref = provider.launch(attempt)

    assert held.exists()
    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed


@pytest.mark.parametrize("step", ["before ln", "after ln", "before the lock"])
def test_a_launch_killed_as_it_makes_launched_leaves_a_run_that_waits(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path, step: str
) -> None:
    """With ``launched`` or not: nothing says that the run is starting."""
    ln, flock, killed = shutil.which("ln"), shutil.which("flock"), tmp_path / "killed"
    kill = f'[ -e "{killed}" ] || {{ touch "{killed}"; kill -KILL "$PPID"; exit 1; }}'
    if step == "before ln":
        on_path("ln", f'{kill}\nexec {ln} "$@"\n')
    elif step == "after ln":
        on_path("ln", f'{ln} "$@"; {kill}\n')
    else:
        on_path("flock", f'case "$*" in "-w 5 8") {kill};; esac\nexec {flock} "$@"\n')
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)

    with pytest.raises(BookingError):
        provider.launch(attempt)

    assert killed.exists()
    assert (_folder(ref) / "launched").exists() is (step != "before ln")
    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    provider.launch(attempt)
    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed
    assert [file.name for file in _folder(ref).glob("launched*")] == ["launched"]


def test_a_launch_leaves_the_start_that_an_older_version_makes_meanwhile(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Version 0.1.0 starts a run outside the bookings' lock: its ``run.sh`` reads ``cores``."""
    attempt = _attempt(provider)
    folder = Path(attempt.folder.as_posix())
    on_path("ln", f': > "{folder}/launched"\nexit 1\n')
    provider.send(attempt)

    with pytest.raises(ProviderError, match="started already"):
        provider.launch(attempt)

    assert (folder / "launched").exists()
    assert (folder / "cores").exists()


def test_a_start_goes_on_where_a_hard_link_hides_its_lock(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """As on WSL's ``/mnt/c``: the links of a file don't share its locks."""
    on_path("ln", 'exec cp "$1" "$2"\n')
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    timeout, provider.timeout = provider.timeout, 2

    with (_folder(ref) / "lock").open("a") as lock:  # run.sh writes its pid under it
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ProviderError, match="hasn't started yet"):
            provider.launch(attempt)
        assert provider.states([ref])[ref].execution is ExecutionState.submitting

    provider.timeout = timeout
    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed


def test_a_run_removed_as_it_starts_says_so(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Its command never starts, and the disk isn't to blame."""
    attempt = _attempt(provider)
    folder = Path(attempt.folder.as_posix())
    on_path("setsid", f'mv "{folder}" "{folder}.gone"\nexec {shutil.which("setsid")} "$@"\n')
    provider.send(attempt)

    with pytest.raises(ProviderError, match="no longer exists"):
        provider.launch(attempt)


def test_a_start_locked_on_another_machine_goes_on(provider: PlainProvider) -> None:
    """Nodes that share the folder may not see each other's locks: the run never starts twice."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    (_folder(ref) / "launched").write_text("another-node\n")

    assert provider.states([ref])[ref].execution is ExecutionState.submitting
    with pytest.raises(BookingError):
        provider.launch(attempt)


def test_a_start_is_on_the_disk_also_with_an_old_sync(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``sync`` before coreutils 8.24 refuses ``-d``: ``python3`` puts the files on the disk."""
    synced = tmp_path / "synced"
    on_path("sync", "exit 1\n")
    on_path(
        "python3",
        f'case "$*" in *O_RDONLY*) "{sys.executable}" "$@" && printf "%s\\n" "$@" >> "{synced}";;\n'
        f'*) exec "{sys.executable}" "$@";; esac\n',
    )
    attempt = _attempt(provider)
    provider.send(attempt)

    ref = provider.launch(attempt)

    assert provider.wait(ref, poll=0.05, timeout=DEADLINE_S).execution is ExecutionState.completed
    names = [Path(line).name for line in synced.read_text().splitlines() if line.startswith("/")]
    assert names[0].startswith("launched.")
    assert names[1:] == ["pid", _folder(ref).name]


def test_a_launch_that_can_t_lock_the_bookings_says_why_in_the_run_folder(
    provider: PlainProvider,
) -> None:
    """Such as in a home folder that refuses the file."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    # a folder in its place can't be opened to write
    in_the_way = f'mkdir -p "$HOME/{BOOKINGS_FOLDER}/bookings.lock"'
    provider.transport.run(["sh", "-c", in_the_way], timeout=DEADLINE_S)

    with pytest.raises(BookingError, match=r"bookings\.lock"):
        provider.launch(attempt)

    assert "bookings.lock" in (provider.states([ref])[ref].reason or "")


@pytest.mark.parametrize("links", [True, False], ids=["hard links", "no hard links"])
def test_a_run_whose_launch_can_t_lock_waits_without_its_cores(
    provider: PlainProvider, on_path: Callable[[str, str], None], *, links: bool
) -> None:
    """Without the lock, nothing would tell a start that died: ``run.sh`` isn't started."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    if not links:
        on_path("ln", "exit 1\n")
    on_path("flock", f'case "$*" in "-w 5 8") exit 1;; esac\nexec {shutil.which("flock")} "$@"\n')
    provider.send(attempt)

    with pytest.raises(ProviderError, match="couldn't lock"):
        provider.launch(attempt)

    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    assert provider.free_cores().free == provider.free_cores().total


def _die_as_it_starts(provider: PlainProvider, attempt: Attempt, signal: str = "KILL") -> None:
    """Launch the run, let the launch stop waiting, then end its ``run.sh`` before its ``pid``."""
    timeout, provider.timeout = provider.timeout, 2
    folder = Path(attempt.folder.as_posix())
    with (folder / "lock").open("a") as lock:  # run.sh writes its pid under it
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(ProviderError, match=r"run\.sh hasn't started yet"):
            provider.launch(attempt)
        kill_starting(folder, signal)
    provider.timeout = timeout


@pytest.mark.parametrize("signal", ["KILL", "TERM"])
def test_a_run_whose_start_died_once_no_launch_waited_starts_again(
    provider: PlainProvider, signal: str
) -> None:
    """Such as when the machine restarts just then: the run waits, and its command runs once.

    A shutdown sends ``TERM`` first: it is no cancel.
    """
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)

    _die_as_it_starts(provider, attempt, signal)

    state = provider.states([ref])[ref]
    assert (state.execution, state.reason) == (ExecutionState.waiting_for_cores, None)
    provider.launch(attempt)
    _wait_for_state(provider, ref, ExecutionState.completed)


def test_a_run_whose_start_died_can_be_removed(provider: PlainProvider) -> None:
    """Nothing can start it any more: no cancel is needed first."""
    attempt = _attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)
    provider.send(attempt)
    _die_as_it_starts(provider, attempt)

    provider.remove(ref)

    assert not _folder(ref).exists()


def test_a_run_survives_the_process_that_started_it(provider: PlainProvider) -> None:
    """The app that started a run is killed with its whole session: the run goes on and ends."""
    attempt = _attempt(provider, "--wait-for", f"../{GATE}")
    app = subprocess.Popen(  # noqa: S603 (this interpreter, with the test's code)
        [sys.executable, "-c", _START_IN_AN_APP, to_json(provider.machine), to_json(attempt)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert app.stdout is not None
        assert app.stdout.readline() == b"started\n"
    finally:
        subprocess.run(["pkill", "-KILL", "-s", str(app.pid)], check=False)  # noqa: S603, S607
        app.wait()
    ref = RunRef("server", attempt.folder)

    assert provider.states([ref])[ref].execution is ExecutionState.running
    (_folder(ref) / GATE).touch()
    assert _wait_for_state(provider, ref, ExecutionState.completed).exit_code == 0


_START_IN_AN_APP = """
import sys
from composeui_hpc.runner.model import SSH, Attempt, Machine
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.serialization import from_json
from composeui_hpc.runner.transport import LocalTransport, SSHTransport

machine = from_json(sys.argv[1], Machine)
attempt = from_json(sys.argv[2], Attempt)
kind = machine.kind
transport = SSHTransport(kind.address) if isinstance(kind, SSH) else LocalTransport()
PlainProvider(machine, transport).start(attempt)
print("started", flush=True)
sys.stdin.read()  # the app stays open until the test kills it
"""


def test_a_second_provider_finds_the_run_from_its_folder_alone(provider: PlainProvider) -> None:
    """Another app, on another computer, follows a run from its machine and folder.

    It cancels the run once it has taken it over.
    """
    _start_held(provider)
    other = PlainProvider(provider.machine, _transport(provider.machine), computer="desktop")
    ref = RunRef("server", provider.machine.workspace / "run-1")

    assert other.states([ref])[ref].execution is ExecutionState.running
    log = _folder(ref) / "run" / "log"
    offset = log.stat().st_size
    stream = subprocess.Popen(other.follow_log(ref, offset), stdout=subprocess.PIPE)  # noqa: S603 (the provider's argv)
    try:
        other.take_over(ref)
        other.cancel(ref)
        assert stream.stdout is not None
        followed = stream.stdout.read()  # to the end of the stream: the run's end
    finally:
        stream.kill()
        stream.wait()
    assert followed == log.read_bytes()[offset:]
    assert other.states([ref])[ref].execution is ExecutionState.canceled


# ---------------------------------------------------------------------------------------------
# States


def test_states_reads_each_run_apart(
    provider: PlainProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """A folder gone is ``unknown``; a file that doesn't parse leaves only its run out, logged."""
    good = _start(provider, run_id="good")
    bad = _start(provider, run_id="bad")
    _wait_for_state(provider, good, ExecutionState.completed)
    _wait_for_state(provider, bad, ExecutionState.completed)
    (_folder(bad) / "exit_code").write_text("x\ty\n")
    gone = RunRef("server", provider.machine.workspace / "gone")

    with caplog.at_level(logging.WARNING):
        states = provider.states([gone, bad, good])

    assert states == {
        gone: RunState(
            ExecutionState.unknown,
            OBSERVED_AT,
            reason="The remote copy no longer exists (perhaps retrieved from another computer).",
        ),
        good: RunState(
            ExecutionState.completed, OBSERVED_AT, native="ended", exit_code=0, cores=_booked(good)
        ),
    }
    assert "x y" in caplog.text


@pytest.mark.parametrize("cores", ["", "-", "3-1", "x\ty\n", None])
def test_cores_that_can_t_be_read_leave_the_run_s_state(
    provider: PlainProvider, cores: Optional[str]
) -> None:
    """A ``cores`` file damaged or missing hides the cores alone: the run's end still shows."""
    ref = _start(provider)
    ended = _wait_for_state(provider, ref, ExecutionState.completed)
    if cores is None:
        (_folder(ref) / "cores").unlink()
    else:
        (_folder(ref) / "cores").write_text(cores)

    assert provider.states([ref]) == {ref: attrs.evolve(ended, cores=None)}


@pytest.mark.parametrize("call", ["states", "stored_runs"])
def test_a_reading_command_that_fails_is_an_error(
    provider: PlainProvider, on_path: Callable[[str, str], None], call: str
) -> None:
    """A machine without ``sh``: no run is left out in silence, as if each were unreadable."""
    ref = _make_folder(provider)
    on_path("sh", 'echo "sh: not found" >&2; exit 127\n')

    read = (lambda: provider.states([ref])) if call == "states" else provider.stored_runs

    with pytest.raises(ProviderError, match="sh: not found"):
        read()


@pytest.mark.parametrize("provider", ["ssh"], indirect=True)
def test_a_connection_dropped_during_states_leaves_the_runs_as_they_are(
    provider: PlainProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cut output is never read as states: the runs go on, and a later check finds them."""
    ref = _start_held(provider)
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=1")

    with pytest.raises(ConnectionFailedError) as raised:
        provider.states([ref])

    assert raised.value.kind is SSHErrorKind.connection_lost
    monkeypatch.delenv("FAKE_SSH_FAIL")
    assert _wait_for_state(provider, ref, ExecutionState.running).native == "running"
    (_folder(ref) / GATE).touch()
    assert _wait_for_state(provider, ref, ExecutionState.completed).exit_code == 0


_BOOT_ID = "/proc/sys/kernel/random/boot_id"
_NO_PROCESS = "99999999"  # past the largest pid Linux gives, 2**22


@pytest.mark.parametrize(
    ("files", "execution", "exit_code"),
    [
        ({"exit_code": "0", "canceled": ""}, ExecutionState.completed, 0),
        # version 0.1.0 could write 124 for a cancel too; watch.py ignores a cancel after the limit
        ({"exit_code": "124", "canceled": ""}, ExecutionState.canceled, 124),
        (
            {"exit_code": "124", "time_limit_reached": "", "cancel_requested": ""},
            ExecutionState.timeout,
            124,
        ),
        ({"exit_code": "124"}, ExecutionState.failed, 124),
        (
            {"exit_code": "143", "cancel_requested": "", "canceled": ""},
            ExecutionState.canceled,
            143,
        ),
        ({"exit_code": "3", "cancel_requested": ""}, ExecutionState.failed, 3),
        ({"exit_code": "137"}, ExecutionState.failed, 137),
        ({"exit_code": "137", "out_of_memory": ""}, ExecutionState.out_of_memory, 137),
        # the kernel's kill ended the run, whatever the cancel or the time limit did after it
        (
            {"exit_code": "143", "cancel_requested": "", "canceled": "", "out_of_memory": ""},
            ExecutionState.out_of_memory,
            143,
        ),
        ({"exit_code": "124", "out_of_memory": ""}, ExecutionState.out_of_memory, 124),
        # a command that ended on its own: a child killed for memory didn't end the run
        ({"exit_code": "0", "out_of_memory": ""}, ExecutionState.completed, 0),
        ({"exit_code": "90"}, ExecutionState.failed, 90),
        ({"pid": _NO_PROCESS, "cancel_requested": ""}, ExecutionState.canceled, None),
    ],
    ids=[
        "the exit code 0 wins over a cancel",
        "a cancel before the time limit wins over its code",
        "a cancel after the time limit",
        "a command that ends with the time limit's code",
        "canceled",
        "a cancel after the command's end",
        "killed",
        "killed for memory",
        "killed for memory as a cancel came",
        "killed for memory at the time limit",
        "the exit code 0 wins over a kill for memory",
        "run folder missing",
        "killed by the cancel, before it wrote exit_code",
    ],
)
def test_the_run_folder_s_files_decide_the_state(
    provider: PlainProvider,
    files: dict[str, str],
    execution: ExecutionState,
    exit_code: int | None,
) -> None:
    """The files that ``run.sh`` and a cancel write, read back as each state of the table."""
    ref = _make_folder(provider)
    folder = _folder(ref)
    (folder / "boot_id").write_text(Path(_BOOT_ID).read_text())
    (folder / "state").write_text("ended\n" if "exit_code" in files else "running\n")
    for name, text in files.items():
        (folder / name).write_text(f"{text}\n")

    state = provider.states([ref])[ref]

    assert (state.execution, state.exit_code) == (execution, exit_code)
    if execution is ExecutionState.failed:
        assert state.reason is not None
    if execution is ExecutionState.out_of_memory:
        assert state.reason == "The run went past its memory limit."


def test_a_run_of_version_0_1_0_past_its_time_limit_is_read(provider: PlainProvider) -> None:
    """Its folder has neither ``watch.py`` nor ``time_limit_reached``: the code alone says it."""
    ref = _make_folder(provider)
    (_folder(ref) / "watch.py").unlink()
    (_folder(ref) / "exit_code").write_text("124\n")

    assert provider.states([ref])[ref].execution is ExecutionState.timeout


def test_a_run_that_its_setup_ended_says_so(provider: PlainProvider) -> None:
    """Its code is another one than the setup line's, ``124`` here: no time limit was reached."""
    failing = Environment(name="failing", path=PurePosixPath("/opt"), setup=("exit 124",))
    provider.machine = attrs.evolve(provider.machine, environments=(failing,))
    ref = provider.start(_attempt(provider, environment="failing"))

    state = _wait_for_state(provider, ref, ExecutionState.failed, ExecutionState.timeout)

    assert state.reason == "The environment's setup lines ended the run: see the log."


@pytest.mark.parametrize("how", ["killed", "rebooted"])
def test_a_run_gone_without_exit_code_is_machine_stopped(provider: PlainProvider, how: str) -> None:
    """The process gone, or a ``boot_id`` of another boot, without ``exit_code``."""
    ref = _start_held(provider)
    if how == "killed":
        pid = (_folder(ref) / "pid").read_text().strip()
        subprocess.run(["pkill", "-KILL", "-s", pid], check=True)  # noqa: S603, S607
    else:
        (_folder(ref) / "boot_id").write_text("another boot\n")

    state = _wait_for_state(provider, ref, ExecutionState.machine_stopped)

    assert state.exit_code is None
    assert state.reason is not None
    assert "machine stopped" in state.reason


# ---------------------------------------------------------------------------------------------
# Cancel


@pytest.mark.parametrize(
    ("solver_args", "exit_code"), [((), 143), (("--ignore-term",), 137)], ids=["term", "kill"]
)
def test_a_cancel_ends_the_run_before_it_returns(
    provider: PlainProvider, solver_args: tuple[str, ...], exit_code: int
) -> None:
    """``TERM`` ends the run; a run that ignores it gets ``KILL`` after the grace."""
    ref = _start_held(provider, *solver_args)

    provider.cancel(ref)

    assert provider.states([ref]) == {
        ref: RunState(
            ExecutionState.canceled,
            OBSERVED_AT,
            native="ended",
            exit_code=exit_code,
            cores=_booked(ref),
        )
    }
    assert not _session_alive(ref)
    assert not (_folder(ref) / "run" / "result.json").exists()


def test_a_cancel_during_a_blocking_setup_line_ends_canceled(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``run.sh`` can't run its trap before ``KILL``: the cancel marks the run itself.

    It waits for its grace only: no ``TERM`` of ``run.sh`` is to come.
    """
    ref = provider.start(_attempt(provider, environment="slow setup"))
    _wait_for_file(_folder(ref) / "in_setup")
    waits = tmp_path / "waits"
    on_path("sleep", f'echo >> {shlex.quote(str(waits))}\nexec /bin/sleep "$@"\n')

    provider.cancel(ref)

    assert len(waits.read_text()) < 100  # 10 for the fixture's 1 s, then those after KILL
    assert provider.states([ref])[ref] == RunState(
        ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=137, cores=_booked(ref)
    )


@pytest.mark.parametrize("end", ["completed", "failed", "machine_stopped"])
def test_a_cancel_after_the_end_changes_nothing(provider: PlainProvider, end: str) -> None:
    """The exit code, or the process gone, wins over a cancel that comes too late."""
    if end == "machine_stopped":
        ref = _start_held(provider)
        pid = (_folder(ref) / "pid").read_text().strip()
        subprocess.run(["pkill", "-KILL", "-s", pid], check=True)  # noqa: S603, S607
    else:
        ref = _start(provider, "--exit-code", "0" if end == "completed" else "3")
    ended = _wait_for_state(provider, ref, ExecutionState(end))

    provider.cancel(ref)

    assert provider.states([ref]) == {ref: ended}


def test_a_cancel_before_run_sh_starts_keeps_the_command_from_running(
    provider: PlainProvider,
) -> None:
    """A cancel that finds no pid yet: ``run.sh``, started after it, ends before the command."""
    ref = _make_folder(provider)
    assert provider.states([ref])[ref].execution is ExecutionState.submitting

    provider.cancel(ref)

    # run.sh may never start, as without setsid: the run is canceled already
    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    subprocess.run(["sh", str(_folder(ref) / "run.sh")], check=False, timeout=DEADLINE_S)  # noqa: S603, S607

    assert provider.states([ref])[ref] == RunState(
        ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=143
    )
    assert not (_folder(ref) / "run" / "log").read_text()
    assert not (_folder(ref) / "run" / "result.json").exists()


# cat: once it has read, or missed, <folder>/pid, it waits while <folder>/hold_pid exists
_CAT_HOLDING_PID = """for target do :; done
/bin/cat "$@"; code=$?
dir=$(dirname "$target")
if [ "$(basename "$target")" = pid ] && [ -e "$dir/hold_pid" ]; then
  : > "$dir/holding_pid"
  while [ -e "$dir/hold_pid" ]; do sleep 0.02; done
fi
exit "$code"
"""


def test_a_cancel_that_crosses_run_sh_s_start_still_ends_the_run(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """``run.sh`` writes ``pid`` and starts the command between the cancel's two steps.

    The cancel found no ``pid``, then marks ``cancel_requested`` too late for ``run.sh`` to
    read it: it reads ``pid`` again, and sends ``TERM``.
    """
    ref = _make_folder(provider, "--wait-for", f"../{GATE}")
    folder = _folder(ref)
    on_path("cat", _CAT_HOLDING_PID)
    hold = folder / "hold_pid"
    hold.touch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            canceling = pool.submit(provider.cancel, ref)
            _wait_for_file(folder / "holding_pid")  # the cancel found no pid
            # detached as start does: the machine's init reaps it, never left a zombie of the
            # test in its session, which the cancel would wait for
            detach = 'setsid sh "$1" </dev/null >/dev/null 2>&1 &'
            subprocess.run(  # noqa: S603 (the test's own run.sh)
                ["sh", "-c", detach, "sh", str(folder / "run.sh")],  # noqa: S607 (sh from PATH)
                check=True,
            )
            _wait_for_log(ref, "waiting for")  # past run.sh's check of cancel_requested
        finally:
            hold.unlink()
        canceling.result(timeout=DEADLINE_S)

    assert provider.states([ref])[ref] == RunState(
        ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=143
    )


def test_a_pid_taken_by_another_process_is_not_the_run(provider: PlainProvider) -> None:
    """``run.sh`` gone without ``exit_code``, its pid reused in the same boot, even by a leader.

    The run is ``machine_stopped``: the cancel leaves the other process alone, and the log is
    not followed for as long as that process lives.
    """
    ref = _make_folder(provider)
    folder = _folder(ref)
    other = subprocess.Popen(["sleep", "600"], start_new_session=True)  # noqa: S607
    try:
        (folder / "boot_id").write_text(Path(_BOOT_ID).read_text())
        (folder / "pid").write_text(f"{other.pid}\n")
        (folder / "state").write_text("running\n")

        assert provider.states([ref])[ref].execution is ExecutionState.machine_stopped
        provider.cancel(ref)
        assert _read_stream(provider.follow_log(ref)) == b""
        assert other.poll() is None
        assert provider.states([ref])[ref].execution is ExecutionState.machine_stopped
    finally:
        other.kill()
        other.wait()


def test_a_pid_taken_by_another_run_is_not_the_run(provider: PlainProvider) -> None:
    """The process is a ``run.sh`` too, of another folder: the cancel leaves it alone."""
    other = _start_held(provider)
    ref = _make_folder(provider, run_id="run-2")
    for name in ("pid", "boot_id"):
        shutil.copy(_folder(other) / name, _folder(ref) / name)
    (_folder(ref) / "state").write_text("running\n")

    assert provider.states([ref])[ref].execution is ExecutionState.machine_stopped
    provider.cancel(ref)

    assert _session_alive(other)


def test_a_run_whose_run_sh_alone_was_killed_runs_until_its_session_ends(
    provider: PlainProvider,
) -> None:
    """The command outlives ``run.sh`` in its session: it is ``running``, and a cancel ends it.

    ``watch.py`` goes on: the command's own code is kept.
    """
    ref = _start_held(provider)
    pid = int((_folder(ref) / "pid").read_text())
    os.kill(pid, signal.SIGKILL)
    _wait_for_gone(Path(f"/proc/{pid}"))  # reaped by the machine's init
    provider.cancel_grace = DEADLINE_S  # watch.py has the time to write the code

    assert provider.states([ref])[ref].execution is ExecutionState.running
    provider.cancel(ref)

    assert provider.states([ref])[ref] == RunState(
        ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=143, cores=_booked(ref)
    )
    assert not _session_alive(ref)


def _start_saving(provider: PlainProvider, *, time_limit_s: Optional[int] = None) -> RunRef:
    """Start a command that notes each ``TERM`` and goes on until the test makes ``go``.

    It makes ``unsaid`` when a ``TERM`` comes without ``term_sending``.
    """
    saves = (
        "trap '[ -e ../term_sending ] || : > ../unsaid; echo TERM >> ../terms' TERM; : > ../ready; "
        "while [ ! -e ../go ] && [ -e ../request.json ]; do sleep 0.01; done; exit 5"
    )
    return _start_command(provider, saves, time_limit_s=time_limit_s)


def _start_command(
    provider: PlainProvider, script: str, *, time_limit_s: Optional[int] = None
) -> RunRef:
    """Start a shell script, and wait until it makes ``ready``."""
    attempt = _attempt(provider)
    resources = attrs.evolve(attempt.request.resources, time_limit_s=time_limit_s)
    request = attrs.evolve(
        attempt.request, command=Command("sh", ("-c", script)), resources=resources
    )
    ref = provider.start(attrs.evolve(attempt, request=request))
    _wait_for_file(_folder(ref) / "ready")
    return ref


def _pid(ref: RunRef, name: str = "pid") -> int:
    """Return the pid in a file of the run folder: ``run.sh``'s, or ``watch_pid``."""
    return int((_folder(ref) / name).read_text())


def _kill(pid: int) -> None:
    """Kill a process, and wait until it is gone."""
    os.kill(pid, signal.SIGKILL)
    _wait_for_gone(Path(f"/proc/{pid}"))


def _kill_both(ref: RunRef) -> None:
    """Kill ``run.sh`` and ``watch.py``: the command goes on alone."""
    watch = _pid(ref, "watch_pid")
    _kill(_pid(ref))
    _kill(watch)


def _cancel_and_let_end(provider: PlainProvider, ref: RunRef) -> None:
    """Cancel the run, and let its command end once it got its ``TERM``, well before ``KILL``."""
    provider.cancel_grace = DEADLINE_S
    with ThreadPoolExecutor(max_workers=1) as pool:
        canceling = pool.submit(provider.cancel, ref)
        try:
            _wait_for_file(_folder(ref) / "terms")
        finally:
            (_folder(ref) / "go").touch()
        canceling.result(DEADLINE_S)


@pytest.mark.parametrize("killed", ["run.sh", "watch.py too"])
def test_two_cancels_without_run_sh_send_one_term(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path, killed: str
) -> None:
    """The cancels then look for ``watch.py``, else signal the session themselves.

    A second ``TERM`` would break the save of a solver.
    """
    ref = _start_saving(provider)
    folder = _folder(ref)
    watched = killed == "run.sh"
    if watched:
        _kill(_pid(ref))
    else:
        _kill_both(ref)
    provider.cancel_grace = DEADLINE_S  # no KILL before the second cancel
    # each cancel notes itself once it has sent its TERM, or none, and waits
    waiting = tmp_path / "waiting"
    note = f'[ "$1" != 0.1 ] || echo "$PPID" >> {shlex.quote(str(waiting))}'
    on_path("sleep", f'{note}\nexec /bin/sleep "$@"\n')

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(provider.cancel, ref)
        _wait_for_file(folder / "terms")
        second = pool.submit(provider.cancel, ref)
        _wait_for_two(waiting)
        (folder / "go").touch()
        first.result(DEADLINE_S)
        second.result(DEADLINE_S)

    state = provider.states([ref])[ref]
    assert (folder / "terms").read_text() == "TERM\n"
    assert not (folder / "unsaid").exists()
    assert (state.execution, state.exit_code) == (ExecutionState.canceled, 5 if watched else 137)


def _make_older(ref: RunRef) -> None:
    """Give the folder the ``watch.py`` of an older version, which doesn't write ``term_sent``."""
    script = _folder(ref) / "watch.py"
    script.write_text(script.read_text().replace(TERM_SENT, "older"))
    (_folder(ref) / TERM_SENT).unlink(missing_ok=True)


@pytest.mark.parametrize("earlier", [False, True], ids=["alone", "after another cancel"])
def test_in_an_older_versions_folder_the_first_cancel_alone_sends_term(
    provider: PlainProvider, *, earlier: bool
) -> None:
    """There, nothing says that the command got its ``TERM``: a later cancel sends ``KILL`` only."""
    ref = _start_saving(provider)
    folder = _folder(ref)
    if earlier:  # its watch.py passed TERM on
        os.kill(_pid(ref), signal.SIGTERM)
        _wait_for_file(folder / "terms")
        _wait_for_file(folder / TERM_SENT)
    _kill_both(ref)
    _make_older(ref)

    if earlier:
        provider.cancel(ref)
    else:
        _cancel_and_let_end(provider, ref)

    assert (folder / "terms").read_text() == "TERM\n"
    assert not _session_alive(ref)


@pytest.mark.parametrize("why", ["an older version", "a file system that refuses it"])
def test_a_cancel_that_finds_no_term_sent_sends_no_term_again(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path, why: str
) -> None:
    """The command got its ``TERM``, and ``term_sent`` can't say so: the cancel remembers it."""
    ref = _start_saving(provider)
    folder = _folder(ref)
    older = why == "an older version"
    if older:
        _make_older(ref)
    else:
        (folder / TERM_SENT).symlink_to(tmp_path / "none" / "none")
        _kill_both(ref)
    provider.cancel_grace = DEADLINE_S
    waits = tmp_path / "waits"
    waits.touch()
    on_path("sleep", f'echo "$1" >> {shlex.quote(str(waits))}\nexec /bin/sleep "$@"\n')

    with ThreadPoolExecutor(max_workers=1) as pool:
        canceling = pool.submit(provider.cancel, ref)
        try:
            _wait_for_file(folder / "terms")
            if older:  # run.sh passed TERM on, then is killed
                _kill_both(ref)
            seen = len(waits.read_text().splitlines())
            deadline = time.monotonic() + DEADLINE_S
            # a wait can have started before the kill: the cancel has looked again after two more
            while len(waits.read_text().splitlines()) < seen + 3:
                assert time.monotonic() < deadline, "the cancel no longer waits"
                time.sleep(0.01)
        finally:
            (folder / "go").touch()
        canceling.result(DEADLINE_S)

    assert (folder / "terms").read_text() == "TERM\n"


def test_two_cancels_at_once_without_watch_py_send_one_term(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """One sends ``TERM`` and makes ``term_sent`` under a lock: the other waits, and sends none.

    An earlier cancel was cut: both give a grace first, then send ``TERM`` at the same time.
    """
    ref = _start_saving(provider)
    folder = _folder(ref)
    _kill_both(ref)
    (folder / "cancel_requested").touch()
    provider.cancel_grace = 4
    held, gate = tmp_path / "held", tmp_path / "gate"
    on_path(
        "pkill",
        f'[ "$1" != -TERM ] || {{ echo "$PPID" >> {shlex.quote(str(held))}\n'
        f"while [ ! -e {shlex.quote(str(gate))} ]; do sleep 0.01; done; }}\n"
        f'exec {shutil.which("pkill")} "$@"\n',
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancels = [pool.submit(provider.cancel, ref) for _ in range(2)]
        try:
            _wait_for_file(held)
            deadline = time.monotonic() + DEADLINE_S
            while not has_waiter(folder / "cancel_requested"):
                assert time.monotonic() < deadline, "the second cancel never waited"
                time.sleep(0.01)
            assert len(held.read_text().splitlines()) == 1
            gate.touch()
            _wait_for_file(folder / "terms")
        finally:
            gate.touch()
            (folder / "go").touch()
        for cancel in cancels:
            cancel.result(DEADLINE_S)

    assert (folder / "terms").read_text() == "TERM\n"
    assert len(held.read_text().splitlines()) == 1


def test_a_cancel_that_can_t_take_the_lock_still_sends_term(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """``flock`` fails, or another cancel was stopped with the lock: ``KILL`` never comes first."""
    ref = _start_saving(provider)
    _kill_both(ref)
    on_path("flock", "exit 1\n")

    _cancel_and_let_end(provider, ref)

    assert (_folder(ref) / "terms").read_text() == "TERM\n"


def _until(condition: str) -> str:
    """Return the shell lines that wait until ``condition``, for 20 s at most."""
    more = "/bin/sleep 0.01; tries=$((tries + 1))"
    return f"tries=0\nuntil {condition} || [ $tries -ge 2000 ]; do {more}; done\n"


def _count_waits(
    on_path: Callable[[str, str], None], folder: Path, waits: Path, *, touch_at: int = 0
) -> None:
    """Make each wait of 0.1 s say whether the command got a ``TERM``: ``saves``, or ``computes``.

    A wait is short. It lets the command take its ``TERM`` first, however slow it is. The wait of
    number ``touch_at`` makes ``term_sending`` again, as another cancel does.
    """
    on_path(
        "sleep",
        f'[ "$1" = 0.1 ] || exec /bin/sleep "$@"\n'
        f"[ -e {shlex.quote(str(folder / TERM_SENT))} ] && said=saves || said=computes\n"
        + _until(f"[ $said = computes ] || [ -e {shlex.quote(str(folder / 'terms'))} ]")
        + f"echo $said >> {shlex.quote(str(waits))}\n"
        f"[ $(wc -l < {shlex.quote(str(waits))}) -ne {touch_at} ] || "
        f"touch {shlex.quote(str(folder / TERM_SENDING))}\n",
    )


@pytest.mark.parametrize("why", ["term_sending", "an earlier cancel", "term_sending made again"])
def test_a_cancel_in_doubt_gives_a_grace_before_it_sends_term(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path, why: str
) -> None:
    """The command may be saving its results: it gets ``TERM`` once it had the time to end.

    ``watch.py`` was killed between ``term_sending`` and ``term_sent``, or an earlier cancel was
    cut, or was an older app's.
    """
    ref = _start_saving(provider)
    folder = _folder(ref)
    _kill_both(ref)
    (folder / ("cancel_requested" if why == "an earlier cancel" else TERM_SENDING)).touch()
    waits, grace = tmp_path / "waits", 10  # the fixture's 1 s
    again = 9 if why.endswith("again") else 0
    _count_waits(on_path, folder, waits, touch_at=again)

    provider.cancel(ref)

    said = waits.read_text().splitlines()
    assert said[: again + grace] == ["computes"] * (again + grace)
    assert said.count("saves") >= grace
    assert (folder / "terms").read_text() == "TERM\n"


def test_a_cancel_in_doubt_that_waited_for_the_lock_gives_another_grace(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """Another cancel made ``term_sending`` meanwhile, and was killed before ``term_sent``."""
    ref = _start_saving(provider)
    folder = _folder(ref)
    _kill_both(ref)
    asked = folder / "cancel_requested"
    asked.touch()
    waits = tmp_path / "waits"
    _count_waits(on_path, folder, waits)

    with asked.open("a") as lock, ThreadPoolExecutor(max_workers=1) as pool:
        fcntl.flock(lock, fcntl.LOCK_EX)
        canceling = pool.submit(provider.cancel, ref)
        try:
            deadline = time.monotonic() + DEADLINE_S
            while not has_waiter(asked):
                assert time.monotonic() < deadline, "the cancel never waited for the lock"
                time.sleep(0.01)
            (folder / TERM_SENDING).touch()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        canceling.result(DEADLINE_S)

    grace = 10  # waits: the fixture's 1 s
    assert waits.read_text().splitlines()[: 2 * grace] == ["computes"] * (2 * grace)
    assert (folder / "terms").read_text() == "TERM\n"


def test_a_cancel_in_doubt_sends_one_term_where_term_sent_is_refused(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """It remembers its ``TERM``: ``KILL`` comes a grace later."""
    ref = _start_saving(provider)
    folder = _folder(ref)
    _kill_both(ref)
    (folder / "cancel_requested").touch()
    (folder / TERM_SENT).symlink_to(tmp_path / "none" / "none")
    sent = tmp_path / "sent"
    on_path("pkill", f'echo "$1" >> {shlex.quote(str(sent))}\nexec {shutil.which("pkill")} "$@"\n')

    provider.cancel(ref)

    assert sent.read_text() == "-TERM\n-KILL\n"


def test_a_term_sent_as_the_grace_ends_still_gets_a_grace(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """Another process sends it between the cancel's last look for ``term_sent`` and its end."""
    ref = _start_saving(provider)
    folder = _folder(ref)
    _kill(_pid(ref))
    os.kill(_pid(ref, "watch_pid"), signal.SIGSTOP)  # it holds the cancel's TERM
    waits, grace = tmp_path / "waits", 10  # the fixture's 1 s
    waits.touch()
    _count_waits(on_path, folder, waits)
    # the cancel looks for the run's processes just before it decides
    made = " ".join(shlex.quote(str(folder / name)) for name in ("terms", TERM_SENT))
    on_path(
        "pgrep",
        f"[ $(wc -l < {shlex.quote(str(waits))}) -ne {grace} ] || touch {made}\n"
        f'exec {shutil.which("pgrep")} "$@"\n',
    )

    provider.cancel(ref)

    said = waits.read_text().splitlines()
    assert said[:grace] == ["computes"] * grace
    assert said.count("saves") >= grace


@pytest.mark.parametrize("known", [True, False], ids=["told", "in doubt"])
def test_run_sh_gives_a_grace_to_a_command_whose_watch_py_was_killed_in_its_save(
    provider: PlainProvider,
    on_path: Callable[[str, str], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    known: bool,
) -> None:
    """It sends no second ``TERM`` in the grace; then ``KILL``, or ``TERM`` when it is in doubt."""
    monkeypatch.setattr(runfolder, "KILL_AFTER_S", 8)
    held, waits = tmp_path / "held", tmp_path / "waits"
    # once TERM was sent, a wait lets the command take it, however slow it is
    taken = f"[ ! -e ../term_sent ] || [ $(wc -l < ../terms) -ge {1 if known else 2} ]"
    on_path(
        "sleep",
        '[ "$1" = 0.1 ] || exec /bin/sleep "$@"\n'
        + _until(f"[ ! -e {shlex.quote(str(held))} ]")
        + "[ -e ../exit_code ] || [ ! -e ../terms ] || {\n"
        + f"{_until(taken)}wc -l < ../terms >> {shlex.quote(str(waits))}; }}\n",
    )
    ref = _start_saving(provider)
    folder = _folder(ref)
    held.touch()  # run.sh waits while the test sets the files
    os.kill(_pid(ref, "watch_pid"), signal.SIGTERM)  # as at the time limit: no cancel_requested
    _wait_for_file(folder / "terms")
    _wait_for_file(folder / TERM_SENT)
    os.kill(_pid(ref, "watch_pid"), signal.SIGKILL)
    if not known:
        (folder / TERM_SENT).unlink()
    held.unlink()

    # run.sh goes on for a moment after exit_code
    deadline = time.monotonic() + DEADLINE_S
    while _session_alive(ref):
        assert time.monotonic() < deadline, "the run goes on"
        time.sleep(0.01)
    assert (folder / "exit_code").exists()

    terms = [int(line) for line in waits.read_text().split()]
    assert terms.count(1) >= 80
    assert terms.count(2) >= (0 if known else 80)
    assert (folder / "terms").read_text() == "TERM\n" * (1 if known else 2)
    assert not (folder / "unsaid").exists()


def test_a_cancel_waits_for_the_term_of_a_run_sh_in_doubt(
    provider: PlainProvider,
    on_path: Callable[[str, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cancel's grace is over first: its ``KILL`` still comes after the ``TERM``."""
    monkeypatch.setattr(runfolder, "KILL_AFTER_S", 4)
    ref = _start_saving(provider)
    folder = _folder(ref)
    sent, terms = (shlex.quote(str(folder / name)) for name in (TERM_SENT, "terms"))
    # once TERM was sent, a wait lets the command take it, however slow it is
    on_path("sleep", _until(f"[ ! -e {sent} ] || [ -e {terms} ]") + 'exec /bin/sleep "$@"\n')
    (folder / TERM_SENDING).touch()
    _kill(_pid(ref, "watch_pid"))

    provider.cancel(ref)  # a grace of 1 s

    assert (folder / "terms").read_text() == "TERM\n"
    assert not _session_alive(ref)


@pytest.mark.parametrize("told_by", ["the time limit", "a cancel"])
def test_a_cancel_sends_no_second_term_once_watch_py_was_killed(
    provider: PlainProvider, told_by: str
) -> None:
    """``watch.py`` noted its ``TERM`` before it was killed: the command saves its results.

    The note is empty: a full disk takes it.
    """
    limited = told_by == "the time limit"
    ref = _start_saving(provider, time_limit_s=5 if limited else None)
    folder = _folder(ref)
    if not limited:
        os.kill(_pid(ref), signal.SIGTERM)  # what a cancel sends
    _wait_for_file(folder / TERM_SENT)
    _wait_for_file(folder / "terms")
    _kill_both(ref)

    provider.cancel(ref)

    assert (folder / "terms").read_text() == "TERM\n"
    assert (folder / TERM_SENT).read_bytes() == b""


@pytest.mark.parametrize("ended_by", ["nobody", "run.sh", "watch.py"])
def test_a_solver_that_its_shell_left_gets_one_term(provider: PlainProvider, ended_by: str) -> None:
    """``watch.py`` sends ``TERM`` to the shell alone, which ends: its solver goes on.

    ``run.sh``, or ``watch.py`` without it, then sends one to the solver. When both were killed
    before, a cancel sends it.
    """
    solver = (
        "trap '[ -e ../term_sending ] || : > ../unsaid; echo TERM >> ../terms' TERM; : > ../ready; "
        "while [ ! -e ../go ] && [ -e ../request.json ]; do sleep 0.01; done"
    )
    ref = _start_command(provider, f"({solver}) & wait")
    folder = _folder(ref)
    script, watch = _pid(ref), _pid(ref, "watch_pid")
    if ended_by == "nobody":
        os.kill(script, signal.SIGSTOP)  # it would end the solver 1 s later
        os.kill(watch, signal.SIGTERM)
        _wait_for_file(folder / "command_ended")
        assert not (folder / "terms").exists()
        _kill(script)
        _cancel_and_let_end(provider, ref)
    else:
        if ended_by == "watch.py":
            _kill(script)
        os.kill(watch, signal.SIGTERM)
        _wait_for_file(folder / "terms")
        _wait_for_file(folder / TERM_SENT)
        _kill(script if ended_by == "run.sh" else watch)
        provider.cancel(ref)

    assert not (folder / "unsaid").exists()
    assert (folder / "terms").read_text() == "TERM\n"


@pytest.mark.parametrize("holder", ["run.sh", "watch.py"])
def test_a_cancel_whose_term_is_lost_sends_it_again_before_kill(
    provider: PlainProvider, holder: str
) -> None:
    """``run.sh``, or ``watch.py`` without it, is killed before it passes ``TERM`` on."""
    ref = _start_saving(provider)
    folder = _folder(ref)
    holding = _pid(ref)
    if holder == "watch.py":
        _kill(holding)
        holding = _pid(ref, "watch_pid")
    os.kill(holding, signal.SIGSTOP)
    provider.cancel_grace = DEADLINE_S

    with ThreadPoolExecutor(max_workers=1) as pool:
        canceling = pool.submit(provider.cancel, ref)
        try:
            deadline = time.monotonic() + DEADLINE_S
            while not _holds_a_term(holding):
                assert time.monotonic() < deadline, "the cancel never sent TERM"
                time.sleep(0.01)
            assert not (folder / "terms").exists()
        finally:
            os.kill(holding, signal.SIGKILL)
        try:
            _wait_for_file(folder / "terms")
        finally:
            (folder / "go").touch()
        canceling.result(DEADLINE_S)

    assert (folder / "terms").read_text() == "TERM\n"
    assert provider.states([ref])[ref].execution is ExecutionState.canceled


@pytest.mark.parametrize("sender", ["this cancel", "another cancel"])
def test_a_kill_comes_a_whole_grace_after_a_late_term(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path, sender: str
) -> None:
    """The first ``TERM`` was lost, and the next comes at the end of the grace.

    The grace counts from there. It is counted in waits of 0.1 s, which the test holds: the last
    wait of the first grace ends once ``TERM`` was lost, or sent by another cancel.
    """
    ref = _start_saving(provider)
    folder = _folder(ref)
    _kill(_pid(ref))
    holding = _pid(ref, "watch_pid")
    os.kill(holding, signal.SIGSTOP)
    waits, gate = tmp_path / "waits", tmp_path / "gate"
    grace = 10  # waits: the fixture's 1 s
    # each wait says whether term_sent exists, and the last of the grace is held
    on_path(
        "sleep",
        f'[ "$1" = 0.1 ] || exec /bin/sleep "$@"\n'
        f"[ -e {shlex.quote(str(folder / TERM_SENT))} ] && said=told || said=untold\n"
        f"echo $said >> {shlex.quote(str(waits))}\n"
        f"[ $(wc -l < {shlex.quote(str(waits))}) -ne {grace} ] || "
        f"while [ ! -e {shlex.quote(str(gate))} ]; do /bin/sleep 0.01; done\n",
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        canceling = pool.submit(provider.cancel, ref)
        try:
            deadline = time.monotonic() + DEADLINE_S
            while not waits.exists() or len(waits.read_text().splitlines()) < grace:
                assert time.monotonic() < deadline, "the cancel never came to its last wait"
                time.sleep(0.01)
            if sender == "another cancel":
                (folder / TERM_SENT).touch()
            else:
                _kill(holding)
        finally:
            gate.touch()
        canceling.result(DEADLINE_S)

    said = waits.read_text().splitlines()
    assert said[:grace] == ["untold"] * grace
    assert said.count("told") >= grace


@pytest.mark.parametrize("changes", [(2, 11), (2, 11, 20)], ids=["gone", "back"])
def test_a_grace_starts_again_when_term_sent_goes_and_comes_back(
    provider: PlainProvider,
    on_path: Callable[[str, str], None],
    tmp_path: Path,
    changes: tuple[int, ...],
) -> None:
    """As when the command ends and leaves a solver, which gets its own ``TERM`` 1 s later.

    The file changes at the end of a grace, during these waits of 0.1 s, in the place of
    ``watch.py`` and ``run.sh``.
    """
    ref = _start_saving(provider)
    _kill(_pid(ref))
    os.kill(_pid(ref, "watch_pid"), signal.SIGSTOP)  # it holds the cancel's TERM
    waits, note = tmp_path / "waits", shlex.quote(str(_folder(ref) / TERM_SENT))
    on_path(
        "sleep",
        f'[ "$1" = 0.1 ] || exec /bin/sleep "$@"\n'
        f"echo >> {shlex.quote(str(waits))}\n"
        f"case $(($(wc -l < {shlex.quote(str(waits))}))) in\n"
        f"{'|'.join(map(str, changes[::2]))}) : > {note} ;;\n"
        f"{'|'.join(map(str, changes[1::2]))}) rm {note} ;;\nesac\n",
    )

    provider.cancel(ref)

    assert len(waits.read_text().splitlines()) >= changes[-1] + 10  # the fixture's grace


def test_a_cancel_without_run_sh_signals_watch_py_alone(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``watch.py`` passes ``TERM`` on: the command would get two.

    Both are stopped as the cancel comes: a ``TERM`` waits where it was sent.
    """
    ref = _start_held(provider)
    folder = _folder(ref)
    _wait_for_file(folder / "watch_pid")
    pid = (folder / "pid").read_text().strip()
    watch = int((folder / "watch_pid").read_text())
    pgrep = ["pgrep", "-P", str(watch)]
    command = int(subprocess.run(pgrep, check=True, capture_output=True, text=True).stdout)  # noqa: S603
    os.kill(int(pid), signal.SIGKILL)
    waiting = tmp_path / "waiting"
    on_path("sleep", f': > {shlex.quote(str(waiting))}\nexec /bin/sleep "$@"\n')

    with ThreadPoolExecutor(max_workers=1) as pool:
        for process in (watch, command):
            os.kill(process, signal.SIGSTOP)
        try:
            canceling = pool.submit(provider.cancel, ref)
            _wait_for_file(waiting)  # the cancel has sent its TERM
            signaled = [_holds_a_term(process) for process in (watch, command)]
        finally:
            for process in (watch, command):
                os.kill(process, signal.SIGCONT)
        canceling.result(DEADLINE_S)

    assert signaled == [True, False]
    assert provider.states([ref])[ref].execution is ExecutionState.canceled


def _holds_a_term(pid: int) -> bool:
    """Return whether a ``TERM`` waits for the process to take it."""
    status = Path(f"/proc/{pid}/status").read_text()
    pending = re.search(r"^ShdPnd:\s*(\w+)$", status, re.MULTILINE)
    assert pending is not None
    return bool(int(pending[1], 16) >> (signal.SIGTERM - 1) & 1)


def test_two_cancels_can_end_the_run_together(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """Both write the end in the place of ``run.sh``: neither fails."""
    ref = _start_held(provider, "--ignore-term")
    provider.cancel_grace = 0.1
    # each cancel is held as it waits for the end, then as it writes it
    for tool, held in (
        ("sleep", '[ "$1" = 0.1 ]'),
        ("mv", "case $2 in *.cancel*) ;; *) false;; esac"),
    ):
        notes, gate = (shlex.quote(str(tmp_path / f"{tool}.{end}")) for end in ("held", "go"))
        wait = f"while [ ! -e {gate} ]; do /bin/sleep 0.02; done"
        on_path(
            tool,
            f'if [ $# -gt 0 ] && {{ {held}; }}; then echo "$PPID" >> {notes}; {wait}; fi\n'
            f'exec /bin/{tool} "$@"\n',
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        cancels = [pool.submit(provider.cancel, ref) for _ in range(2)]
        try:
            for tool in ("sleep", "mv"):
                _wait_for_two(tmp_path / f"{tool}.held")
                (tmp_path / f"{tool}.go").touch()
        finally:
            for tool in ("sleep", "mv"):
                (tmp_path / f"{tool}.go").touch()
        for cancel in cancels:
            cancel.result(DEADLINE_S)

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.canceled, 137)


def _wait_for_two(notes: Path) -> None:
    """Wait until two processes have noted themselves."""
    deadline = time.monotonic() + DEADLINE_S
    while not notes.exists() or len(set(notes.read_text().split())) < 2:
        assert time.monotonic() < deadline, "the second cancel never came"
        time.sleep(0.01)


def test_a_run_whose_run_sh_was_killed_and_not_reaped_runs_until_its_session_ends(
    provider: PlainProvider,
) -> None:
    """In a container without an init, ``run.sh`` stays as a zombie: only its command counts."""
    ref = _make_folder(provider, "--wait-for", f"../{GATE}")
    # the test is its parent, and reaps it at the end only
    process = subprocess.Popen(  # noqa: S603 (the test's own run.sh)
        ["sh", str(_folder(ref) / "run.sh")],  # noqa: S607 (sh from PATH)
        start_new_session=True,
    )
    try:
        _wait_for_log(ref, "waiting for")
        process.kill()
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)

        assert provider.states([ref])[ref].execution is ExecutionState.running
        assert b"waiting for" in _read_stream(
            provider.follow_log(ref)
        )  # it ends, and is read again
        provider.cancel(ref)

        assert provider.states([ref])[ref].execution is ExecutionState.canceled
    finally:
        subprocess.run(["pkill", "-KILL", "-s", str(process.pid)], check=False)  # noqa: S603, S607
        process.wait()


def test_the_log_s_stream_ends_with_a_run_whose_run_sh_nothing_reaps(
    provider: PlainProvider,
) -> None:
    """In a container without an init, ``run.sh`` stays as a zombie after its end."""
    ref = _make_folder(provider, "--wait-for", f"../{GATE}")
    process = subprocess.Popen(  # noqa: S603 (the test's own run.sh)
        ["sh", str(_folder(ref) / "run.sh")],  # noqa: S607 (sh from PATH)
        start_new_session=True,
    )
    try:
        _wait_for_log(ref, "waiting for")
        argv = provider.follow_log(ref)
        # without a buffer, which communicate would leave out
        stream = subprocess.Popen(argv, stdout=subprocess.PIPE, bufsize=0)  # noqa: S603
        assert stream.stdout is not None
        first = stream.stdout.readline()  # the stream follows the run
        (_folder(ref) / GATE).touch()

        rest, _ = stream.communicate(timeout=DEADLINE_S)

        assert first + rest == (_folder(ref) / "run" / "log").read_bytes()
        assert process.returncode is None  # not reaped
    finally:
        subprocess.run(["pkill", "-KILL", "-s", str(process.pid)], check=False)  # noqa: S603, S607
        process.wait()


@pytest.mark.parametrize("by", ["cancel", "machine"])
def test_a_run_killed_as_it_ends_what_its_command_left_keeps_its_exit_code(
    provider: PlainProvider, by: str
) -> None:
    """The command has succeeded: the run is ``completed``, though ``run.sh`` was killed."""
    stays = "trap '' TERM; while [ -e ../request.json ]; do sleep 0.05; done"
    attempt = _attempt(provider)
    command = Command("sh", ("-c", f"({stays}) & exit 0"))
    request = attrs.evolve(attempt.request, command=command)
    ref = provider.start(attrs.evolve(attempt, request=request))
    _wait_for_file(_folder(ref) / "command_ended")

    if by == "cancel":
        provider.cancel(ref)  # its grace is shorter than the one that run.sh gives
    else:
        pid = (_folder(ref) / "pid").read_text().strip()
        kill = ["pkill", "-KILL", "-s", pid]
        # again until none is found: the command can start one meanwhile
        while subprocess.run(kill, check=False).returncode == 0:  # noqa: S603
            time.sleep(0.02)

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)
    assert not (_folder(ref) / "canceled").exists()


def test_a_cancel_refuses_a_pid_file_without_a_process_id(provider: PlainProvider) -> None:
    """A damaged ``pid`` never reaches ``kill``: ``kill -TERM -1`` would end every process."""
    ref = _make_folder(provider)
    (_folder(ref) / "boot_id").write_text(Path(_BOOT_ID).read_text())
    (_folder(ref) / "pid").write_text("not a pid\n")

    with pytest.raises(ProviderError, match="no process ID"):
        provider.cancel(ref)


def test_a_cancel_of_a_folder_gone_does_nothing(provider: PlainProvider) -> None:
    """A run folder removed, or retrieved and removed elsewhere: nothing is left to stop."""
    gone = RunRef("server", provider.machine.workspace / "gone")

    provider.cancel(gone)

    assert not _folder(gone).exists()


# ---------------------------------------------------------------------------------------------
# The orders of writes and reads that a reader on the machine relies on. A fake tool first on
# PATH holds a process at the exact step, while the test acts.

# mv: holds the move to <folder>/<name> while <folder>/hold_<name> exists
_HOLDING_MV = """for target do :; done
dir=$(dirname "$target"); name=$(basename "$target")
if [ -e "$dir/hold_$name" ]; then
  touch "$dir/holding_$name"
  while [ -e "$dir/hold_$name" ]; do sleep 0.02; done
fi
exec /bin/mv "$@"
"""


def test_a_cancel_that_comes_after_the_command_s_end_leaves_its_exit_code(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """``TERM`` while ``run.sh`` writes ``exit_code``: ``failed``, and no ``TERM`` to the child.

    The child is reaped by then: its pid may be another process's.
    """
    on_path("mv", _HOLDING_MV)
    attempt = _attempt(
        provider, "--wait-for", f"../{GATE}", "--exit-code", "3", environment="kill logged"
    )
    ref = provider.start(attempt)
    folder = _folder(ref)
    _wait_for_log(ref, "waiting for")
    hold = folder / "hold_exit_code"
    hold.touch()
    try:
        (folder / GATE).touch()
        _wait_for_file(folder / "holding_exit_code")  # the command has ended with 3
        os.kill(int((folder / "pid").read_text()), signal.SIGTERM)
    finally:
        hold.unlink()

    state = _wait_for_state(provider, ref, ExecutionState.failed, ExecutionState.canceled)

    assert (state.execution, state.exit_code) == (ExecutionState.failed, 3)
    assert (folder / "cancel_requested").exists()  # the trap ran: the TERM crossed the end
    kills = (folder / "kills").read_text().splitlines()
    assert not [line for line in kills if line.startswith("kill -TERM")]


def test_a_cancel_after_the_command_is_reaped_leaves_its_exit_code(
    provider: PlainProvider,
) -> None:
    """``TERM`` after the command's end, before ``run.sh`` writes its verdict: ``failed``."""
    attempt = _attempt(
        provider, "--wait-for", f"../{GATE}", "--exit-code", "3", environment="reap held"
    )
    ref = provider.start(attempt)
    folder = _folder(ref)
    _wait_for_log(ref, "waiting for")
    hold = folder / "hold_reaped"
    hold.touch()
    try:
        (folder / GATE).touch()
        _wait_for_file(folder / "holding_reaped")  # the command has ended with 3, reaped
        os.kill(int((folder / "pid").read_text()), signal.SIGTERM)
        _wait_for_file(folder / "cancel_requested")  # the trap ran, before chpc_finish
    finally:
        hold.unlink()

    state = _wait_for_state(provider, ref, ExecutionState.failed, ExecutionState.canceled)

    assert (state.execution, state.exit_code) == (ExecutionState.failed, 3)


def test_canceled_is_written_before_exit_code(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """A reader that finds ``exit_code`` 143 finds ``canceled`` too: never a ``failed`` run."""
    on_path("mv", _HOLDING_MV)
    ref = _start_held(provider)
    folder = _folder(ref)
    hold = folder / "hold_exit_code"
    hold.touch()
    try:
        os.kill(int((folder / "pid").read_text()), signal.SIGTERM)
        _wait_for_file(folder / "holding_exit_code")

        assert (folder / "canceled").exists()
        assert provider.states([ref])[ref].execution is ExecutionState.running
    finally:
        hold.unlink()
    assert _wait_for_state(provider, ref, ExecutionState.canceled).exit_code == 143


# cat: when it reads a run folder's boot_id while <folder>/hold_states exists, the held run
# ends first: it is released, and gone before cat answers
_ENDING_CAT = """for file do :; done
dir=$(dirname "$file")
if [ "$(basename "$file")" = boot_id ] && [ -e "$dir/hold_states" ]; then
  rm -f "$dir/hold_states"
  touch "$dir/release"
  while kill -0 "$(/bin/cat "$dir/pid")" 2>/dev/null; do sleep 0.02; done
fi
exec /bin/cat "$@"
"""


def test_a_run_that_ends_during_states_is_never_machine_stopped(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """The run ends just before the check of its process: ``exit_code`` is read after it."""
    on_path("cat", _ENDING_CAT)
    ref = _start_held(provider)
    (_folder(ref) / "hold_states").touch()

    state = provider.states([ref])[ref]

    assert not (_folder(ref) / "hold_states").exists()  # the run ended during the command
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)


# cat: run.sh's read of the boot ID waits while <run folder>/hold_boot_id exists
_HOLDING_CAT = """for file do :; done
script=$(/bin/cat /proc/$PPID/cmdline | tr '\\0' '\\n' | sed -n 2p)
dir=$(dirname "$script")
if [ "$file" = /proc/sys/kernel/random/boot_id ] && [ "$(basename "$script")" = run.sh ] &&
  [ -e "$dir/hold_boot_id" ]; then
  touch "$dir/holding_boot_id"
  while [ -e "$dir/hold_boot_id" ]; do sleep 0.02; done
fi
exec /bin/cat "$@"
"""


def test_a_run_sh_that_is_starting_is_never_machine_stopped(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """``run.sh`` writes ``boot_id`` before ``pid``: a reader between the two sees it starting."""
    on_path("cat", _HOLDING_CAT)
    ref = _make_folder(provider)
    hold = _folder(ref) / "hold_boot_id"
    hold.touch()
    run_sh = subprocess.Popen(  # noqa: S603 (the test's own run.sh)
        ["sh", str(_folder(ref) / "run.sh")],  # noqa: S607 (sh from PATH, as on a machine)
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        _wait_for_file(_folder(ref) / "holding_boot_id")

        assert provider.states([ref])[ref].execution is ExecutionState.submitting
    finally:
        hold.unlink()
        run_sh.wait(timeout=DEADLINE_S)
    assert provider.states([ref])[ref].execution is ExecutionState.completed


# small pools: the words and separators of the states command's lines
_FILE_TEXT = st.text(alphabet="0123\t\n -folderuningsmt", max_size=16)


@given(exit_code=_FILE_TEXT, state=_FILE_TEXT)
# without the states command's own line breaks, these would speak for the run before
@example(exit_code="\n0\tmissing\nx", state="ended")
@example(exit_code="0", state="\n0\tmissing\nx")
@settings(max_examples=30, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_a_damaged_run_folder_never_changes_another_run_s_state(
    provider: PlainProvider, exit_code: str, state: str
) -> None:
    """Whatever ``exit_code`` and ``state`` hold, the runs before and after read the same."""
    boot_id = Path(_BOOT_ID).read_text()
    refs = [_folder_ref(provider, name) for name in ("before", "damaged", "after")]
    for ref, files in zip(
        refs,
        [
            {"exit_code": "0\n", "state": "ended\n"},
            {"exit_code": exit_code, "state": state},
            {"pid": f"{_NO_PROCESS}\n", "state": "running\n"},
        ],
    ):
        for name, text in {"boot_id": boot_id, **files}.items():
            (_folder(ref) / name).write_text(text)

    states = provider.states(refs)

    assert states[refs[0]] == RunState(
        ExecutionState.completed, OBSERVED_AT, native="ended", exit_code=0
    )
    assert states[refs[2]].execution is ExecutionState.machine_stopped
    damaged = states.get(refs[1])
    if damaged is not None and damaged.exit_code is not None:
        assert str(damaged.exit_code) == exit_code.strip()


def _folder_ref(provider: PlainProvider, run_id: str) -> RunRef:
    """Return the run folder ``run_id``, made the first time, without ``run.sh`` started."""
    ref = RunRef("server", provider.machine.workspace / run_id)
    return ref if _folder(ref).exists() else _make_folder(provider, run_id=run_id)


# ---------------------------------------------------------------------------------------------
# Stored runs

_RETRIEVED = """{
  "format_version": 1,
  "retrievals": [
    {
      "computer": "desktop",
      "retrieved_at": "2026-12-05T15:00:00+00:00",
      "files": ["result.json", "log"]
    }
  ]
}
"""


def test_stored_runs_reads_each_run_folder_of_the_workspace(provider: PlainProvider) -> None:
    """Each run's attempt, starter, holder, state and retrievals; a plain file is no run."""
    ended = _start(provider, run_id="run-1")
    _wait_for_state(provider, ended, ExecutionState.completed)
    (_folder(ended) / "retrieved").write_text(_RETRIEVED)
    sent = _make_folder(provider, run_id="run-2")
    (Path(provider.machine.workspace.as_posix()) / "notes.txt").write_text("not a run")

    runs = provider.stored_runs()

    assert runs == StoredRuns(
        runs=(
            StoredRun(
                ref=ended,
                attempt=_attempt(provider, run_id="run-1"),
                computer="laptop",
                holder="laptop",
                state=RunState(
                    ExecutionState.completed,
                    OBSERVED_AT,
                    native="ended",
                    exit_code=0,
                    cores=_booked(ended),
                ),
                retrieved=(
                    Retrieval(
                        computer="desktop",
                        retrieved_at=datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc),
                        files=(PurePosixPath("result.json"), PurePosixPath("log")),
                    ),
                ),
            ),
            StoredRun(
                ref=sent,
                attempt=_attempt(provider, run_id="run-2"),
                computer="laptop",
                holder="laptop",
                state=RunState(ExecutionState.submitting, OBSERVED_AT),
            ),
        )
    )


@pytest.mark.parametrize(
    ("files", "error", "message", "readable"),
    [
        (
            {"request.json": '{"format_version": 5, "a key of version 5": 1}'},
            NewerFormatError,
            "Written by a newer version, in format 5",
            False,
        ),
        ({"request.json": None}, UnreadableError, "The folder has no request.json", False),
        ({"request.json": "{"}, UnreadableError, "request.json: not valid JSON", False),
        (
            {"request.json": '{"format_version": 1, "computer": "laptop"}'},
            UnreadableError,
            "request.json: ",
            False,
        ),
        (
            {"retrieved": '{"format_version": 1, "retrievals": 3}'},
            UnreadableError,
            "retrieved: ",
            True,
        ),
        ({"retrieved": '{"format_version": 9}'}, NewerFormatError, "in format 9", True),
    ],
    ids=[
        "a newer request.json",
        "no request.json",
        "request.json isn't JSON",
        "request.json lacks the attempt",
        "a damaged retrieved",
        "a newer retrieved",
    ],
)
def test_a_run_folder_that_can_t_be_read_is_listed_with_its_problem(
    provider: PlainProvider,
    files: dict[str, str | None],
    error: type[UnreadableError],
    message: str,
    readable: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """A folder of a newer version, or one that ComposeUI HPC didn't make, is listed, not read.

    A run whose ``retrieved`` alone can't be read is still a run, with its state.
    """
    ref = _make_folder(provider)
    for name, text in files.items():
        path = _folder(ref) / name
        if text is None:
            path.unlink()
        else:
            path.write_text(text)

    stored = provider.stored_runs()

    listed: tuple[StoredRun | UnreadableFolder, ...] = (*stored.runs, *stored.unreadable)
    (folder,) = listed
    assert folder.ref == ref
    assert type(folder.problem) is error
    assert message in str(folder.problem)
    if readable:
        (run,) = stored.runs
        assert run.state is not None
    else:
        assert stored.runs == ()


def test_a_workspace_that_doesn_t_exist_holds_no_runs(provider: PlainProvider) -> None:
    """A new machine, before its first run: no runs, and no error."""
    fresh = _in_workspace(provider, provider.machine.workspace / "new")

    assert fresh.stored_runs() == StoredRuns()


_KB = 1024


def _fill(folder: Path, kilobytes: int) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "data").write_bytes(os.urandom(kilobytes * _KB))  # no file system compresses it


def test_stored_sizes_gives_each_folder_and_the_whole_workspace(provider: PlainProvider) -> None:
    """The total also counts a folder that isn't a run, a removal's leftover and a plain file.

    A link isn't followed: what it leads to isn't in the workspace.
    """
    workspace = Path(provider.machine.workspace.as_posix())
    run = _make_folder(provider)
    _fill(_folder(run) / "run" / "deep", 3000)
    _fill(workspace / "not a run", 1000)
    _fill(workspace / ".run-0.removed", 500)
    (workspace / "notes.txt").write_bytes(os.urandom(500 * _KB))
    _fill(workspace.parent / "elsewhere", 4000)
    (workspace / "link").symlink_to(workspace.parent / "elsewhere")

    stored = provider.stored_sizes()

    slack = 100 * _KB  # the folders themselves, and the blocks that end the files
    assert [folder.ref.folder.name for folder in stored.folders] == ["not a run", "run-1"]
    assert stored.folders[1].ref == run
    other, filled = (folder.size for folder in stored.folders)
    assert 0 <= other - 1000 * _KB < slack
    assert 0 <= filled - 3000 * _KB < slack
    assert 0 <= stored.total - 5000 * _KB < 2 * slack
    assert stored.complete


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_not_read_whole_has_no_size_and_the_total_is_a_minimum(
    provider: PlainProvider,
) -> None:
    """A size too small would mislead: the folder is left out, the others keep theirs."""
    workspace = Path(provider.machine.workspace.as_posix())
    _fill(workspace / "closed", 1000)
    _fill(workspace / "open", 1000)
    (workspace / "closed" / "private").mkdir(mode=0)
    try:
        stored = provider.stored_sizes()
    finally:
        (workspace / "closed" / "private").chmod(0o700)

    assert [folder.ref.folder.name for folder in stored.folders] == ["open"]
    assert not stored.complete
    assert stored.total >= 2000 * _KB


def test_a_folder_removed_while_the_sizes_are_read_is_left_out(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """Another app removes it: the sizes of what is left are still complete."""
    workspace = Path(provider.machine.workspace.as_posix())
    _fill(workspace / "gone", 10)
    _fill(workspace / "kept", 10)
    on_path("du", 'case $3 in */gone) rm -r "$3"; exit 1;; esac; echo "12 $3"\n')

    stored = provider.stored_sizes()

    assert [folder.ref.folder.name for folder in stored.folders] == ["kept"]
    assert stored.complete
    assert stored.total == 12 * _KB


def test_a_read_of_the_sizes_past_its_timeout_leaves_no_du_on_the_machine(
    provider: PlainProvider, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """Else each new read of a slow workspace would add one, and slow it more."""
    pid, reached = tmp_path / "pid", tmp_path / "reached"
    on_path("du", f"echo $$ > {pid}; touch {reached}; exec sleep 60\n")
    if shutil.which("bash") is not None:
        on_path("sh", 'exec bash "$@"\n')  # unlike dash, it becomes its last command
    _make_folder(provider)

    with pytest.raises(CommandTimeoutError):
        provider.stored_sizes(timeout=2)

    _wait_for_file(reached)
    _wait_for_gone(Path("/proc") / pid.read_text().strip())


def test_the_sizes_may_take_longer_than_the_other_commands(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """A large workspace is slow to read: the provider's timeout doesn't bound it."""
    _make_folder(provider)
    on_path("du", 'sleep 1.5; echo "5 $3"\n')

    assert _other(provider, "laptop", timeout=1).stored_sizes().total == 5 * _KB


def test_an_empty_workspace_or_none_uses_no_space(provider: PlainProvider) -> None:
    """A new machine, before its first run: no sizes, and no error."""
    assert provider.stored_sizes() == StoredSizes()
    fresh = _in_workspace(provider, provider.machine.workspace / "new")

    assert fresh.stored_sizes() == StoredSizes()


# names that the shell and the listing could split: spaces, line breaks, tabs, quotes, a dash
_FOLDER_NAMES = st.text(alphabet=" \n\t'\"\\$-ab", min_size=1, max_size=6)
# what each folder's request.json holds: a run's, a broken text, a NUL, a newer format's
_CONTENTS = st.sampled_from(["run", "broken", "nul", "newer"])


def _request_text(provider: PlainProvider, name: str, content: str) -> str:
    if content == "run":
        attempt = attrs.evolve(
            _attempt(provider, run_id=name), folder=provider.machine.workspace / name
        )
        return to_versioned_json(RequestFile(attempt=attempt, computer="laptop"))
    return {
        "broken": '{"format',
        "nul": '{"format_version": 1\0}',
        "newer": '{"format_version": 5}',
    }[content]


@given(folders=st.dictionaries(_FOLDER_NAMES, _CONTENTS, min_size=1, max_size=4))
@example(folders={"a\nb": "nul", "b": "run"})
@example(folders={"-a": "run", "a b": "newer", "'$a": "broken"})
@settings(max_examples=25, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_stored_runs_lists_each_folder_whatever_its_name_and_files(
    provider: PlainProvider, folders: dict[str, str]
) -> None:
    """Each folder is listed once, under its own name, with its own request.json and size read."""
    workspace = Path(provider.machine.workspace.as_posix())
    for old in workspace.iterdir():
        shutil.rmtree(old)
    for name, content in folders.items():
        (workspace / name).mkdir()
        (workspace / name / "request.json").write_text(_request_text(provider, name, content))

    stored = provider.stored_runs()

    listed: tuple[StoredRun | UnreadableFolder, ...] = (*stored.runs, *stored.unreadable)
    assert sorted(folder.ref.folder.name for folder in listed) == sorted(folders)
    assert {folder.ref for folder in listed} == {
        folder.ref for folder in provider.stored_sizes().folders
    }
    for run in stored.runs:
        assert folders[run.ref.folder.name] == "run"
        assert run.problem is None
        assert run.attempt.folder == run.ref.folder
    for folder in stored.unreadable:
        content = folders[folder.ref.folder.name]
        assert content != "run"
        assert type(folder.problem) is (NewerFormatError if content == "newer" else UnreadableError)


# ---------------------------------------------------------------------------------------------
# Take over


def _other(provider: PlainProvider, computer: str, *, timeout: float = DEADLINE_S) -> PlainProvider:
    """Return the provider of another app, on ``computer``, with its own connection."""
    return PlainProvider(
        provider.machine,
        _transport(provider.machine),
        computer=computer,
        timeout=timeout,
        cancel_grace=1,
        clock=lambda: OBSERVED_AT,
    )


def _ended(provider: PlainProvider) -> RunRef:
    ref = _start(provider)
    _wait_for_state(provider, ref, ExecutionState.completed)
    return ref


def _app(provider: PlainProvider, app: str) -> PlainProvider:
    """Return the provider of the app ``app``, on the computer of ``provider``."""
    return PlainProvider(
        provider.machine,
        provider.transport,
        computer=provider.computer,
        app=app,
        cancel_grace=1,
    )


def _results(provider: PlainProvider, ref: RunRef) -> tuple[RemoteFile, ...]:
    return list_results(provider.transport, ref.folder, timeout=DEADLINE_S)


def _refused_by_the_disk(_fd: int) -> None:
    msg = "Input/output error"
    raise OSError(msg)


def _empty_folder(path: Path) -> Path:
    path.mkdir()
    return path


@contextlib.contextmanager
def _lock_held(ref: RunRef) -> Generator[None, None, None]:
    """Hold the run folder's lock from another process until the block ends."""
    held, gate = _folder(ref) / "lock_held", _folder(ref) / "lock_gate"
    holding = subprocess.Popen(  # noqa: S603 (an argv list)
        [  # noqa: S607 (flock, from PATH as on the machine)
            "flock",
            str(_folder(ref) / "lock"),
            "sh",
            "-c",
            'touch "$1"; while [ ! -e "$2" ]; do sleep 0.02; done',
            "sh",
            str(held),
            str(gate),
        ]
    )
    try:
        _wait_for_file(held)
        yield
    finally:
        gate.touch()
        holding.wait(timeout=DEADLINE_S)


def test_files_that_the_disk_refuses_are_not_recorded_as_retrieved(
    provider: PlainProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A power cut could leave them cut here, while the machine says that they came."""
    ref = _ended(provider)
    files = _results(provider, ref)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", _refused_by_the_disk)
        with pytest.raises(OSError, match="Input/output error"):
            provider.retrieve(ref, files, _empty_folder(tmp_path / "refused"))
    assert provider.results(ref).retrieved == ()

    provider.retrieve(ref, files, _empty_folder(tmp_path / "accepted"))
    assert provider.results(ref).retrieved_by("laptop") == {file.name for file in files}


def test_a_run_taken_over_is_retrieved_by_its_new_holder_alone(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """Another computer finds a run, takes it over, and retrieves it; the first can't any more."""
    ref = _start_held(provider)
    desktop = _other(provider, "desktop")
    (found,) = desktop.stored_runs().runs
    assert found.state is not None
    assert (found.ref, found.holder, found.state.execution) == (
        ref,
        "laptop",
        ExecutionState.running,
    )

    assert desktop.take_over(found.ref) == _attempt(provider, "--wait-for", f"../{GATE}")
    (_folder(ref) / GATE).touch()
    _wait_for_state(provider, ref, ExecutionState.completed)
    files = _results(provider, ref)
    laptop_study = _empty_folder(tmp_path / "laptop")
    with pytest.raises(RunTakenOverError) as raised:
        provider.retrieve(ref, files, laptop_study)
    desktop.retrieve(ref, files, _empty_folder(tmp_path / "desktop"))

    assert raised.value.holder == "desktop"
    assert list(laptop_study.iterdir()) == []
    assert json.loads((tmp_path / "desktop" / "result.json").read_text())["steps"] == 3
    (run,) = provider.stored_runs().runs
    assert run.holder == "desktop"
    assert run.retrieved == (Retrieval("desktop", OBSERVED_AT, tuple(file.name for file in files)),)
    desktop.remove(ref)
    gone = provider.states([ref])[ref]
    assert (gone.execution, gone.reason) == (
        ExecutionState.unknown,
        "The remote copy no longer exists (perhaps retrieved from another computer).",
    )
    with pytest.raises(RemoteCopyGoneError):
        provider.retrieve(ref, files, laptop_study)


def test_a_run_taken_over_by_an_app_leaves_the_other_apps_of_its_computer(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """Its cancel, its results and its removal are that app's, until another takes it over.

    A provider without an app acts for the whole computer.
    """
    ref = _start_held(provider)
    first, second = _app(provider, "first"), _app(provider, "second")
    assert not first.observe([ref])[ref].other_app  # started here: every app's

    second.take_over(ref)

    seen = first.observe([ref])[ref]
    assert (seen.holder, seen.other_app) == ("laptop", True)
    assert not second.observe([ref])[ref].other_app
    assert not provider.observe([ref])[ref].other_app
    with pytest.raises(RunTakenOverError, match="Another app on this computer") as raised:
        first.cancel(ref)
    assert (raised.value.holder, raised.value.other_app) == ("laptop", True)
    (_folder(ref) / GATE).touch()
    _wait_for_state(provider, ref, ExecutionState.completed)
    files = _results(provider, ref)
    study = _empty_folder(tmp_path / "study")
    with pytest.raises(RunTakenOverError, match="Another app on this computer"):
        first.retrieve(ref, files, study)
    for remove in (first.remove, functools.partial(remove_failed_send, first)):
        with pytest.raises(RunTakenOverError, match="Another app on this computer"):
            remove(ref)
    assert [run.other_app for run in first.stored_runs().runs] == [True]
    assert first.results(ref).other_app
    second.retrieve(ref, files, study)
    assert (study / "log").is_file()
    assert not second.results(ref).other_app
    provider.retrieve(ref, files, _empty_folder(tmp_path / "whole"))
    assert (tmp_path / "whole" / "log").is_file()

    first.take_over(ref)
    assert second.observe([ref])[ref].other_app
    provider.take_over(ref)

    assert not any(app.observe([ref])[ref].other_app for app in (first, second))
    second.remove(ref)
    assert not _folder(ref).exists()


@pytest.mark.parametrize("text", ["", "desktop/second"])
def test_a_run_whose_last_takeover_names_no_app_of_its_holder_is_every_app_s(
    provider: PlainProvider, text: str
) -> None:
    """Version 0.1.0 took it over, or another computer whose takeover was cut before it held it."""
    ref = _ended(provider)
    (_folder(ref) / "taken_over").write_text(text)
    first = _app(provider, "first")

    assert not first.observe([ref])[ref].other_app
    first.remove(ref)

    assert not _folder(ref).exists()


def test_a_run_taken_over_is_canceled_by_its_new_holder_alone(provider: PlainProvider) -> None:
    """The states name the new holder; a cancel of the first computer leaves no mark.

    Nor on a run whose ``run.sh`` hasn't written its ``pid``: the mark would stop it later.
    """
    running, sent = _start_held(provider), _make_folder(provider, run_id="run-2")
    assert [run.holder for run in provider.observe([running, sent]).values()] == ["laptop"] * 2
    desktop = _other(provider, "desktop")
    for ref in (running, sent):
        desktop.take_over(ref)

        with pytest.raises(RunTakenOverError) as raised:
            provider.cancel(ref)

        assert raised.value.holder == "desktop"
        assert not (_folder(ref) / "cancel_requested").exists()
    observed = provider.observe([running])[running]
    assert (observed.holder, observed.state.execution) == ("desktop", ExecutionState.running)
    desktop.cancel(running)
    assert provider.states([running])[running].execution is ExecutionState.canceled


def test_a_run_that_no_computer_holds_can_be_canceled(provider: PlainProvider) -> None:
    """Such as one whose ``holder`` is lost: nobody else follows it, whoever took it over."""
    ref = _start_held(provider)
    _app(provider, "first").take_over(ref)
    (_folder(ref) / "holder").unlink()

    _app(provider, "second").cancel(ref)

    observed = provider.observe([ref])[ref]
    assert (observed.holder, observed.state.execution) == (None, ExecutionState.canceled)


def test_a_labelled_run_in_format_2_is_listed_taken_over_and_removed(
    provider: PlainProvider,
) -> None:
    """Its ``request.json`` is in format 2: each reader, and each check on the machine, takes it.

    An older version's check would let it write ``holder`` on a run that it can't read.
    """
    attempt = provider.new_attempt(attrs.evolve(_attempt(provider).request, label="beam"))
    ref = provider.start(attempt)
    _wait_for_state(provider, ref, ExecutionState.completed)
    desktop = _other(provider, "desktop")

    stored = desktop.stored_runs()
    assert stored.unreadable == ()
    assert [run.attempt for run in stored.runs] == [attempt]
    assert desktop.take_over(ref) == attempt
    desktop.remove(ref)

    assert not _folder(ref).exists()


def test_the_last_takeover_wins_and_the_other_learns_it_from_the_folder(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """Two computers take a run over one after the other: the run folder names the last."""
    ref = _ended(provider)
    desktop, office = _other(provider, "desktop"), _other(provider, "office")
    desktop.take_over(ref)
    office.take_over(ref)

    with pytest.raises(RunTakenOverError) as raised:
        desktop.retrieve(ref, _results(provider, ref), _empty_folder(tmp_path / "study"))

    assert raised.value.holder == "office"
    assert list((tmp_path / "study").iterdir()) == []


def test_a_folder_without_holder_is_retrieved_only_once_taken_over(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """A folder that no computer holds, as one made before holders: its starter takes it over."""
    ref = _ended(provider)
    (_folder(ref) / "holder").unlink()
    files = _results(provider, ref)

    with pytest.raises(RunTakenOverError) as raised:
        provider.retrieve(ref, files, _empty_folder(tmp_path / "refused"))
    provider.take_over(ref)
    provider.retrieve(ref, files, _empty_folder(tmp_path / "study"))

    assert raised.value.holder == ""
    assert "No computer holds the run" in str(raised.value)
    assert (tmp_path / "study" / "result.json").exists()


@pytest.mark.parametrize("operation", ["take over", "retrieve", "remove"])
def test_the_run_folder_s_lock_keeps_other_apps_out(
    provider: PlainProvider, tmp_path: Path, operation: str
) -> None:
    """While another app holds the lock, an action waits for it, then changes nothing."""
    ref = _ended(provider)
    files = _results(provider, ref)
    study = _empty_folder(tmp_path / "study")
    computer = "desktop" if operation == "take over" else "laptop"
    impatient = _other(provider, computer, timeout=0.5)

    def act() -> None:
        if operation == "take over":
            impatient.take_over(ref)
        elif operation == "retrieve":
            impatient.retrieve(ref, files, study)
        else:
            impatient.remove(ref)

    with _lock_held(ref), pytest.raises(RunBusyError):
        act()
    assert (_folder(ref) / "holder").read_text() == "laptop\n"
    assert not (_folder(ref) / "retrieved").exists()
    assert list(study.iterdir()) == []

    act()  # the lock is free again


def test_a_retrieval_holds_the_lock_until_its_stream_ends(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """A takeover during the stream waits for its end: no one takes the run mid-retrieval."""
    ref = _ended(provider)
    # bigger than the pipes: the remote tar can't end before this computer reads it all
    (_folder(ref) / "run" / "big.bin").write_bytes(b"\x03" * 8_000_000)
    desktop = _other(provider, "desktop", timeout=0.5)
    during: list[str] = []

    def take_over_once(_: int) -> None:
        if not during:
            try:
                desktop.take_over(ref)
                during.append("taken")
            except RunBusyError:
                during.append("busy")

    provider.retrieve(
        ref, _results(provider, ref), _empty_folder(tmp_path / "study"), progress=take_over_once
    )

    assert during == ["busy"]
    assert (tmp_path / "study" / "big.bin").stat().st_size == 8_000_000
    desktop.take_over(ref)


@pytest.mark.parametrize("provider", ["ssh"], indirect=True)
@pytest.mark.parametrize("operation", ["take over", "retrieve"])
def test_a_connection_dropped_under_the_lock_leaves_it_free(
    provider: PlainProvider, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operation: str
) -> None:
    """The drop ends the remote processes that hold the lock: nothing waits on a dead session."""
    ref = _ended(provider)
    (_folder(ref) / "run" / "big.bin").write_bytes(b"\x04" * 2_000_000)
    files = _results(provider, ref)
    study = _empty_folder(tmp_path / "study")
    desktop = _other(provider, "desktop")
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=100")

    def act() -> None:
        if operation == "take over":
            desktop.take_over(ref)
        else:
            provider.retrieve(ref, files, study)

    with pytest.raises(ConnectionFailedError):
        act()

    monkeypatch.delenv("FAKE_SSH_FAIL")
    assert (_folder(ref) / "holder").read_text() in {"laptop\n", "desktop\n"}
    assert not (_folder(ref) / "retrieved").exists()
    assert list(study.iterdir()) == []
    # not busy: the lock went with the dropped session
    _other(provider, "office", timeout=0.5).take_over(ref)


@pytest.mark.parametrize(
    ("request_json", "error", "message"),
    [
        ('{"format_version": 5}', NewerFormatError, "in format 5"),
        (None, UnreadableError, "request.json: not valid JSON"),
        ("REWRITTEN", UnreadableError, "isn't written as format 1, 2, 3 or 4 is"),
    ],
    ids=["a newer version's run", "no request.json", "request.json written by hand"],
)
def test_a_run_that_can_t_be_read_is_never_taken_over(
    provider: PlainProvider,
    request_json: str | None,
    error: type[UnreadableError],
    message: str,
) -> None:
    """A newer version's run, or a folder that this version can't read, keeps its holder."""
    ref = _make_folder(provider)
    path = _folder(ref) / "request.json"
    if request_json is None:
        path.unlink()
    elif request_json == "REWRITTEN":
        path.write_text(json.dumps(json.loads(path.read_text())))  # valid, on one line
    else:
        path.write_text(request_json)

    with pytest.raises(UnreadableError, match=message) as raised:
        _other(provider, "desktop").take_over(ref)

    assert type(raised.value) is error
    assert (_folder(ref) / "holder").read_text() == "laptop\n"


def test_a_run_folder_gone_can_t_be_taken_over_or_retrieved(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """Removed, perhaps after a retrieval elsewhere: a state to show, not a failure.

    A folder without its working folder has no results to list: that one is an error.
    """
    ref = RunRef("server", provider.machine.workspace / "gone")
    empty = RunRef("server", provider.machine.workspace / "empty")
    _folder(empty).mkdir()

    with pytest.raises(RemoteCopyGoneError):
        provider.results(ref)
    with pytest.raises(ProviderError, match="couldn't be listed"):
        provider.results(empty)
    with pytest.raises(RemoteCopyGoneError):
        provider.take_over(ref)
    with pytest.raises(RemoteCopyGoneError):
        provider.retrieve(
            ref, (RemoteFile(PurePosixPath("log"), 1),), _empty_folder(tmp_path / "study")
        )


@pytest.mark.parametrize("operation", ["take over", "retrieve", "remove"])
def test_a_run_folder_removed_just_before_the_lock_is_gone(
    provider: PlainProvider,
    on_path: Callable[[str, str], None],
    tmp_path: Path,
    operation: str,
) -> None:
    """Another app removes the folder between its test and ``flock``: gone, not a failure."""
    ref = _ended(provider)
    files = _results(provider, ref)
    flock = shutil.which("flock")
    assert flock is not None
    # the other app's removal, at that exact step; the real flock then finds no folder
    on_path("flock", f'rm -rf -- "${{5%/lock}}"\nexec {shlex.quote(flock)} "$@"\n')

    if operation == "remove":
        provider.remove(ref)  # gone already: nothing to do
    elif operation == "take over":
        with pytest.raises(RemoteCopyGoneError):
            provider.take_over(ref)
    else:
        study = _empty_folder(tmp_path / "study")
        with pytest.raises(RemoteCopyGoneError):
            provider.retrieve(ref, files, study)

    assert not _folder(ref).exists()


def test_a_copy_of_a_run_that_goes_on_is_not_a_retrieval(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The files as they are now come; ``retrieved`` stays empty, and only the holder copies."""
    ref = _start_held(provider)
    files = provider.results(ref).files
    copy = _empty_folder(tmp_path / "copy")
    received: list[int] = []

    provider.copy(ref, files, copy, progress=received.append)

    assert [path.name for path in copy.iterdir()] == ["log"]
    assert "waiting for" in (copy / "log").read_text()
    assert received
    assert provider.results(ref).retrieved == ()
    desktop = _other(provider, "desktop")
    with pytest.raises(RunTakenOverError):
        desktop.copy(ref, files, _empty_folder(tmp_path / "desktop"))
    (_folder(ref) / GATE).touch()
    _wait_for_state(provider, ref, ExecutionState.completed)


@pytest.mark.parametrize(
    "retrieved", ['{"format_version": 2, "retrievals": []}', "not json"], ids=["newer", "damaged"]
)
def test_a_retrieved_file_that_can_t_be_read_is_left_as_it_is(
    provider: PlainProvider,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    retrieved: str,
) -> None:
    """The files are in place; the record that can't be added is logged, never overwritten."""
    ref = _ended(provider)
    (_folder(ref) / "retrieved").write_text(retrieved)

    with caplog.at_level(logging.WARNING):
        provider.retrieve(ref, _results(provider, ref), _empty_folder(tmp_path / "study"))

    assert (tmp_path / "study" / "result.json").exists()
    assert (_folder(ref) / "retrieved").read_text() == retrieved
    assert "wasn't recorded" in caplog.text
    results = provider.results(ref)
    assert results.retrieved == ()
    assert isinstance(results.problem, UnreadableError)


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere")
def test_a_takeover_that_can_t_write_the_holder_is_an_error(provider: PlainProvider) -> None:
    """A run folder that the account can't write to: the holder stays, and the error says so."""
    ref = _ended(provider)
    _folder(ref).chmod(0o500)
    try:
        with pytest.raises(ProviderError, match="couldn't be taken over") as raised:
            _other(provider, "desktop").take_over(ref)
    finally:
        _folder(ref).chmod(0o700)

    assert type(raised.value) is ProviderError
    assert (_folder(ref) / "holder").read_text() == "laptop\n"


@pytest.mark.parametrize("name", ["holder.tmp", "taken_over.tmp"])
def test_a_takeover_that_a_full_disk_refuses_leaves_the_folder_to_its_send(
    provider: PlainProvider, name: str
) -> None:
    """Marked as taken over, the folder of a send that fails would stay, and fill the disk."""
    ref = _make_folder(provider)
    (_folder(ref) / name).symlink_to("/dev/full")

    with pytest.raises(ProviderError, match="couldn't be taken over"):
        _app(_other(provider, "desktop"), "first").take_over(ref)

    assert (_folder(ref) / "holder").read_text() == "laptop\n"
    remove_failed_send(provider, ref)
    assert not _folder(ref).exists()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere")
@pytest.mark.parametrize("refused", [False, True], ids=["on the disk", "disk refuses"])
def test_a_partial_retrieval_records_only_the_files_in_place(
    provider: PlainProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, refused: bool
) -> None:
    """The record in ``retrieved`` names what is in the destination, not what was asked for.

    A disk that refuses them hides neither the partial retrieval nor its lists.
    """
    ref = _ended(provider)
    (_folder(ref) / "run" / "results").mkdir()
    (_folder(ref) / "run" / "results" / "b.txt").write_text("b")
    (_folder(ref) / "run" / "a.txt").write_text("a")
    files = tuple(file for file in _results(provider, ref) if file.name.stem in {"a", "b"})
    study = _empty_folder(tmp_path / "study")
    (study / "results").mkdir()
    (study / "results").chmod(0o500)  # a folder that this account can't write to
    if refused:
        monkeypatch.setattr(os, "fsync", _refused_by_the_disk)
    try:
        with pytest.raises(PartlyRetrievedError) as raised:
            provider.retrieve(ref, files, study)
    finally:
        (study / "results").chmod(0o700)

    (run,) = provider.stored_runs().runs
    recorded: list[tuple[PurePosixPath, ...]] = [] if refused else [(PurePosixPath("a.txt"),)]
    assert [retrieval.files for retrieval in run.retrieved] == recorded
    assert tuple(raised.value.retrieved) == (PurePosixPath("a.txt"),)


def test_a_tar_that_fails_on_the_machine_is_a_transfer_error(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The run's working folder gone: the machine's ``tar`` fails, and nothing is written."""
    ref = _ended(provider)
    files = _results(provider, ref)
    shutil.rmtree(_folder(ref) / "run")
    study = _empty_folder(tmp_path / "study")

    with pytest.raises(TransferError) as raised:
        provider.retrieve(ref, files, study)

    assert type(raised.value) is TransferError
    assert list(study.iterdir()) == []
    assert not (_folder(ref) / "retrieved").exists()


# ---------------------------------------------------------------------------------------------
# Remove


def test_the_holder_removes_a_run_that_has_ended(provider: PlainProvider) -> None:
    """The remote copy goes; a second removal, as from another app, does nothing."""
    ref = _ended(provider)

    provider.remove(ref)
    provider.remove(ref)

    assert not _folder(ref).exists()
    assert provider.stored_runs() == StoredRuns()


_KEPT: dict[str, tuple[type[Exception], str]] = {
    "running": (ProviderError, "goes on: cancel it first"),
    "starting": (ProviderError, "goes on: cancel it first"),
    "held elsewhere": (RunTakenOverError, "The computer desktop holds the run"),
    "no request.json": (UnreadableError, "nothing proves that ComposeUI HPC made it"),
    "newer request.json": (UnreadableError, "nothing proves that ComposeUI HPC made it"),
}


@pytest.mark.parametrize("case", list(_KEPT))
def test_a_run_folder_is_removed_only_when_nothing_is_lost(
    provider: PlainProvider, case: str
) -> None:
    """A run that goes on, another computer's run, or a folder not proven ours, is kept."""
    ref = _start_held(provider) if case == "running" else _make_folder(provider)
    folder = _folder(ref)
    if case == "starting":
        (folder / "launched").touch()  # run.sh may still start
    elif case == "held elsewhere":
        (folder / "holder").write_text("desktop\n")
    elif case == "no request.json":
        (folder / "request.json").unlink()
    elif case == "newer request.json":
        (folder / "request.json").write_text('{\n  "format_version": 5,\n  "a": 1\n}\n')
    error, message = _KEPT[case]

    with pytest.raises(error, match=message) as raised:
        provider.remove(ref)

    assert type(raised.value) is error
    assert (folder / "run").is_dir()
    if case == "running":
        assert _session_alive(ref)


@pytest.mark.parametrize("how", ["canceled before its start", "never launched"])
def test_a_run_that_can_t_start_any_more_is_removed(provider: PlainProvider, how: str) -> None:
    """Launched without a pid but canceled, or never launched: nothing goes on."""
    ref = _make_folder(provider)
    if how == "canceled before its start":
        (_folder(ref) / "launched").touch()
        provider.cancel(ref)

    provider.remove(ref)

    assert not _folder(ref).exists()


@pytest.mark.parametrize(
    "how",
    [
        "removed",
        "canceled",
        "canceled and removed",
        "ended and removed elsewhere",
        "ended elsewhere and taken back",
    ],
)
def test_an_attempt_canceled_or_removed_is_never_sent_again(
    provider: PlainProvider, how: str
) -> None:
    """The computer that sends it can sleep between two tries, and not know it."""
    ended = how.startswith("ended")
    ref = _ended(provider) if ended else _make_folder(provider)
    desktop = PlainProvider(provider.machine, provider.transport, computer="desktop")
    if ended:
        desktop.take_over(ref)
        remover = desktop
        if how == "ended elsewhere and taken back":  # by another session, not the one that sends
            provider.take_over(ref)
            remover = provider
        remover.remove(ref)
    elif how == "canceled":
        provider.cancel(ref)  # in another session
    elif how != "removed":
        desktop.take_over(ref)
        desktop.cancel(ref)
        provider.take_over(ref)
    if how == "canceled":
        remove_failed_send(provider, ref)  # what the send does before its next try
    elif not ended:
        provider.remove(ref)

    with pytest.raises(RunFolderError, match="canceled or removed: it isn't sent again") as raised:
        provider.send(_attempt(provider))

    assert not isinstance(raised.value, RunFolderExistsError)
    assert not _folder(ref).exists()
    assert provider.stored_runs() == StoredRuns()  # what the removal left isn't a run


def test_the_removal_of_an_ended_run_by_its_sender_leaves_nothing(provider: PlainProvider) -> None:
    """Its computer knows that the run ended: the workspace doesn't fill with a file per run."""
    provider.remove(_ended(provider))

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_a_run_that_goes_on_is_seen_alive_through_another_path(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """Two computers name one workspace by two paths: neither takes the other's run for dead."""
    ref = _start_held(provider)
    (tmp_path / "link").symlink_to(_folder(ref).parent)
    machine = attrs.evolve(provider.machine, workspace=remote_path(tmp_path / "link"))
    linked = PlainProvider(machine, provider.transport, computer="laptop", cancel_grace=1)
    there = RunRef(machine=ref.machine, folder=machine.workspace / ref.folder.name)

    state = linked.states([there])[there]

    assert state.execution is ExecutionState.running
    with pytest.raises(ProviderError, match="goes on"):
        linked.remove(there)
    with pytest.raises(RunFolderError, match="goes on"):
        linked.send(linked.next_attempt(_attempt(linked), Resources()))
    assert _session_alive(ref)
    linked.cancel(there)
    assert not _session_alive(ref)


@pytest.mark.parametrize("links", [True, False])
def test_an_attempt_removed_on_a_full_disk_is_never_sent_again(
    provider: PlainProvider, on_path: Callable[[str, str], None], *, links: bool
) -> None:
    """The disk refuses the file that says so: one of the run folder's own takes its place.

    Also where the file system has no hard ``links``.
    """
    if not links:
        on_path("ln", "exit 1\n")
    ref = _make_folder(provider)
    mark = _folder(ref).with_name(f"{NEVER_SENT}run-1")
    mark.symlink_to(_folder(ref).parent / "missing" / "file")  # no file can be made there
    before = mark.with_name("before")
    on_path("mv", f'[ ! -e "{mark}" ] || touch "{before}"\nexec /bin/mv "$@"\n')

    provider.remove(ref)

    assert not _folder(ref).exists()
    assert before.exists() is links  # a link comes before the folder's name is free
    with pytest.raises(RunFolderError, match="canceled or removed"):
        provider.send(_attempt(provider))


@pytest.mark.parametrize("linked", [False, True], ids=["folder", "link"])
def test_a_removal_forgets_the_runs_removed_long_ago(
    provider: PlainProvider, tmp_path: Path, *, linked: bool
) -> None:
    """The workspace doesn't fill with a file per run, and a run removed lately stays refused."""
    workspace = Path(provider.machine.workspace.as_posix())
    if linked:  # as /scratch often is
        (tmp_path / "scratch").mkdir()
        workspace.rmdir()
        workspace.symlink_to(tmp_path / "scratch")
    days = {f"{NEVER_SENT}old": NEVER_SENT_DAYS + 2, f"{NEVER_SENT}new": NEVER_SENT_DAYS - 2}
    days["notes.txt"] = NEVER_SENT_DAYS + 2  # a file of the user
    for name, age in days.items():
        (workspace / name).touch()
        then = time.time() - age * 24 * 3600
        os.utime(workspace / name, (then, then))

    provider.remove(_make_folder(provider))

    left = {path.name for path in workspace.iterdir()}
    assert left == {f"{NEVER_SENT}new", "notes.txt", f"{NEVER_SENT}run-1"}


def test_a_send_that_slept_for_more_than_a_day_makes_no_folder(
    provider: PlainProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine can have forgotten meanwhile that the run was removed."""
    now = datetime.now(timezone.utc)
    asleep = PlainProvider(
        provider.machine, provider.transport, computer=provider.computer, clock=lambda: now
    )
    check_earlier = PlainProvider.check_earlier

    def sleeps(self: PlainProvider, request: RunRequest) -> int:
        nonlocal now
        now += timedelta(days=40)
        return check_earlier(self, request)

    monkeypatch.setattr(PlainProvider, "check_earlier", sleeps)
    attempt = _attempt(provider)

    with pytest.raises(RunFolderError, match="began more than a day ago"):
        asleep.send(attempt)

    assert not Path(attempt.folder.as_posix()).exists()


def test_an_attempt_whose_send_failed_is_sent_again(provider: PlainProvider) -> None:
    """Nobody canceled it: the next try makes its folder again."""
    ref = _make_folder(provider)
    remove_failed_send(provider, ref)

    provider.send(_attempt(provider))

    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores


@pytest.mark.parametrize("case", ["waiting", "running", "the second waiting"])
def test_an_attempt_isn_t_made_while_an_earlier_one_goes_on(
    provider: PlainProvider, case: str
) -> None:
    """Such as one that its computer sent again since: the two would compute at once."""
    earlier = _attempt(provider)
    ref = _start_held(provider) if case == "running" else _make_folder(provider)
    if case == "the second waiting":
        provider.cancel(ref)
        earlier = provider.next_attempt(earlier, Resources())
        provider.send(earlier)
    attempt = provider.next_attempt(earlier, Resources())

    with pytest.raises(RunFolderError, match=f"The attempt {earlier.number} of the run goes on"):
        provider.send(attempt)

    assert not Path(attempt.folder.as_posix()).exists()
    assert Path(earlier.folder.as_posix()).is_dir()


@pytest.mark.parametrize(
    "case",
    [
        "ended",
        "canceled",
        "session gone",
        "rebooted",
        "damaged pid",
        "no request.json",
        "other name",
    ],
)
def test_an_attempt_is_made_beside_one_that_can_t_compute(
    provider: PlainProvider, case: str
) -> None:
    """It has ended, or never starts. A folder that isn't an attempt of the run doesn't count."""
    if case == "ended":
        ref = _ended(provider)
    elif case == "rebooted":
        ref = _start_held(provider)  # another process can have its pid since
        (_folder(ref) / "boot_id").write_text("another boot\n")
    else:
        ref = _make_folder(provider)
    folder = _folder(ref)
    if case == "canceled":
        provider.cancel(ref)
    elif case == "session gone":
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text()
        gone = subprocess.Popen(["true"], start_new_session=True)  # noqa: S607
        gone.wait()
        (folder / "boot_id").write_text(boot_id)
        (folder / "pid").write_text(f"{gone.pid}\n")
    elif case == "damaged pid":
        (folder / "pid").touch()
    elif case == "no request.json":
        (folder / "request.json").unlink()
    elif case == "other name":
        folder.rename(folder.with_name("run-1.copy"))
    second = provider.next_attempt(_attempt(provider), Resources())

    provider.send(second)

    assert Path(second.folder.as_posix()).is_dir()


def test_an_attempt_isn_t_made_once_a_later_one_is_on_the_machine(
    provider: PlainProvider,
) -> None:
    """Its computer slept during its send: another one tried the run again meanwhile."""
    second = provider.next_attempt(_attempt(provider), Resources())
    provider.send(second)

    with pytest.raises(RunFolderError, match="The attempt 2 of the run is on the machine already"):
        provider.send(_attempt(provider))

    assert not Path(_attempt(provider).folder.as_posix()).exists()


def _holding(tool: str, name: str) -> str:
    """Return a fake ``tool`` that waits, on the path ``name``, while its folder has ``hold``."""
    return f"""for path do :; done
dir=$(dirname "$path")
if [ "$(basename "$path")" = {name} ] && [ -e "$dir/hold" ]; then
  touch "$dir/holding"
  while [ -e "$dir/hold" ]; do sleep 0.02; done
fi
exec /bin/{tool} "$@"
"""


@contextlib.contextmanager
def _held(provider: PlainProvider, act: Callable[[], None]) -> Generator[Future[None]]:
    """Run ``act`` until its fake tool waits; it goes on once the block ends."""
    workspace = Path(provider.machine.workspace.as_posix())
    hold = workspace / "hold"
    hold.touch()
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            acting = pool.submit(act)
            deadline = time.monotonic() + DEADLINE_S
            while not (workspace / "holding").exists():
                if acting.done():
                    acting.result()  # its own error, not a wait for a tool that never runs
                assert time.monotonic() < deadline
                time.sleep(0.02)
            yield acting
        finally:
            hold.unlink()


def test_two_attempts_made_at_once_are_never_both_sent(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """The first has its folder, not its files yet: it finds the second once it has them."""
    on_path("tar", _holding("tar", "run-1"))
    first = _attempt(provider)
    second = provider.next_attempt(first, Resources())

    with _held(provider, lambda: provider.send(first)) as sending:
        provider.send(second)

    with pytest.raises(RunFolderError, match="The attempt 2 of the run is on the machine already"):
        sending.result(DEADLINE_S)
    assert not Path(first.folder.as_posix()).exists()
    assert Path(second.folder.as_posix()).is_dir()


def test_an_attempt_removed_just_before_its_folder_is_made_again_isn_t_sent(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """The send looks for the removal's file once it has the folder's name, not before."""
    ref = _make_folder(provider)
    on_path("mkdir", _holding("mkdir", "run-1"))

    with _held(provider, lambda: provider.send(_attempt(provider))) as sending:
        provider.remove(ref)

    with pytest.raises(RunFolderError, match="canceled or removed: it isn't sent again"):
        sending.result(DEADLINE_S)
    assert not _folder(ref).exists()


def test_a_removal_leaves_its_file_before_it_frees_the_name_of_the_folder(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """A send that takes the name just after finds the file."""
    ref = _make_folder(provider)
    on_path("mv", _holding("mv", ".removing-run-1"))

    with _held(provider, lambda: provider.remove(ref)) as removing:
        assert _folder(ref).is_dir()
        assert _folder(ref).with_name(f"{NEVER_SENT}run-1").exists()

    removing.result(DEADLINE_S)
    assert not _folder(ref).exists()


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere")
def test_a_removal_that_fails_is_an_error(provider: PlainProvider) -> None:
    """A workspace that the account can't write to: the folder stays, and the error says so."""
    ref = _ended(provider)
    workspace = Path(provider.machine.workspace.as_posix())
    workspace.chmod(0o500)
    try:
        with pytest.raises(ProviderError, match="couldn't be removed") as raised:
            provider.remove(ref)
    finally:
        workspace.chmod(0o700)

    assert type(raised.value) is ProviderError
    assert _folder(ref).is_dir()


# ---------------------------------------------------------------------------------------------
# Inputs from an earlier run


def _continuing(
    provider: PlainProvider, script: str, *earlier: EarlierInput, run_id: str = "run-2"
) -> Attempt:
    """Return an attempt whose command is ``script``, with ``earlier`` as its inputs."""
    request = RunRequest(
        machine="server",
        environment="dev",
        command=Command("sh", ("-c", script)),
        input_folder=LocalPath("/home/user/case"),
        earlier_inputs=earlier,
    )
    return Attempt(
        run_id=run_id, number=1, request=request, folder=provider.machine.workspace / run_id
    )


def _earlier_run(provider: PlainProvider) -> RunRef:
    """Run the solver, which writes ``result.json``, then add a folder ``base`` to its files.

    ``base`` holds a file, a folder and a link to the file, which stays inside it.
    """
    ref = _start(provider)
    _wait_for_state(provider, ref, ExecutionState.completed)
    base = _folder(ref) / "run" / "base"
    (base / "sub").mkdir(parents=True)
    (base / "glob.1").write_text("database\n")
    (base / "sub" / "x").write_text("x\n")
    (base / "link").symlink_to("glob.1")
    return ref


def test_an_input_from_an_earlier_run_is_copied_before_the_command_starts(
    provider: PlainProvider,
) -> None:
    """The command reads its copy, and a change to it leaves the earlier run's files as they were.

    A link that stays inside the copied folder is copied as a link; a path given twice is copied
    once.
    """
    earlier = _earlier_run(provider)
    base = EarlierInput(earlier.folder, PurePosixPath("base"))
    result = EarlierInput(earlier.folder, PurePosixPath("result.json"))
    attempt = _continuing(
        provider,
        "cat ../earlier/run-1/base/glob.1 ../earlier/run-1/result.json && "
        "echo changed >> ../earlier/run-1/base/glob.1",
        base,
        result,
        base,
    )

    assert provider.check_earlier(attempt.request) > 0
    ref = provider.start(attempt)

    _wait_for_state(provider, ref, ExecutionState.completed)
    log = (_folder(ref) / "run" / "log").read_text(encoding="utf-8")
    assert "database\n" in log
    assert '"steps": 3' in log
    copy = Path(earlier_path(attempt, base).as_posix())
    assert copy == _folder(ref) / "earlier" / "run-1" / "base"
    assert (copy / "glob.1").read_text() == "database\nchanged\n"
    assert (copy / "sub" / "x").read_text() == "x\n"
    assert not (copy / "base").exists()  # copied once
    assert (copy / "link").readlink() == Path("glob.1")
    assert (_folder(earlier) / "run" / "base" / "glob.1").read_text() == "database\n"
    assert Path(earlier_path(attempt, result).as_posix()).is_file()


def _hold_earlier(provider: PlainProvider) -> RunRef:
    return _start_held(provider)


@pytest.mark.parametrize(
    ("case", "error", "message"),
    [
        ("gone", EarlierRunGoneError, "The earlier run run-1 is no longer on the machine"),
        ("missing", RequestRefusedError, "The earlier run run-1 has no base/none"),
        (
            "through a link",
            RequestRefusedError,
            "base/link/x of the earlier run run-1 goes through",
        ),
        ("link out", RequestRefusedError, "is absolute or leads out of it: base/out"),
        ("absolute link", RequestRefusedError, "is absolute or leads out of it: base/abs"),
        ("goes on", RequestRefusedError, "The earlier run run-1 goes on"),
        ("never ran", RequestRefusedError, "The earlier run run-1 hasn't run"),
        ("not a run", RequestRefusedError, "is no run of this version"),
    ],
)
def test_an_input_from_an_earlier_run_that_can_t_be_copied_is_refused_before_the_send(
    provider: PlainProvider, tmp_path: Path, case: str, error: type[Exception], message: str
) -> None:
    """The check names the earlier run and its path; nothing is made on the machine."""
    path = {"missing": "base/none", "through a link": "base/link/x"}.get(case, "base")
    if case == "goes on":
        earlier = _hold_earlier(provider)
        (_folder(earlier) / "run" / "base").mkdir()
    elif case == "never ran":
        earlier = _make_folder(provider)
        (_folder(earlier) / "run" / "base").mkdir()
    else:
        earlier = _earlier_run(provider)
    folder = _folder(earlier)
    if case == "gone":
        shutil.rmtree(folder)
    elif case == "through a link":
        (folder / "run" / "base" / "link").unlink()
        (folder / "run" / "base" / "link").symlink_to("sub")
    elif case == "link out":
        (folder / "run" / "base" / "out").symlink_to(tmp_path)
    elif case == "absolute link":
        # inside the folder, but the copy's link would still lead to the earlier run's file
        (folder / "run" / "base" / "abs").symlink_to(folder / "run" / "base" / "glob.1")
    elif case == "not a run":
        (folder / "request.json").write_text("{}\n")
    attempt = _continuing(provider, "true", EarlierInput(earlier.folder, PurePosixPath(path)))

    try:
        with pytest.raises(error, match=message):
            provider.start(attempt)
    finally:
        if case == "goes on":
            (folder / GATE).touch()
    assert not _folder(RunRef("server", attempt.folder)).exists()


def test_an_earlier_run_removed_after_the_send_fails_the_run_at_its_start(
    provider: PlainProvider,
) -> None:
    """The copy fails, with its reason in the log, and the command never starts."""
    earlier = _earlier_run(provider)
    attempt = _continuing(
        provider, ": > started", EarlierInput(earlier.folder, PurePosixPath("base"))
    )
    provider.send(attempt)
    shutil.rmtree(_folder(earlier))

    ref = provider.launch(attempt)

    state = _wait_for_state(provider, ref, ExecutionState.failed)
    assert state.reason == "An input from an earlier run couldn't be copied: see the log."
    log = (_folder(ref) / "run" / "log").read_text(encoding="utf-8")
    assert "The earlier run run-1 is no longer on the machine." in log
    assert not (_folder(ref) / "run" / "started").exists()


def test_an_earlier_run_removed_during_the_copy_fails_the_run(
    provider: PlainProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """``cp`` can list a folder just emptied, and succeed: the command never starts on that."""
    earlier = _earlier_run(provider)
    copying, removed = tmp_path / "copying", tmp_path / "removed"
    # it copies nothing, and says that it succeeded
    on_path(
        "cp",
        f": > {shlex.quote(str(copying))}\n"
        f"while [ ! -e {shlex.quote(str(removed))} ]; do sleep 0.02; done\n",
    )
    ref = provider.start(
        _continuing(provider, ": > started", EarlierInput(earlier.folder, PurePosixPath("base")))
    )
    try:
        _wait_for_file(copying)
        provider.remove(earlier)
    finally:
        removed.touch()

    state = _wait_for_state(provider, ref, ExecutionState.failed, ExecutionState.completed)

    assert state.reason == "An input from an earlier run couldn't be copied: see the log."
    log = (_folder(ref) / "run" / "log").read_text(encoding="utf-8")
    assert "The earlier run run-1 was removed during the copy." in log
    assert not (_folder(ref) / "run" / "started").exists()


def test_a_copy_that_fails_fails_the_run(
    provider: PlainProvider, on_path: Callable[[str, str], None]
) -> None:
    """The earlier run is still there, and ``cp`` stops, such as on a full disk."""
    earlier = _earlier_run(provider)
    on_path("cp", "echo 'cp: No space left on device' >&2\nexit 1\n")
    ref = provider.start(
        _continuing(provider, ": > started", EarlierInput(earlier.folder, PurePosixPath("base")))
    )

    state = _wait_for_state(provider, ref, ExecutionState.failed, ExecutionState.completed)

    assert state.reason == "An input from an earlier run couldn't be copied: see the log."
    log = (_folder(ref) / "run" / "log").read_text(encoding="utf-8")
    assert "cp: No space left on device" in log
    assert not (_folder(ref) / "run" / "started").exists()


def test_a_cancel_during_the_copy_ends_it_and_the_command_never_starts(
    provider: PlainProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy runs as the command does, so that a cancel reaches it: the run is canceled."""
    earlier = _earlier_run(provider)
    real = shutil.which("cp")
    assert real is not None
    gates = tmp_path / "gates"
    gates.mkdir()
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "cp").write_text(
        "#!/bin/sh\n"
        f": > {shlex.quote(str(gates / 'copying'))}\n"
        f"while [ ! -e {shlex.quote(str(gates / 'release'))} ]; do sleep 0.02; done\n"
        f'exec {shlex.quote(real)} "$@"\n'
    )
    (fake / "cp").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake}{os.pathsep}{os.environ['PATH']}")
    attempt = _continuing(
        provider, ": > started", EarlierInput(earlier.folder, PurePosixPath("base"))
    )
    ref = provider.start(attempt)
    try:
        _wait_for_file(gates / "copying")

        provider.cancel(ref)

        state = _wait_for_state(provider, ref, ExecutionState.canceled)
    finally:
        (gates / "release").touch()
    # run.sh's own end, not the cancel's KILL after its grace
    assert state.exit_code == EXIT_CANCELED_BEFORE_START
    assert not (_folder(ref) / "run" / "started").exists()


def test_a_cancel_that_found_no_pid_stops_the_copies_before_they_start(
    provider: PlainProvider,
) -> None:
    """A cancel before ``run.sh`` wrote its ``pid`` leaves ``cancel_requested`` alone: no copy."""
    earlier = _earlier_run(provider)
    attempt = _continuing(
        provider, ": > started", EarlierInput(earlier.folder, PurePosixPath("base"))
    )
    provider.send(attempt)
    (_folder(RunRef("server", attempt.folder)) / "cancel_requested").touch()

    ref = provider.launch(attempt)

    state = _wait_for_state(provider, ref, ExecutionState.canceled)
    assert state.exit_code == EXIT_CANCELED_BEFORE_START
    assert not (_folder(ref) / "earlier").exists()
    assert not (_folder(ref) / "run" / "started").exists()
