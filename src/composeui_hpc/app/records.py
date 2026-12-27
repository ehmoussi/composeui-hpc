"""The local record of the runs: an index of the machines' run folders, kept by the app.

The app writes a run's record before it sends anything, so that a crash never lets it start
the same run twice. The run folder on the machine stays the authority: the record follows it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, ClassVar, Optional

import attrs
from composeui.core.jobs import current_job
from composeui.core.model import RefusedError
from composeui.core.sqlitemodel import SqliteDatabase, SqliteTable, table
from typing_extensions import assert_never, override

from composeui_hpc.runner import serialization
from composeui_hpc.runner.locks import try_claim
from composeui_hpc.runner.model import (
    Attempt,
    ConnectionState,
    ExecutionState,
    LocalPath,
    MemoryCap,
    Run,
    RunRef,
    RunRequest,
    RunState,
    TransferState,
    attempt_name,
)

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence

    from composeui_hpc.runner.locks import FileClaim

__all__ = [
    "AttemptTakenError",
    "RetrievalChoice",
    "RunIdTakenError",
    "RunRecord",
    "RunRecordTable",
    "RunRecords",
    "holds_machine",
    "removed_from_machine",
]

_LOGGER = logging.getLogger(__name__)


class RunIdTakenError(RefusedError):
    """A run with this ID is recorded already: draw a new run, with a new ID."""

    def __init__(self, run_id: str) -> None:
        """Keep the ID that is taken."""
        super().__init__(f"A run with the ID {run_id} is recorded already.")
        self.run_id = run_id


class AttemptTakenError(RefusedError):
    """An attempt with this number is recorded already for its run."""

    def __init__(self, attempt: Attempt) -> None:
        """Keep the attempt whose number is taken."""
        super().__init__(
            f"The attempt {attempt.number} of the run {attempt.run_id} is recorded already."
        )
        self.attempt = attempt


@attrs.frozen
class RetrievalChoice:
    """What the user chose to retrieve of an attempt: the files, and where they come.

    ``into`` is the attempt's own folder, in the folder that the user chose. ``None`` is the
    run's results folder, ``RunJobs.results_folder``.
    """

    files: tuple[PurePosixPath, ...]
    into: Optional[LocalPath] = None


@attrs.frozen
class RetrievedBefore:
    """A run already ``retrieved`` when a retrieval starts, and what the user had chosen then."""

    choice: Optional[RetrievalChoice]


@attrs.frozen
class RunRecord:
    """What the app knows of one attempt of a run: the run, the attempt, and its states apart.

    ``execution`` is ``None`` until a provider has read the run's state once.
    ``transfer_reason`` says why the transfer is in its state, such as why it failed.
    ``removed_after_retrieval``: this computer had every file of the run, and removed its folder
    from the machine, whose ``remove_after_retrieval`` says so. The transfer stays ``retrieved``.
    ``removed_from_machine`` also counts the folder that the user removed.
    ``choice`` is what the user chose at the last retrieval that they asked for: ``None`` when
    every file came by itself. When that retrieval leaves the run ``retrieved`` without its files,
    ``choice`` is the one of the retrieval before.
    ``received`` holds each file that a retrieval brought whole to this computer, also when the
    machine couldn't note it in its ``retrieved`` file. It can be deleted from here since.
    """

    run: Run
    attempt: Attempt
    transfer: TransferState
    connection: ConnectionState
    execution: Optional[RunState] = None
    transfer_reason: Optional[str] = None
    removed_after_retrieval: bool = False
    choice: Optional[RetrievalChoice] = None
    received: frozenset[PurePosixPath] = frozenset()

    @property
    def ref(self) -> RunRef:
        """Return where the attempt is on its machine."""
        return RunRef(machine=self.attempt.request.machine, folder=self.attempt.folder)

    @property
    def cores(self) -> Optional[str]:
        """Return the cores that the attempt got, in ``taskset`` syntax, such as ``8-15``.

        ``None`` until a provider has read them, once the attempt is launched. They stay known
        once its folder is gone from the machine.
        """
        return None if self.execution is None else self.execution.cores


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
    cores: Optional[str]
    memory_cap: Optional[str]
    removed_after_retrieval: int
    choice: Optional[str]
    received: str


# each attempt of each run, with its states
#: held while a session of this process takes a claim for an instant, to look (``followed``)
_LOOKING = threading.Lock()

_SELECT = """
SELECT runs.id, runs.computer, runs.request,
       attempts.number, attempts.request AS attempt_request, attempts.folder,
       states.transfer, states.transfer_reason, states.connection,
       states.execution, states.observed_at, states.native, states.reason, states.exit_code,
       states.cores, states.memory_cap, states.removed_after_retrieval,
       states.choice, states.received
