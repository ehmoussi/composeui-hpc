"""Record how two real apps of one computer retrieve a run, as traces of `TwoApps.tla`.

See `retrieval_traces.py`, which has the run, its studies and how a trace is written. One trace is
Windows' alone: the provider holds the folder's lock in this process, where a trace can stop it.
"""

from __future__ import annotations

import contextlib
import threading
from typing import TYPE_CHECKING, Any, Optional
from unittest import mock

from bookings_traces import DEADLINE_S, wait_until
from retrieval_traces import write_retrievals

from composeui_hpc.runner.locks import FileClaim, try_claim
from composeui_hpc.runner.windows import folder as folder_module
from composeui_hpc.runner.windows import provider as windows_module

if TYPE_CHECKING:
    from pathlib import Path

    from retrieval_traces import RetrievalTrace

    from composeui_hpc.runner.model import RunRef


def _retrieved_then_taken_over(trace: RetrievalTrace) -> None:
    """Retrieve the run in an app, then take it over in the other: the files come there too."""
    trace.check()
    trace.set_machine(remove_after_retrieval=True)
    trace.take_over("second", trace.apps["two"])
    trace.expect("cleared", trace.apps["two"])


def _taken_over_then_wanted(trace: RetrievalTrace) -> None:
    """Take over in an app the run whose files wait for a choice in the other, which loses it."""
    trace.set_machine(retrieve_choose_mb=0)
    trace.check()
    trace.expect("waiting_for_choice")
    trace.set_machine(retrieve_choose_mb=2048)
    trace.take_over("second", trace.apps["two"])
    trace.choose(["log"])
    trace.expect("taken_over")


def _taken_over_before_the_removal(trace: RetrievalTrace) -> None:
    """Take the run over just before the other app removes its folder: it stays."""
    trace.set_machine(remove_after_retrieval=True)
    two, remove = trace.apps["two"].provider, trace.kind.remove

    def late(provider: Any, ref: RunRef) -> None:  # noqa: ANN401 (either provider)
        two.take_over(ref)
        trace.log()
        remove(provider, ref)

    with mock.patch.object(trace.kind, "remove", late):
        trace.check()
    trace.expect("retrieved")


def _wait(event: threading.Event) -> None:
    if not event.wait(DEADLINE_S):
        msg = "a held step never came, or was never released"
        raise TimeoutError(msg)


def _taken_over_during_a_retrieval(trace: RetrievalTrace) -> None:
    """Take the run over while the other app copies its files: the takeover waits for the end."""
    trace.set_machine(retrieve_choose_mb=0)
    trace.check()
    trace.expect("waiting_for_choice")
    one, two = trace.app, trace.apps["two"]
    record = one.records.get(trace.run_id)
    files = one.provider.results(record.ref).files
    (stored,) = two.provider.stored_runs().runs
    receiving, asked = threading.Event(), threading.Event()
    received, taken = threading.Event(), threading.Event()
    receive, take_over = (
        windows_module._receive,  # noqa: SLF001 (the step under the lock)
        trace.kind.take_over,
    )

    def held_receive(*args: Any) -> None:  # noqa: ANN401 (_receive's own)
        receiving.set()
        _wait(received)
        receive(*args)

    def claims(path: Path) -> Optional[FileClaim]:
        claim = try_claim(path)
        if claim is None:
            asked.set()  # the takeover waits for the lock
        return claim

    def holds() -> bool:
        results = two.provider.results(record.ref)
        return (trace.folder / "taken_over").exists() and not results.other_app

    def held_take_over(*args: Any) -> Any:  # noqa: ANN401 (take_over's own)
        attempt = take_over(*args)
        asked.set()  # without the lock, it didn't wait: the spec refuses what follows
        _wait(taken)  # the machine has its new holder, and the records don't
        return attempt

    with contextlib.ExitStack() as stack:
        for owner, name, held in (
            (windows_module, "_receive", held_receive),
            (folder_module, "try_claim", claims),
            (trace.kind, "take_over", held_take_over),
        ):
            stack.enter_context(mock.patch.object(owner, name, held))
        try:
            retrieval = one.jobs.retrieve(record.attempt, files)
            _wait(receiving)
            takeover = two.jobs.take_over(stored, trace.home / "second")
            _wait(asked)
            trace.log()
            received.set()
            one.done(retrieval)
            trace.expect("retrieved")
            wait_until(holds)
            trace.log()
        finally:
            received.set()
            taken.set()
        two.done(takeover)
    trace.end(two)
    trace.expect("waiting_for_choice", two)


def record(folder: Path) -> list[Path]:
    """Write each trace of two apps in `folder`, and return their files."""
    lives = (
        _retrieved_then_taken_over,
        _taken_over_then_wanted,
        _taken_over_before_the_removal,
    )
    apps, files = ("one", "two"), ("log",)
    on_windows = (*lives, _taken_over_during_a_retrieval)
    return [
        *write_retrievals(folder, lives, apps=apps, files=files),
        *write_retrievals(folder, on_windows, apps=apps, files=files, windows=True),
    ]
