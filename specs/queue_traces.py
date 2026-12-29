"""Record how the real `RunJobs` and `RunChecks` launch the runs that wait, for `Queue.tla`.

Each trace is a line of runs on a machine that is this computer, in a `HOME` of its own, with two
of its cores: `big` takes both, and each small run takes one. The service of the app checks nothing
by itself: a trace asks for each check, at its step. After each step, it reads the run folders and
the records, and writes them with the spec's variable names: a line of JSON per step, with the name
of the step. `check_specs.py` then asks everystate whether the spec allows each trace. No step is
hidden: else a small run that passes `big` would look like one that the user started next.
"""

from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Optional
from unittest import mock

from bookings_traces import DEADLINE_S, UNTIL_END, own_home, wait_for_run_sh
from records_traces import Computer

from composeui_hpc.app import checks as checks_module
from composeui_hpc.app.records import note_launch, started_next, waits_for_cores
from composeui_hpc.runner.cores import parse_cores
from composeui_hpc.runner.model import (
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider

if TYPE_CHECKING:
    from composeui_hpc.app import RunRecord, RunRecordTable
    from composeui_hpc.runner.model import Attempt, RunRef

#: the runs of the spec: `Big` and `Small` in Queue.cfg
_BIG = "big"
_SMALL = ("a", "b", "c")


class _Trace:
    """The line of one app on a machine of two cores, and its trace."""

    def __init__(self, home: Path) -> None:
        self.cores = tuple(sorted(os.sched_getaffinity(0))[-2:])
        machine = Machine(
            name="machine",
            kind=Local(cores=self.cores),
            workspace=PurePosixPath(home / "workspace"),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
        )
        self.workspace = Path(machine.workspace)
        self.workspace.mkdir()
        self.app = Computer("laptop", home, lambda: machine)
        #: the ID of each run of the spec: a small run that starts again is another run
        self.runs: dict[str, str] = {}
        self.lines: list[dict[str, Any]] = []
        self.log()

    def _folder(self, run: str) -> Path:
        return Path(self.app.records.get(self.runs[run]).attempt.folder)

    def _phase(self, run: str) -> str:
        """Return the run's phase, from the last file written to the first."""
        if run not in self.runs:
            return "new"
        folder = self._folder(run)
        if (folder / "exit_code").exists():
            return "ended" if run == _BIG else "new"
        if (folder / "pid").exists():
            return "running"
        if not (folder / "state").exists():
            return "new"
        return "waiting" if waits_for_cores(self.app.records.get(self.runs[run])) else "launching"

    def _started_next(self) -> Optional[str]:
        """Return the last run started next, as the records keep it, also once it has ended."""
        with self.app.records.reading() as db:
            row = db.execute(
                "SELECT run_id FROM attempts WHERE ahead IS NOT NULL ORDER BY ahead DESC LIMIT 1"
            ).fetchone()
        return None if row is None else str(row[0])

    def log(self, step: Optional[str] = None, *params: str) -> None:
        """Write the runs, the cores and the last run started next, once the spec's `step` ends."""
        phase = {run: self._phase(run) for run in (_BIG, *_SMALL)}
        core = ["none"] * len(self.cores)
        for run, now in phase.items():
            if now == "running":
                for booked in parse_cores((self._folder(run) / "cores").read_text().strip()):
                    core[self.cores.index(booked)] = run
        moved = self._started_next()
        chosen = next((name for name, run_id in self.runs.items() if run_id == moved), "none")
        if phase.get(chosen) == "new":
            chosen = "none"  # a small run that has ended comes back as another one
        stale = False
        if moved is not None:
            record = self.app.records.get(moved)
            stale = waits_for_cores(record) and (Path(record.attempt.folder) / "pid").exists()
        state = {"phase": phase, "core": core, "chosen": chosen, "stale": stale}
        line: dict[str, Any] = {"state": state}
        if step is not None:
            line["action"] = step
        if params:
            line["params"] = list(params)
        self.lines.append(line)

    def run(self, name: str) -> None:
        """Start the run: `big` on both cores, a small one on one."""
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", UNTIL_END)),
            input_folder=LocalPath(str(self.app.folder)),
            resources=Resources(threads=len(self.cores) if name == _BIG else 1),
            keep_on_machine=True,
        )
        launch, trace = PlainProvider.launch, self

        def launches(provider: PlainProvider, attempt: Attempt) -> RunRef:
            trace.runs[name] = attempt.run_id
            trace.log("Send", name)
            return launch(provider, attempt)

        with mock.patch.object(PlainProvider, "launch", launches):
            self.app.done(self.app.jobs.run(request))
        launched = self.runs.get(name) == self.app.study[-1]
        self.runs[name] = self.app.study[-1]
        self.log("Launch" if launched else "Send", name)  # no launch while the cores are kept

    def start_next(self, name: str) -> None:
        """Click "Start next" on the run."""
        self.app.jobs.start_next(self.runs[name])
        self.log("StartNext", name)

    def check(self) -> None:
        """Read the runs' states and launch those that wait, as the app's service does."""
        names = {run_id: name for name, run_id in self.runs.items()}

        def reads(records: RunRecordTable, machine: str) -> Optional[RunRecord]:
            found = started_next(records, machine)
            if records.waiting(machine) or self.lines[-1]["state"]["stale"]:
                self.log("Check")
            return found

        def notes(records: RunRecordTable, attempt: Attempt, reason: Optional[str]) -> None:
            note_launch(records, attempt, reason)  # once for each run of the line, tried or not
            self.log("Try", names[attempt.run_id])

        patches = mock.patch.multiple(checks_module, started_next=reads, note_launch=notes)
        with patches:
            self.app.checks.check(self.app.records)

    def end(self, name: str) -> None:
        """Let the run's command end, and wait until its folder says so."""
        (self._folder(name) / "end").touch()
        ref = self.app.records.get(self.runs[name]).ref
        self.app.provider.wait(ref, poll=0.05, timeout=DEADLINE_S)
        self.log("End", name)

    def stop(self) -> None:
        """End the runs that go on, close the app, then wait for the end of each `run.sh`."""
        for name in self.runs:
            (self._folder(name) / "end").touch()
        self.app.close()
        wait_for_run_sh(self.workspace)


