"""The provider on a real SLURM: what the fake one of ``composeui_hpc.testing`` only plays.

``sbatch`` reads the options of ``run.sh``, ``slurmd`` signals the processes, and ``squeue`` and
``sacct`` say how a job ended. The contract tests cover the rest with the fake SLURM.
"""

from __future__ import annotations

import shutil
import sys
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import attrs
import pytest

from composeui_hpc.runner.check import CheckFailed, CheckStep, CheckSucceeded, check_machine
from composeui_hpc.runner.model import (
    Attempt,
    Command,
    Environment,
    ExecutionState,
    LocalPath,
    Machine,
    Resources,
    RunRef,
    RunRequest,
    RunState,
    Slurm,
)
from composeui_hpc.runner.providers import ProviderError, SlurmProvider
from composeui_hpc.runner.transfers import build_file_list
from composeui_hpc.runner.transport import SSHTransport
from tests.images import docker
from tests.slurm.conftest import HOST

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = [
    pytest.mark.slurm,
    pytest.mark.skipif(sys.platform == "win32", reason="the tests' ssh is a shell script"),
]

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
DEADLINE_S = 60
GATE = "release"  # the file in the run folder that lets a held solver end
_HELD = ("--wait-for", f"../{GATE}")
_ENDED = tuple(state for state in ExecutionState if state.ended)
# it writes "saved" for each TERM, takes a second to save, then ends with 0
_SAVES = "trap 'echo saved; sleep 1; exit 0' TERM; echo ready; while :; do sleep 0.1; done"


def _sh(provider: SlurmProvider, script: str, *args: str) -> str:
    """Run ``script`` on the login node, and return its output."""
    completed = provider.transport.run(["sh", "-c", script, "sh", *args], timeout=DEADLINE_S)
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    return completed.stdout.decode()


@pytest.fixture
def provider(cluster: str, tmp_path: Path) -> Iterator[SlurmProvider]:
    """Return a provider of the cluster, with a workspace of the test's own; end its jobs after."""
    del cluster
    root = PurePosixPath("/home/user/tests") / uuid.uuid4().hex
    machine = Machine(
        name="cluster",
        kind=Slurm(address=HOST, partition="main", account="project"),
        workspace=root / "workspace",
        tmpdir=root / "node" / "tmp",
        environments=(Environment(name="dev", path=PurePosixPath("/usr")),),
    )
    case = tmp_path / "case"
    case.mkdir()
    shutil.copy(SOLVER, case / "solver.py")
    slurm = SlurmProvider(machine, SSHTransport(HOST), computer="laptop", cancel_grace=5)
    try:
        yield slurm
    finally:
        _sh(slurm, "scancel -u user; while squeue -h | grep -q .; do sleep 0.2; done")


def _start(
    provider: SlurmProvider,
    case: Path,
    command: Command,
    resources: Resources = Resources(),  # noqa: B008 (frozen)
) -> RunRef:
    request = RunRequest(
        machine="cluster",
        environment="dev",
        command=command,
        input_folder=LocalPath("/home/user/case"),
        resources=resources,
    )
    folder = provider.machine.workspace / "run-1"
    attempt = Attempt(run_id="run-1", number=1, request=request, folder=folder)
    return provider.start(attempt, inputs=build_file_list(case))


def _solver(*args: str) -> Command:
    return Command("python3", ("../inputs/solver.py", *args))


def _wait(provider: SlurmProvider, ref: RunRef, *wanted: ExecutionState) -> RunState:
    deadline = time.monotonic() + DEADLINE_S
    while True:
        state = provider.states([ref]).get(ref)
        if state is not None and state.execution in wanted:
            return state
        if time.monotonic() > deadline:
            files = _sh(provider, 'cd "$1"; ls; tail -n 20 slurm.log exit_code', str(ref.folder))
            msg = f"{ref.folder} never reached {wanted}; last seen: {state}\n{files}"
            raise AssertionError(msg)
        time.sleep(0.2)


def _wait_for_log(provider: SlurmProvider, ref: RunRef, text: str) -> str:
    deadline = time.monotonic() + DEADLINE_S
    while True:
        log = _sh(provider, 'cat -- "$1/run/log" 2>/dev/null || true', str(ref.folder))
        if text in log:
            return log
        if time.monotonic() > deadline:
            msg = f"{text!r} never reached the log of {ref.folder}: {log}"
            raise AssertionError(msg)
        time.sleep(0.2)


