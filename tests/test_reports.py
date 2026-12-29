"""A solver's reports go through its log: the lines that the worker writes, and their reading."""

from __future__ import annotations

import ast
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from composeui_hpc.runner import reports, worker
from composeui_hpc.runner.reports import Metrics, Progress, ReportReader, read_report

if TYPE_CHECKING:
    import composeui_hpc as hpc

WORKER = Path(worker.__file__)


def _printed(code: str, tmp_path: Path) -> str:
    """Return what ``code`` prints in a Python that finds a copy of the worker module only."""
    (tmp_path / "copied_worker.py").write_bytes(WORKER.read_bytes())
    completed = subprocess.run(  # noqa: S603 (this Python, the test's script)
        [sys.executable, "-S", "-c", f"from copied_worker import *\n{code}"],
        cwd=tmp_path,
        capture_output=True,
        check=True,
    )
    return completed.stdout.decode()


def test_what_the_worker_writes_is_read_back(tmp_path: Path) -> None:
    """A copy of the module is enough, without site-packages. The lines keep their order."""
    code = (
        "print('first')\n"
        "report_progress(3, 10, 'Résolution\\nfinale')\n"
        "report_progress(4)\n"
        "report_metrics(4, residual=1e-3, current=float('nan'))\n"
        "print('last')"
    )

    printed = _printed(code, tmp_path).replace("\r\n", "\n")
    shown, found = ReportReader().feed(printed)

    assert [line[:8] for line in printed.splitlines()] == ["first", *["::chpc::"] * 3, "last"]
    assert shown == "first\nlast\n"
    assert found[:2] == (Progress(3, 10, "Résolution\nfinale"), Progress(4))
    metrics = found[2]
    assert isinstance(metrics, Metrics)
    values = dict(metrics.values)
    assert (metrics.step, values["residual"]) == (4.0, 1e-3)
    assert math.isnan(values["current"])


def test_the_worker_runs_on_python_3_6() -> None:
    """RHEL 8's python3 is 3.6: no newer syntax, and no annotations from __future__."""
    tree = ast.parse(WORKER.read_text(encoding="ascii"), feature_version=(3, 6))

    assert not any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__" for node in tree.body
    )


@pytest.mark.parametrize("closing", ["os.close(1)", "sys.stdout.close()", "sys.stdout = None"])
def test_a_report_never_fails_the_computation(tmp_path: Path, closing: str) -> None:
    """With its output closed, the solver goes on."""
    code = (
        f"import os, sys\n{closing}\nreport_progress(1, 2)\nreport_metrics(1, r=1)\n"
        "open('went-on', 'w').close()\nos._exit(0)"
    )

    _printed(code, tmp_path)

    assert (tmp_path / "went-on").exists()


def test_the_numbers_of_a_library_are_reported(tmp_path: Path) -> None:
    """JSON refuses numbers of another type, such as numpy's: the worker converts them."""
    code = "from fractions import Fraction as F\nreport_metrics(F(1, 2), residual=F(1, 4))"

    _, found = ReportReader().feed(_printed(code, tmp_path))

    assert found == (Metrics(0.5, {"residual": 0.25}),)


