"""The local record of the runs: an index of the machines' run folders, kept by the app.

The app writes a run's record before it sends anything, so that a crash never lets it start
the same run twice. The run folder on the machine stays the authority: the record follows it.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs
from composeui.core.model import RefusedError
from composeui.core.sqlitemodel import SqliteDatabase, SqliteTable, table
from typing_extensions import assert_never

from composeui_hpc.runner import serialization
from composeui_hpc.runner.model import (
    Attempt,
    ConnectionState,
    ExecutionState,
    Run,
    RunRef,
    RunRequest,
    RunState,
    TransferState,
)

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Collection, Iterator, Sequence

__all__ = ["RunIdTakenError", "RunRecord", "RunRecordTable", "RunRecords", "holds_machine"]


class RunIdTakenError(RefusedError):
    """A run with this ID is recorded already: draw a new attempt, with a new ID."""

    def __init__(self, run_id: str) -> None:
        """Keep the ID that is taken."""
        super().__init__(f"A run with the ID {run_id} is recorded already.")
        self.run_id = run_id


@attrs.frozen
class RunRecord:
    """What the app knows of a run: the run, its last attempt and its states, kept apart.

    ``execution`` is ``None`` until a provider has read the run's state once.
    ``transfer_reason`` says why the transfer is in its state, such as why it failed.
    """

    run: Run
    attempt: Attempt
    transfer: TransferState
    connection: ConnectionState
    execution: Optional[RunState] = None
    transfer_reason: Optional[str] = None

    @property
    def ref(self) -> RunRef:
        """Return where the run's last attempt is on its machine."""
        return RunRef(machine=self.attempt.request.machine, folder=self.attempt.folder)


@attrs.frozen
class _Row:
    """A run's row, as the query of ``RunRecordTable._records`` reads it."""

    id: str
    computer: str
    request: str
    number: int
    attempt_request: str
    folder: str
    transfer: str
    transfer_reason: Optional[str]
    connection: str
    execution: Optional[str]
    observed_at: Optional[str]
    native: Optional[str]
    reason: Optional[str]
    exit_code: Optional[int]


_SELECT = """
SELECT runs.id, runs.computer, runs.request,
       attempts.number, attempts.request AS attempt_request, attempts.folder,
       states.transfer, states.transfer_reason, states.connection,
       states.execution, states.observed_at, states.native, states.reason, states.exit_code
FROM runs
JOIN states ON states.run_id = runs.id
JOIN attempts ON attempts.run_id = runs.id
    AND attempts.number = (SELECT MAX(number) FROM attempts WHERE run_id = runs.id)
"""


