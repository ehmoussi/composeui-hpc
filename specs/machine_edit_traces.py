"""Record how the real jobs take a machine that the user edits, as traces of `MachineEdit.tla`.

Each trace is one run on a machine that is this computer, in a `HOME` of its own. The machine is
in a real `machines.json`. It has no address: its workspace stands for the one of the spec. An edit
moves it to another folder, through `update_machines` and `check_change`, as an app does. A trace
makes the edit just before the write of the records that holds the machine, the last moment that
allows it. No trace removes the machine: the app's own can't be. After each step, it reads the
file, the records and the two workspaces, and writes them with the spec's variable names: a line
of JSON per step. `check_specs.py` then asks everystate whether the spec allows each trace.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from unittest import mock

import attrs
from bookings_traces import UNTIL_END, own_home, wait_for_run_sh
from records_traces import Computer

from composeui_hpc.app.records import RunRecordTable
from composeui_hpc.runner.machines import (
    MachinesError,
    check_change,
    load_machines,
    update_machines,
)
from composeui_hpc.runner.model import (
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
    TransferState,
)
from composeui_hpc.runner.providers import PlainProvider, ProviderError, RequestRefusedError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from composeui_hpc.runner.model import RunRef
    from composeui_hpc.runner.providers import ObservedRun, StoredRun


class _Trace:
    """One run, `new` or `there` in the spec, the machine that the user edits, and the trace."""

    def __init__(self, home: Path, run: str) -> None:
        self.run = run
        self.workspaces = {name: home / name for name in ("a", "b")}
        for workspace in self.workspaces.values():
            workspace.mkdir()
        self.given = Machine(
            name="machine",
            kind=Local(),
            workspace=PurePosixPath(self.workspaces["a"]),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
        )
        self.file = home / "machines.json"
        self.app = Computer("laptop", home, lambda: load_machines(self.file, self.given)[0])
        self.desk = Computer("desk", home, lambda: self.given)
        self.lines: list[dict[str, Any]] = []

    def request(self) -> RunRequest:
        """Return the request of a run that goes on until the trace ends it."""
        return RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", UNTIL_END)),
            input_folder=LocalPath(str(self.app.folder)),
            resources=Resources(threads=1),
            keep_on_machine=True,
        )

    def _place(self) -> str:
        """Return the workspace that has a run folder: a trace has one run at a time."""
        for name, workspace in self.workspaces.items():
            if any(workspace.iterdir()):
                return name
        return "nowhere"

    def log(self) -> None:
        """Write the machine, and whether the run holds it and where it is."""
        machine = Path(load_machines(self.file, self.given)[0].workspace)
        place, held = {"new": "nowhere", "there": "a"}, {"new": False, "there": False}
        place[self.run] = self._place()
        held[self.run] = bool(self.app.records.holding("machine"))
        self.lines.append({"state": {"machine": machine.name, "place": place, "held": held}})

    def edit(self, to: str, *, refused: bool = False) -> None:
        """Move the machine to the workspace `to`, as the app's dialog does."""

        def change(machines: tuple[Machine, ...]) -> list[Machine]:
            new = attrs.evolve(machines[0], workspace=PurePosixPath(self.workspaces[to]))
            check_change(machines[0], new, self.app.records.holding("machine"))
            return [new]

        try:
            update_machines(self.file, self.given, change)
        except MachinesError:
            if not refused:
                raise
        else:
            if refused:
                msg = "the edit of a machine that a run holds was allowed"
                raise RuntimeError(msg)
        self.log()

    def edited_before(self, write: str) -> Any:  # noqa: ANN401 (mock's own patch)
        """Move the machine to `b` just before the records' `write`, which holds it.

        For `set_transfer`, it is the first one to `sent`.
        """
        real, trace = getattr(RunRecordTable, write), self
        edited: list[None] = []

        def edit_first(records: RunRecordTable, *args: Any, **options: Any) -> None:  # noqa: ANN401 (the method's)
            if not edited and (write != "set_transfer" or args[1] is TransferState.sent):
                edited.append(None)
                trace.edit("b")
            real(records, *args, **options)

        return mock.patch.object(RunRecordTable, write, edit_first)

    def sends(self) -> Any:  # noqa: ANN401 (mock's own patch)
        """Write a line before and after the send, with an edit refused in between."""
        send, trace = PlainProvider.send, self

        def sent(provider: PlainProvider, attempt: Any, *args: Any) -> None:  # noqa: ANN401 (send's)
            trace.log()
            trace.edit("b", refused=True)
            send(provider, attempt, *args)
            trace.log()

        return mock.patch.object(PlainProvider, "send", sent)

    def refused(self, job: Any) -> None:  # noqa: ANN401 (a job of any result)
        """Wait for a job that the edit makes fail."""
        outcome = self.app.outcome(job)
        if not isinstance(outcome, RequestRefusedError):
            msg = f"the job went on with a machine that changed: {outcome}"
            raise RuntimeError(msg)  # noqa: TRY004 (what the job did, not an argument)
        self.log()

    def abandon(self) -> None:
        """Let the machine go."""
        self.app.jobs.abandon(self.app.study[-1])
        self.log()

    def stored(self) -> StoredRun:
        """Return the run on the machine, as the Machines screen reads it."""
        return self.app.jobs.provider("machine").stored_runs().runs[0]

    def stop(self) -> None:
        """End the run, close the apps, then wait for the end of its `run.sh`."""
        for workspace in self.workspaces.values():
            for folder in workspace.glob("*/request.json"):
                (folder.parent / "end").touch()
        self.app.close()
        self.desk.close()
        for workspace in self.workspaces.values():
            wait_for_run_sh(workspace)


