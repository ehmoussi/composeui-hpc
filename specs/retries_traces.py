"""Record how the real `RunJobs` of two computers try a run again, as traces of `Retries.tla`.

See `records_traces.py`, which has the two computers and how a trace is written.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from records_traces import expect, write_traces

if TYPE_CHECKING:
    from pathlib import Path

    from records_traces import Trace


def _canceled_then_tried_again(trace: Trace) -> None:
    """Cancel the run, then make its next attempt, which computes, on the same computer."""
    trace.start()
    trace.cancel(trace.laptop)
    trace.retry(trace.laptop)
    trace.cancel(trace.laptop)


def _tried_again_on_the_other_computer(trace: Trace) -> None:
    """Try the run again on the desk while the laptop sleeps in the send of its first attempt."""

    def meanwhile() -> None:
        trace.take_over(trace.desk)
        trace.cancel(trace.desk)
        trace.remove(trace.desk)
        trace.retry(trace.desk)

    expect(trace.start(meanwhile), "isn't sent again")
    trace.cancel(trace.desk)


def _tried_again_by_both(trace: Trace) -> None:
    """Try the run again on the desk, then on the laptop, which doesn't know: one attempt starts."""
    trace.start()
    trace.cancel(trace.laptop)
    trace.take_over(trace.desk)
    trace.retry(trace.desk)
    trace.retry(trace.laptop, fails="started the attempt 2")
    trace.cancel(trace.desk)


def record(folder: Path) -> list[Path]:
    """Write each trace of two attempts in `folder`, and return their files."""
    lives = (
        _canceled_then_tried_again,
        _tried_again_on_the_other_computer,
        _tried_again_by_both,
    )
    return write_traces(folder, lives, attempts=2, retrieves=False)
