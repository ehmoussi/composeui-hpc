"""The run records keep each run before it is sent, and only the states that are news."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional

import attrs
import pytest
from composeui.core.model import DatabaseVersionError
from composeui.core.services import service
from composeui.core.sqlitemodel import DatabaseModel, shared

from composeui_hpc.app import (
    AttemptTakenError,
    RetrievalChoice,
    RunIdTakenError,
    RunRecords,
    can_start_next,
    holds_machine,
)
from composeui_hpc.app.records import (
    RetrievedBefore,
    changed_after,
    ended_in,
    last_sent,
    note_before,
    note_launch,
    read_before,
    started_next,
    withdraw,
)
from composeui_hpc.runner import serialization
from composeui_hpc.runner.model import (
    Attempt,
    Command,
    ConnectionState,
    ExecutionState,
    LocalPath,
    MemoryCap,
    Run,
    RunRequest,
    RunState,
    TransferState,
)
from tests.app.runs import DEADLINE_S, RECORDS_FILES, run_service, update_records

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    from composeui.core.services import ServiceContext

    from composeui_hpc.app import RunRecordTable
    from composeui_hpc.runner.locks import FileClaim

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


def test_the_writes_of_a_block_are_shown_once_at_its_end(records: RunRecordTable) -> None:
    """A block emits once, at its end, and only if it wrote; one inside it emits nothing."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    changes = _count_changes(records)

    with changed_after(records):
        records.set_transfer(attempt, TransferState.sending, T0)
        with changed_after(records):
            records.set_transfer(attempt, TransferState.sent, T0)
        assert changes == []
    assert len(changes) == 1

    with changed_after(records):
        records.set_transfer(attempt, TransferState.sent, T0)  # it is so already
    assert len(changes) == 1

    records.set_transfer(attempt, TransferState.retrieved, T0)
    assert len(changes) == 2
    assert [record.run.id for record in records.attempts("r1")] == ["r1"]


def test_the_error_of_a_slot_comes_out_after_a_refused_write_of_its_own(
    records: RunRecordTable,
) -> None:
    """The slot writes in a block too, whose emission the database refuses, then has a bug."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)

    def slot() -> None:
        with records.connection() as db:
            db.execute("CREATE TEMP TRIGGER full BEFORE INSERT ON runs BEGIN SELECT json('{'); END")
        with changed_after(records):
            records.set_transfer(attempt, TransferState.sent, T0)
        msg = "a bug"
        raise ValueError(msg)

    records.changed.connect(slot)
    with pytest.raises(ValueError, match="a bug"), changed_after(records):
        records.set_transfer(attempt, TransferState.sending, T0)

    assert records.get("r1").transfer is TransferState.sent


def test_the_writes_of_a_block_reach_the_service_of_the_app(records: RunRecordTable) -> None:
    """The service follows the runs that a session writes in a block, as any other write."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    seen: list[TransferState] = []
    ready, sent = threading.Event(), threading.Event()

    class Model(DatabaseModel):
        runs = shared(RunRecords, location=RECORDS_FILES[records])

    def follow(context: ServiceContext) -> Generator[None, None, None]:
        model = Model()
        try:
            context.use_model(model)

            def look() -> None:
                seen.append(model.runs.records.get("r1").transfer)
                if seen[-1] is TransferState.sent:
                    sent.set()

            model.runs.records.changed.connect(look)
            ready.set()
            yield
        finally:
            model.close()

    run_service(service(follow))
    assert ready.wait(DEADLINE_S)
    with changed_after(records):
        records.set_transfer(attempt, TransferState.sent, T0)

    assert sent.wait(DEADLINE_S), seen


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
    records.observe(attempt, later)

    records.observe(attempt, RunState(ExecutionState.waiting_for_cores, T0 + timedelta(minutes=59)))

    assert records.get(run.id).execution == later