FROM runs
JOIN attempts ON attempts.run_id = runs.id
JOIN states ON states.run_id = attempts.run_id AND states.number = attempts.number
"""
# the last attempt of each run
_LAST = (
    "attempts.number = (SELECT MAX(last.number) FROM attempts AS last WHERE last.run_id = runs.id)"
)

# the table from version 2 to version 5: the migration from version 1 makes it
_STATES_2 = """
CREATE TABLE states (
    run_id TEXT NOT NULL,
    number INTEGER NOT NULL,
    transfer TEXT NOT NULL,
    transfer_reason TEXT,
    connection TEXT NOT NULL,
    execution TEXT,
    observed_at TEXT,
    native TEXT,
    reason TEXT,
    exit_code INTEGER,
    PRIMARY KEY (run_id, number),
    FOREIGN KEY (run_id, number) REFERENCES attempts (run_id, number) ON DELETE CASCADE,
    -- an execution state is one observation: its state and its time, set together
    CHECK ((execution IS NULL) = (observed_at IS NULL))
);
"""
_STATES = _STATES_2.replace(
    "exit_code INTEGER,",
    """exit_code INTEGER,
    cores TEXT,
    removed_after_retrieval INTEGER NOT NULL DEFAULT 0,
    memory_cap TEXT,
    choice TEXT,
    received TEXT NOT NULL DEFAULT '[]',
    retrieved_before TEXT,""",
)


def _attempt_states(db: sqlite3.Connection) -> None:
    """Give each run's states to its attempt: before version 2, every run had one attempt."""
    db.execute("ALTER TABLE states RENAME TO states_1")
    db.execute(_STATES_2)
    db.execute(
        """
        INSERT INTO states (run_id, number, transfer, transfer_reason, connection, execution,
                            observed_at, native, reason, exit_code)
        SELECT run_id, 1, transfer, transfer_reason, connection, execution,
               observed_at, native, reason, exit_code
        FROM states_1
        """
    )
    db.execute("DROP TABLE states_1")
    db.execute("ALTER TABLE events ADD COLUMN number INTEGER NOT NULL DEFAULT 1")


def _ahead(db: sqlite3.Connection) -> None:
    """Give each attempt its place ahead in its machine's line, from version 4: none yet."""
    db.execute("ALTER TABLE attempts ADD COLUMN ahead INTEGER")


def _abandoned_state(_db: sqlite3.Connection) -> None:
    """Change nothing: version 3 adds the transfer state ``abandoned``.

    Its number alone makes an older app refuse records that hold a state it can't read.
    """


def _send_canceled_state(_db: sqlite3.Connection) -> None:
    """Change nothing: version 5 adds the transfer state ``send_canceled``, as version 3 did."""


def _cores(db: sqlite3.Connection) -> None:
    """Give each attempt the cores that it got, from version 6: none is known yet."""
    db.execute("ALTER TABLE states ADD COLUMN cores TEXT")


def _removed_after_retrieval(db: sqlite3.Connection) -> None:
    """Note each removal after a retrieval, from version 7: those before aren't known."""
    db.execute("ALTER TABLE states ADD COLUMN removed_after_retrieval INTEGER NOT NULL DEFAULT 0")


def _memory_cap(db: sqlite3.Connection) -> None:
    """Give each attempt how its memory was capped, from version 8: none is known yet."""
    db.execute("ALTER TABLE states ADD COLUMN memory_cap TEXT")


def _choice(db: sqlite3.Connection) -> None:
    """Note what the user chose, and the files received, from version 9: none is known yet."""
    db.execute("ALTER TABLE states ADD COLUMN choice TEXT")
    db.execute("ALTER TABLE states ADD COLUMN received TEXT NOT NULL DEFAULT '[]'")


def _retrieved_before(db: sqlite3.Connection) -> None:
    """Note what a run had before its retrieval goes on, from version 10: none is known yet."""
    db.execute("ALTER TABLE states ADD COLUMN retrieved_before TEXT")


class _Late(threading.local):
    """What this thread did in its ``changed_after``."""

    #: whether it wrote in the block, or ``None`` outside one
    written: Optional[bool] = None
    #: whether its last commit reached the slots of ``changed``
    emitted: bool = False


