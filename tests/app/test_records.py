"""The run records keep each run before it is sent, and only the states that are news."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Callable

import pytest

from composeui_hpc.app import RunIdTakenError, holds_machine
from composeui_hpc.runner.model import (
    Attempt,
    Command,
    ConnectionState,
    ExecutionState,
    LocalPath,
    Run,
    RunRequest,
    RunState,
    TransferState,
)

if TYPE_CHECKING:
    from composeui_hpc.app import RunRecordTable

T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
# the same instant as `T0 + 1 h`, written in another zone, as a provider may read it
PARIS = timezone(timedelta(hours=1))


def _run(run_id: str, machine: str = "server") -> tuple[Run, Attempt]:
    request = RunRequest(
        machine=machine,
        environment="stable",
        command=Command("python3", ("solver.py", "case.json")),
        input_folder=LocalPath("/home/me/study/case"),
    )
    attempt = Attempt(
        run_id=run_id, number=1, request=request, folder=PurePosixPath("/work") / run_id
    )
    return Run(id=run_id, request=request, computer="my-laptop"), attempt


def _count_changes(records: RunRecordTable) -> list[None]:
    """Return a list that grows by one each time a write of ``records`` commits."""
    changes: list[None] = []
    records.changed.connect(lambda: changes.append(None))
    return changes


def test_a_run_is_recorded_waiting_to_send_and_read_again_after_a_restart(
    new_records: Callable[[], RunRecordTable],
) -> None:
    """The record is in its file before anything is sent; no execution state is known yet."""
    run, attempt = _run("20261210-090000-3f9a2c7e")
    new_records().add(run, attempt, T0)

    record = new_records().get(run.id)

    assert (record.run, record.attempt) == (run, attempt)
    assert record.transfer is TransferState.waiting_to_send
    assert record.connection is ConnectionState.connected
    assert record.execution is None


def test_a_run_id_recorded_already_is_refused_and_the_first_run_kept(
    records: RunRecordTable,
) -> None:
    """Two machines can draw the same ID: the second run is refused, so the app draws again."""
    run, attempt = _run("20261210-090000-3f9a2c7e", machine="server")
    records.add(run, attempt, T0)
    other, other_attempt = _run(run.id, machine="cluster")

    with pytest.raises(RunIdTakenError) as refused:
        records.add(other, other_attempt, T0)

    assert refused.value.run_id == run.id
    assert records.get(run.id).run == run


def test_an_observation_older_than_the_stored_one_is_dropped(records: RunRecordTable) -> None:
    """A check that started before a later one can answer after it: it changes nothing."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    later = RunState(ExecutionState.running, (T0 + timedelta(hours=1)).astimezone(PARIS))
    records.observe(run.id, later)

    records.observe(run.id, RunState(ExecutionState.waiting_for_cores, T0 + timedelta(minutes=59)))

    assert records.get(run.id).execution == later


def test_an_ended_execution_state_is_final(records: RunRecordTable) -> None:
    """A later observation never brings an ended run back, such as a ``pid`` reused."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    ended = RunState(ExecutionState.machine_stopped, T0, reason="the machine stopped")
    records.observe(run.id, ended)

    records.observe(run.id, RunState(ExecutionState.running, T0 + timedelta(hours=1)))

    assert records.get(run.id).execution == ended


def test_an_unchanged_state_is_not_written_again(records: RunRecordTable) -> None:
    """Each check reads every run; only a change is written, and refreshes the views."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    records.observe(run.id, RunState(ExecutionState.running, T0, native="running"))
    records.set_connection(run.id, ConnectionState.lost, T0)
    changes = _count_changes(records)

    records.observe(run.id, RunState(ExecutionState.running, T0 + timedelta(1), native="running"))
    records.set_connection(run.id, ConnectionState.lost, T0 + timedelta(1))
    records.set_transfer(run.id, TransferState.waiting_to_send, T0 + timedelta(1))

    assert changes == []
    assert records.get(run.id).execution == RunState(ExecutionState.running, T0, native="running")