def test_the_cores_and_memory_cap_of_a_run_stay_known_once_read(records: RunRecordTable) -> None:
    """None before the launch; then a state read without them, as of a folder gone, keeps them."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    assert records.get(run.id).cores is None
    records.observe(attempt, RunState(ExecutionState.waiting_for_cores, T0))
    assert records.get(run.id).cores is None

    # the state is the same: the cores and the memory cap alone are written
    records.observe(attempt, RunState(ExecutionState.unknown, T0 + timedelta(minutes=1)))
    read = RunState(
        ExecutionState.unknown,
        T0 + timedelta(minutes=2),
        cores="8-15",
        memory_cap=MemoryCap.uncapped,
    )
    records.observe(attempt, read)
    assert records.get(run.id).execution == read

    records.observe(
        attempt, RunState(ExecutionState.unknown, T0 + timedelta(minutes=3), reason="gone")
    )
    record = records.get(run.id)
    assert record.execution is not None
    assert (record.execution.reason, record.cores, record.execution.memory_cap) == (
        "gone",
        "8-15",
        MemoryCap.uncapped,
    )


def test_a_memory_cap_of_a_newer_version_is_read_as_not_known(
    new_records: Callable[[], RunRecordTable], tmp_path: Path
) -> None:
    """A value that a later version writes, on the same computer, leaves the runs readable."""
    run, attempt = _run("r1")
    records = new_records()
    records.add(run, attempt, T0)
    records.observe(attempt, RunState(ExecutionState.running, T0, memory_cap=MemoryCap.cgroup))
    db = sqlite3.connect(tmp_path / "runs.sqlite")
    with db:
        db.execute("UPDATE states SET memory_cap = 'later'")
    db.close()

    record = new_records().get(run.id)

    assert record.execution == RunState(ExecutionState.running, T0)


def test_an_ended_execution_state_is_final(records: RunRecordTable) -> None:
    """A later observation never brings an ended run back, such as a ``pid`` reused."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    ended = RunState(ExecutionState.machine_stopped, T0, reason="the machine stopped")
    records.observe(attempt, ended)

    records.observe(attempt, RunState(ExecutionState.running, T0 + timedelta(hours=1)))

    assert records.get(run.id).execution == ended


def test_an_unchanged_state_is_not_written_again(records: RunRecordTable) -> None:
    """Each check reads every run; only a change is written, and refreshes the views."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    records.observe(attempt, RunState(ExecutionState.running, T0, native="running"))
    records.set_connection(attempt, ConnectionState.lost, T0)
    changes = _count_changes(records)

    records.observe(attempt, RunState(ExecutionState.running, T0 + timedelta(1), native="running"))
    records.set_connection(attempt, ConnectionState.lost, T0 + timedelta(1))
    records.set_transfer(attempt, TransferState.waiting_to_send, T0 + timedelta(1))

    assert changes == []
    assert records.get(run.id).execution == RunState(ExecutionState.running, T0, native="running")


def test_the_reason_of_a_failed_launch_is_written_only_for_a_run_that_waits(
    records: RunRecordTable,
) -> None:
    """A run read running, or abandoned, by another session during the try keeps its state."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    waiting = RunState(ExecutionState.waiting_for_cores, T0)
    records.observe(attempt, waiting)
    note_launch(records, attempt, "the disk is full")
    assert records.get(run.id).execution == attrs.evolve(waiting, reason="the disk is full")
    changes = _count_changes(records)
    note_launch(records, attempt, "the disk is full")
    assert changes == []
    for let_go in (TransferState.abandoned, TransferState.taken_over, TransferState.removed):
        records.set_transfer(attempt, let_go, T0)
        note_launch(records, attempt, "another reason")
        assert records.get(run.id).execution == attrs.evolve(waiting, reason="the disk is full")
    records.set_transfer(attempt, TransferState.sent, T0)
    running = RunState(ExecutionState.running, T0 + timedelta(minutes=1))
    records.observe(attempt, running)

    note_launch(records, attempt, "another reason")

    assert records.get(run.id).execution == running


def test_the_attempts_that_cannot_start_yet_are_those_that_wait_after_a_failed_launch(
    records: RunRecordTable,
) -> None:
    """By name, with why, or ``None`` for one that only waits for its cores.

    One that its app let go isn't there.
    """
    for run_id, machine in (("a", "server"), ("b", "server"), ("c", "server"), ("d", "cluster")):
        run, attempt = _run(run_id, machine=machine)
        records.add(run, attempt, T0)
        records.observe(attempt, RunState(ExecutionState.waiting_for_cores, T0))
        if run_id != "b":
            note_launch(records, attempt, f"the disk is full for {run_id}")
        if run_id == "c":
            records.set_transfer(attempt, TransferState.abandoned, T0)

    assert records.cannot_start_yet("server") == {
        "a": "the disk is full for a",
        "b": None,
    }