def _start(trace: _Trace) -> None:
    """Refuse a run whose machine moved, start it once it is back, then move the machine."""
    trace.log()
    with trace.edited_before("add"):
        trace.refused(trace.app.jobs.run(trace.request()))
    trace.edit("a")
    with trace.sends():
        trace.app.done(trace.app.jobs.run(trace.request()))
    trace.abandon()
    trace.edit("b")


def _retry(trace: _Trace) -> None:
    """Do the same with the next attempt of a run whose send failed."""
    with mock.patch.object(PlainProvider, "send", side_effect=ProviderError("no space")):
        trace.app.outcome(trace.app.jobs.run(trace.request()))
    run_id = trace.app.study[0]
    trace.log()
    with trace.edited_before("add_attempt"):
        trace.refused(trace.app.jobs.retry(run_id, Resources(threads=1)))
    trace.edit("a")
    with trace.sends():
        trace.app.done(trace.app.jobs.retry(run_id, Resources(threads=1)))


def _take_over(trace: _Trace) -> None:
    """Refuse the takeover of a run whose machine moved, then take it over."""
    trace.desk.done(trace.desk.jobs.run(trace.request()))
    trace.log()
    stored = trace.stored()
    with trace.edited_before("add"):
        trace.refused(trace.app.jobs.take_over(stored, trace.app.folder))
    trace.edit("a")
    trace.app.done(trace.app.jobs.take_over(stored, trace.app.folder))
    trace.log()
    trace.edit("b", refused=True)


def _take_back(trace: _Trace) -> None:
    """Refuse the takeover of a run that this computer had, then take it back."""
    trace.app.done(trace.app.jobs.run(trace.request()))
    trace.desk.done(trace.desk.jobs.take_over(trace.stored(), trace.desk.folder))
    trace.app.checks.check(trace.app.records)  # it reads that the desktop holds the run
    trace.log()
    stored = trace.stored()
    with trace.edited_before("set_transfer"):
        trace.refused(trace.app.jobs.take_over(stored, trace.app.folder))
    trace.edit("a")
    trace.app.done(trace.app.jobs.take_over(stored, trace.app.folder))
    trace.log()
    trace.edit("b", refused=True)


def _read_back(trace: _Trace) -> None:
    """Move the machine as a check reads that this computer holds the run again."""
    trace.app.done(trace.app.jobs.run(trace.request()))
    ref = trace.app.records.get(trace.app.study[0]).ref
    laptop = trace.app.jobs.provider("machine")
    trace.desk.done(trace.desk.jobs.take_over(trace.stored(), trace.desk.folder))
    observe = PlainProvider.observe
    second = 2  # the check reads the holder, then reads it again before it records it
    reads: list[None] = []

    def taken_back_at_the_second(
        provider: PlainProvider, refs: Sequence[RunRef]
    ) -> dict[RunRef, ObservedRun]:
        reads.append(None)
        if len(reads) == second:  # another window of the app takes the run back
            trace.log()
            laptop.take_over(ref)
        return observe(provider, refs)

    with (
        trace.edited_before("set_transfer"),
        mock.patch.object(PlainProvider, "observe", taken_back_at_the_second),
    ):
        trace.app.checks.check(trace.app.records)
    trace.log()
    trace.edit("a")


def _follow_again(trace: _Trace) -> None:
    """Refuse to follow again an abandoned run whose machine moved, then follow it."""
    trace.app.done(trace.app.jobs.run(trace.request()))
    run_id = trace.app.study[0]
    trace.app.checks.check(trace.app.records)
    trace.abandon()
    with trace.edited_before("set_transfer"):
        trace.refused(trace.app.jobs.follow_again(run_id))
    trace.edit("a")
    trace.app.done(trace.app.jobs.follow_again(run_id))
    trace.log()
    trace.edit("b", refused=True)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    # the jobs that the edits make fail are expected: ComposeUI would log each one's traceback
    logging.getLogger("COMPOSEUI").setLevel(logging.CRITICAL)
    files = []
    for steps, run in (
        (_start, "new"),
        (_retry, "new"),
        (_take_over, "there"),
        (_take_back, "there"),
        (_read_back, "there"),
        (_follow_again, "there"),
    ):
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = _Trace(home, run)
            try:
                steps(trace)
            finally:
                trace.stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files
