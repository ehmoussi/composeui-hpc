"""Record starts of runs of the real `SlurmProvider` as traces of `SlurmStart.tla`.

Each trace sends one run to a cluster, with a `HOME` of its own, then launches, cancels, checks or
removes it. The commands of SLURM are the fake ones of `composeui_hpc.testing`: a job really runs
`run.sh`. After each step, the trace reads the run folder and the jobs from outside the code, and
writes them with the spec's variable names, a line of JSON per step. `check_specs.py` then asks
everystate whether the spec allows each trace.

The spec's other variables, such as the steps of a cancel, are left out of the lines. It needs
Linux, as the fake SLURM does.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Optional
from unittest import mock

from bookings_traces import DEADLINE_S, own_home, wait_until

from composeui_hpc.runner.bookings import BookingError
from composeui_hpc.runner.model import (
    Command,
    Environment,
    LocalPath,
    Machine,
    Resources,
    RunRef,
    RunRequest,
    Slurm,
)
from composeui_hpc.runner.providers import ProviderError, SlurmProvider
from composeui_hpc.runner.transport import LocalTransport
from composeui_hpc.testing import fake_slurm
from composeui_hpc.testing._slurm import Cluster

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from composeui_hpc.testing import FakeSlurm

#: the command: it notes that it starts, and ends once the file `end` is in its run folder
_COMMAND = """echo started >> ../starts
while [ -e ../request.json ] && [ ! -e ../end ]; do sleep 0.02; done"""
#: what a job is for the spec while SLURM has it; it is "over" in each other state
_GOES_ON = {"PENDING": "pending", "RUNNING": "running", "COMPLETING": "completing"}
#: `squeue` in place of the fake one: it shows nothing while the file `unseen` exists
_SQUEUE = """#!/bin/sh
[ ! -e {unseen} ] || exit 0
exec {squeue} "$@"
"""
#: `sbatch`, which submits, then says that it refuses, while the file `unseen` exists
_SBATCH = """#!/bin/sh
{sbatch} "$@" || exit
[ ! -e {unseen} ] || {{ echo "sbatch: error: misread" >&2; exit 1; }}
"""


def slurm_provider(
    home: Path, setup: tuple[str, ...] = (), cancel_grace: float = DEADLINE_S
) -> SlurmProvider:
    """Return the provider of a cluster whose login node is this computer."""
    machine = Machine(
        name="cluster",
        kind=Slurm(address="login"),
        workspace=PurePosixPath(home / "workspace"),
        tmpdir=PurePosixPath(home),
        environments=(Environment(name="any", path=PurePosixPath("/usr"), setup=setup),),
    )
    return SlurmProvider(machine, LocalTransport(), computer="desk", cancel_grace=cancel_grace)


def shell_request(home: Path, command: str, limit_s: Optional[int] = None) -> RunRequest:
    """Return the request of a run whose command is a shell script."""
    return RunRequest(
        machine="cluster",
        environment="any",
        command=Command("sh", ("-c", command)),
        input_folder=LocalPath(str(home)),
        resources=Resources(time_limit_s=limit_s),
    )


@contextlib.contextmanager
def own_slurm(home: Path) -> Iterator[FakeSlurm]:
    """Give the trace a fake SLURM, and end its jobs after."""
    with fake_slurm(home / "slurm") as slurm:
        try:
            yield slurm
        finally:
            cluster = Cluster(slurm.folder)
            for number in cluster.jobs():
                cluster.end(number, "CANCELLED")


class _Trace:
    """One run on a cluster, and its trace."""

    def __init__(self, home: Path, slurm: FakeSlurm) -> None:
        self.slurm = slurm
        self.unseen = home / "unseen"
        self.provider = slurm_provider(home, cancel_grace=1)
        self.attempt = self.provider.new_attempt(shell_request(home, _COMMAND))
        self.ref = RunRef("cluster", self.attempt.folder)
        self.folder = Path(self.attempt.folder)
        self.canceled = False
        self.lines: list[dict[str, Any]] = []
        self.provider.send(self.attempt)
        self.log()

    def jobs(self) -> dict[str, str]:
        """Return the state of each job of the spec."""
        found = {"job1": "none", "job2": "none"}
        for number, job in Cluster(self.slurm.folder).jobs().items():
            state = _GOES_ON.get(job["state"], "over")
            hidden = state == "pending" and self.unseen.exists()
            found[f"job{number}"] = "unseen" if hidden else state
        return found

    def _claim(self) -> str:
        """Return who has the claim, as the spec names it."""
        words = (self.folder / "claim").read_text().split() if self.has("claim") else []
        if not words:
            return "nobody"
        return f"job{words[1]}" if words[0] == "job" else "cancel"

    def has(self, name: str) -> bool:
        """Return whether a file is in the run folder."""
        return (self.folder / name).exists()

    def log(self) -> None:
        """Write the run as its files and SLURM say it now."""
        state: dict[str, Any] = {"job": self.jobs(), "canceled": self.canceled}
        if self.folder.exists():
            starts = self.folder / "starts"
            state.update(
                folder="there",
                tried=self.has("launched"),
                claim=self._claim(),
                asked=self.has("cancel_requested"),
                exited=self.has("exit_code"),
                starts=len(starts.read_text().split()) if starts.exists() else 0,
                settled=self.has("claim") and "settled" in (self.folder / "claim").read_text(),
            )
        else:
            state["folder"] = "gone"
        self.lines.append({"state": state})

    def launch(self) -> None:
        """Submit the run."""
        self.provider.launch(self.attempt)

    def refused(self) -> None:
        """Submit the run, which SLURM or the run folder refuses."""
        with contextlib.suppress(ProviderError, BookingError):
            self.launch()
            msg = "the launch passed"
            raise AssertionError(msg)

    def computes(self) -> None:
        """Wait until the command has started."""
        wait_until(lambda: self.has("starts"))
        self.log()

    def over(self, *jobs: str) -> None:
        """Wait until jobs have ended."""
        wait_until(lambda: all(self.jobs()[job] == "over" for job in jobs))
        self.log()

    def cancel(self) -> None:
        """Cancel the run."""
        self.provider.cancel(self.ref)
        self.canceled = True
        self.log()

    def check(self) -> None:
        """Read the run's state, which can settle its claim."""
        self.provider.states([self.ref])
        self.log()

    def remove(self) -> None:
        """Remove the run's folder."""
        self.provider.remove(self.ref)
        self.log()


