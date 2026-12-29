"""End to end on a real ``sshd``: what only a real machine shows, the caps first.

Each test sends the fake solver as an input, runs it detached through the system's OpenSSH,
and reads the run folder on the machine. The provider contract tests cover the rest with the
fake ``ssh``.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional

import attrs
import pytest

from composeui_hpc.runner.model import (
    SSH,
    Attempt,
    Command,
    EarlierInput,
    Environment,
    ExecutionState,
    LocalPath,
    Machine,
    MemoryCap,
    Resources,
    RunRef,
    RunRequest,
    RunState,
)
from composeui_hpc.runner.providers import PlainProvider, RunTakenOverError, WaitingForCoresError
from composeui_hpc.runner.providers.shared import machine_cores
from composeui_hpc.runner.runfolder import MEMORY_PROBE, NO_MEMORY_LIMIT, earlier_path
from composeui_hpc.runner.transfers import build_file_list, list_results
from composeui_hpc.runner.transport import SSHTransport
from tests.images import skip
from tests.sshd.conftest import HOST, unique_folder

if TYPE_CHECKING:
    from collections.abc import Iterator

    from composeui_hpc.runner.transport import Completed

pytestmark = [
    pytest.mark.sshd,
    pytest.mark.skipif(sys.platform == "win32", reason="the tests' ssh is a shell script"),
]

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
DEADLINE_S = 60
GATE = "release"  # the file in the run folder that lets a held solver end
_ENDED = (
    ExecutionState.completed,
    ExecutionState.failed,
    ExecutionState.canceled,
    ExecutionState.timeout,
)


def _sh(transport: SSHTransport, script: str, *args: str) -> str:
    """Run ``script`` on the machine, and return its output."""
    completed = transport.run(["sh", "-c", script, "sh", *args], timeout=DEADLINE_S)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    return completed.stdout.decode()


@pytest.fixture
def provider(real_ssh: None, tmp_path: Path) -> Iterator[PlainProvider]:
    """Return a provider of the machine, with a workspace of the test's own and two cores.

    Kill the session of each run it started, then remove its folders, after the test.
    """
    del real_ssh
    transport = SSHTransport(HOST)
    home = PurePosixPath(_sh(transport, 'printf %s "$HOME"'))
    root = unique_folder(home)
    _sh(transport, 'mkdir -p -- "$1/workspace" "$1/tmp"', str(root))
    affinity = _sh(transport, "python3 -c 'import os; print(*sorted(os.sched_getaffinity(0)))'")
    cores = tuple(int(core) for core in affinity.split())[-2:]
    machine = Machine(
        name="server",
        kind=SSH(address=HOST, cores=cores),
        workspace=root / "workspace",
        tmpdir=root / "tmp",
        environments=(Environment(name="dev", path=PurePosixPath("/usr")),),
    )
    case = tmp_path / "case"
    case.mkdir()
    shutil.copy(SOLVER, case / "solver.py")
    try:
        yield PlainProvider(machine, transport, computer="laptop", cancel_grace=1)
    finally:
        _sh(
            transport,
            'for p in "$1"/workspace/*/pid; do [ -e "$p" ] && pkill -KILL -s "$(cat "$p")"; done;'
            ' rm -rf -- "$1"',
            str(root),
        )


def _attempt(
    provider: PlainProvider, command: Command, resources: Resources, run_id: str = "run-1"
) -> Attempt:
    request = RunRequest(
        machine="server",
        environment="dev",
        command=command,
        input_folder=LocalPath("/home/user/case"),
        resources=resources,
    )
    return Attempt(
        run_id=run_id, number=1, request=request, folder=provider.machine.workspace / run_id
    )


def _solver(*args: str) -> Command:
    return Command("python3", ("../inputs/solver.py", *args))


def _start(provider: PlainProvider, attempt: Attempt, case: Path) -> RunRef:
    """Send the case and start the run; wait for the cores another test holds, if any."""
    ref = _started(lambda: provider.start(attempt, inputs=build_file_list(case)))
    deadline = time.monotonic() + DEADLINE_S
    while ref is None:
        if time.monotonic() > deadline:
            msg = f"{attempt.folder} never got its cores"
            raise AssertionError(msg)
        time.sleep(0.2)
        ref = _started(lambda: provider.launch(attempt))
    return ref


def _started(start: Callable[[], RunRef]) -> Optional[RunRef]:
    """Return the run that ``start`` started, or ``None`` when it waits for its cores."""
    try:
        return start()
    except WaitingForCoresError:
        return None


def _wait_for_state(provider: PlainProvider, ref: RunRef, *wanted: ExecutionState) -> RunState:
    deadline = time.monotonic() + DEADLINE_S
    while True:
        state = provider.states([ref]).get(ref)
        if state is not None and state.execution in wanted:
            return state
        if time.monotonic() > deadline:
            msg = f"{ref.folder} never reached {wanted}; last seen: {state}"
            raise AssertionError(msg)
        time.sleep(0.2)


def _log(provider: PlainProvider, ref: RunRef) -> str:
    assert isinstance(provider.transport, SSHTransport)
    return _sh(provider.transport, 'cat -- "$1/run/log"', str(ref.folder))


def _wait_for_log(provider: PlainProvider, ref: RunRef, text: str) -> None:
    """Wait for ``text``, and first for the log: ``run.sh`` can make it after ``start`` returns."""
    assert isinstance(provider.transport, SSHTransport)
    deadline = time.monotonic() + DEADLINE_S
    read = '[ ! -e "$1/run/log" ] || cat -- "$1/run/log"'
    while text not in (log := _sh(provider.transport, read, str(ref.folder))):
        if time.monotonic() > deadline:
            state = provider.states([ref]).get(ref)
            msg = f"{text!r} never reached the log of {ref.folder}: {log!r}; last seen: {state}"
            raise AssertionError(msg)
        time.sleep(0.2)


def _core_list(provider: PlainProvider) -> tuple[int, ...]:
    cores = machine_cores(provider.machine)
    assert isinstance(cores, tuple)  # the fixture's machine has a core list
    return cores


def _cores(provider: PlainProvider) -> str:
    return ",".join(map(str, _core_list(provider)))


@pytest.mark.parametrize(("code", "execution"), [(0, "completed"), (3, "failed")])
def test_a_run_ends_with_its_code_and_its_results_come_back(
    provider: PlainProvider, tmp_path: Path, code: int, execution: str
) -> None:
    """The run folder, the run's end and the results go through the system's OpenSSH.

    That the run is detached from the connection is the contract tests': ``setsid`` there.
    """
    attempt = _attempt(
        provider,
        _solver("--steps", "3", "--step-time", "0.3", "--exit-code", str(code)),
        Resources(),
    )
    ref = _start(provider, attempt, tmp_path / "case")

    state = _wait_for_state(provider, ref, *_ENDED)

    assert (state.execution.value, state.exit_code) == (execution, code)
    files = list_results(provider.transport, ref.folder, timeout=DEADLINE_S)
    destination = tmp_path / "results"
    destination.mkdir()
    provider.retrieve(ref, files, destination)
    assert (destination / "result.json").read_text() == '{"steps": 3, "threads": "1"}\n'
    assert f"done, exit code {code}" in (destination / "log").read_text(encoding="utf-8")


def test_the_threads_run_on_the_booked_cores(provider: PlainProvider, tmp_path: Path) -> None:
    """``taskset`` pins the run to its booked cores, and ``OMP_NUM_THREADS`` is its threads."""
    if len(_core_list(provider)) < 2:
        skip("the machine has fewer than two cores")
    ref = _start(provider, _attempt(provider, _solver(), Resources(threads=2)), tmp_path / "case")

    _wait_for_state(provider, ref, ExecutionState.completed)

    assert f"· 2 threads · 3 steps · cores {_cores(provider)}\n" in _log(provider, ref)


def test_each_mpi_rank_runs_on_the_run_s_cores(provider: PlainProvider, tmp_path: Path) -> None:
    """The ranks inherit the run's cores: the MPI library's own binding is off."""
    assert isinstance(provider.transport, SSHTransport)
    if len(_core_list(provider)) < 2:
        skip("the machine has fewer than two cores")
    if not _sh(provider.transport, "command -v mpirun || true").strip():
        skip("the machine has no mpirun")
    command = Command("mpirun", ("-np", "2", "python3", "../inputs/solver.py", "--steps", "1"))
    ref = _start(provider, _attempt(provider, command, Resources(ranks=2)), tmp_path / "case")

    _wait_for_state(provider, ref, ExecutionState.completed)

    lines = [line for line in _log(provider, ref).splitlines() if line.startswith("fake solver")]
    assert lines == [f"fake solver · 1 threads · 1 steps · cores {_cores(provider)}"] * 2


def test_a_run_past_its_time_limit_is_ended(provider: PlainProvider, tmp_path: Path) -> None:
    """``watch.py`` sends ``TERM``, and the run is ``timeout`` with exit code 124."""
    attempt = _attempt(provider, _solver("--wait-for", f"../{GATE}"), Resources(time_limit_s=1))
    ref = _start(provider, attempt, tmp_path / "case")

    state = _wait_for_state(provider, ref, *_ENDED)

    assert (state.execution, state.exit_code) == (ExecutionState.timeout, 124)


def _in_cgroup_v2(transport: SSHTransport) -> bool:
    """Return whether the machine is in cgroup v2, where an account can cap its runs."""
    controllers = "/sys/fs/cgroup/cgroup.controllers"
    return transport.run(["test", "-e", controllers], timeout=DEADLINE_S).returncode == 0


def _try_the_memory_cap(transport: SSHTransport) -> Completed:
    """Run the check of the memory limit under ``systemd-run --user``, as ``run.sh`` does."""
    scope = ["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryMax=64M"]
    return transport.run(
        [*scope, "-p", "MemorySwapMax=0", "--", "sh", "-c", MEMORY_PROBE], timeout=DEADLINE_S
    )


def test_a_run_past_its_memory_cap_is_killed(provider: PlainProvider, tmp_path: Path) -> None:
    """``systemd-run``'s ``MemoryMax`` kills the run: exit code 137, without a cancel.

    The image runs systemd, so the cap must work there, unless Docker's computer is in cgroup
    v1. A machine of the tester's own, named by ``COMPOSEUI_HPC_SSHD_CONFIG``, may lack it too:
    the test skips there, and says why.
    """
    assert isinstance(provider.transport, SSHTransport)
    if not _in_cgroup_v2(provider.transport):
        skip("the machine is in cgroup v1: systemd-run --user caps no memory")
    probe = _try_the_memory_cap(provider.transport)
    if probe.returncode != 0:
        reason = f"systemd-run --user doesn't cap memory on the machine: {probe}"
        if os.environ.get("COMPOSEUI_HPC_SSHD_CONFIG", ""):
            skip(reason)
        raise AssertionError(reason)
    command = _solver("--memory", "512", "--wait-for", f"../{GATE}")
    attempt = _attempt(provider, command, Resources(memory_mb=64))
    ref = _start(provider, attempt, tmp_path / "case")

    state = _wait_for_state(provider, ref, *_ENDED)

    assert (state.execution, state.exit_code, state.memory_cap) == (
        ExecutionState.failed,
        137,
        MemoryCap.systemd,
    )


def test_the_memory_cap_leaves_the_command_s_arguments_as_they_are(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """From systemd 258, ``systemd-run`` replaces ``${x}`` and ``$$`` unless told not to."""
    assert isinstance(provider.transport, SSHTransport)
    if _try_the_memory_cap(provider.transport).returncode != 0:  # the test of the cap says why
        skip("systemd-run --user doesn't cap memory on the machine: the run goes without it")
    command = Command("sh", ("-c", 'x=kept; echo "[${x}] [$$]"'))
    # a run ID of its own: a run killed for its memory leaves its systemd unit, named after its ID
    attempt = _attempt(provider, command, Resources(memory_mb=64), run_id="run-arguments")
    ref = _start(provider, attempt, tmp_path / "case")

    state = _wait_for_state(provider, ref, ExecutionState.completed)

    assert state.memory_cap is MemoryCap.systemd
    assert re.search(r"^\[kept\] \[\d+\]$", _log(provider, ref), re.MULTILINE)


def test_a_run_with_a_memory_limit_is_uncapped_in_cgroup_v1(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """``systemd-run`` works there and limits nothing: the run goes past its limit, and says so."""
    assert isinstance(provider.transport, SSHTransport)
    if _in_cgroup_v2(provider.transport):
        skip("the machine is in cgroup v2, where systemd-run --user caps memory")
    probe = _try_the_memory_cap(provider.transport)
    if probe.returncode != NO_MEMORY_LIMIT:  # systemd-run fails: the run would be uncapped for that
        reason = f"systemd-run --user doesn't work on the machine, or caps root's runs: {probe}"
        if os.environ.get("COMPOSEUI_HPC_SSHD_CONFIG", ""):
            skip(reason)
        raise AssertionError(reason)
    attempt = _attempt(provider, _solver("--memory", "128"), Resources(memory_mb=64))
    ref = _start(provider, attempt, tmp_path / "case")

    state = _wait_for_state(provider, ref, *_ENDED)

    assert (state.execution, state.memory_cap) == (ExecutionState.completed, MemoryCap.uncapped)


def test_the_run_s_temporary_folder_is_the_machine_s(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """``TMPDIR`` is the machine's ``tmpdir``, where solvers write their scratch files."""
    command = Command("sh", ("-c", 'echo "tmpdir=$TMPDIR"'))
    ref = _start(provider, _attempt(provider, command, Resources()), tmp_path / "case")

    _wait_for_state(provider, ref, ExecutionState.completed)

    assert f"tmpdir={provider.machine.tmpdir}\n" in _log(provider, ref)