def test_a_lost_connection_leaves_the_execution_state(records: RunRecordTable) -> None:
    """A dropped connection is a connection state, never a failed run."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    running = RunState(ExecutionState.running, T0)
    records.observe(run.id, running)

    records.set_connection(run.id, ConnectionState.lost, T0 + timedelta(minutes=5))
    records.set_transfer(run.id, TransferState.sent, T0 + timedelta(minutes=5))

    record = records.get(run.id)
    assert (record.connection, record.transfer, record.execution) == (
        ConnectionState.lost,
        TransferState.sent,
        running,
    )


def test_a_machine_s_checking_job_reads_its_runs_that_go_on(records: RunRecordTable) -> None:
    """Not a run never observed, an ended run, nor a run of another machine."""
    observed = {
        "a-not-observed": None,
        "b-waiting": ExecutionState.waiting_for_cores,
        "c-unknown": ExecutionState.unknown,
        "d-running": ExecutionState.running,
        "e-completed": ExecutionState.completed,
    }
    for run_id, execution in observed.items():
        run, attempt = _run(run_id)
        records.add(run, attempt, T0)
        if execution is not None:
            records.observe(run_id, RunState(execution, T0))
    other, other_attempt = _run("f-cluster", machine="cluster")
    records.add(other, other_attempt, T0)
    records.observe(other.id, RunState(ExecutionState.running, T0))

    records.set_transfer("e-completed", TransferState.retrieved, T0)
    other_ended, other_ended_attempt = _run("g-cluster", machine="cluster")
    records.add(other_ended, other_ended_attempt, T0)
    records.observe(other_ended.id, RunState(ExecutionState.completed, T0))
    records.set_transfer(other_ended.id, TransferState.retrieved, T0)

    found = records.unfinished("server")

    assert [record.run.id for record in found] == ["b-waiting", "c-unknown", "d-running"]
    assert found[0].ref.folder == PurePosixPath("/work/b-waiting")
    assert {record.ref.machine for record in found} == {"server"}
    # the ended runs, for their retrieval, and those retrieved, for "Remove all retrieved"
    assert [record.run.id for record in records.ended("server")] == ["e-completed"]
    assert records.retrieved("server") == ("e-completed",)


_HOLD = [
    # the send goes on, then the run, then its results wait on the machine
    (TransferState.waiting_to_send, None, True),
    (TransferState.sending, None, True),
    (TransferState.sent, ExecutionState.running, True),
    (TransferState.sent, ExecutionState.completed, True),
    (TransferState.waiting_for_choice, ExecutionState.completed, True),
    (TransferState.waiting_to_retrieve, ExecutionState.completed, True),
    (TransferState.retrieving, ExecutionState.completed, True),
    (TransferState.partly_retrieved, ExecutionState.completed, True),
    (TransferState.destination_missing, ExecutionState.completed, True),
    (TransferState.failed, ExecutionState.failed, True),  # a failed retrieval
    (TransferState.taken_over, ExecutionState.running, True),  # it still runs there
    # nothing left there that this computer needs
    (TransferState.failed, None, False),  # a failed send: the run never started
    (TransferState.retrieved, ExecutionState.completed, False),
    (TransferState.removed, ExecutionState.canceled, False),
    (TransferState.taken_over, ExecutionState.completed, False),
]


@pytest.mark.parametrize(("transfer", "execution", "holds"), _HOLD)
def test_a_run_holds_its_machine_while_it_goes_on_or_isn_t_retrieved(
    records: RunRecordTable,
    transfer: TransferState,
    execution: ExecutionState | None,
    holds: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Such a run keeps the machine as it is: its folder is there, at the machine's address."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    if execution is not None:
        records.observe(run.id, RunState(execution, T0))
    records.set_transfer(run.id, transfer, T0)

    assert holds_machine(records.get(run.id)) is holds
    assert records.holding("server") == (("run-1",) if holds else ())


def test_a_machine_is_held_by_its_own_runs_only(records: RunRecordTable) -> None:
    """The runs of another machine don't hold it; its own come in the order they were made."""
    for run_id, machine in [("b", "server"), ("c", "cluster"), ("a", "server")]:
        run, attempt = _run(run_id, machine=machine)
        records.add(run, attempt, T0)

    assert records.holding("server") == ("a", "b")


def test_a_retrieval_that_ends_never_writes_over_a_removal(records: RunRecordTable) -> None:
    """The user removed the run folder during its retrieval: the run stays ``removed``.

    The stored state is read in the write's own transaction.
    """
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    records.set_transfer(run.id, TransferState.retrieving, T0)
    records.set_transfer(run.id, TransferState.removed, T0)
    changes = _count_changes(records)

    records.set_transfer(run.id, TransferState.failed, T0, "gone", unless=[TransferState.removed])

    record = records.get(run.id)
    assert (record.transfer, record.transfer_reason) == (TransferState.removed, None)
    assert changes == []
    records.set_transfer(run.id, TransferState.retrieved, T0, unless=[TransferState.failed])
    assert records.get(run.id).transfer is TransferState.retrieved


def _get(records: RunRecordTable) -> None:
    records.get("nowhere")


def _observe(records: RunRecordTable) -> None:
    records.observe("nowhere", RunState(ExecutionState.running, T0))


def _set_transfer(records: RunRecordTable) -> None:
    records.set_transfer("nowhere", TransferState.sent, T0)


@pytest.mark.parametrize("write", [_get, _observe, _set_transfer], ids=["get", "observe", "set"])
def test_a_run_never_recorded_is_a_key_error(
    records: RunRecordTable,
    write: Callable[[RunRecordTable], None],
) -> None:
    """No call makes up a record for a run ID the app never recorded."""
    with pytest.raises(KeyError, match="nowhere"):
        write(records)


def test_a_time_without_a_timezone_is_refused(records: RunRecordTable) -> None:
    """A naive time can't be ordered against a provider's, so it is never stored."""
    run, attempt = _run("r1")

    with pytest.raises(ValueError, match="timezone"):
        records.add(run, attempt, T0.replace(tzinfo=None))

    with pytest.raises(KeyError):
        records.get(run.id)