def _ends_and_goes(trace: _Trace) -> None:
    """Run the command to its end, then remove the run."""
    trace.launch()
    trace.computes()
    (trace.folder / "end").touch()
    trace.over("job1")
    trace.check()
    trace.remove()


def _refused_then_launched(trace: _Trace) -> None:
    """Refuse the first submission: the run waits, and the second one is its first job."""
    trace.slurm.refuse("Invalid qos specification")
    trace.refused()
    trace.log()
    trace.slurm.work()
    trace.launch()
    trace.computes()


def _refused_then_removed(trace: _Trace) -> None:
    """Remove a run that SLURM never took."""
    trace.slurm.refuse("Invalid qos specification")
    trace.refused()
    trace.log()
    trace.remove()


def _loses_its_answer(trace: _Trace) -> None:
    """Lose the answer of `sbatch`: the launch finds the job by its name."""
    trace.slurm.lose_answers()
    trace.launch()
    trace.computes()


def _never_submitted(trace: _Trace) -> None:
    """Get no answer, and no job: the run stays submitted for all, until a cancel claims it."""
    trace.slurm.refuse("Socket timed out on send/recv operation")
    trace.refused()
    trace.log()
    trace.check()
    trace.cancel()
    trace.remove()


def _submitted_twice(trace: _Trace) -> None:
    """Take a job for a refusal, and submit again: one job alone starts the command."""
    trace.slurm.hold()
    trace.unseen.touch()
    trace.refused()
    trace.log()
    trace.refused()
    trace.log()
    trace.unseen.unlink()
    trace.log()
    trace.slurm.go()
    wait_until(lambda: sorted(trace.jobs().values()) == ["over", "running"])
    trace.computes()