def _two_run_and_big_waits(trace: _Trace) -> None:
    for name in ("a", "b", _BIG):
        trace.run(name)


def _kept_for_the_run_started_next(trace: _Trace) -> None:
    """Start `big` next: it starts before a run that waits, and before one sent since."""
    _two_run_and_big_waits(trace)
    trace.run("c")
    trace.start_next(_BIG)
    trace.end("a")
    trace.check()
    trace.run("a")
    trace.check()
    trace.end("b")
    trace.check()
    trace.end(_BIG)
    trace.run("b")  # the records say that `big` waits until a check reads it: `b` waits too
    trace.check()


def _passed_without_a_click(trace: _Trace) -> None:
    """Leave the line as it is: small runs pass `big`, until none is left."""
    _two_run_and_big_waits(trace)
    trace.run("c")
    trace.end("a")
    trace.check()
    trace.end("b")
    trace.run("a")
    trace.end("c")
    trace.end("a")
    trace.check()
    trace.end(_BIG)


def _freed_by_another_started_next(trace: _Trace) -> None:
    """Start `big` next, then a small run: the others pass `big` again."""
    _two_run_and_big_waits(trace)
    trace.run("c")
    trace.start_next(_BIG)
    trace.end("a")
    trace.check()
    trace.start_next("c")
    trace.check()
    trace.end("b")
    trace.run("b")  # the records say that `c` waits until a check reads it: `b` waits too
    trace.check()


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in (
        _kept_for_the_run_started_next,
        _passed_without_a_click,
        _freed_by_another_started_next,
    ):
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home:
            trace = _Trace(home)
            try:
                steps(trace)
            finally:
                trace.stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files