@pytest.mark.parametrize(("code", "execution"), [(0, "completed"), (3, "failed")])
def test_a_run_gets_what_it_asks_for_and_ends_with_its_code(
    provider: SlurmProvider, tmp_path: Path, code: int, execution: str
) -> None:
    """SLURM reads each option of ``run.sh``, and the node makes the temporary folder."""
    ref = _start(
        provider,
        tmp_path / "case",
        _solver("--exit-code", str(code), *_HELD),
        Resources(ranks=2, memory_mb=50, time_limit_s=600),
    )
    _wait_for_log(provider, ref, "waiting for")

    job = _sh(provider, 'squeue -h -n chpc-run-1 -o "%P %a %C %m %l %D"').split()
    _sh(provider, '[ -d "$1" ] && touch "$2"', str(provider.machine.tmpdir), f"{ref.folder}/{GATE}")
    state = _wait(provider, ref, *_ENDED)

    assert job == ["main", "project", "2", "50M", "15:00", "1"]
    assert (state.execution.value, state.exit_code) == (execution, code)


def test_a_cancel_gives_the_command_one_term_and_the_time_to_save(
    provider: SlurmProvider, tmp_path: Path
) -> None:
    """The cancel goes to ``run.sh`` alone: a TERM to the whole job would come twice."""
    ref = _start(provider, tmp_path / "case", Command("sh", ("-c", _SAVES)))
    _wait_for_log(provider, ref, "ready")

    provider.cancel(ref)

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)
    assert _wait_for_log(provider, ref, "saved").count("saved") == 1


def test_a_cancel_ends_a_run_that_slurm_suspended(
    provider: SlurmProvider, cluster: str, tmp_path: Path
) -> None:
    """SLURM refuses the signal of a cancel to such a job: it ends the job itself."""
    ref = _start(provider, tmp_path / "case", _solver(*_HELD))
    _wait_for_log(provider, ref, "waiting for")
    job = _sh(provider, "squeue -h -o %i -n chpc-run-1").strip()
    docker("exec", cluster, "scontrol", "suspend", job)
    assert _sh(provider, "squeue -h -o %T -n chpc-run-1").strip() == "SUSPENDED"

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    assert _sh(provider, "pgrep -f '[s]olver.py' || true") == ""


def test_a_cancel_kills_a_command_that_ignores_term(
    provider: SlurmProvider, tmp_path: Path
) -> None:
    """After the grace, SLURM kills the job, and no process of the run is left."""
    ref = _start(provider, tmp_path / "case", _solver("--ignore-term", *_HELD))
    _wait_for_log(provider, ref, "waiting for")

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    assert _sh(provider, "pgrep -f '[s]olver.py' || true") == ""


def test_a_command_that_ended_before_the_kill_keeps_its_end(
    provider: SlurmProvider, tmp_path: Path
) -> None:
    """SLURM kills the job while ``watch.py`` ends what the command left."""
    leaves = "(trap '' TERM; echo ready; while :; do sleep 0.1; done) & sleep 1; exit 0"
    ref = _start(provider, tmp_path / "case", Command("sh", ("-c", leaves)))
    _wait_for_log(provider, ref, "ready")
    _sh(provider, 'until [ -e "$1/command_ended" ]; do sleep 0.1; done', str(ref.folder))

    provider.cancel_grace = 1  # shorter than the time that what is left has
    provider.cancel(ref)

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)


def test_a_run_waits_in_the_queue_with_slurm_s_reason_and_leaves_it_when_canceled(
    provider: SlurmProvider, tmp_path: Path
) -> None:
    """The run of another user's place in the queue: its command never starts."""
    _sh(provider, "sbatch --exclusive --nodes=2 --wrap 'sleep 600'")
    ref = _start(provider, tmp_path / "case", _solver())

    state = _wait(provider, ref, ExecutionState.pending)
    deadline = time.monotonic() + DEADLINE_S
    while state.reason is None:  # SLURM looks for a reason a moment after the submission
        assert time.monotonic() < deadline, f"SLURM gave no reason; last seen: {state}"
        time.sleep(0.5)
        state = _wait(provider, ref, ExecutionState.pending)
    provider.cancel(ref)

    assert "SLURM: " in state.reason
    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    assert "chpc-run-1" not in _sh(provider, "squeue -h -o %j")


