"""What a solver reports in its log: its progress and its metrics, read line by line."""

from __future__ import annotations

import json
import logging
import math
from typing import TYPE_CHECKING, Any, Optional, Protocol, Union

import attrs

from composeui_hpc.runner.worker import MARK

if TYPE_CHECKING:
    from collections.abc import Mapping

_LOGGER = logging.getLogger(__name__)

#: the characters of a line read for a report: a longer one, such as a file without line ends, is
#: text, and isn't kept until its end
LINE_LIMIT = 64 * 1024


def _known_total(total: Optional[int]) -> Optional[int]:
    return None if total is None or total <= 0 else total


@attrs.frozen
class Progress:
    """How far a solver is: ``current`` of ``total`` steps, and what it does now.

    ``total`` is ``None`` while it is unknown, as for a total of 0.
    """

    current: int
    total: Optional[int] = attrs.field(default=None, converter=_known_total)
    message: str = ""


def _pairs(values: Mapping[str, float]) -> tuple[tuple[str, float], ...]:
    return tuple(values.items())


@attrs.frozen
class Metrics:
    """The values of a solver's metrics at one step, such as ``Metrics(12, {"residual": 3e-4})``.

    ``step`` is a number of the solver's own, such as an iteration or a time. ``values`` holds a
    pair per metric: its name and its value.
    """

    step: float
    values: tuple[tuple[str, float], ...] = attrs.field(converter=_pairs)


#: what a solver reports in one line of its log
Report = Union[Progress, Metrics]


class LineReader(Protocol):
    """An app's object that reads the lines of one log, for a solver that writes only text."""

    def __call__(self, line: str, /) -> Optional[Report]:
        """Return what the line reports, or ``None``."""


def read_report(line: str) -> Optional[Report]:
    """Return what a line of the log reports, or ``None`` for a line of ordinary text.

    So is a marked line that can't be read: another program can print anything.
    """
    if not line.startswith(MARK):
        return None
    try:
        fields = json.loads(line[len(MARK) :])
        return _report(fields) if isinstance(fields, dict) else None
    # a number too long for a float, or too many nested lists
    except (ValueError, OverflowError, RecursionError):
        return None


def _report(fields: dict[str, Any]) -> Report:
    """Return the report of a line's fields; raise ``ValueError`` when they make none.

    A line with a ``step`` holds metrics, also one named ``current``.
    """
    if "step" in fields:
        step = _number(fields.pop("step"))
        if not math.isfinite(step) or not fields:
            msg = "Metrics need a step and a value"
            raise ValueError(msg)
        return Metrics(step, {name: _number(value) for name, value in fields.items()})
    total, message = fields.get("total"), fields.get("message", "")
    if not isinstance(message, str):
        msg = f"Not a text: {message!r}"
        raise ValueError(msg)  # noqa: TRY004 (the line's content, not a caller's type)
    # a number with decimals is refused, and so are NaN and the infinities
    return Progress(
        _whole(fields.get("current")), None if total is None else _whole(total), message
    )


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        msg = f"Not a number: {value!r}"
        raise ValueError(msg)  # noqa: TRY004 (as above)
    return float(value)


def _whole(value: object) -> int:
    number = _number(value)
    if not number.is_integer():
        msg = f"Not a whole number: {value!r}"
        raise ValueError(msg)
    return int(number)


class ReportReader:
    """Takes the reports out of a log that comes in pieces, cut anywhere.

    A report can come after a text whose line has not ended, such as a progress bar: the text goes
    on after it. ``read_line``, the app's, reads each line that isn't a report, such as those of a
    solver that writes only text.
    """

    def __init__(self, read_line: Optional[LineReader] = None) -> None:
        """Read the reports, and the other lines with ``read_line``."""
        self._read_line = read_line
        self._text = ""  # what is shown of the line that has not ended yet, up to LINE_LIMIT
        self._is_long = False  # it went past the limit: it isn't kept for read_line
        self._held = ""  # the end of this line, not shown: it is a report, or can become one

    def feed(self, text: str, *, final: bool = False) -> tuple[str, tuple[Report, ...]]:
        """Return the text to show of a piece of the log, without the reports, and the reports.

        What can still be a report is held until its line ends, or until ``final``.
        """
        shown: list[str] = []
        reports: list[Report] = []
        *ended, rest = text.split("\n")
        for part in ended:
            self._add(part, shown)
            self._end("\n", shown, reports)
        self._add(rest, shown)
        if final and (self._text or self._held):
            self._end("", shown, reports)
        return "".join(shown), tuple(reports)

    def _add(self, part: str, shown: list[str]) -> None:
        """Add a part of a line: show it up to what can be a report."""
        self._held += part
        start = _mark_start(self._held)
        if len(self._held) - start > LINE_LIMIT:
            start = len(self._held)
        self._show(start, shown)

    def _show(self, end: int, shown: list[str]) -> None:
        """Show what is held up to ``end``: it is text."""
        shown.append(self._held[:end])
        if not self._is_long:
            self._text += self._held[:end]
        self._held = self._held[end:]
        if len(self._text) > LINE_LIMIT:
            self._text, self._is_long = "", True

    def _end(self, end: str, shown: list[str], reports: list[Report]) -> None:
        """End the line: with a report, the text before it goes on; else the app reads it."""
        report = read_report(self._held.rstrip("\r"))
        if report is not None:
            self._held = ""
        else:
            self._show(len(self._held), shown)
            shown.append(end)
            if not self._is_long:
                report = self._read(self._text.rstrip("\r"))
            self._text, self._is_long = "", False
        if report is not None:
            reports.append(report)

    def _read(self, line: str) -> Optional[Report]:
        if self._read_line is None:
            return None
        try:
            return self._read_line(line)
        except Exception:  # the app's object: the log goes on without it
            _LOGGER.exception(
                "The app's line_reader failed: this read of the log no longer calls it."
            )
            self._read_line = None
            return None


def _mark_start(text: str) -> int:
    """Return where the mark starts in ``text``, also cut by its end; its length without one."""
    start = text.find(MARK)
    if start >= 0:
        return start
    cut = next((size for size in range(len(MARK) - 1, 0, -1) if text.endswith(MARK[:size])), 0)
    return len(text) - cut
