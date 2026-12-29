"""Report how far a solver is, from inside its own Python: its progress and its metrics.

Each report is a line of the run's log, which the app reads as the log comes:

    ::chpc:: {"current": 120, "total": 500, "message": "Solving"}
    ::chpc:: {"step": 120, "residual": 0.00031}

A solver in another language prints such lines itself.

This file is all that a solver needs: where ``composeui-hpc`` isn't installed, copy it beside the
solver. It uses the standard library only, no syntax newer than Python 3.6, and ASCII only.
"""

# Python 3.6 has no "from __future__ import annotations": the annotations come from typing.
import contextlib
import json
import os
import sys
from typing import Dict, Optional

__all__ = ["MARK", "report_metrics", "report_progress"]

MARK = "::chpc::"
"""What starts the line of a report in the log."""

_STDOUT = 1


def report_progress(current: int, total: Optional[int] = None, message: str = "") -> None:
    """Report that the solver has done ``current`` of its ``total`` steps, and what it does now.

    Without ``total``, the app shows the step reached, and no percentage.
    """
    line: Dict[str, object] = {"current": int(current), "message": str(message)}
    if total is not None:
        line["total"] = int(total)
    _report(line)


def report_metrics(step: float, **metrics: float) -> None:
    """Report the values of ``metrics`` at ``step``, such as ``residual=3e-4``.

    ``step`` is a number of the solver's own, such as an iteration or a time. A value can be NaN:
    its curve has a gap there.
    """
    line = {name: float(value) for name, value in metrics.items()}
    line["step"] = float(step)
    _report(line)


def _report(line: object) -> None:
    """Write a report as one line of the standard output, unless a person reads it in a terminal."""
    # a computation never fails for its report: the output can be closed, or its disk full
    with contextlib.suppress(OSError, ValueError, AttributeError):
        # what the solver printed before comes first
        sys.stdout.flush()
    with contextlib.suppress(OSError):
        if not os.isatty(_STDOUT):
            # in one write: the lines of two processes that share the log aren't mixed
            os.write(_STDOUT, f"{MARK} {json.dumps(line)}\n".encode("ascii"))