def test_a_terminal_shows_no_report(
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    """Someone who runs the solver by hand sees its own lines only."""
    worker.report_progress(1)
    assert capfd.readouterr().out.startswith(worker.MARK)

    def is_terminal(_descriptor: int) -> bool:
        return True

    monkeypatch.setattr(os, "isatty", is_terminal)
    worker.report_progress(2, 2)
    worker.report_metrics(2, residual=1)

    assert capfd.readouterr().out == ""


@pytest.mark.parametrize(
    ("line", "report"),
    [
        ('{"current": 120, "total": 500, "message": "Solving"}', Progress(120, 500, "Solving")),
        ('{"current": 5.0}', Progress(5)),
        ('{"current": 0, "total": 0}', Progress(0)),
        ('{"step": 0.5, "current": 12}', Metrics(0.5, {"current": 12.0})),
        ('{"step": 1, "residual": Infinity}', Metrics(1.0, {"residual": math.inf})),
    ],
)
def test_a_line_printed_by_a_solver_in_any_language_is_read(line: str, report: hpc.Report) -> None:
    """The format is a contract: solvers installed on machines print it."""
    assert read_report(f"::chpc:: {line}") == report


@pytest.mark.parametrize(
    "line",
    [
        "",
        " not JSON",
        " [1]",
        " {}",
        ' {"total": 5}',
        ' {"current": 1.5}',
        ' {"current": NaN}',
        ' {"current": true}',
        ' {"current": 1, "message": 2}',
        ' {"step": 1}',
        ' {"step": NaN, "r": 1}',
        ' {"step": 1, "r": "2"}',
        pytest.param(' {"step": 1, "r": 1' + "0" * 400 + "}", id="too long a number"),
        # a short name: Windows refuses one of 50,000 characters
        pytest.param(" " + "[" * 50_000, id="nested too deep"),
    ],
)
def test_a_marked_line_that_can_t_be_read_is_text(line: str) -> None:
    """Another program can print anything: the log shows it, and goes on."""
    text = f"::chpc::{line}\nnext\n"

    assert ReportReader().feed(text) == (text, ())


# lines that look like a report, up to a piece of the mark, and pieces of text
_REPORT = '::chpc:: {"current": 1}'
_LINES = st.lists(
    st.sampled_from(
        ["", "step 1", "::chpc", "::chpc:: {", _REPORT, f"x{_REPORT}", "::chpc::x", ":", "é\r"]
    ),
    max_size=8,
)


@given(lines=_LINES, cuts=st.lists(st.integers(0, 80), max_size=6))
@example(lines=[_REPORT], cuts=[4])
@example(lines=[f"x{_REPORT}", "step 1"], cuts=[4])
@example(lines=["::chpc", ""], cuts=[6])
def test_a_log_cut_anywhere_reads_as_whole(lines: list[str], cuts: list[int]) -> None:
    """The pieces of a stream give the text and the reports of the whole log, none twice."""
    log = "\n".join(lines)
    # the last line has no end
    expected = log.replace(f"{_REPORT}\n", "").replace(_REPORT, "")
    bounds = [0, *sorted(min(cut, len(log)) for cut in cuts), len(log)]
    reader = ReportReader()

    pieces = [reader.feed(log[start:end]) for start, end in zip(bounds, bounds[1:])]
    pieces.append(reader.feed("", final=True))

    assert "".join(text for text, _ in pieces) == expected
    assert sum(len(found) for _, found in pieces) == log.count(_REPORT)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("\r 50%|####    |", "\r 60%|#####   |\n"),  # a progress bar redraws its line
        ("iter", "ation 3\n"),  # a C library wrote its buffer, cut anywhere
        ("x" * 200, "x\n"),  # past the limit
    ],
)
def test_a_report_can_come_inside_a_line(
    monkeypatch: pytest.MonkeyPatch, before: str, after: str
) -> None:
    """The text before it shows at once, and goes on after it: the app reads the line whole."""
    monkeypatch.setattr(reports, "LINE_LIMIT", 100)
    read: list[str] = []

    def read_line(line: str) -> Optional[hpc.Report]:
        read.append(line)
        return None

    reader = ReportReader(read_line)

    assert reader.feed(f"{before}::ch") == (before, ())
    assert reader.feed(f'pc:: {{"current": 1}}\n{after}') == (after, (Progress(1),))
    assert read == ([] if len(before) > 100 else [f"{before}{after}".rstrip("\n")])


def test_text_shows_before_its_line_ends() -> None:
    """A prompt or a row of dots isn't held; only what can become a report is."""
    reader = ReportReader()

    assert [reader.feed(text)[0] for text in ("step 1..", ".", "\n::ch", "ild\n")] == [
        "step 1..",
        ".",
        "\n",
        "::child\n",
    ]


def test_a_line_without_an_end_isn_t_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Past the limit it is text, also marked, and the app doesn't read it; the next line counts."""
    monkeypatch.setattr(reports, "LINE_LIMIT", 100)
    read: list[str] = []

    def read_line(line: str) -> Optional[hpc.Report]:
        read.append(line)
        return None

    reader = ReportReader(read_line)
    start = "::chpc:: " + "x" * 100

    assert reader.feed(start) == (start, ())
    assert reader.feed("x" * 100) == ("x" * 100, ())
    end = '\nnext\n::chpc:: {"current": 1}\n'
    assert reader.feed(end) == ("\nnext\n", (Progress(1),))
    assert read == ["next"]


def test_the_app_reads_the_lines_that_aren_t_marked() -> None:
    """They stay in the text. A Windows line end isn't given to the app."""

    def read_line(line: str) -> Optional[hpc.Report]:
        assert not line.endswith("\r")
        return Progress(int(line[5:])) if line.startswith("step ") else None

    log = f"start\r\nstep 1\r\n::chpc:: {json.dumps({'current': 2})}\r\nstep 3"
    reader = ReportReader(read_line)

    assert reader.feed(log) == ("start\r\nstep 1\r\nstep 3", (Progress(1), Progress(2)))
    assert reader.feed("", final=True) == ("", (Progress(3),))


def test_a_read_line_that_fails_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    """The log goes on, and the marked lines are still read."""

    def read_line(_line: str) -> Optional[hpc.Report]:
        msg = "a bug of the app"
        raise KeyError(msg)

    reader = ReportReader(read_line)

    assert reader.feed('a\nb\n::chpc:: {"current": 1}\n') == ("a\nb\n", (Progress(1),))
    assert len(caplog.records) == 1
    assert "a bug of the app" in caplog.text
