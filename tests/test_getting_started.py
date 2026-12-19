"""The whole script of ``docs/getting-started.md`` runs as the page says."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs" / "getting-started.md"
# the line that introduces the whole script, then the script and the output that the page shows
_WHOLE = re.compile(
    r"The six steps together, in `first_run\.py`:\n\n```python\n(?P<script>.*?)```"
    r".*?```text\n(?P<output>.*?)```",
    re.DOTALL,
)
_STEP = re.compile(r"^### \d\. .*?\n```python\n(.*?)```", re.DOTALL | re.MULTILINE)
_HEADING = re.compile(r"^# \d\. .*\n", re.MULTILINE)


def _expected(output: str) -> re.Pattern[str]:
    """Return the page's output as a pattern: ``...`` stands for lines, the cores vary."""
    lines = (
        r"(?:.*\n)*?"
        if line == "..."
        else re.sub(r"cores\\ \S+", r"cores [0-9,]+", re.escape(line)) + r"\n"
        for line in output.strip().splitlines()
    )
    return re.compile("".join(lines))


@pytest.mark.skipif(sys.platform != "linux", reason="a run on your computer needs Linux")
def test_the_whole_script_runs_and_prints_what_the_page_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tutorial's script starts the fake solver, follows it and gets its results back."""
    page = PAGE.read_text(encoding="utf-8")
    found = _WHOLE.search(page)
    assert found is not None, "the whole script or its output is missing from the page"
    first_run = page[page.index("## Your first run") : page.index("### The whole script")]
    assert "\n".join(_STEP.findall(first_run)) == _HEADING.sub("", found["script"])
    monkeypatch.setenv("HOME", str(tmp_path))  # this computer's bookings, the test's own
    (tmp_path / "case").mkdir()
    shutil.copy(ROOT / "examples" / "solver.py", tmp_path / "case")
    (tmp_path / "first_run.py").write_text(found["script"], encoding="utf-8")

    try:
        completed = subprocess.run(
            [sys.executable, "first_run.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    finally:
        # the run is detached: its session outlives the script when the script fails
        for pid in (tmp_path / "work").glob("*/pid"):
            if not (pid.parent / "exit_code").exists():
                session = pid.read_text().strip()
                subprocess.run(["pkill", "-KILL", "-s", session], check=False)  # noqa: S603, S607

    assert completed.returncode == 0, completed.stderr
    assert _expected(found["output"]).fullmatch(completed.stdout), completed.stdout
    assert (tmp_path / "case" / "result.json").is_file()
    assert (tmp_path / "case" / "log").is_file()