class RunRecordTable(SqliteTable):
    """The runs, their attempts, their states and the changes of their states."""

    create = """
    CREATE TABLE runs (
        id TEXT PRIMARY KEY,
        machine TEXT NOT NULL,
        computer TEXT NOT NULL,
        created_at TEXT NOT NULL,
        request TEXT NOT NULL
    );
    CREATE TABLE attempts (
        run_id TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
        number INTEGER NOT NULL CHECK (number >= 1),
        request TEXT NOT NULL,
        folder TEXT NOT NULL,
        PRIMARY KEY (run_id, number)
    );
    CREATE TABLE states (
        run_id TEXT PRIMARY KEY REFERENCES runs (id) ON DELETE CASCADE,
        transfer TEXT NOT NULL,
        transfer_reason TEXT,
        connection TEXT NOT NULL,
        execution TEXT,
        observed_at TEXT,
        native TEXT,
        reason TEXT,
        exit_code INTEGER,
        -- an execution state is one observation: its state and its time, set together
        CHECK ((execution IS NULL) = (observed_at IS NULL))
    );
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
        at TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('execution', 'transfer', 'connection')),
        value TEXT NOT NULL
    );
    CREATE INDEX runs_machine ON runs (machine);
    """

    def add(self, run: Run, attempt: Attempt, at: datetime) -> None:
        """Record a new run and its first attempt, before anything is sent.

        Raise ``RunIdTakenError`` when a run with its ID is recorded already: two machines
        can give the same ID, and only one of them checks its own workspace.
        """
        with self.connection() as db:
            if db.execute("SELECT 1 FROM runs WHERE id = ?", (run.id,)).fetchone() is not None:
                raise RunIdTakenError(run.id)
            db.execute(
                "INSERT INTO runs (id, machine, computer, created_at, request)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    run.id,
                    run.request.machine,
                    run.computer,
                    _time(at),
                    serialization.to_json(run.request),
                ),
            )
            db.execute(
                "INSERT INTO attempts (run_id, number, request, folder) VALUES (?, ?, ?, ?)",
                (
                    attempt.run_id,
                    attempt.number,
                    serialization.to_json(attempt.request),
                    str(attempt.folder),
                ),
            )
            db.execute(
                "INSERT INTO states (run_id, transfer, connection) VALUES (?, ?, ?)",
                (run.id, TransferState.waiting_to_send.value, ConnectionState.connected.value),
            )
            _event(db, run.id, at, "transfer", TransferState.waiting_to_send.value)

    def get(self, run_id: str) -> RunRecord:
        """Return the record of the run ``run_id``; raise ``KeyError`` if none is recorded."""
        rows = self.fetch(_Row, f"{_SELECT} WHERE runs.id = ?", (run_id,))
        if not rows:
            raise KeyError(run_id)
        return _record(rows[0])

    def unfinished(self, machine: str) -> tuple[RunRecord, ...]:
        """Return the runs on ``machine`` whose execution goes on, for its checking job.

        A run is there once a provider has read its state, and until that state has ended.
        """
        records = self._on(machine)
        return tuple(
            record
            for record in records
            if record.execution is not None and not record.execution.execution.ended
        )

    def ended(self, machine: str) -> tuple[RunRecord, ...]:
        """Return the runs on ``machine`` whose execution has ended, in the order they were made."""
        records = self._on(machine)
        return tuple(
            record
            for record in records
            if record.execution is not None and record.execution.execution.ended
        )

    def retrieved(self, machine: str) -> tuple[str, ...]:
        """Return the IDs of the runs on ``machine`` whose results are retrieved, in order."""
        return tuple(
            record.run.id
            for record in self._on(machine)
            if record.transfer is TransferState.retrieved
        )

    def holding(self, machine: str) -> tuple[str, ...]:
        """Return the IDs of the runs that hold ``machine`` as it is, in the order they were made.

        These runs go on, wait, or aren't completely retrieved (``holds_machine``): the
        machine's removal, and a change of its name, address, workspace or kind, wait for
        them (``check_change``).
        """
        return tuple(record.run.id for record in self._on(machine) if holds_machine(record))

    def _on(self, machine: str) -> Iterator[RunRecord]:
        """Return the records of the runs on ``machine``, in the order they were made."""
        rows = self.fetch(_Row, f"{_SELECT} WHERE runs.machine = ? ORDER BY runs.id", (machine,))
        return map(_record, rows)

    def observe(self, run_id: str, state: RunState) -> None:
        """Write the run's execution ``state``, read by a provider, if it is new.

        An observation older than the stored one is dropped: a check that started before a
        cancel can answer after it. An ended state is final, and an unchanged one isn't
        written again.
        """
        with self.connection() as db:
            stored = _stored(db, run_id)
            if stored is not None:
                if state.observed_at < stored.observed_at or stored.execution.ended:
                    return
                if attrs.evolve(state, observed_at=stored.observed_at) == stored:
                    return
            db.execute(
                "UPDATE states SET execution = ?, observed_at = ?, native = ?, reason = ?,"
                " exit_code = ? WHERE run_id = ?",
                (
                    state.execution.value,
                    _time(state.observed_at),
                    state.native,
                    state.reason,
                    state.exit_code,
                    run_id,
                ),
            )
            _event(db, run_id, state.observed_at, "execution", state.execution.value)

    def set_transfer(
        self,
        run_id: str,
        state: TransferState,
        at: datetime,
        reason: Optional[str] = None,
        *,
        unless: Collection[TransferState] = (),
    ) -> None:
        """Write the run's transfer ``state`` and its ``reason``, if they changed.

        Nothing is written while the stored state is one of ``unless``, read in the same
        transaction: a retrieval that ends never writes over a removal that came first.
        """
        skip = tuple(transfer.value for transfer in unless)
        self._set(run_id, "transfer", at, skip, transfer=state.value, transfer_reason=reason)

    def set_connection(self, run_id: str, state: ConnectionState, at: datetime) -> None:
        """Write whether the app reaches the run's machine, if it changed.

        It never changes the run's execution state: a dropped connection fails no run.
        """
        self._set(run_id, "connection", at, (), connection=state.value)

    def _set(
        self,
        run_id: str,
        kind: str,
        at: datetime,
        unless: Sequence[str],
        **columns: Optional[str],
    ) -> None:
        """Write ``columns`` of the run's states, and the event of ``kind``, if they are new.

        Nothing is written while the stored value of ``kind`` is one of ``unless``.
        """
        # the columns' names are written in this module, never a caller's text
        names = ", ".join(columns)
        assignments = ", ".join(f"{name} = ?" for name in columns)
        values = tuple(columns.values())
        with self.connection() as db:
            row = db.execute(
                f"SELECT {names} FROM states WHERE run_id = ?",  # noqa: S608 (see above)
                (run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(run_id)
            if tuple(row) == values or row[kind] in unless:
                return
            db.execute(
                f"UPDATE states SET {assignments} WHERE run_id = ?",  # noqa: S608 (see above)
                (*values, run_id),
            )
            _event(db, run_id, at, kind, str(columns[kind]))


# one branch per state, so that mypy refuses a new state without its answer
def holds_machine(record: RunRecord) -> bool:
    """Return whether the run of ``record`` holds its machine: it goes on, or isn't retrieved.

    A run whose send failed never started. A run retrieved, removed from the machine, or taken
    over by another computer leaves nothing that this computer still needs there.
    """
    execution = record.execution
    if execution is not None and not execution.execution.ended:
        return True
    transfer = record.transfer
    if transfer is TransferState.waiting_to_send or transfer is TransferState.sending:
        return True  # the send goes on
    if (
        transfer is TransferState.sent
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.destination_missing
    ):
        return True  # the results are on the machine, not all here
    if transfer is TransferState.failed:
        # a failed retrieval leaves the results there; a failed send started nothing
        return execution is not None
    if (
        transfer is TransferState.retrieved
        or transfer is TransferState.removed
        or transfer is TransferState.taken_over
    ):
        return False
    assert_never(transfer)


class RunRecords(SqliteDatabase):
    """The database of the run records, shared by every study and session of an app.

    Declare it with ``shared(RunRecords, location=...)``, in a file of its own: a run is
    recorded before it is sent, whether or not the study is saved.
    """

    records = table(RunRecordTable)


def _time(at: datetime) -> str:
    """Return ``at`` as stored: ISO 8601 text with its timezone, refused without one."""
    if at.tzinfo is None:
        msg = f"A recorded time needs a timezone: {at.isoformat()}"
        raise ValueError(msg)
    return at.isoformat()


def _event(db: sqlite3.Connection, run_id: str, at: datetime, kind: str, value: str) -> None:
    db.execute(
        "INSERT INTO events (run_id, at, kind, value) VALUES (?, ?, ?, ?)",
        (run_id, _time(at), kind, value),
    )


def _stored(db: sqlite3.Connection, run_id: str) -> Optional[RunState]:
    """Return the run's stored execution state; raise ``KeyError`` if no run is recorded."""
    row = db.execute(
        "SELECT execution, observed_at, native, reason, exit_code FROM states WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if row is None:
        raise KeyError(run_id)
    return _run_state(*row)


def _run_state(
    execution: Optional[str],
    observed_at: Optional[str],
    native: Optional[str],
    reason: Optional[str],
    exit_code: Optional[int],
) -> Optional[RunState]:
    """Return the execution state of a ``states`` row, ``None`` before the first observation."""
    # the table's CHECK sets the two together
    if execution is None or observed_at is None:
        return None
    return RunState(
        execution=ExecutionState(execution),
        observed_at=datetime.fromisoformat(observed_at),
        native=native,
        reason=reason,
        exit_code=exit_code,
    )


def _record(row: _Row) -> RunRecord:
    request = serialization.from_json(row.request, RunRequest)
    return RunRecord(
        run=Run(id=row.id, request=request, computer=row.computer),
        attempt=Attempt(
            run_id=row.id,
            number=row.number,
            request=serialization.from_json(row.attempt_request, RunRequest),
            folder=PurePosixPath(row.folder),
        ),
        transfer=TransferState(row.transfer),
        transfer_reason=row.transfer_reason,
        connection=ConnectionState(row.connection),
        execution=_run_state(row.execution, row.observed_at, row.native, row.reason, row.exit_code),
    )