class RunRecordTable(SqliteTable):
    """The runs, their attempts, the states of each attempt, and its events.

    An event is a change of one of these states, or a takeover, which can change none.
    """

    create = (
        """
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
        ahead INTEGER,
        PRIMARY KEY (run_id, number)
    );
    """
        + _STATES
        + """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES runs (id) ON DELETE CASCADE,
        at TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('execution', 'transfer', 'connection')),
        value TEXT NOT NULL,
        number INTEGER NOT NULL DEFAULT 1
    );
    CREATE INDEX runs_machine ON runs (machine);
    """
    )

    def __init__(self, database: SqliteDatabase) -> None:
        """Make the table of ``database``."""
        super().__init__(database)
        #: what each thread did in its ``changed_after``
        self._late = _Late()
        # the first slot, before the app's: when it ran, an error comes from a slot of the app
        self.changed.connect(self._note_emitted)

    def _note_emitted(self) -> None:
        """Note that the write is committed: ``changed`` comes after."""
        self._late.emitted = True

    @override
    @contextlib.contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Give the database's connection for one transaction, as ``SqliteTable`` does.

        In a ``changed_after``, its commit doesn't emit ``changed``: the block's end does. A
        constraint that fails there raises ``sqlite3.IntegrityError``, not ``RefusedError``.
        """
        if self._late.written is None:
            with super().connection() as db:
                yield db
            return
        written = self._late.written
        try:
            with self._database.connection() as db:
                before = db.total_changes
                yield db
                if db.total_changes != before:
                    self._late.written = True
        except BaseException:  # such as a commit refused: what the block wrote is rolled back
            self._late.written = written
            raise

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
            _insert_attempt(db, attempt, at)

    def add_attempt(self, attempt: Attempt, at: datetime) -> None:
        """Record another attempt of a recorded run, before anything of it is sent.

        Its request gets the run's input folder: one that another computer made, taken over,
        has that computer's. Raise ``KeyError`` when its run isn't recorded, and
        ``AttemptTakenError`` when an attempt with its number is.
        """
        with self.connection() as db:
            run = db.execute("SELECT request FROM runs WHERE id = ?", (attempt.run_id,)).fetchone()
            if run is None:
                raise KeyError(attempt.run_id)
            taken = db.execute(
                "SELECT 1 FROM attempts WHERE run_id = ? AND number = ?",
                (attempt.run_id, attempt.number),
            ).fetchone()
            if taken is not None:
                raise AttemptTakenError(attempt)
            folder = serialization.from_json(run["request"], RunRequest).input_folder
            request = attrs.evolve(attempt.request, input_folder=folder)
            _insert_attempt(db, attrs.evolve(attempt, request=request), at)

    def forget(self, attempt: Attempt, *, unless: Collection[TransferState] = ()) -> None:
        """Forget a later attempt that never started from here, with its states and events.

        Such as one whose folder another computer made first: that computer's attempt, taken
        over, is recorded in its place. Nothing is forgotten while its transfer state is one of
        ``unless``, read in the same statement. Raise ``ValueError`` for a first attempt: its
        run would be left without one.
        """
        if attempt.number == 1:
            msg = f"The first attempt of the run {attempt.run_id} can't be forgotten."
            raise ValueError(msg)
        key = (attempt.run_id, attempt.number)
        with self.connection() as db:
            kept = ", ".join("?" for _ in unless)
            forgotten = db.execute(
                f"DELETE FROM states WHERE run_id = ? AND number = ? AND transfer NOT IN ({kept})",  # noqa: S608 (only marks)
                (*key, *(transfer.value for transfer in unless)),
            )
            if forgotten.rowcount == 0:
                return
            for table_name in ("events", "attempts"):
                db.execute(
                    f"DELETE FROM {table_name} WHERE run_id = ? AND number = ?",  # noqa: S608 (the tables' names are written here)
                    key,
                )

    def get(self, run_id: str) -> RunRecord:
        """Return the record of the run's last attempt; raise ``KeyError`` if none is recorded."""
        rows = self.fetch(_Row, f"{_SELECT} WHERE runs.id = ? AND {_LAST}", (run_id,))
        if not rows:
            raise KeyError(run_id)
        return _record(rows[0])

    def attempt(self, run_id: str, number: int) -> RunRecord:
        """Return the record of the run's attempt ``number``; raise ``KeyError`` without one."""
        rows = self.fetch(
            _Row, f"{_SELECT} WHERE runs.id = ? AND attempts.number = ?", (run_id, number)
        )
        if not rows:
            raise KeyError(attempt_name(run_id, number))
        return _record(rows[0])

    def claim(self, attempt: Attempt) -> Optional[FileClaim]:
        """Take the claim of the attempt's transfer, or return ``None`` while another holds it.

        A session that sends or retrieves an attempt holds its claim until its last state is
        written, or until the attempt's folder is removed once retrieved: another session or app
        on this computer that reads the transfer going on leaves it alone. A transfer state that
        goes on with its claim free was cut, such as by a crash: the system released the claim.
        It is a file in the folder ``<records' file>-transfers``, removed as it is released.
        Read the record again once the claim is taken: its holder may have just ended. A takeover
        holds it too, so that no session retrieves the attempt meanwhile.
        """
        return self._claim(f"{attempt.name}.lock")

    def claim_copies(self, attempt: Attempt) -> Optional[FileClaim]:
        """Take the claim of the attempt's copies, or return ``None`` while another holds it.

        A session that copies files of an attempt, or removes its copies, holds it until the end:
        another one does neither, nor changes the run's input folder. It isn't ``claim``: the
        run can end, and be retrieved, during its copy.
        """
        return self._claim(f"{attempt.name}.copies.lock")

    def _claim(self, name: str) -> Optional[FileClaim]:
        with self.reading() as db:
            _, _, file = db.execute("PRAGMA database_list").fetchone()
        folder = Path(file).with_name(f"{Path(file).name}-transfers")
        folder.mkdir(exist_ok=True)
        return try_claim(folder / name)

    def attempts(self, run_id: str) -> tuple[RunRecord, ...]:
        """Return the records of the run's attempts recorded here, by number.

        Return none for a run that isn't recorded. A run taken over from another computer can
        lack its first attempts.
        """
        rows = self.fetch(_Row, f"{_SELECT} WHERE runs.id = ? ORDER BY attempts.number", (run_id,))
        return tuple(map(_record, rows))

    def unfinished(self, machine: str) -> tuple[RunRecord, ...]:
        """Return the attempts on ``machine`` whose execution goes on, for its checking job.

        An attempt is there once a provider has read its state, and until that state has ended,
        the user abandons or removes it, or another computer or app takes it over.
        """
        records = self._on(machine)
        return tuple(
            record
            for record in records
            if record.execution is not None
            and not record.execution.execution.ended
            and not let_go(record.transfer)
        )

    def ended(self, machine: str) -> tuple[RunRecord, ...]:
        """Return the attempts on ``machine`` whose execution has ended, by run then number.

        An attempt that the user abandoned isn't there: nothing of it is retrieved.
        """
        records = self._on(machine)
        return tuple(
            record
            for record in records
            if record.execution is not None
            and record.execution.execution.ended
            and record.transfer is not TransferState.abandoned
        )

    def waiting(self, machine: str) -> tuple[RunRecord, ...]:
        """Return the attempts on ``machine`` that wait for their cores, in their launch order.

        The attempts moved ahead come first, the last moved first, then the others in the order
        recorded here. The checks launch them in this order: a smaller run may still pass one
        that doesn't fit, except the last one moved: its cores are kept for it. The line is this
        app's: a run of another computer or app can take the cores first. A place is not a promise.
        """
        rows = self.fetch(
            _Row,
            f"{_SELECT} WHERE runs.machine = ? ORDER BY attempts.ahead IS NULL, "
            "attempts.ahead DESC, runs.created_at, runs.id, attempts.number",
            (machine,),
        )
        return tuple(record for record in map(_record, rows) if waits_for_cores(record))

    def cannot_start_yet(self, machine: str) -> dict[str, Optional[str]]:
        """Return why each waiting attempt on ``machine`` can't start yet, by the attempt's name.

        Its last launch failed, such as on a full disk, and its app tries again. An attempt that
        only waits for its cores has ``None``. An attempt's name is that of its folder,
        ``Attempt.name``. ``MachinesScreen.show`` takes these texts, by machine.
        """
        return {
            record.attempt.name: None if record.execution is None else record.execution.reason
            for record in self.waiting(machine)
        }

    def move_ahead(self, attempt: Attempt) -> bool:
        """Move the attempt to the front of its machine's line; return whether it waits there.

        The app keeps the cores that it may use for it, no longer for one moved before.

        Nothing is written for an attempt that doesn't wait for its cores, read in the same
        statement: one that a launch or the user changed meanwhile stays as it is.
        """
        with self.connection() as db:
            moved = db.execute(
                """
                UPDATE attempts SET ahead = (SELECT COALESCE(MAX(ahead), 0) + 1 FROM attempts)
                WHERE run_id = ? AND number = ? AND EXISTS (
                    SELECT 1 FROM states
                    WHERE states.run_id = attempts.run_id AND states.number = attempts.number
                    AND states.execution = ? AND states.transfer NOT IN (?, ?, ?)
                )
                """,
                (
                    attempt.run_id,
                    attempt.number,
                    ExecutionState.waiting_for_cores.value,
                    TransferState.abandoned.value,
                    TransferState.taken_over.value,
                    TransferState.removed.value,
                ),
            )
            return moved.rowcount == 1

    def relocate(self, run_id: str, input_folder: LocalPath) -> None:
        """Write ``input_folder`` in the requests of the run and of its attempts, in one go.

        Raise ``KeyError`` for a run that isn't recorded. Call ``RunJobs.relocate`` instead: it
        refuses the change while a job holds the old folder.
        """
        with self.connection() as db:
            run = db.execute("SELECT request FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            db.execute(
                "UPDATE runs SET request = ? WHERE id = ?",
                (_relocated(run["request"], input_folder), run_id),
            )
            for row in db.execute(
                "SELECT number, request FROM attempts WHERE run_id = ?", (run_id,)
            ).fetchall():
                db.execute(
                    "UPDATE attempts SET request = ? WHERE run_id = ? AND number = ?",
                    (_relocated(row["request"], input_folder), run_id, row["number"]),
                )

    def retrieved(self, machine: str) -> tuple[str, ...]:
        """Return the names of the attempts on ``machine`` whose results are retrieved, in order.

        An attempt's name is that of its folders, ``Attempt.name``: ``<run ID>``, ``<run ID>.2``.
        """
        return tuple(
            record.attempt.name
            for record in self._on(machine)
            if record.transfer is TransferState.retrieved
        )

    def followed(self, machine: str) -> tuple[str, ...]:
        """Return the names of the attempts on ``machine`` that these records follow, in order.

        A session or app of this computer sends them, they go on, or have their results on the
        machine, or the user abandoned them and can follow them again. An attempt removed, or taken
        over by another computer or app, isn't there, nor one whose send failed or was canceled, nor
        one sent whose state was never read, nor one whose send the app's stop cut, which only
        Open ends, if the study has the run. When this computer holds one of these on the machine,
        such as after an app that stopped as it took the run over, ``MachinesScreen`` lets the
        user take it over again. An attempt's name is that of its folder, ``Attempt.name``.
        """
        return tuple(
            record.attempt.name
            for record in self._on(machine)
            if _followed(record) and not self._send_cut(record)
        )

    def _send_cut(self, record: RunRecord) -> bool:
        """Return whether nobody carries on the attempt's send: its claim is free.

        So is it for an attempt that a retry has just forgotten.
        """
        if record.transfer not in (TransferState.waiting_to_send, TransferState.sending):
            return False
        with _LOOKING:  # or another session that looks too would pass for the send
            claim = self.claim(record.attempt)
            if claim is None:
                return False
            try:
                # read again, once claimed: a send that has just ended wrote its last state
                now = self.attempt(record.run.id, record.attempt.number)
            except KeyError:
                return True
            finally:
                claim.release()
        return now.transfer is record.transfer

    def holding(self, machine: str) -> tuple[str, ...]:
        """Return the IDs of the runs that hold ``machine`` as it is, in the order recorded here.

        These runs go on, wait, or aren't completely retrieved (``holds_machine``): the
        machine's removal, and a change of its name, address, workspace or kind, wait for
        them (``check_change``).
        """
        holding = (record.run.id for record in self._on(machine) if holds_machine(record))
        return tuple(dict.fromkeys(holding))

    def _on(self, machine: str) -> Iterator[RunRecord]:
        """Return the records of the attempts on ``machine``, in the order recorded here."""
        rows = self.fetch(
            _Row,
            # by time first: a run's ID starts with its label, which sorts its own way
            f"{_SELECT} WHERE runs.machine = ? ORDER BY runs.created_at, runs.id, attempts.number",
            (machine,),
        )
        return map(_record, rows)

    def observe(self, attempt: Attempt, state: RunState) -> None:
        """Write the attempt's execution ``state``, read by a provider, if it is new.

        An observation older than the stored one is dropped: a check that started before a
        cancel can answer after it. An ended state is final, and an unchanged one isn't
        written again. A state read without the run's cores or its memory cap, such as once its
        folder is gone, keeps those read before. A run that still waits keeps the reason of its
        last launch here (``note_launch``), or none: its folder may have another computer's.
        """
        with self.connection() as db:
            if not db.in_transaction:
                # another app on this computer can't write between the read and the write
                db.execute("BEGIN IMMEDIATE")
            stored = _stored(db, attempt)
            if stored is not None:
                if state.observed_at < stored.observed_at or stored.execution.ended:
                    return
                state = attrs.evolve(
                    state,
                    cores=state.cores or stored.cores,
                    memory_cap=state.memory_cap or stored.memory_cap,
                )
                waiting = ExecutionState.waiting_for_cores
                if state.execution is waiting and stored.execution is waiting:
                    state = attrs.evolve(state, reason=stored.reason)
                if attrs.evolve(state, observed_at=stored.observed_at) == stored:
                    return
            db.execute(
                "UPDATE states SET execution = ?, observed_at = ?, native = ?, reason = ?,"
                " exit_code = ?, cores = ?, memory_cap = ? WHERE run_id = ? AND number = ?",
                (
                    state.execution.value,
                    _time(state.observed_at),
                    state.native,
                    state.reason,
                    state.exit_code,
                    state.cores,
                    None if state.memory_cap is None else state.memory_cap.value,
                    attempt.run_id,
                    attempt.number,
                ),
            )
            _event(db, attempt, state.observed_at, "execution", state.execution.value)

    def set_transfer(
        self,
        attempt: Attempt,
        state: TransferState,
        at: datetime,
        reason: Optional[str] = None,
        *,
        unless: Collection[TransferState] = (),
    ) -> None:
        """Write the attempt's transfer ``state`` and its ``reason``, if they changed.

        Nothing is written while the stored state is one of ``unless``, read in the same
        statement: a retrieval that ends never writes over a removal that came first.
        """
        skip = tuple(transfer.value for transfer in unless)
        self._set(attempt, "transfer", at, skip, transfer=state.value, transfer_reason=reason)

    def set_removed_after_retrieval(self, attempt: Attempt) -> None:
        """Note that the attempt's folder was removed from its machine, once all retrieved.

        Its transfer state stays as it is: ``retrieved``, or what the user asked meanwhile.
        """
        with self.connection() as db:
            db.execute(
                "UPDATE states SET removed_after_retrieval = 1 WHERE run_id = ? AND number = ?",
                (attempt.run_id, attempt.number),
            )

    def set_choice(self, attempt: Attempt, choice: Optional[RetrievalChoice]) -> None:
        """Write what the user chose to retrieve; ``None`` forgets it.

        A retrieval that the app's stop cut then goes on with this choice.
        """
        text = None if choice is None else serialization.to_json(choice)
        with self.connection() as db:
            db.execute(
                "UPDATE states SET choice = ? WHERE run_id = ? AND number = ?",
                (text, attempt.run_id, attempt.number),
            )

    def add_received(self, attempt: Attempt, names: Iterable[PurePosixPath]) -> None:
        """Note that the files ``names`` came here whole, beside those noted before."""
        with self.connection() as db:
            received = self.attempt(attempt.run_id, attempt.number).received.union(names)
            db.execute(
                "UPDATE states SET received = ? WHERE run_id = ? AND number = ?",
                (json.dumps(sorted(map(str, received))), attempt.run_id, attempt.number),
            )

    def set_connection(self, attempt: Attempt, state: ConnectionState, at: datetime) -> None:
        """Write whether the app reaches the attempt's machine, if it changed.

        It never changes the attempt's execution state: a dropped connection fails no run.
        """
        self._set(attempt, "connection", at, (), connection=state.value)

    def _set(
        self,
        attempt: Attempt,
        kind: str,
        at: datetime,
        unless: Sequence[str],
        **columns: Optional[str],
    ) -> None:
        """Write ``columns`` of the attempt's states, and the event of ``kind``, if they are new.

        Nothing is written while the stored value of ``kind`` is one of ``unless``, also when
        another app writes it just before.
        """
        # the columns' names are written in this module, never a caller's text
        names = ", ".join(columns)
        assignments = ", ".join(f"{name} = ?" for name in columns)
        values = tuple(columns.values())
        with self.connection() as db:
            key = (attempt.run_id, attempt.number)
            row = db.execute(
                f"SELECT {names} FROM states WHERE run_id = ? AND number = ?",  # noqa: S608 (see above)
                key,
            ).fetchone()
            if row is None:
                raise KeyError(attempt.name)
            if tuple(row) == values or row[kind] in unless:
                return
            kept = ", ".join("?" for _ in unless)
            # the read takes no lock of the file: the condition is read again as it is written
            written = db.execute(
                f"UPDATE states SET {assignments} WHERE run_id = ? AND number = ?"  # noqa: S608 (see above)
                f" AND ifnull({kind}, '') NOT IN ({kept})",
                (*values, *key, *unless),
            )
            if written.rowcount:
                _event(db, attempt, at, kind, str(columns[kind]))