def test_the_run_s_own_time_limit_comes_before_slurm_s(
    provider: SlurmProvider, tmp_path: Path
) -> None:
    """``watch.py`` ends the command, with the time to save."""
    limits = Resources(time_limit_s=2)
    ref = _start(provider, tmp_path / "case", Command("sh", ("-c", _SAVES)), limits)

    state = _wait(provider, ref, *_ENDED)

    assert state.execution is ExecutionState.timeout
    assert _wait_for_log(provider, ref, "saved").count("saved") == 1


def test_a_run_canceled_in_slurm_is_canceled(provider: SlurmProvider, tmp_path: Path) -> None:
    """The user's own ``scancel`` in a terminal: ``sacct`` or ``squeue`` says who ended it."""
    ref = _start(provider, tmp_path / "case", _solver(*_HELD))
    _wait_for_log(provider, ref, "waiting for")

    _sh(provider, "scancel -n chpc-run-1")

    assert _wait(provider, ref, *_ENDED).execution is ExecutionState.canceled


def test_a_run_that_slurm_ends_at_its_own_limit_is_timeout(
    cluster: str, provider: SlurmProvider, tmp_path: Path
) -> None:
    """Such as a limit that the administrator shortened: a job lasts a minute at least."""
    ref = _start(provider, tmp_path / "case", _solver(*_HELD))
    _wait_for_log(provider, ref, "waiting for")
    job = _sh(provider, "squeue -h -n chpc-run-1 -o %i").strip()

    docker("exec", cluster, "scontrol", "update", f"JobId={job}", "EndTime=now")

    assert _wait(provider, ref, *_ENDED).execution is ExecutionState.timeout


def test_a_run_killed_without_a_word_ends_with_what_slurm_says(
    cluster: str, provider: SlurmProvider, tmp_path: Path
) -> None:
    """Every process of the run is killed at once, as when a node fails: SLURM alone knows its end.

    What a compute node writes can come late, so the end shows 90 s after the job has left the
    queue: the test moves this time back.
    """
    ref = _start(provider, tmp_path / "case", _solver(*_HELD))
    _wait_for_log(provider, ref, "waiting for")

    docker("exec", cluster, "pkill", "-KILL", "-f", r"slurm_script|watch\.py|solver\.py")
    left = 'while squeue -h -n chpc-run-1 | grep -q .; do sleep 0.2; done; touch -d -3min "$1"'
    _sh(provider, left, f"{ref.folder}/left_queue")

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.failed, None)


def test_a_run_that_slurm_refuses_says_why(provider: SlurmProvider, tmp_path: Path) -> None:
    """The words of ``sbatch`` reach the user, and the run can be launched again."""
    wrong = attrs.evolve(provider.cluster, partition="nope")
    refused = SlurmProvider(
        attrs.evolve(provider.machine, kind=wrong), provider.transport, computer="laptop"
    )

    with pytest.raises(ProviderError, match="invalid partition"):
        _start(refused, tmp_path / "case", _solver())

    ref = RunRef("cluster", provider.machine.workspace / "run-1")
    state = provider.states([ref])[ref]
    assert state.execution is ExecutionState.waiting_for_cores
    assert "partition" in (state.reason or "")


def test_test_connection_tries_the_machine_s_partition_and_counts_its_cores(
    cluster: str, provider: SlurmProvider
) -> None:
    """A partition that doesn't exist fails there, with the names of the cluster's own.

    The version is read: the launch refuses nothing without it.
    """
    good = {result.step: result for result in check_machine(provider.machine)}
    wrong = attrs.evolve(provider.machine, kind=Slurm(address=HOST, partition="nope"))
    *_, bad = check_machine(wrong)

    scheduler = good[CheckStep.scheduler]
    assert isinstance(scheduler, CheckSucceeded)
    version = scheduler.found
    assert version is not None
    assert version in docker("exec", cluster, "sbatch", "--version")
    assert "2" in good[CheckStep.cores].message
    assert isinstance(good[CheckStep.ready], CheckSucceeded)
    assert isinstance(bad, CheckFailed)
    assert bad.step is CheckStep.scheduler
    assert any("main" in line.text for line in bad.help)
    assert provider.cores() == 2