def test_a_waiting_run_read_again_keeps_the_reason_of_its_failed_launch(
    records: RunRecordTable,
) -> None:
    """A read of its folder, which can hold another computer's reason, changes nothing.

    The first read takes the folder's reason: this computer hasn't launched the run yet.
    """
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    waiting = RunState(ExecutionState.waiting_for_cores, T0)
    elsewhere = attrs.evolve(waiting, reason="no setsid")
    records.observe(attempt, elsewhere)
    assert records.get(run.id).execution == elsewhere
    note_launch(records, attempt, "the disk is full")
    changes = _count_changes(records)

    records.observe(attempt, attrs.evolve(elsewhere, observed_at=T0 + timedelta(minutes=1)))

    assert changes == []
    assert records.get(run.id).execution == attrs.evolve(waiting, reason="the disk is full")
    running = RunState(ExecutionState.running, T0 + timedelta(minutes=2))
    records.observe(attempt, running)
    assert records.get(run.id).execution == running


def test_a_lost_connection_leaves_the_execution_state(records: RunRecordTable) -> None:
    """A dropped connection is a connection state, never a failed run."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    running = RunState(ExecutionState.running, T0)
    records.observe(attempt, running)

    records.set_connection(attempt, ConnectionState.lost, T0 + timedelta(minutes=5))
    records.set_transfer(attempt, TransferState.sent, T0 + timedelta(minutes=5))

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
    attempts: dict[str, Attempt] = {}
    for run_id, execution in observed.items():
        run, attempts[run_id] = _run(run_id)
        records.add(run, attempts[run_id], T0)
        if execution is not None:
            records.observe(attempts[run_id], RunState(execution, T0))
    other, other_attempt = _run("f-cluster", machine="cluster")
    records.add(other, other_attempt, T0)
    records.observe(other_attempt, RunState(ExecutionState.running, T0))

    records.set_transfer(attempts["e-completed"], TransferState.retrieved, T0)
    # abandoned by the user, as they were: neither read again nor retrieved
    for run_id, execution in [
        ("h-abandoned", ExecutionState.running),
        ("i-abandoned", ExecutionState.completed),
    ]:
        run, attempts[run_id] = _run(run_id)
        records.add(run, attempts[run_id], T0)
        records.observe(attempts[run_id], RunState(execution, T0))
        records.set_transfer(attempts[run_id], TransferState.abandoned, T0)
    other_ended, other_ended_attempt = _run("g-cluster", machine="cluster")
    records.add(other_ended, other_ended_attempt, T0)
    records.observe(other_ended_attempt, RunState(ExecutionState.completed, T0))
    records.set_transfer(other_ended_attempt, TransferState.retrieved, T0)

    found = records.unfinished("server")

    assert [record.run.id for record in found] == ["b-waiting", "c-unknown", "d-running"]
    assert found[0].ref.folder == PurePosixPath("/work/b-waiting")
    assert {record.ref.machine for record in found} == {"server"}
    # the ended runs, for their retrieval, and those retrieved, for "Remove all retrieved"
    assert [record.run.id for record in records.ended("server")] == ["e-completed"]
    retrieved = ended_in(records, (TransferState.retrieved,))
    assert [record.run.id for record in retrieved] == ["e-completed", "g-cluster"]
    assert ended_in(records, (TransferState.sent, TransferState.waiting_to_send)) == ()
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
    # nothing left there that this computer needs
    (TransferState.failed, None, False),  # a failed send: the run never started
    (TransferState.retrieved, ExecutionState.completed, False),
    (TransferState.removed, ExecutionState.canceled, False),
    (TransferState.taken_over, ExecutionState.completed, False),
    # the user abandoned it, whatever its last state: this computer let the machine go
    (TransferState.abandoned, ExecutionState.running, False),
    (TransferState.abandoned, ExecutionState.completed, False),
    (TransferState.abandoned, None, False),  # a cut send
    # so did a takeover, also while the run goes on: the other computer needs the machine now
    (TransferState.taken_over, ExecutionState.running, False),
    # and a removal, also of a run whose end no check had read
    (TransferState.removed, ExecutionState.running, False),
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
        records.observe(attempt, RunState(execution, T0))
    records.set_transfer(attempt, transfer, T0)

    assert holds_machine(records.get(run.id)) is holds
    assert records.holding("server") == (("run-1",) if holds else ())


_FOLLOWED = [
    *(
        (transfer, execution, True)
        for transfer, execution, holds in _HOLD
        if holds and transfer not in (TransferState.waiting_to_send, TransferState.sending)
    ),
    (TransferState.waiting_to_send, None, False),  # its send was cut: no job holds its claim
    (TransferState.sending, None, False),
    (TransferState.retrieved, ExecutionState.completed, True),  # its files can come again
    (TransferState.abandoned, ExecutionState.running, True),  # the user can follow it again
    (TransferState.abandoned, None, True),  # so can one whose send was cut
    (TransferState.failed, None, False),
    (TransferState.sent, None, False),  # a takeover cut before the study has the run
    (TransferState.send_canceled, None, False),
    (TransferState.taken_over, ExecutionState.running, False),
    (TransferState.removed, ExecutionState.running, False),
]


@pytest.mark.parametrize(("transfer", "execution", "followed"), _FOLLOWED)
def test_a_run_is_followed_while_its_user_can_act_on_it_from_here(
    records: RunRecordTable,
    transfer: TransferState,
    execution: ExecutionState | None,
    followed: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Another one that this computer holds on the machine can only be taken over again."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    if execution is not None:
        records.observe(attempt, RunState(execution, T0))
    records.set_transfer(attempt, transfer, T0)

    assert records.followed("server") == (("run-1",) if followed else ())


@pytest.mark.parametrize("transfer", [TransferState.waiting_to_send, TransferState.sending])
def test_a_run_is_followed_while_a_job_of_this_computer_sends_it(
    records: RunRecordTable, transfer: TransferState
) -> None:
    """The job holds the claim of the attempt, also when another app runs it."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    records.set_transfer(attempt, transfer, T0)
    claim = records.claim(attempt)
    assert claim is not None

    try:
        assert records.followed("server") == ("run-1",)
    finally:
        claim.release()


