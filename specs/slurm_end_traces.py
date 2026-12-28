"""Record ends of runs of the real `SlurmProvider` as traces of `SlurmEnd.tla`.

Each trace starts one run on a cluster, with a `HOME` of its own, and makes it end in one way: by
itself, at its time limit, by cancels, or by SLURM. The commands of SLURM are the fake ones of
`composeui_hpc.testing`: a job really runs `run.sh` and `watch.py`. After each step, the trace reads
the run folder and the job from outside the code, then the state that the provider shows, and writes
them with the spec's variable names, a line of JSON per step. `check_specs.py` then asks everystate
whether the spec allows each trace.

The spec's other variables, such as the steps of a cancel, are left out of the lines. It needs
Linux, as the fake SLURM does.
"""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from bookings_traces import DEADLINE_S, goes_on, own_home, wait_until
from run_end_traces import COMMAND, HOLDS_CLOCK, LEAVES, LIMIT_S
from slurm_start_traces import own_slurm, shell_request, slurm_provider

from composeui_hpc.testing._slurm import Cluster

if TYPE_CHECKING:
    from collections.abc import Callable

    from composeui_hpc.testing import FakeSlurm

_NONE = "none"
_CODES = {0: "zero", 3: "error"}
_VERDICTS = {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT"}
#: the states of the provider that the spec has as one: SLURM ended the run
_FAILED = {"machine_stopped": "failed", "out_of_memory": "failed"}
_ENDS = {"completed", "failed", "timeout", "canceled"}
_LATE_S = 180  # longer than a file can be late


def _verdict(word: Optional[str]) -> str:
    """Return SLURM's word for the end of a job as the spec names it."""
    if word is None:
        return _NONE
    return word if word in _VERDICTS else "OTHER"


class _Trace:
    """One run on a cluster, and its trace."""

    def __init__(self, home: Path, slurm: FakeSlurm, command: str) -> None:
        self.slurm = slurm
        self.cluster = Cluster(slurm.folder)
        self.provider = slurm_provider(home, (HOLDS_CLOCK,))
        self.hasty = slurm_provider(home, cancel_grace=1)
        self.ref = self.provider.start(
            self.provider.new_attempt(shell_request(home, command, LIMIT_S))
        )
        self.folder = Path(self.ref.folder)
        self.given: Optional[int] = None  # the code that the trace gave the command
        self.shown = "running"
        self.lines: list[dict[str, Any]] = []
        wait_until((self.folder / "command").exists)
        self.log()

    def terms(self) -> int:
        """Return how many TERMs the command got."""
        file = self.folder / "terms"
        return len(file.read_text().splitlines()) if file.exists() else 0

    def _file(self, name: str) -> dict[str, str]:
        """Return `exit_code` or `command_ended` as the spec has it."""
        if not (self.folder / name).exists():
            return {"code": _NONE, "cause": _NONE}
        code, cause = (self.folder / name).read_text().split()
        # the limit writes 124 in place of the command's own code
        own = self.given if cause == "limit" else int(code)
        return {
            "code": _CODES.get(-1 if own is None else own, "stopped"),
            "cause": _NONE if cause == "-" else cause,
        }

    def _state(self) -> dict[str, Any]:
        """Return the run as its files and SLURM say it now."""
        (job,) = self.cluster.jobs().values()
        settings = self.cluster.settings()
        over = job["state"] not in {"RUNNING", "COMPLETING"}
        verdict = _verdict(job["state"] if over else job["verdict"])
        # `squeue` says it too for a while: the spec has the two as one source
        says = settings["accounts"] == "ok" or not settings["forgets"]
        left, kept = self.folder / "left_queue", self.folder / "slurm_end"
        terms = self.terms()
        computes = goes_on(self.folder / "command")
        return {
            "command": ("saves" if terms else "computes") if computes else "ended",
            "job": "over" if over else job["state"].lower(),
            "verdict": verdict,
            "accounts": settings["accounts"] != "disabled",
            "sacct": verdict if over and says else _NONE,
            "asked": (self.folder / "cancel_requested").exists(),
            "noted": self._file("command_ended"),
            "file": self._file("exit_code"),
            "late": left.exists() and time.time() - left.stat().st_mtime > _LATE_S / 2,
            "kept": _verdict(kept.read_text().strip() if kept.exists() else None),
            "shown": self.shown,
            "again": terms > 1,
        }

    def log(self) -> None:
        """Write the run as it is, then with the state that the provider shows."""
        self._write()
        shown = self.provider.states([self.ref])[self.ref].execution.value
        self.shown = _FAILED.get(shown, shown)
        self._write()

    def _write(self) -> None:
        state = self._state()
        if self.shown in _ENDS and state["kept"] == _NONE:
            # the code asks SLURM nothing when `exit_code` says it all: it has nothing to keep
            del state["kept"]
        # a check that finds nothing new is no step of the spec
        if not self.lines or self.lines[-1]["state"] != state:
            self.lines.append({"state": state})

    def let_end(self, code: int) -> None:
        """Let the command end with `code`."""
        self.given = code
        (self.folder / "end.tmp").write_text(str(code))
        (self.folder / "end.tmp").rename(self.folder / "end")

    def end_noted(self, code: int) -> None:
        """Let the command end with `code`, and wait until watch.py ends what it left."""
        self.let_end(code)
        wait_until((self.folder / "command_ended").exists)
        self.log()

    def over(self) -> None:
        """Wait until SLURM has ended the job."""

        def ended() -> bool:
            (job,) = self.cluster.jobs().values()
            return job["state"] not in {"RUNNING", "COMPLETING"}

        wait_until(ended)
        self.log()

    def saves(self) -> None:
        """Wait until the command has its TERM."""
        wait_until(lambda: self.terms() > 0)
        self.log()

    def pass_delay(self) -> None:
        """Let the time pass in which a compute node's file can be late."""
        before = time.time() - _LATE_S
        os.utime(self.folder / "left_queue", (before, before))
        self.log()

    def reach_limit(self) -> None:
        """Reach the time limit: watch.py sends TERM to the command."""
        (self.folder / "clock.new").write_text(str(LIMIT_S))
        (self.folder / "clock.new").rename(self.folder / "clock")
        self.saves()

    def slurm_ends(self, word: str, code: int) -> None:
        """End the job in SLURM, for `word`; the command saves, then ends with `code`."""
        with ThreadPoolExecutor(max_workers=1) as pool:
            ending = pool.submit(self.slurm.end, self.folder.name, word)
            wait_until(lambda: self.terms() > 0)
            self.let_end(code)
            ending.result(DEADLINE_S)
        self.over()

    def stopped(self, word: str = "NODE_FAIL") -> None:
        """Kill the whole job at once: nothing writes its end."""
        self.slurm.end(self.folder.name, word)
        self.over()


def _succeeds(trace: _Trace) -> None:
    """Let the command succeed: the run is `completed`."""
    trace.let_end(0)
    trace.over()


def _fails(trace: _Trace) -> None:
    """Let the command fail: the run is `failed`."""
    trace.let_end(3)
    trace.over()


def _limited(trace: _Trace) -> None:
    """Reach the time limit; the command saves and ends with 0: the run is `timeout`."""
    trace.reach_limit()
    trace.let_end(0)
    trace.over()


def _canceled_after_the_limit(trace: _Trace) -> None:
    """Cancel the run while it saves at its limit: it gets no second TERM."""
    trace.reach_limit()
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        wait_until((trace.folder / "cancel_requested").exists)
        trace.log()
        trace.let_end(3)
        cancel.result(DEADLINE_S)
    trace.over()


def _canceled_twice(trace: _Trace) -> None:
    """Cancel the run again while the command saves: one TERM, and the run is `canceled`."""
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(trace.provider.cancel, trace.ref)
        trace.saves()
        asked = trace.folder / "cancel_requested"
        before = asked.stat().st_mtime_ns
        second = pool.submit(trace.provider.cancel, trace.ref)
        wait_until(lambda: asked.stat().st_mtime_ns != before)
        trace.log()
        trace.let_end(3)
        first.result(DEADLINE_S)
        second.result(DEADLINE_S)
    trace.over()


def _succeeds_during_a_cancel(trace: _Trace) -> None:
    """Let the command save and end with 0 after the cancel: the run is `completed`."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        cancel = pool.submit(trace.provider.cancel, trace.ref)
        trace.saves()
        trace.let_end(0)
        cancel.result(DEADLINE_S)
    trace.over()


def _killed_by_a_cancel(trace: _Trace) -> None:
    """Cancel a command that goes on after TERM: SLURM kills it, and the run is `canceled`."""
    trace.hasty.cancel(trace.ref)
    trace.over()


def _ended_by_slurm_at_its_limit(trace: _Trace) -> None:
    """End the job at SLURM's own limit: `timeout`, also when the command saves and gives 0."""
    trace.slurm_ends("TIMEOUT", 0)


def _preempted_and_saved(trace: _Trace) -> None:
    """End the job for another one; the command saves and gives 0: the run is `completed`."""
    trace.slurm_ends("PREEMPTED", 0)


def _preempted(trace: _Trace) -> None:
    """End the job for another one; the command gives an error: the run is `failed`."""
    trace.slurm_ends("PREEMPTED", 3)


def _canceled_in_slurm(trace: _Trace) -> None:
    """End the job as the user's own `scancel` does: the run is `canceled`."""
    trace.slurm_ends("CANCELLED", 3)


def _loses_its_node(trace: _Trace) -> None:
    """Stop the node: the run ends once `exit_code` can't be late."""
    trace.stopped()
    trace.pass_delay()


def _out_of_memory_then_canceled(trace: _Trace) -> None:
    """Cancel a run once SLURM's word for its end is read: the end stays."""
    trace.stopped("OUT_OF_MEMORY")
    trace.pass_delay()
    trace.provider.cancel(trace.ref)
    trace.log()


def _accounted_late(trace: _Trace) -> None:
    """Get SLURM's word after the delay: the run is `unknown`, then `failed`."""
    trace.slurm.forget_ended_jobs()
    trace.slurm.account("late")
    trace.stopped()
    trace.pass_delay()
    trace.slurm.account("ok")
    trace.log()


def _forgotten_without_accounts(trace: _Trace) -> None:
    """Get no word at all: the run is `unknown`, until a cancel makes it `canceled`."""
    trace.stopped()
    trace.pass_delay()
    trace.provider.cancel(trace.ref)
    trace.log()


def _killed_as_it_ends_what_is_left(trace: _Trace) -> None:
    """Cancel a run whose command succeeded and left a process: the run is `completed`."""
    trace.end_noted(0)
    trace.hasty.cancel(trace.ref)
    trace.over()


def _loses_its_node_as_it_ends_what_is_left(trace: _Trace) -> None:
    """Stop the node after the command failed: the run is `failed`, with its own code."""
    trace.end_noted(3)
    trace.stopped()
    trace.pass_delay()


#: the traces whose command leaves a process that ignores TERM
_LEAVING = (_killed_as_it_ends_what_is_left, _loses_its_node_as_it_ends_what_is_left)

#: the traces, each with a `HOME` and a SLURM of its own
_TRACES: tuple[Callable[[_Trace], None], ...] = (
    _succeeds,
    _fails,
    _limited,
    _canceled_after_the_limit,
    _canceled_twice,
    _succeeds_during_a_cancel,
    _killed_by_a_cancel,
    _ended_by_slurm_at_its_limit,
    _preempted_and_saved,
    _preempted,
    _canceled_in_slurm,
    _loses_its_node,
    _out_of_memory_then_canceled,
    _accounted_late,
    _forgotten_without_accounts,
    *_LEAVING,
)


def record(folder: Path) -> list[Path]:
    """Write each trace in `folder`, and return their files."""
    files = []
    for steps in _TRACES:
        name = steps.__name__.strip("_")
        with own_home(folder / name) as home, own_slurm(home) as slurm:
            if steps is _forgotten_without_accounts:  # the spec's `accounts` never changes
                slurm.forget_ended_jobs()
                slurm.account("disabled")
            trace = _Trace(home, slurm, LEAVES if steps in _LEAVING else COMMAND)
            steps(trace)
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        files.append(file)
    return files