def _relocated(request: str, input_folder: LocalPath) -> str:
    """Return the stored ``request`` with ``input_folder`` as its input folder."""
    stored = serialization.from_json(request, RunRequest)
    return serialization.to_json(attrs.evolve(stored, input_folder=input_folder))


def let_go(transfer: TransferState) -> bool:
    """Return whether this computer no longer follows a run in ``transfer``, whatever its state.

    The user abandoned the run, or removed its folder, or another computer or app took it over. Its
    execution state stays the last one read here, which can still say that it goes on.
    """
    if (
        transfer is TransferState.abandoned
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
    ):
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.sent
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
    ):
        return False
    assert_never(transfer)


@contextlib.contextmanager
def changed_after(records: RunRecordTable) -> Iterator[None]:
    """Emit ``changed`` at the block's end only, once, if this thread wrote in it.

    Enter it before a lock that a write is made under, so that the lock is free by then. On the
    web, a job that emits waits for the session's lock: a click that holds that one, and waits for
    the job's lock, would wait for ever. A block in another one leaves the emission to it.
    """
    late = records._late  # noqa: SLF001 (this module's own)
    if late.written is not None:
        yield
        return
    late.written = False
    try:
        yield
    finally:
        written, late.written = late.written, None
        if written:
            _emit_changed(records)


