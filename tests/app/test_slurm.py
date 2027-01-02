"""An app whose runs go to a SLURM cluster: its records, its checks and its views follow the queue.

The fake SLURM runs behind the fake ``ssh``. The contract tests own what the provider does.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import attrs
import pytest

from composeui_hpc.app import LogReports, LogText, stream_log
from composeui_hpc.app.views.attempts import AttemptRow
from composeui_hpc.runner.model import Command, ExecutionState, Slurm, TransferState
from composeui_hpc.runner.reports import Progress
from composeui_hpc.testing import fake_slurm
from tests.app.runs import GATE, App, request, stop_apps

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from composeui_hpc.app import LogEvent, RunRecordTable
    from composeui_hpc.runner.model import Machine
    from composeui_hpc.testing import FakeSlurm

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the fake SLURM reads /proc")


@pytest.fixture
def slurm(tmp_path: Path) -> Iterator[FakeSlurm]:
    """Return the fake SLURM of the cluster."""
    with fake_slurm(tmp_path / "slurm") as slurm:
        yield slurm


@pytest.fixture
def cluster(
    records: RunRecordTable, slurm: FakeSlurm, machine: Machine, tmp_path: Path
) -> Iterator[App]:
    """Return an app whose machine is a cluster; stop its checks before SLURM goes."""
    del slurm  # requested to end after the app
    case = tmp_path / "study"
    case.mkdir()
    yield App(
        records,
        attrs.evolve(machine, kind=Slurm(address="login")),
        case=case,
        # the app's transport logs what it does: the provider of the cluster is made with it
        remote_log=lambda attempt: tmp_path / f"{attempt.run_id}.log",
    )
    stop_apps()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_run_waits_in_slurm_s_queue_then_its_results_come_back(
    cluster: App, slurm: FakeSlurm
) -> None:
    """The record is ``pending``, its attempt gives SLURM's reason, and the study gets its files."""
    slurm.hold("QOSMaxCpuPerUserLimit")

    run_id = cluster.run()
    state = cluster.wait_for(run_id, ExecutionState.pending)
    attempt = AttemptRow.of(cluster.records.get(run_id))
    slurm.go()

    assert state.reason == "SLURM: QOSMaxCpuPerUserLimit"
    reasons = [row.value for row in attempt.details if row.name == "Reason"]
    assert (attempt.execution, reasons) == ("Pending", [state.reason])
    cluster.wait_for(run_id, ExecutionState.completed)
    cluster.wait_for_transfer(run_id, TransferState.retrieved)
    assert cluster.case is not None
    assert (cluster.case / "results" / run_id / "result.json").exists()


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_the_reports_of_a_run_of_a_cluster_come_with_its_log(cluster: App) -> None:
    """The job's output is the run's log, as on a plain machine."""
    code = "from composeui_hpc.runner.worker import *; report_progress(1, 2); print('text')"
    started = attrs.evolve(request(), command=Command(sys.executable, ("-c", code)))
    run_id = cluster.outcome(cluster.jobs.run(started))
    assert isinstance(run_id, str)
    events: list[LogEvent] = []

    job = cluster.main_view.jobs.start(stream_log, cluster.jobs.log(run_id))
    job.progress.connect(events.append)

    assert cluster.outcome(job) is None
    # the text and the report can come in one piece of the log, or in two: in either order
    assert LogReports((Progress(1, 2),)) in events
    assert "".join(event.text for event in events if isinstance(event, LogText)) == "text\n"


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_run_that_slurm_refuses_says_why_until_it_is_submitted_again(
    cluster: App, slurm: FakeSlurm
) -> None:
    """The run holds no other one back, and each round of the checks submits it again."""
    slurm.refuse("Invalid qos specification")
    refused = cluster.run()

    def says_why() -> bool:
        state = cluster.records.get(refused).execution
        return state is not None and "Invalid qos" in (state.reason or "")

    cluster.wait(says_why)
    slurm.work()

    cluster.wait_for(refused, ExecutionState.completed)


@pytest.mark.parametrize("machine", ["ssh"], indirect=True)
def test_a_canceled_run_of_a_cluster_ends_without_a_failure(cluster: App) -> None:
    """Cancel reaches the job through SLURM; what the run wrote still comes back."""
    run_id = cluster.run("--wait-for", f"../{GATE}")
    cluster.wait_for(run_id, ExecutionState.running)

    cluster.outcome(cluster.jobs.cancel(run_id))

    cluster.wait_for(run_id, ExecutionState.canceled)
    cluster.wait_for_transfer(run_id, TransferState.retrieved)
