"""The runs of the contract tests: the fake solver of ``examples/``, on any provider."""

from __future__ import annotations

import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from composeui_hpc.runner.model import (
    Attempt,
    Command,
    ExecutionState,
    LocalPath,
    RunRef,
    RunRequest,
    RunState,
)
from composeui_hpc.runner.runfolder import FolderState

if TYPE_CHECKING:
    from composeui_hpc.runner.providers import Provider

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
OBSERVED_AT = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
DEADLINE_S = 30
GATE = "release"  # the file in the run folder that lets a held solver end


def make_attempt(
    provider: Provider, *solver_args: str, run_id: str = "run-1", environment: str = "dev"
) -> Attempt:
    """Return the first attempt of a run of the fake solver, in the provider's workspace."""
    request = RunRequest(
        machine="server",
        environment=environment,
        command=Command(sys.executable, (str(SOLVER), *solver_args)),
        input_folder=LocalPath("/home/user/case"),
    )
    return Attempt(
        run_id=run_id, number=1, request=request, folder=provider.machine.workspace / run_id
    )


def start(provider: Provider, *solver_args: str, run_id: str = "run-1") -> RunRef:
    """Start the fake solver."""
    return provider.start(make_attempt(provider, *solver_args, run_id=run_id))


def folder_of(ref: RunRef) -> Path:
    """Return the run folder as a path of this computer."""
    return Path(ref.folder.as_posix())  # the fake machine shares this file system


def booked(ref: RunRef) -> Optional[str]:
    """Return the cores that the run's booking wrote for ``run.sh``: none on a cluster."""
    cores = folder_of(ref) / "cores"
    return cores.read_text().strip() if cores.exists() else None


def wait_for_state(provider: Provider, ref: RunRef, *wanted: ExecutionState) -> RunState:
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


def ended_run(provider: Provider) -> RunRef:
    """Start a run, and return once it has completed."""
    ref = start(provider)
    wait_for_state(provider, ref, ExecutionState.completed)
    return ref