def _emit_changed(records: RunRecordTable) -> None:
    """Emit ``changed`` here and in the other sessions, by a write that leaves nothing.

    ComposeUI emits only for a commit that changed rows. When the database refuses this write, the
    log says why: the change is recorded already, and the next one shows it. What a slot of the app
    raises reaches the caller, such as a click, except in a job: the job goes on, and keeps its own
    error if it has one. The log then says what the slot raised.
    """
    late = records._late  # noqa: SLF001 (this module's own)
    # a slot can write in a block of its own: the outer value comes back at the end
    outer, late.emitted = late.emitted, False
    try:
        with records.connection() as db:
            db.execute(
                "INSERT INTO runs (id, machine, computer, created_at, request)"
                " VALUES ('', '', '', '', '')"
            )
            db.execute("DELETE FROM runs WHERE id = ''")
    except Exception:
        if late.emitted and current_job() is None:
            raise
        _LOGGER.exception("A change of the runs is recorded, but showing it failed")
    finally:
        late.emitted = outer


def ended_in(
    records: RunRecordTable, transfers: Collection[TransferState]
) -> tuple[RunRecord, ...]:
    """Return the ended attempts of every machine whose transfer state is one of ``transfers``.

    In the order of ``RunRecordTable.ended``. SQLite leaves out the others: a session asks for
    those to retrieve every few seconds, however many runs are recorded.
    """
    ends = tuple(state.value for state in ExecutionState if state.ended)
    states = tuple(transfer.value for transfer in transfers)
    rows = records.fetch(
        _Row,
        f"{_SELECT} WHERE states.execution IN ({', '.join('?' for _ in ends)})"
        f" AND states.transfer IN ({', '.join('?' for _ in states)})"
        " ORDER BY runs.created_at, runs.id, attempts.number",
        (*ends, *states),
    )
    return tuple(map(_record, rows))