def test_a_send_that_ends_as_the_screen_looks_at_it_is_no_cut_send(
    records: RunRecordTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its job wrote ``sent`` and released the claim, just before the screen took it."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    records.set_transfer(attempt, TransferState.sending, T0)
    claim = records.claim

    def ends_first(claimed: Attempt) -> FileClaim | None:
        records.set_transfer(claimed, TransferState.sent, T0)
        return claim(claimed)

    monkeypatch.setattr(records, "claim", ends_first)

    assert records.followed("server") == ("run-1",)


def test_an_attempt_forgotten_as_the_screen_looks_at_it_is_not_followed(
    records: RunRecordTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry found that another computer had made the attempt first."""
    run, first = _run("run-1")
    records.add(run, first, T0)
    records.set_transfer(first, TransferState.failed, T0)
    second = _second(first)
    records.add_attempt(second, T0)
    claim = records.claim

    def forgotten_first(claimed: Attempt) -> FileClaim | None:
        records.forget(claimed)
        return claim(claimed)

    monkeypatch.setattr(records, "claim", forgotten_first)

    assert records.followed("server") == ()


def test_two_sessions_that_look_at_once_both_see_a_cut_send(
    records: RunRecordTable, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The claim that one holds for an instant isn't a send's: the other waits for its turn."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    records.set_transfer(attempt, TransferState.sending, T0)
    claim = records.claim
    looks: list[tuple[str, ...]] = []
    asked = threading.Event()
    other = threading.Thread(target=lambda: looks.append(records.followed("server")))

    def held(claimed: Attempt) -> FileClaim | None:
        if threading.current_thread() is other:
            asked.set()
            return claim(claimed)
        taken = claim(claimed)
        other.start()
        assert not asked.wait(0.3)  # it waits, or it would find the claim held
        return taken

    monkeypatch.setattr(records, "claim", held)

    looks.append(records.followed("server"))
    other.join(DEADLINE_S)

    assert looks == [(), ()]


def test_no_other_app_writes_a_state_between_the_read_and_the_write_of_one(
    records: RunRecordTable,
) -> None:
    """A check that read ``running`` would write it over the end that the other app recorded."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    refused: list[str] = []

    def other_app_writes(statement: str) -> None:
        if not statement.startswith("SELECT"):
            return
        with contextlib.closing(sqlite3.connect(str(RECORDS_FILES[records]), timeout=0)) as other:
            try:
                other.execute("UPDATE states SET execution = 'canceled'")
            except sqlite3.OperationalError as error:
                refused.append(str(error))

    with records.connection() as db:
        db.set_trace_callback(other_app_writes)

    records.observe(attempt, RunState(ExecutionState.running, T0))

    with records.connection() as db:
        db.set_trace_callback(None)
    assert set(refused) == {"database is locked"}


def test_each_attempt_followed_has_its_own_name(records: RunRecordTable) -> None:
    """The name is its folder's on the machine, where the first attempt's can be taken over."""
    run, first = _run("run-1")
    records.add(run, first, T0)
    records.set_transfer(first, TransferState.failed, T0)
    second = _second(first)
    records.add_attempt(second, T0)
    records.observe(second, RunState(ExecutionState.running, T0))
    records.set_transfer(second, TransferState.sent, T0)

    assert records.followed("server") == ("run-1.2",)


def test_a_run_removed_once_retrieved_is_no_longer_followed(records: RunRecordTable) -> None:
    """Nothing of it is on the machine: it stays ``retrieved``."""
    run, attempt = _run("run-1")
    records.add(run, attempt, T0)
    records.observe(attempt, RunState(ExecutionState.completed, T0))
    records.set_transfer(attempt, TransferState.retrieved, T0)

    records.set_removed_after_retrieval(attempt)

    assert records.followed("server") == ()


def test_a_machine_s_runs_come_in_the_order_they_were_made_whatever_their_labels(
    records: RunRecordTable,
) -> None:
    """A run's ID starts with its label: ``z-…`` made first still comes first."""
    for run_id, minutes in [("z-20261210-090000-00000000", 0), ("a-20261210-090100-11111111", 1)]:
        run, attempt = _run(run_id)
        records.add(run, attempt, T0 + timedelta(minutes=minutes))
        records.observe(attempt, RunState(ExecutionState.completed, T0))

    assert [record.run.id[0] for record in records.ended("server")] == ["z", "a"]
    waiting = ended_in(records, (TransferState.waiting_to_send,))
    assert [record.run.id[0] for record in waiting] == ["z", "a"]
    assert records.holding("server") == ("z-20261210-090000-00000000", "a-20261210-090100-11111111")


def test_a_machine_s_line_puts_the_runs_moved_ahead_first_the_last_moved_first(
    records: RunRecordTable,
) -> None:
    """Then the others as they were made. A run that doesn't wait for its cores isn't moved.

    Such as one running, one abandoned, one taken over, one removed, or one of another machine's
    line.
    """
    attempts: dict[str, Attempt] = {}
    for minutes, (run_id, machine, execution) in enumerate(
        [
            ("a", "server", ExecutionState.waiting_for_cores),
            ("b", "server", ExecutionState.waiting_for_cores),
            ("c", "server", ExecutionState.waiting_for_cores),
            ("d", "server", ExecutionState.running),
            ("e", "server", ExecutionState.waiting_for_cores),
            ("f", "cluster", ExecutionState.waiting_for_cores),
            ("g", "server", ExecutionState.waiting_for_cores),
            ("h", "server", ExecutionState.waiting_for_cores),
        ]
    ):
        run, attempt = _run(run_id, machine)
        records.add(run, attempt, T0 + timedelta(minutes=minutes))
        records.observe(attempt, RunState(execution, T0))
        attempts[run_id] = attempt
    records.set_transfer(attempts["e"], TransferState.abandoned, T0)
    records.set_transfer(attempts["g"], TransferState.taken_over, T0)
    records.set_transfer(attempts["h"], TransferState.removed, T0)
    changes = _count_changes(records)

    assert records.move_ahead(attempts["c"])
    assert records.move_ahead(attempts["b"])
    assert not records.move_ahead(attempts["d"])
    assert not records.move_ahead(attempts["e"])
    assert not records.move_ahead(attempts["g"])
    assert not records.move_ahead(attempts["h"])

    assert [record.run.id for record in records.waiting("server")] == ["b", "c", "a"]
    assert [can_start_next(records.get(run_id)) for run_id in "ade"] == [True, False, False]
    assert [record.run.id for record in records.waiting("cluster")] == ["f"]
    assert len(changes) == 2  # a refused move writes nothing
    assert records.move_ahead(attempts["c"])
    assert [record.run.id for record in records.waiting("server")] == ["c", "b", "a"]


def test_the_run_started_next_is_the_last_one_moved_while_it_waits(
    records: RunRecordTable,
) -> None:
    """Once it starts, it isn't the one moved before it, nor one of another machine.

    Nor is one that the user abandoned.
    """

    def next_on(machine: str) -> Optional[str]:
        record = started_next(records, machine)
        return None if record is None else record.run.id

    attempts: dict[str, Attempt] = {}
    for minutes, (run_id, machine) in enumerate(
        [("a", "server"), ("b", "server"), ("c", "cluster")]
    ):
        run, attempt = _run(run_id, machine)
        records.add(run, attempt, T0 + timedelta(minutes=minutes))
        records.observe(attempt, RunState(ExecutionState.waiting_for_cores, T0))
        attempts[run_id] = attempt
    assert next_on("server") is None

    for run_id in "abc":
        assert records.move_ahead(attempts[run_id])

    assert next_on("server") == "b"
    records.observe(attempts["b"], RunState(ExecutionState.running, T0 + timedelta(minutes=9)))
    assert next_on("server") is None
    assert next_on("cluster") == "c"
    records.set_transfer(attempts["c"], TransferState.abandoned, T0)
    assert next_on("cluster") is None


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
    records.set_transfer(attempt, TransferState.retrieving, T0)
    records.set_transfer(attempt, TransferState.removed, T0)
    changes = _count_changes(records)

    records.set_transfer(attempt, TransferState.failed, T0, "gone", unless=[TransferState.removed])

    record = records.get(run.id)
    assert (record.transfer, record.transfer_reason) == (TransferState.removed, None)
    assert changes == []
    records.set_transfer(attempt, TransferState.retrieved, T0, unless=[TransferState.failed])
    assert records.get(run.id).transfer is TransferState.retrieved


def test_a_run_s_new_input_folder_is_written_for_all_its_attempts_and_kept(
    new_records: Callable[[], RunRecordTable],
) -> None:
    """Each attempt's request gets it, and keeps the rest; another run keeps its own folder."""
    records = new_records()
    run, first = _run("r1")
    other, other_attempt = _run("r2")
    second = _second(attrs.evolve(first, request=attrs.evolve(first.request, label="plate")))
    records.add(run, first, T0)
    records.add(other, other_attempt, T0)
    records.add_attempt(second, T0)
    records.set_transfer(first, TransferState.destination_missing, T0, "gone")
    records.set_transfer(second, TransferState.sent, T0)
    moved = LocalPath("/home/me/archive/case")

    records.relocate("r1", moved)

    stored = new_records()
    assert [record.attempt for record in stored.attempts("r1")] == [
        attrs.evolve(one, request=attrs.evolve(one.request, input_folder=moved))
        for one in (first, second)
    ]
    assert stored.get("r1").run.request == attrs.evolve(run.request, input_folder=moved)
    assert stored.attempts("r1")[0].transfer is TransferState.destination_missing
    assert stored.get("r2").run == other


def test_an_attempt_made_elsewhere_gets_the_run_s_input_folder(records: RunRecordTable) -> None:
    """Another computer's attempt, taken over, names its own folder: its retry would use it."""
    run, first = _run("r1")
    records.add(run, first, T0)
    moved = LocalPath("/home/me/archive/case")
    records.relocate("r1", moved)

    records.add_attempt(_second(first), T0)

    assert records.get("r1").attempt == _second(
        attrs.evolve(first, request=attrs.evolve(first.request, input_folder=moved))
    )


def test_the_send_of_a_run_recorded_again_is_another_one(records: RunRecordTable) -> None:
    """SQLite gives the IDs of the events that a forgotten run had again."""
    run, attempt = _run("again")
    sent: list[tuple[int, str]] = []
    for at in (T0, T0 + timedelta(seconds=1)):
        records.add(run, attempt, at)
        records.set_transfer(attempt, TransferState.sent, at)
        sent.append(last_sent(records)["again"])
        withdraw(records, attempt, TransferState.sent)

    first, second = sent
    assert first[0] == second[0]
    assert first != second


def _relocate(records: RunRecordTable) -> None:
    records.relocate("nowhere", LocalPath("/home/me/archive/case"))


def _get(records: RunRecordTable) -> None:
    records.get("nowhere")


def _attempt(records: RunRecordTable) -> None:
    records.attempt("nowhere", 1)


def _observe(records: RunRecordTable) -> None:
    records.observe(_run("nowhere")[1], RunState(ExecutionState.running, T0))


def _set_transfer(records: RunRecordTable) -> None:
    records.set_transfer(_run("nowhere")[1], TransferState.sent, T0)


@pytest.mark.parametrize(
    "write",
    [_get, _attempt, _observe, _set_transfer, _relocate],
    ids=["get", "attempt", "observe", "set", "relocate"],
)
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


def _second(attempt: Attempt) -> Attempt:
    return attrs.evolve(attempt, number=2, folder=attempt.folder.with_name(f"{attempt.run_id}.2"))


def test_each_attempt_of_a_run_keeps_its_own_states(records: RunRecordTable) -> None:
    """A second attempt starts waiting to send; the first keeps its end and its retrieval."""
    run, first = _run("r1")
    records.add(run, first, T0)
    out_of_memory = RunState(ExecutionState.out_of_memory, T0)
    records.observe(first, out_of_memory)
    second = _second(first)

    records.add_attempt(second, T0 + timedelta(minutes=1))
    records.observe(second, RunState(ExecutionState.running, T0 + timedelta(minutes=2)))
    records.set_transfer(first, TransferState.retrieved, T0 + timedelta(minutes=3))
    records.set_removed_after_retrieval(first)

    last = records.get(run.id)
    assert (last.attempt, last.transfer) == (second, TransferState.waiting_to_send)
    assert [record.attempt for record in records.attempts(run.id)] == [first, second]
    earlier = records.attempts(run.id)[0]
    assert (earlier.execution, earlier.transfer) == (out_of_memory, TransferState.retrieved)
    assert (earlier.removed_after_retrieval, last.removed_after_retrieval) == (True, False)
    assert [record.attempt for record in records.unfinished("server")] == [second]
    assert [record.attempt for record in records.ended("server")] == [first]
    # by the names of their folders, for "Remove all retrieved"
    assert records.retrieved("server") == ("r1",)
    assert records.holding("server") == ("r1",)


@pytest.mark.parametrize("write", ["set_transfer", "forget"])
def test_a_state_that_another_app_writes_during_a_write_is_kept(
    records: RunRecordTable, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    """Another app on this computer locks nothing here: it can write after the read."""
    run, first = _run("r1")
    records.add(run, first, T0)
    second = _second(first)
    records.add_attempt(second, T0)
    connection = records.connection
    with connection() as db:
        events = db.execute("SELECT count(*) FROM events").fetchone()[0]

    class Raced:
        """The database, where the other app records a removal just before the write."""

        def __init__(self, db: sqlite3.Connection) -> None:
            self._db = db

        def execute(self, statement: str, values: Sequence[object]) -> sqlite3.Cursor:
            if not statement.startswith("SELECT"):
                self._db.execute("UPDATE states SET transfer = 'removed'")
            return self._db.execute(statement, values)

    @contextlib.contextmanager
    def raced() -> Generator[Raced, None, None]:
        with connection() as db:
            yield Raced(db)

    with monkeypatch.context() as patch:
        patch.setattr(records, "connection", raced)
        if write == "forget":
            records.forget(second, unless=[TransferState.removed])
        else:
            records.set_transfer(second, TransferState.failed, T0, unless=[TransferState.removed])

    assert records.attempt("r1", 2).transfer is TransferState.removed
    with connection() as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == events


def _read(records: RunRecordTable, attempt: Attempt) -> None:
    records.get(attempt.run_id)


def _write(records: RunRecordTable, attempt: Attempt) -> None:
    records.set_transfer(attempt, TransferState.retrieved, T0)


def _claim(records: RunRecordTable, attempt: Attempt) -> None:
    records.claim(attempt)


def _write_late(records: RunRecordTable, attempt: Attempt) -> None:
    with changed_after(records):
        records.set_transfer(attempt, TransferState.retrieved, T0)


@pytest.mark.parametrize(
    "use",
    [_read, _write, _write_late, _claim],
    ids=["read", "write", "write_in_changed_after", "claim"],
)
def test_records_that_a_newer_app_updated_meanwhile_are_neither_read_nor_written(
    records: RunRecordTable, use: Callable[[RunRecordTable, Attempt], None]
) -> None:
    """A window left open during the app's update could misread a run, or lose its new fields."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)
    update_records(records)

    with pytest.raises(DatabaseVersionError):
        use(records, attempt)

    with contextlib.closing(sqlite3.connect(RECORDS_FILES[records])) as db:
        assert db.execute("SELECT transfer FROM states").fetchall() == [("waiting_to_send",)]


def test_a_write_that_an_update_of_the_app_rolls_back_is_not_said_to_be_recorded(
    records: RunRecordTable, caplog: pytest.LogCaptureFixture
) -> None:
    """The newer app updates the records once the block has begun: its end is refused."""
    run, attempt = _run("r1")
    records.add(run, attempt, T0)

    def write() -> None:
        with changed_after(records), records.connection():
            update_records(records)
            records.set_transfer(attempt, TransferState.retrieved, T0)

    with pytest.raises(DatabaseVersionError):
        write()

    with contextlib.closing(sqlite3.connect(RECORDS_FILES[records])) as db:
        assert db.execute("SELECT transfer FROM states").fetchall() == [("waiting_to_send",)]
    assert "is recorded" not in caplog.text


def test_an_attempt_recorded_already_or_of_a_run_never_recorded_is_refused(
    records: RunRecordTable,
) -> None:
    """No call makes up a run, nor writes over an attempt."""
    run, first = _run("r1")
    with pytest.raises(KeyError, match="r1"):
        records.add_attempt(_second(first), T0)
    records.add(run, first, T0)
    records.add_attempt(_second(first), T0)

    with pytest.raises(AttemptTakenError, match="attempt 2 of the run r1"):
        records.add_attempt(_second(first), T0)
    assert records.attempts("nowhere") == ()
    with pytest.raises(ValueError, match="first attempt"):
        records.forget(first)
    records.forget(_second(first))
    assert records.attempts(run.id) == (records.get(run.id),)


# the tables as the version 1 of the records made them, before the states of each attempt
_VERSION_1 = """
CREATE TABLE runs (id TEXT PRIMARY KEY, machine TEXT NOT NULL, computer TEXT NOT NULL,
                   created_at TEXT NOT NULL, request TEXT NOT NULL);
CREATE TABLE attempts (run_id TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
                       number INTEGER NOT NULL CHECK (number >= 1), request TEXT NOT NULL,
                       folder TEXT NOT NULL, PRIMARY KEY (run_id, number));
CREATE TABLE states (run_id TEXT PRIMARY KEY REFERENCES runs (id) ON DELETE CASCADE,
                     transfer TEXT NOT NULL, transfer_reason TEXT, connection TEXT NOT NULL,
                     execution TEXT, observed_at TEXT, native TEXT, reason TEXT,
                     exit_code INTEGER,
                     CHECK ((execution IS NULL) = (observed_at IS NULL)));
CREATE TABLE events (id INTEGER PRIMARY KEY,
                     run_id TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
                     at TEXT NOT NULL,
                     kind TEXT NOT NULL CHECK (kind IN ('execution', 'transfer', 'connection')),
                     value TEXT NOT NULL);
CREATE INDEX runs_machine ON runs (machine);
PRAGMA user_version = 1;
"""


def test_records_of_version_1_give_their_states_to_each_run_s_first_attempt(
    new_records: Callable[[], RunRecordTable], tmp_path: Path
) -> None:
    """An app's records from before the states of each attempt open with nothing lost."""
    run, attempt = _run("r1")
    request = serialization.to_json(run.request)
    db = sqlite3.connect(tmp_path / "runs.sqlite")
    db.executescript(_VERSION_1)
    with db:
        db.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
            (run.id, "server", run.computer, T0.isoformat(), request),
        )
        db.execute("INSERT INTO attempts VALUES (?, 1, ?, ?)", (run.id, request, "/work/r1"))
        db.execute(
            "INSERT INTO states (run_id, transfer, connection, execution, observed_at, exit_code)"
            " VALUES (?, 'retrieved', 'lost', 'failed', ?, 3)",
            (run.id, T0.isoformat()),
        )
    db.close()

    records = new_records()

    record = records.get(run.id)
    assert record.attempt == attempt
    assert (record.transfer, record.connection) == (TransferState.retrieved, ConnectionState.lost)
    assert record.execution == RunState(ExecutionState.failed, T0, exit_code=3)
    assert not record.removed_after_retrieval
    assert record.choice is None
    choice = RetrievalChoice((PurePosixPath("log"),), LocalPath("/archive/r1"))
    records.set_choice(attempt, choice)
    assert records.get(run.id).choice == choice
    assert read_before(records, attempt) is None
    for before in (RetrievedBefore(None), RetrievedBefore(choice), None):
        note_before(records, attempt, before)
        assert read_before(records, attempt) == before
    assert record.received == frozenset()
    records.add_received(attempt, [PurePosixPath("log")])
    records.add_received(attempt, [PurePosixPath("out/a b")])
    assert records.get(run.id).received == {PurePosixPath("log"), PurePosixPath("out/a b")}
    later = _second(attempt)
    records.add_attempt(later, T0)
    records.observe(later, RunState(ExecutionState.running, T0, cores="0-3"))
    assert records.get(run.id).attempt.number == 2
    assert [record.cores for record in records.attempts(run.id)] == [None, "0-3"]
