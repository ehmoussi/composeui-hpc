"""The app of the tests: a main view that no toolkit shows, its ``RunJobs``, and the fake solver.

Each test runs the fake solver of ``examples/`` for real, detached: on this computer, or over
the fake ``ssh``.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Optional, Union

import attrs
from composeui.core.view import MainView

from composeui_hpc.app import RunJobs
from composeui_hpc.runner.model import (
    Command,
    EarlierInput,
    ExecutionState,
    LocalPath,
    Machine,
    Resources,
    RunRequest,
    RunState,
    TransferState,
)

if TYPE_CHECKING:
    from composeui.core.jobs import Job

    from composeui_hpc.app import RunRecord, RunRecordTable
    from composeui_hpc.runner.model import Attempt
    from composeui_hpc.runner.transfers import FileList

SOLVER = Path(__file__).resolve().parents[2] / "examples" / "solver.py"
DEADLINE_S = 30
GATE = "release"  # the file in the run folder that lets a held solver end


class App:
    """A main view that no toolkit shows, its ``RunJobs``, and the run IDs of its study."""

    def __init__(  # noqa: PLR0913 (each setting is a keyword argument with a default)
        self,
        records: RunRecordTable,
        machine: Machine,
        main_view: Optional[MainView] = None,
        *,
        computer: str = "laptop",
        case: Optional[Path] = None,
        results: str = "results",
        remote_log: Optional[Callable[[Attempt], Path]] = None,
    ) -> None:
        """Start and follow the runs of ``machine`` in ``records``, checked every 50 ms.

        ``computer`` names the computer that the app runs on. ``case`` is the input folder of
        the runs that ``run`` starts: their results go to its folder ``results``.
        """
        self.records = records
        self.machine = machine
        self.case = case
        self.main_view = MainView() if main_view is None else main_view
        self.study: list[str] = []
        #: the name and the transfer state of each attempt that ``transfer_ended`` was called for
        self.ended: list[tuple[str, TransferState]] = []
        #: called after each ``transfer_ended``, in its job's thread: a test can hold it there
        self.on_ended: Callable[[RunRecord], None] = lambda _: None
        self.jobs = RunJobs(
            self.main_view,
            records,
            lambda: [self.machine],
            self.study.append,
            computer=computer,
            every=0.05,
            retry_delay=0.01,
            results=results,
            transfer_ended=self._transfer_ended,
            remote_log=remote_log,
        )

    def wait(self, until: Callable[[], bool]) -> None:
        """Hand the jobs' results to the main thread until ``until()`` is true."""
        self.main_view.jobs.wait(DEADLINE_S, until=until)

    def _transfer_ended(self, record: RunRecord) -> None:
        self.ended.append((record.attempt.name, record.transfer))
        self.on_ended(record)

    def run(
        self,
        *solver_args: str,
        inputs: Union[FileList, None] = None,
        threads: int = 1,
        earlier_inputs: tuple[EarlierInput, ...] = (),
        keep_on_machine: bool = False,
        allowed_cores: Optional[tuple[int, ...]] = None,
    ) -> str:
        """Start the solver, wait for the start's outcome, and return the run's ID."""
        folder = None if self.case is None else LocalPath(str(self.case))
        started = attrs.evolve(
            request(
                *solver_args, threads=threads, input_folder=folder, allowed_cores=allowed_cores
            ),
            earlier_inputs=earlier_inputs,
            keep_on_machine=keep_on_machine,
        )
        run_id = self.outcome(self.jobs.run(started, inputs))
        assert isinstance(run_id, str), run_id
        return run_id

    def outcome(self, job: Optional[Job[Any, Any]]) -> object:
        """Wait for the job's end; return its result, or the error it failed with."""
        assert job is not None
        outcome: list[object] = []
        job.finished.connect(outcome.append)
        job.failed.connect(outcome.append)
        self.wait(lambda: bool(outcome))
        return outcome[0]

    def wait_for(self, run_id: str, *wanted: ExecutionState) -> RunState:
        """Wait until the run's recorded execution state is one of ``wanted``, and return it."""

        def reached() -> bool:
            execution = self.records.get(run_id).execution
            return execution is not None and execution.execution in wanted

        self.wait(reached)
        execution = self.records.get(run_id).execution
        assert execution is not None
        return execution

    def wait_for_transfer(self, run_id: str, *wanted: TransferState) -> RunRecord:
        """Wait until the run's recorded transfer state is one of ``wanted``; return the record."""
        self.wait(lambda: self.records.get(run_id).transfer in wanted)
        return self.records.get(run_id)

    def folder(self, run_id: str) -> Path:
        """Return the run's folder: the fake machine shares this file system."""
        return Path(self.records.get(run_id).attempt.folder.as_posix())


def request(
    *solver_args: str,
    machine: str = "server",
    threads: int = 1,
    input_folder: Optional[LocalPath] = None,
    allowed_cores: Optional[tuple[int, ...]] = None,
) -> RunRequest:
    """Return a request of the fake solver with ``solver_args``.

    Without ``input_folder``, the run's input folder doesn't exist: its results aren't
    retrieved (``destination_missing``).
    """
    return RunRequest(
        machine=machine,
        environment="dev",
        command=Command(sys.executable, (str(SOLVER), *solver_args)),
        input_folder=input_folder or LocalPath("/home/user/case"),
        resources=Resources(threads=threads, allowed_cores=allowed_cores),
    )