def note_taken(records: RunRecordTable, attempt: Attempt, at: datetime) -> None:
    """Write that the attempt taken over is ``sent``, with an event even if it was already.

    The event tells each session and app of a takeover that changes nothing else.
    """
    with records.connection() as db:
        taken = records.attempt(attempt.run_id, attempt.number)
        if taken.transfer is TransferState.sent:
            _event(db, attempt, at, "transfer", TransferState.sent.value)
        records.set_transfer(attempt, TransferState.sent, at)


def last_sent(records: RunRecordTable) -> dict[str, tuple[int, str]]:
    """Return the last event that says ``sent`` of each attempt, by name: its ID and its time.

    A send makes one, and so do each takeover (``note_taken``) and a run followed again. The time
    tells two events with the same ID apart: SQLite gives the ID of a forgotten attempt's event
    again.
    """
    with records.reading() as db:
        rows = db.execute(
            "SELECT run_id, number, max(id), at FROM events"  # ``at`` is the one of max(id)'s row
            " WHERE kind = 'transfer' AND value = ? GROUP BY run_id, number",
            (TransferState.sent.value,),
        ).fetchall()
    return {attempt_name(run_id, number): (event, at) for run_id, number, event, at in rows}


def withdraw(records: RunRecordTable, attempt: Attempt, state: TransferState) -> None:
    """Forget an attempt just recorded in ``state``, before anything of it is sent or retrieved.

    Its run goes with it when it has no other attempt: nothing of the run stays. Nothing is
    forgotten once its transfer state is another one: another session has written it since.
    """
    key = (attempt.run_id, attempt.number)
    with records.connection() as db:
        for table_name in ("events", "attempts"):
            db.execute(
                f"DELETE FROM {table_name} WHERE run_id = ? AND number = ? AND EXISTS"  # noqa: S608 (the tables' names are written here)
                " (SELECT 1 FROM states WHERE run_id = ? AND number = ? AND transfer = ?)",
                (*key, *key, state.value),
            )
        db.execute(
            "DELETE FROM runs WHERE id = ? AND NOT EXISTS"
            " (SELECT 1 FROM attempts WHERE run_id = runs.id)",
            (attempt.run_id,),
        )