def _submitted_twice_then_canceled(trace: _Trace) -> None:
    """Cancel a run with two jobs in the queue: neither starts the command."""
    trace.slurm.hold()
    trace.unseen.touch()
    trace.refused()
    trace.refused()
    trace.log()
    trace.unseen.unlink()
    trace.log()
    trace.cancel()


def _computes_after_a_misread_answer(trace: _Trace) -> None:
    """Let the job of a submission taken for a refusal run: a launch adds no second one."""
    trace.unseen.touch()
    trace.refused()
    trace.unseen.unlink()
    trace.computes()
    trace.refused()
    trace.check()
    trace.cancel()


def _canceled_while_unseen(trace: _Trace) -> None:
    """Cancel a run whose job SLURM shows later: the job starts, and finds the claim."""
    trace.slurm.hold()
    trace.unseen.touch()
    trace.refused()
    trace.log()
    trace.cancel()
    trace.unseen.unlink()
    trace.log()
    trace.slurm.go()
    trace.over("job1")
    trace.remove()


def _canceled_before_its_launch(trace: _Trace) -> None:
    """Cancel a run that waits: a launch refuses it."""
    trace.cancel()
    trace.refused()
    trace.log()


def _canceled_in_the_queue(trace: _Trace) -> None:
    """Cancel a pending run, twice: its job leaves the queue."""
    trace.slurm.hold()
    trace.launch()
    trace.log()
    trace.cancel()
    trace.cancel()
    trace.check()


def _canceled_as_it_computes(trace: _Trace) -> None:
    """Cancel a run that computes."""
    trace.launch()
    trace.computes()
    trace.cancel()
    trace.over("job1")
    trace.remove()


def _ended_in_the_queue(trace: _Trace) -> None:
    """End a pending job by hand: the check settles the run."""
    trace.slurm.hold()
    trace.launch()
    trace.log()
    trace.slurm.end(trace.folder.name, "CANCELLED")
    trace.log()
    trace.check()
    trace.remove()


def _loses_its_node(trace: _Trace) -> None:
    """Stop the node of a run that computes: nothing writes its end."""
    trace.launch()
    trace.computes()
    trace.slurm.end(trace.folder.name, "NODE_FAIL")
    trace.over("job1")
    trace.check()


#: the traces, each with a `HOME` and a SLURM of its own
_TRACES: tuple[Callable[[_Trace], None], ...] = (
    _ends_and_goes,
    _refused_then_launched,
    _refused_then_removed,
    _loses_its_answer,
    _never_submitted,
    _submitted_twice,
    _submitted_twice_then_canceled,
    _computes_after_a_misread_answer,
    _canceled_while_unseen,
    _canceled_before_its_launch,
    _canceled_in_the_queue,
    _canceled_as_it_computes,
    _ended_in_the_queue,
    _loses_its_node,
)


@contextlib.contextmanager
def _late_queue(home: Path) -> Iterator[None]:
    """Put first on `PATH` the `squeue` and `sbatch` that can hide a job."""
    tools = home / "tools"
    tools.mkdir()
    fake = {name: shutil.which(name) for name in ("squeue", "sbatch")}
    for name, text in (("squeue", _SQUEUE), ("sbatch", _SBATCH)):
        (tools / name).write_text(text.format(unseen=home / "unseen", **fake))
        (tools / name).chmod(0o700)
    with mock.patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}):
        yield


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in _TRACES:
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home, own_slurm(home) as slurm, _late_queue(home):
            trace = _Trace(home, slurm)
            steps(trace)
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files