def test_a_second_app_cancels_a_run_once_it_took_it_over(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """Another app, on another connection, follows the run; its cancel needs the takeover."""
    attempt = _attempt(provider, _solver("--wait-for", f"../{GATE}"), Resources())
    ref = _start(provider, attempt, tmp_path / "case")
    _wait_for_log(provider, ref, "waiting for")
    other = PlainProvider(
        provider.machine, SSHTransport(HOST, compress=False), computer="desk", cancel_grace=1
    )

    assert other.states([ref])[ref].execution is ExecutionState.running
    with pytest.raises(RunTakenOverError, match="laptop"):
        other.cancel(ref)
    other.take_over(ref)
    other.cancel(ref)

    state = _wait_for_state(provider, ref, *_ENDED)
    assert (state.execution, state.exit_code) == (ExecutionState.canceled, 143)


def _second_app(provider: PlainProvider, computer: str, *, timeout: float = 30) -> PlainProvider:
    """Return another app's provider of the machine, on another connection."""
    return PlainProvider(
        provider.machine,
        SSHTransport(HOST, compress=False),
        computer=computer,
        timeout=timeout,
        cancel_grace=1,
    )


def test_a_second_app_takes_a_run_over_and_retrieves_it(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The case of ROADMAP §16; the first app then finds the remote copy gone."""
    attempt = _attempt(provider, _solver("--wait-for", f"../{GATE}"), Resources())
    ref = _start(provider, attempt, tmp_path / "case")
    _wait_for_log(provider, ref, "waiting for")
    desktop = _second_app(provider, "desktop")

    (found,) = desktop.stored_runs().runs
    assert (found.ref, found.holder) == (ref, "laptop")
    assert desktop.take_over(ref) == attempt
    assert isinstance(provider.transport, SSHTransport)
    _sh(provider.transport, 'touch -- "$1/$2"', str(ref.folder), GATE)
    assert _wait_for_state(desktop, ref, *_ENDED).execution is ExecutionState.completed
    files = list_results(desktop.transport, ref.folder, timeout=DEADLINE_S)
    laptop_study, desktop_study = tmp_path / "laptop", tmp_path / "desktop"
    laptop_study.mkdir()
    desktop_study.mkdir()
    with pytest.raises(RunTakenOverError, match="desktop"):
        provider.retrieve(ref, files, laptop_study)
    desktop.retrieve(ref, files, desktop_study)
    desktop.remove(ref)

    assert list(laptop_study.iterdir()) == []
    assert (desktop_study / "result.json").exists()
    assert provider.states([ref])[ref].reason == (
        "The remote copy no longer exists (perhaps retrieved from another computer)."
    )


class _CutError(Exception):
    """The app stopped a retrieval, as when it closes during one."""


def test_a_retrieval_cut_on_this_computer_frees_the_run_folder_s_lock(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The real sshd ends the remote tar and its flock with the session: no stale lock."""
    attempt = _attempt(provider, _solver(), Resources())
    ref = _start(provider, attempt, tmp_path / "case")
    _wait_for_state(provider, ref, *_ENDED)
    assert isinstance(provider.transport, SSHTransport)
    # bigger than the buffers on the way: the remote tar still writes when the cut comes
    _sh(provider.transport, 'head -c 50000000 /dev/zero > "$1/run/big.bin"', str(ref.folder))
    files = list_results(provider.transport, ref.folder, timeout=DEADLINE_S)
    destination = tmp_path / "results"
    destination.mkdir()

    def cut(_: int) -> None:
        raise _CutError

    with pytest.raises(_CutError):
        provider.retrieve(ref, files, destination, progress=cut)

    assert list(destination.iterdir()) == []
    # raises RunBusyError if the lock outlived the cut session
    _second_app(provider, "desktop", timeout=20).take_over(ref)


def test_a_run_continues_an_earlier_one_from_a_copy_of_its_files(provider: PlainProvider) -> None:
    """The machine's own ``cp``, ``find`` and ``realpath`` copy a folder with a link inside.

    The later run changes its copy: the earlier run's file stays as it was.
    """
    first = _attempt(
        provider,
        Command("sh", ("-c", "mkdir base && echo database > base/glob.1 && ln -s glob.1 base/l")),
        Resources(),
    )
    _wait_for_state(provider, _launched(provider, first), ExecutionState.completed)
    base = EarlierInput(first.folder, PurePosixPath("base"))
    second = _attempt(
        provider,
        Command(
            "sh", ("-c", "cat ../earlier/run-1/base/l; echo more >> ../earlier/run-1/base/glob.1")
        ),
        Resources(),
        run_id="run-2",
    )
    second = attrs.evolve(second, request=attrs.evolve(second.request, earlier_inputs=(base,)))

    ref = _launched(provider, second)

    assert _wait_for_state(provider, ref, *_ENDED).execution is ExecutionState.completed
    assert "database" in _log(provider, ref)
    assert isinstance(provider.transport, SSHTransport)
    copy = str(earlier_path(second, base))
    assert _sh(provider.transport, 'cat -- "$1/glob.1"; readlink -- "$1/l"', copy) == (
        "database\nmore\nglob.1\n"
    )
    assert _sh(provider.transport, 'cat -- "$1/run/base/glob.1"', str(first.folder)) == (
        "database\n"
    )


def test_an_input_that_the_machine_kept_reaches_the_next_run_without_a_send(
    provider: PlainProvider, tmp_path: Path
) -> None:
    """The server's own ``python3`` keeps it and copies it, and the next command reads it."""
    case = tmp_path / "study"
    case.mkdir()
    (case / "mesh.med").write_bytes(b"\x01" * (2 * 1024**2))
    inputs = build_file_list(case)
    command = Command("sha256sum", ("../inputs/mesh.med",))
    provider.send(_attempt(provider, command, Resources()), inputs)
    sent: list[int] = []
    second = _attempt(provider, command, Resources(), run_id="run-2")

    provider.send(second, inputs, sent.append)
    ref = _on_its_cores(provider, second)

    _wait_for_state(provider, ref, ExecutionState.completed)
    assert _log(provider, ref).startswith(
        hashlib.sha256((case / "mesh.med").read_bytes()).hexdigest()
    )
    # the tar stream that follows holds no file: its end alone, a few kB
    assert 2 * 1024**2 in sent
    assert max(sent) < 2 * 1024**2 + 100_000


def _launched(provider: PlainProvider, attempt: Attempt) -> RunRef:
    """Send and start a run without inputs; wait for the cores another test holds, if any."""
    provider.send(attempt)
    return _on_its_cores(provider, attempt)


def _on_its_cores(provider: PlainProvider, attempt: Attempt) -> RunRef:
    """Start a run already sent; wait for the cores another test holds, if any."""
    deadline = time.monotonic() + DEADLINE_S
    while True:
        ref = _started(lambda: provider.launch(attempt))
        if ref is not None:
            return ref
        if time.monotonic() > deadline:
            msg = f"{attempt.folder} never got its cores"
            raise AssertionError(msg)
        time.sleep(0.2)