def put_back(
    records: RunRecordTable, attempt: Attempt, before: Sequence[RunRecord], at: datetime
) -> None:
    """Undo the record of a takeover of ``attempt``: its run had the attempts ``before``.

    A transfer state that another session has written since ``sent`` stays, such as ``removed``.
    """
    with records.connection() as db:
        db.execute("BEGIN IMMEDIATE")  # another session reads the run before or after, whole
        known = [record for record in before if record.attempt.number == attempt.number]
        if not known:
            withdraw(records, attempt, TransferState.sent)
        for record in known:
            db.execute(
                "UPDATE attempts SET request = ?, folder = ? WHERE run_id = ? AND number = ?",
                (
                    serialization.to_json(record.attempt.request),
                    str(record.attempt.folder),
                    attempt.run_id,
                    attempt.number,
                ),
            )
            records.set_choice(attempt, record.choice)
            records.set_transfer(
                attempt,
                record.transfer,
                at,
                reason=record.transfer_reason,
                unless=tuple(state for state in TransferState if state is not TransferState.sent),
            )
        for record in before[:1]:
            records.relocate(attempt.run_id, record.run.request.input_folder)


def note_before(
    records: RunRecordTable, attempt: Attempt, before: Optional[RetrievedBefore]
) -> None:
    """Note what the attempt had before the retrieval that starts, for one that a stop cuts."""
    with records.connection() as db:
        db.execute(
            "UPDATE states SET retrieved_before = ? WHERE run_id = ? AND number = ?",
            (
                None if before is None else serialization.to_json(before),
                attempt.run_id,
                attempt.number,
            ),
        )


def read_before(records: RunRecordTable, attempt: Attempt) -> Optional[RetrievedBefore]:
    """Return what ``note_before`` noted for the attempt's last retrieval."""
    with records.reading() as db:
        (text,) = db.execute(
            "SELECT retrieved_before FROM states WHERE run_id = ? AND number = ?",
            (attempt.run_id, attempt.number),
        ).fetchone()
    return None if text is None else serialization.from_json(text, RetrievedBefore)


def note_launch(records: RunRecordTable, attempt: Attempt, reason: Optional[str]) -> None:
    """Write why the last launch of a waiting attempt failed, or ``None`` when it didn't.

    Nothing is written once the records say that the attempt no longer waits, read in the same
    statement: one that another session canceled, or read running, meanwhile stays as it is. So
    does one that the user abandoned or removed, or that another computer or app took over: it isn't
    tried again.
    """
    with records.connection() as db:
        db.execute(
            "UPDATE states SET reason = ? WHERE run_id = ? AND number = ? AND execution = ?"
            " AND transfer NOT IN (?, ?, ?) AND reason IS NOT ?",
            (
                reason,
                attempt.run_id,
                attempt.number,
                ExecutionState.waiting_for_cores.value,
                TransferState.abandoned.value,
                TransferState.taken_over.value,
                TransferState.removed.value,
                reason,
            ),
        )


def started_next(records: RunRecordTable, machine: str) -> Optional[RunRecord]:
    """Return the run that the user started next on ``machine``, while it waits for its cores.

    It is the last one moved ahead, and the app keeps its cores for it: ``None`` once a check has
    read that it started, or when this computer lets it go. The cores aren't kept for one moved
    before it: so the user frees them by starting another run next.
    """
    rows = records.fetch(
        _Row,
        f"{_SELECT} WHERE runs.machine = ? AND attempts.ahead IS NOT NULL"
        " ORDER BY attempts.ahead DESC LIMIT 1",
        (machine,),
    )
    return next((record for record in map(_record, rows) if waits_for_cores(record)), None)


def waits_for_cores(record: RunRecord) -> bool:
    """Return whether the attempt of ``record`` waits for its app to launch it on its cores.

    An attempt that this computer let go (``let_go``) doesn't: its app no longer launches it.
    The same rule is in ``RunRecordTable.move_ahead``'s statement.
    """
    # one branch per state, so that mypy refuses a new state without its answer
    if record.execution is None or let_go(record.transfer):
        return False
    execution = record.execution.execution
    if execution is ExecutionState.waiting_for_cores:
        return True
    if (
        execution is ExecutionState.submitting
        or execution is ExecutionState.unknown
        or execution is ExecutionState.pending
        or execution is ExecutionState.running
        or execution is ExecutionState.completed
        or execution is ExecutionState.failed
        or execution is ExecutionState.canceled
        or execution is ExecutionState.timeout
        or execution is ExecutionState.out_of_memory
        or execution is ExecutionState.machine_stopped
    ):
        return False
    assert_never(execution)


# one branch per state, so that mypy refuses a new state without its answer
def holds_machine(record: RunRecord) -> bool:
    """Return whether the run of ``record`` holds its machine: it goes on, or isn't retrieved.

    A run whose send failed or was canceled never started. A run retrieved, removed from the
    machine leaves nothing that this computer still needs there. Nor does a run that the user
    abandoned, or that another computer or app took over, whatever its last state: this computer let
    its machine go.
    """
    transfer = record.transfer
    # as let_go says: named here, so that mypy leaves them out below
    if (
        transfer is TransferState.abandoned
        or transfer is TransferState.taken_over
        or transfer is TransferState.removed
    ):
        return False
    execution = record.execution
    if execution is not None and not execution.execution.ended:
        return True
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
    if transfer is TransferState.retrieved or transfer is TransferState.send_canceled:
        return False
    assert_never(transfer)


