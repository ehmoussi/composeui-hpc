"""The provider contract: start, follow, states, cancel and finding a run again, on each provider.

Each test runs the fake solver of ``examples/`` for real, detached, on the local machine and
over the fake ``ssh``.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest

from composeui_hpc.runner.model import (
    Attempt,
    Command,
    Environment,
    ExecutionState,
    LocalPath,
    Machine,
    MachineKind,
    RunRef,
    RunRequest,
    RunState,
)
from composeui_hpc.runner.providers import PlainProvider, ProviderError, RequestRefusedError
from composeui_hpc.runner.runfolder import RequestFile, create_run_folder, run_script
from composeui_hpc.runner.serialization import from_versioned_json, to_json
from composeui_hpc.runner.transport import LocalTransport, SshTransport
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator

    from composeui_hpc.runner.transport import Transport

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="run.sh needs setsid, GNU tail and timeout, and /proc"
)

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
OBSERVED_AT = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
DEADLINE_S = 30
GATE = "release"  # the file in the run folder that lets a held solver end


def _transport(machine: Machine) -> Transport:
    return SshTransport(machine.address) if machine.address is not None else LocalTransport()


@pytest.fixture(params=["local", "ssh"])
def provider(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[PlainProvider]:
    """Return a provider of each kind; kill the session of each run it started, after the test."""
    if request.param == "ssh":
        root = request.getfixturevalue("fake_ssh")
        assert isinstance(root, Path)
        kind, address = MachineKind.ssh, "server"
    else:
        root, kind, address = tmp_path / "machine", MachineKind.local, None
        root.mkdir()
    workspace = root / "workspace"
    workspace.mkdir()
    machine = Machine(
        name="server",
        kind=kind,
        address=address,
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


def _make_folder(provider: PlainProvider) -> RunRef:
    """Make a run folder as ``start`` does, without starting ``run.sh``."""
    attempt = _attempt(provider)
    request_file = RequestFile(attempt=attempt, computer="laptop")
    script = run_script(request_file, provider.machine.environments[0], provider.machine.tmpdir)
    create_run_folder(provider.transport, request_file, script, timeout=DEADLINE_S)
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


def _wait_for_log(ref: RunRef, text: str) -> None:
    log = _folder(ref) / "run" / "log"
    deadline = time.monotonic() + DEADLINE_S
    while not (log.exists() and text in log.read_text(encoding="utf-8")):
        if time.monotonic() > deadline:
            msg = f"{text!r} never reached the log of {ref.folder}"
            raise AssertionError(msg)
        time.sleep(0.02)


def _wait_for_state(provider: PlainProvider, ref: RunRef, *wanted: ExecutionState) -> RunState:
    deadline = time.monotonic() + DEADLINE_S
    while True:
        state = provider.states([ref]).get(ref)
        if state is not None and state.execution in wanted:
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
        ref: RunState(ExecutionState.completed, OBSERVED_AT, native="ended", exit_code=0)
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


def test_a_refused_request_makes_no_run_folder(provider: PlainProvider) -> None:
    """``start`` checks the request before anything reaches the machine."""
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
        provider.start(attempt)

    assert not _folder(RunRef("server", attempt.folder)).exists()


def test_a_run_that_doesn_t_start_is_reported(
    provider: PlainProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a working ``setsid``, ``run.sh`` never writes its pid: ``start`` says so."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "setsid").write_text("#!/bin/sh\nexit 1\n")
    (tools / "setsid").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    provider.timeout = 1

    with pytest.raises(ProviderError, match="setsid"):
        _start(provider)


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
from composeui_hpc.runner.model import Attempt, Machine
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.serialization import from_json
from composeui_hpc.runner.transport import LocalTransport, SshTransport

machine = from_json(sys.argv[1], Machine)
attempt = from_json(sys.argv[2], Attempt)
transport = SshTransport(machine.address) if machine.address else LocalTransport()
PlainProvider(machine, transport).start(attempt)
print("started", flush=True)
sys.stdin.read()  # the app stays open until the test kills it
"""


def test_a_second_provider_finds_the_run_from_its_folder_alone(provider: PlainProvider) -> None:
    """Another app, on another computer, follows and cancels a run from its machine and folder."""
    _start_held(provider)
    other = PlainProvider(provider.machine, _transport(provider.machine), computer="desktop")
    ref = RunRef("server", provider.machine.workspace / "run-1")

    assert other.states([ref])[ref].execution is ExecutionState.running
    log = _folder(ref) / "run" / "log"
    offset = log.stat().st_size
    stream = subprocess.Popen(other.follow_log(ref, offset), stdout=subprocess.PIPE)  # noqa: S603 (the provider's argv)
    try:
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
            reason="The run folder no longer exists: it was removed, or retrieved elsewhere.",
        ),
        good: RunState(ExecutionState.completed, OBSERVED_AT, native="ended", exit_code=0),
    }
    assert "x y" in caplog.text


_BOOT_ID = "/proc/sys/kernel/random/boot_id"
_NO_PROCESS = "99999999"  # past the largest pid Linux gives, 2**22


@pytest.mark.parametrize(
    ("files", "execution", "exit_code"),
    [
        ({"exit_code": "0", "cancel_requested": ""}, ExecutionState.completed, 0),
        ({"exit_code": "124", "cancel_requested": ""}, ExecutionState.timeout, 124),
        ({"exit_code": "143", "cancel_requested": ""}, ExecutionState.canceled, 143),
        ({"exit_code": "137"}, ExecutionState.failed, 137),
        ({"exit_code": "90"}, ExecutionState.failed, 90),
        ({"pid": _NO_PROCESS, "cancel_requested": ""}, ExecutionState.canceled, None),
    ],
    ids=[
        "the exit code wins over a cancel",
        "time limit",
        "canceled",
        "killed",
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
        ref: RunState(ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=exit_code)
    }
    assert not _session_alive(ref)
    assert not (_folder(ref) / "run" / "result.json").exists()


def test_a_cancel_during_a_blocking_setup_line_ends_canceled(provider: PlainProvider) -> None:
    """``run.sh`` can't run its trap before ``KILL``: the cancel marks the run itself."""
    ref = provider.start(_attempt(provider, environment="slow setup"))
    _wait_for_file(_folder(ref) / "in_setup")

    provider.cancel(ref)

    assert provider.states([ref])[ref] == RunState(
        ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=137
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
    subprocess.run(["sh", str(_folder(ref) / "run.sh")], check=False, timeout=DEADLINE_S)  # noqa: S603, S607

    assert provider.states([ref])[ref] == RunState(
        ExecutionState.canceled, OBSERVED_AT, native="ended", exit_code=143
    )
    assert not (_folder(ref) / "run" / "log").read_text()
    assert not (_folder(ref) / "run" / "result.json").exists()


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
