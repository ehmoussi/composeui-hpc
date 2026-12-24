"""Record how two real apps of one computer retrieve a run, as traces of `TwoApps.tla`.

See `retrieval_traces.py`, which has the run, its studies and how a trace is written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from retrieval_traces import write_retrievals

if TYPE_CHECKING:
    from pathlib import Path

    from retrieval_traces import RetrievalTrace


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
    trace.set_machine(retrieve_choose_mb=2048)
    trace.take_over("second", trace.apps["two"])
    trace.choose(["log"])
    trace.expect("taken_over")


def record(folder: Path) -> list[Path]:
    """Write each trace of two apps in `folder`, and return their files."""
    lives = (_retrieved_then_taken_over, _taken_over_then_wanted)
    return write_retrievals(folder, lives, apps=("one", "two"), files=("log",))