def removed_from_machine(record: RunRecord) -> bool:
    """Return whether this computer removed the folder of ``record``'s run from its machine.

    It did once it had every file of the run, or as the user asked: nothing is left there to show
    or retrieve. ``False`` doesn't prove that the folder is there: another computer, or someone
    on the machine, can have removed it. Nor is it known for a canceled send, whose folder can
    stay on a machine that doesn't answer.
    """
    if record.removed_after_retrieval:
        return True
    transfer = record.transfer
    if transfer is TransferState.removed:
        return True
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.sent
        or transfer is TransferState.send_canceled
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.failed
        or transfer is TransferState.destination_missing
        or transfer is TransferState.taken_over
        or transfer is TransferState.abandoned
    ):
        return False
    assert_never(transfer)


def _followed(record: RunRecord) -> bool:
    """Return whether the user can act on the run of ``record`` from here, or its app does."""
    if removed_from_machine(record):
        return False
    transfer = record.transfer
    if transfer is TransferState.failed or transfer is TransferState.send_canceled:
        return record.execution is not None  # a send that ended so started nothing from here
    if transfer is TransferState.sent:
        # without a state, a takeover or a launch was cut: only Open goes on with it, if the
        # study has the run
        return record.execution is not None
    if transfer is TransferState.taken_over or transfer is TransferState.removed:
        return False
    if (
        transfer is TransferState.waiting_to_send
        or transfer is TransferState.sending
        or transfer is TransferState.waiting_for_choice
        or transfer is TransferState.waiting_to_retrieve
        or transfer is TransferState.retrieving
        or transfer is TransferState.retrieved
        or transfer is TransferState.partly_retrieved
        or transfer is TransferState.destination_missing
        or transfer is TransferState.abandoned
    ):
        return True
    assert_never(transfer)


class RunRecords(SqliteDatabase):
    """The database of the run records, shared by every study and session of an app.

    Declare it with ``shared(RunRecords, location=...)``, in a file of its own: a run is
    recorded before it is sent, whether or not the study is saved.
    """

    records = table(RunRecordTable)
    schema_version: ClassVar[int] = 10
    migrations: ClassVar[Mapping[int, Callable[[sqlite3.Connection], None]]] = {
        1: _attempt_states,
        2: _abandoned_state,
        3: _ahead,
        4: _send_canceled_state,
        5: _cores,
        6: _removed_after_retrieval,
        7: _memory_cap,
        8: _choice,
        9: _retrieved_before,
    }


def _time(at: datetime) -> str:
    """Return ``at`` as stored: ISO 8601 text in UTC, refused without a timezone.

    In one zone, the texts sort as the times do: the runs are ordered by their text.
    """
    if at.tzinfo is None:
        msg = f"A recorded time needs a timezone: {at.isoformat()}"
        raise ValueError(msg)
    return at.astimezone(timezone.utc).isoformat()


def _insert_attempt(db: sqlite3.Connection, attempt: Attempt, at: datetime) -> None:
    """Record ``attempt`` of a recorded run, waiting to be sent."""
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
        "INSERT INTO states (run_id, number, transfer, connection) VALUES (?, ?, ?, ?)",
        (
            attempt.run_id,
            attempt.number,
            TransferState.waiting_to_send.value,
            ConnectionState.connected.value,
        ),
    )
    _event(db, attempt, at, "transfer", TransferState.waiting_to_send.value)


def _event(db: sqlite3.Connection, attempt: Attempt, at: datetime, kind: str, value: str) -> None:
    db.execute(
        "INSERT INTO events (run_id, number, at, kind, value) VALUES (?, ?, ?, ?, ?)",
        (attempt.run_id, attempt.number, _time(at), kind, value),
    )


def _stored(db: sqlite3.Connection, attempt: Attempt) -> Optional[RunState]:
    """Return the attempt's stored execution state; raise ``KeyError`` if it isn't recorded."""
    row = db.execute(
        "SELECT execution, observed_at, native, reason, exit_code, cores, memory_cap FROM states"
        " WHERE run_id = ? AND number = ?",
        (attempt.run_id, attempt.number),
    ).fetchone()
    if row is None:
        raise KeyError(attempt.name)
    return _run_state(*row)


def _run_state(  # noqa: PLR0913, PLR0917 (a column each)
    execution: Optional[str],
    observed_at: Optional[str],
    native: Optional[str],
    reason: Optional[str],
    exit_code: Optional[int],
    cores: Optional[str],
    memory_cap: Optional[str],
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
        cores=cores,
        memory_cap=_read_memory_cap(memory_cap),
    )


def _read_memory_cap(value: Optional[str]) -> Optional[MemoryCap]:
    """Return a ``states`` row's memory cap, ``None`` when not known.

    A later version, on the same computer, may write a value that this one doesn't know: the
    run stays readable, as its run folder's ``memory_cap`` file does.
    """
    try:
        return None if value is None else MemoryCap(value)
    except ValueError:
        return None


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
        execution=_run_state(
            row.execution,
            row.observed_at,
            row.native,
            row.reason,
            row.exit_code,
            row.cores,
            row.memory_cap,
        ),
        removed_after_retrieval=bool(row.removed_after_retrieval),
        choice=(
            None if row.choice is None else serialization.from_json(row.choice, RetrievalChoice)
        ),
        received=frozenset(map(PurePosixPath, json.loads(row.received))),
    )
