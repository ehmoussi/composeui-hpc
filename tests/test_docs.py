"""The Python samples of the documentation run as their pages say, and print what they show.

Each page's ``python`` blocks are joined in order into one script, as a reader runs them. The
script runs on your computer, with the fake ``ssh`` playing the server: the page's example
values (the server's workspace, the study's folder) become folders of the test. A comment
states a result, and is checked:

- **on a ``print(...)`` line,** the comment is the text that the line prints;
- **on an expression or an assignment,** a comment that is a Python literal is its value.

A comment that starts with a value and goes on with words is refused: the test couldn't check it.
A block that isn't meant to run follows a ``<!-- not run -->`` line; it must still parse.
"""

from __future__ import annotations

import ast
import io
import re
import shutil
import subprocess
import sys
import textwrap
import tokenize
from pathlib import Path
from typing import TYPE_CHECKING

import attrs
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
SOLVER = ROOT / "examples" / "solver.py"

runs = pytest.mark.skipif(
    sys.platform != "linux", reason="a run on your computer needs Linux, and the fake ssh sh"
)

# a fence, indented in a list or not, after the line that says it doesn't run, if any
_BLOCK = re.compile(
    r"^(?P<mark>[ \t]*<!-- not run -->\n)?(?P<indent>[ \t]*)```python\n(?P<code>.*?)"
    r"^(?P=indent)```",
    re.MULTILINE | re.DOTALL,
)
# any opening fence of Python, which _BLOCK must have found
_FENCE = re.compile(r"^[ \t]*(```|~~~)[ \t]*(python|py)\b", re.MULTILINE)

# the example values of the pages, and what they become in a test: {tmp} is the test's folder,
# {machine} the folder that plays the server
EXAMPLES = {
    "/home/user/studies/plate": "{tmp}/studies/plate",
    "/scratch/user/my-app": "{machine}/scratch/user/my-app",
    "/home/user/runs": "{machine}/home/user/runs",
    "/opt/solver/1.0": "{machine}/opt/solver/1.0",
    "/data/meshes/plate.mesh": "{tmp}/data/meshes/plate.mesh",
    # values that the samples only name
    "/home/user/venvs/solver-dev": "{machine}/home/user/venvs/solver-dev",
    "/home/user/my-app/runs": "{machine}/home/user/my-app/runs",
    "/home/user/dev/install": "{machine}/home/user/dev/install",
    "/scratch/colleague/my-app": "{machine}/scratch/colleague/my-app",
}
# the absolute paths that a page may use as they are: they exist on a Linux computer
REAL = ("/usr", "/tmp")  # noqa: S108 (paths that the pages name, not files of the test)
# an absolute path in a string: at its start, or after a space or a quote
_PATH = re.compile(r"""(?<![^\s"'])/[\w.-][^"'\s]*""")
# the token types of a string's text: an f-string's parts since Python 3.12
_STRING_TOKENS = {tokenize.STRING, getattr(tokenize, "FSTRING_MIDDLE", tokenize.STRING)}


def _strings(code: str) -> list[str]:
    """Return the text of the strings of ``code``."""
    return [
        token.string
        for token in tokenize.generate_tokens(io.StringIO(code).readline)
        if token.type in _STRING_TOKENS
    ]


@attrs.frozen
class Sample:
    """A script made of some of a page's blocks, and the test's lines before it."""

    page: str
    #: the blocks, counted from 0 in the page, in the order the script runs them
    blocks: tuple[int, ...]
    #: what the page takes from another page, such as ``server``, run before the blocks
    given: str = ""
    #: whether the page shows the script's whole output, in the ``text`` block after its first
    shows_output: bool = False
    #: the changes that the page's text asks of the reader, as (old, new) texts of the blocks
    edits: tuple[tuple[str, str], ...] = ()
    #: the files that the page says the script makes, relative to the test's folder
    makes: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        """Name the sample in the test's id: the page, and its blocks."""
        return f"{self.page}:{','.join(map(str, self.blocks))}"


def _found(page: str) -> list[tuple[bool, int, str]]:
    """Return each ``python`` block of the page: whether it runs, its first line, its code."""
    text = (DOCS.parent / page).read_text(encoding="utf-8")
    return [
        (
            not found["mark"],
            text.count("\n", 0, found.start("code")) + 1,
            textwrap.dedent(found["code"]),
        )
        for found in _BLOCK.finditer(text)
    ]


def blocks(page: str) -> list[tuple[int, str]]:
    """Return the page's ``python`` blocks to run: their first line in the page, and their code."""
    return [(line, code) for runs, line, code in _found(page) if runs]


_CHECKS = """
def _doc_print(line, expected, show):
    import contextlib, io
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        show()
    printed = out.getvalue().rstrip("\\n")
    print(printed)
    if printed != expected:
        raise AssertionError(f"line {line} printed {printed!r}, the page says {expected!r}")


def _doc_value(line, expected, value):
    if value != expected:
        raise AssertionError(f"line {line} gives {value!r}, the page says {expected!r}")
    return value


def _doc_exit(code=0):
    # the page's script ends here; the sample goes on to the page's next blocks
    if code:
        raise AssertionError(f"the sample exits with {code}")
"""
# the last line of a script that ran to its end
_END = "<the end of the sample>"


def _comments(code: str) -> dict[int, str]:
    """Return the comment at the end of each line of ``code`` that has one, by line number."""
    found: dict[int, str] = {}
    for token in tokenize.generate_tokens(io.StringIO(code).readline):
        if token.type == tokenize.COMMENT:
            found[token.start[0]] = token.string[1:].strip()
    return found


def _literal(text: str) -> tuple[bool, object]:
    """Return whether ``text`` is a Python literal, and its value."""
    try:
        return True, ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return False, None


def _is_print(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "print"
    )


def _states_a_value(comment: str) -> bool:
    """Return whether ``comment`` starts with a Python literal, such as ``64: the cores``."""
    return _literal(comment)[0] or _literal(re.split(r":\s|\s", comment, maxsplit=1)[0])[0]


def checked(code: str, first: int) -> str:
    """Return ``code`` with each result that its comments state checked.

    ``first`` is the page's line of the code's first line: an error names the page's line. A
    comment that states a result the test can't check is refused.
    """
    comments = _comments(code)
    lines = code.splitlines()
    nodes = [
        node
        for node in ast.walk(ast.parse(code))
        if isinstance(node, ast.stmt)
        and node.end_lineno in comments
        and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and not (isinstance(node, (ast.If, ast.For, ast.While, ast.With, ast.Try)))
    ]
    # from the last: a change keeps the line numbers of the statements above it
    for node in sorted(nodes, key=lambda node: node.lineno, reverse=True):
        end = node.end_lineno
        assert end is not None
        comment = comments[end]
        page_line = first + end - 1
        line = lines[node.lineno - 1]
        indent = line[: len(line) - len(line.lstrip())]
        statement = ast.get_source_segment(code, node)
        assert statement is not None
        # the offsets count bytes: a line may hold a letter of several
        rest = lines[end - 1].encode()[node.end_col_offset :].decode()
        whole = node.col_offset == len(indent) and rest.lstrip().startswith("#")
        value = comment
        new = None
        if _is_print(node):
            new = f"{indent}_doc_print({page_line}, {comment!r}, lambda: ({statement}))"
        elif _literal(comment)[0]:
            if isinstance(node, ast.Expr):
                new = f"{indent}_doc_value({page_line}, {value}, ({statement}))"
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if len(targets) == 1:
                    target = ast.unparse(targets[0])
                    new = f"{statement}\n{indent}_doc_value({page_line}, {value}, {target})"
        if new is None:
            if _is_print(node) or _states_a_value(comment):
                msg = f"line {page_line} states a result that the test can't check: {comment}"
                raise AssertionError(msg)
            continue
        if not whole:
            msg = f"line {page_line} holds more than the statement whose result it states"
            raise AssertionError(msg)
        lines[node.lineno - 1 : end] = new.splitlines()
    return "\n".join(lines) + "\n"


def script(sample: Sample, tmp: Path, machine: Path) -> str:
    """Return the sample's script, with the page's example values made the test's."""
    found = blocks(sample.page)
    parts = [_CHECKS, textwrap.dedent(sample.given)]
    for index in sample.blocks:
        first, code = found[index]
        for old, new in sample.edits:
            code = code.replace(old, new)
        parts.append(checked(code, first))
    # a ``from __future__`` import must open the script
    future = "from __future__ import annotations\n"
    parts.append(f"print({_END!r})")
    text = future + "\n".join(part.replace(future, "") for part in parts)
    for old, _ in sample.edits:
        assert any(old in found[index][1] for index in sample.blocks), f"no {old} to change"
    for example, value in EXAMPLES.items():
        # the path, not a longer one that starts with it
        pattern = re.escape(example) + r"(?=[\"'/\s])"
        text = re.sub(pattern, value.format(tmp=tmp, machine=machine), text)
    unknown = [
        path
        for string in _strings(text)
        for path in _PATH.findall(string)
        if not path.startswith((str(tmp), str(machine), *REAL))
    ]
    assert not unknown, f"{sample.page} uses example paths that the test doesn't know: {unknown}"
    return text


def _study(tmp: Path, machine: Path) -> None:
    """Make the study of the pages, and the solver of the server's environment ``stable``."""
    solver = machine / "opt" / "solver" / "1.0" / "bin" / "solver"
    solver.parent.mkdir(parents=True)
    solver.write_text("#!/bin/sh\necho 'fake solver 1.0'\n", encoding="utf-8")
    solver.chmod(0o755)
    (tmp / "case").mkdir()  # the tutorial's, beside its script
    shutil.copy(SOLVER, tmp / "case")
    study = tmp / "studies" / "plate"
    (study / "meshes").mkdir(parents=True)
    shutil.copy(SOLVER, study)
    (study / "case.json").write_text('{"steps": 3, "step_time": 0.1}\n', encoding="utf-8")
    (study / "meshes" / "plate.mesh").write_text("mesh\n", encoding="utf-8")
    (tmp / "data" / "meshes").mkdir(parents=True)
    (tmp / "data" / "meshes" / "plate.mesh").write_text("mesh\n", encoding="utf-8")


def _stop_runs(*folders: Path) -> None:
    """Kill the session of each run still going: a run is detached, and outlives its script."""
    for folder in folders:
        for pid in folder.glob("**/pid"):
            if not (pid.parent / "exit_code").exists():
                session = pid.read_text().strip()
                subprocess.run(["pkill", "-KILL", "-s", session], check=False)  # noqa: S603, S607


def run_sample(
    sample: Sample, tmp: Path, machine: Path, monkeypatch: pytest.MonkeyPatch
) -> subprocess.CompletedProcess[str]:
    """Run the sample's script in ``tmp``, with ``tmp`` as your computer's home."""
    monkeypatch.setenv("HOME", str(tmp / "home"))  # your computer's bookings, the test's own
    _study(tmp, machine)
    path = tmp / "sample.py"
    path.write_text(script(sample, tmp, machine), encoding="utf-8")
    try:
        return subprocess.run(  # noqa: S603 (this Python, on the test's script)
            [sys.executable, str(path)],
            cwd=tmp,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    finally:
        _stop_runs(tmp, machine)


SERVER = """
import composeui_hpc as hpc
from pathlib import PurePosixPath

server = hpc.Machine(
    name="server",
    kind=hpc.SSH(address="user@server.example.org", cores=hpc.ALL_CORES),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="stable", path=PurePosixPath("/opt/solver/1.0")),),
)
"""


# what a page takes from another page: the server of Machines, the provider of Runs
PROVIDER = (
    SERVER
    + """
provider = hpc.PlainProvider(server, hpc.transport_for(server))
"""
)
# a run that the laptop started, then forgot: the runs of Stored runs
LAPTOPS_RUN = (
    SERVER
    + """
from pathlib import Path

laptop = hpc.PlainProvider(server, hpc.transport_for(server), computer="laptop")
request = hpc.RunRequest(
    machine="server",
    environment="stable",
    command=hpc.Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
    input_folder=hpc.LocalPath("/home/user/studies/plate"),
)
laptop.start(
    laptop.new_attempt(request),
    inputs=hpc.build_file_list(Path("/home/user/studies/plate")),
)
provider = hpc.PlainProvider(server, hpc.transport_for(server))
"""
)
# the app's machines.json, and the local machine that the app gives
MACHINES = (
    SERVER
    + """
from pathlib import Path

path = Path.home() / "machines.json"
local = hpc.Machine(
    name="local",
    kind=hpc.Local(),
    workspace=PurePosixPath("/tmp/runs"),
    tmpdir=PurePosixPath("/tmp"),
)
hpc.update_machines(path, local, lambda machines: [*machines, server])
"""
)


def _every(page: str) -> tuple[int, ...]:
    return tuple(range(len(blocks(page))))


def _samples() -> Iterator[Sample]:
    # the whole script, and what it brings back
    yield Sample(
        "docs/getting-started.md", (6,), shows_output=True, makes=("case/result.json", "case/log")
    )
    yield Sample("docs/getting-started.md", (6, 7))  # then the check of the machine
    # step 1, the server in place of its machine, then steps 2 to 6
    yield Sample(
        "docs/getting-started.md",
        (0, 8, 2, 3, 4, 5),
        edits=(('machine="local"', 'machine="server"'),),  # as the page says
    )
    for page in ("machines", "runs", "transfers", "how-runs-work"):
        yield Sample(f"docs/user-guide/{page}.md", _every(f"docs/user-guide/{page}.md"))
    yield Sample("docs/user-guide/providers.md", (0, 1), SERVER)
    yield Sample("docs/api/index.md", (0,))
    yield Sample("docs/_site/skills/composeui-hpc/SKILL.md", (0,))
    yield Sample(
        "docs/user-guide/stored-runs.md", _every("docs/user-guide/stored-runs.md"), LAPTOPS_RUN
    )
    # the page's first sample uses its SolverHooks, defined below it
    # the page's first sample uses its SolverHooks, defined below it; its command line ends with
    # sys.exit, and the page goes on
    yield Sample(
        "docs/user-guide/test-connection.md",
        (1, 0, 2, 3, 4),
        MACHINES,
        edits=(("sys.exit(", "_doc_exit("),),
    )


SAMPLES: Sequence[Sample] = tuple(_samples())


@runs
@pytest.mark.parametrize("sample", SAMPLES, ids=[sample.id for sample in SAMPLES])
def test_the_samples_run(
    sample: Sample, tmp_path: Path, fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each page's samples, joined in order, run to the end and print what the page says."""
    completed = run_sample(sample, tmp_path, fake_ssh, monkeypatch)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    printed = completed.stdout.removesuffix(f"{_END}\n")
    assert printed != completed.stdout, f"the sample stopped early:\n{completed.stdout}"
    if sample.shows_output:
        assert shown(sample).fullmatch(printed), printed
    for made in sample.makes:
        assert (tmp_path / made).is_file(), f"the sample made no {made}"


def shown(sample: Sample) -> re.Pattern[str]:
    """Return the output that the page shows after the sample's first block, as a pattern.

    ``...`` stands for lines, and the core list may differ: it is the one your computer books.
    """
    text = (DOCS.parent / sample.page).read_text(encoding="utf-8")
    first = blocks(sample.page)[sample.blocks[0]][0]
    after = "\n".join(text.splitlines()[first:])
    found = re.search(r"^```text\n(.*?)^```", after, re.MULTILINE | re.DOTALL)
    assert found is not None, f"{sample.page} shows no output after the block of line {first}"
    lines = (
        r"(?:.*\n)*?"
        if line == "..."
        else re.sub(r"cores\\ \S+", r"cores [0-9,]+", re.escape(line)) + r"\n"
        for line in found[1].strip().splitlines()
    )
    return re.compile("".join(lines))


_HEADING = re.compile(r"^# \d\. .*\n", re.MULTILINE)


def test_the_tutorial_steps_make_its_whole_script() -> None:
    """The six steps of the tutorial, joined, are its whole script without the step headings."""
    found = blocks("docs/getting-started.md")
    assert "\n".join(code for _, code in found[:6]) == _HEADING.sub("", found[6][1])


def test_the_readme_runs_the_tutorial_s_script() -> None:
    """The README's script is the tutorial's whole script, so the same test covers both."""
    assert blocks("README.md")[0][1] == blocks("docs/getting-started.md")[6][1]


@runs
def test_the_testing_page_s_tests_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests that the Testing page writes pass, as an app's own tests run them."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    page = "docs/user-guide/testing.md"
    path = tmp_path / "test_app.py"
    path.write_text("\n".join(code for _, code in blocks(page)), encoding="utf-8")
    shutil.copy(SOLVER, tmp_path)  # the page's test runs a copy of the fake solver
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")  # not this project's

    try:
        completed = subprocess.run(  # noqa: S603 (this Python, on the page's tests)
            [
                *(sys.executable, "-m", "pytest", str(path), "-c", str(tmp_path / "pytest.ini")),
                *("--basetemp", str(tmp_path / "pytest"), "-p", "no:cacheprovider"),
                *("-p", "no:xdist", "-rs"),
            ],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    finally:
        _stop_runs(tmp_path)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert " passed" in completed.stdout
    assert "skipped" not in completed.stdout, completed.stdout


_DRIVE_THE_APP = """
from composeui.core.application import ModelApplication

import minimal_app as app


def ended():
    ids = model.study.runs.ids()
    if not ids:
        return False
    transfer = model.runs.records.get(ids[0]).transfer
    return transfer is not None and transfer.value in ("retrieved", "failed")


shown = []
build = ModelApplication(
    build_main_view=app.AppView,
    build_model=app.Model,
    setup_model=app.connect,
    services=[app.CHECKS.service],  # as run(..., services=[...]) does
)
with build:  # runs the services, as run does
    main_view, model = build.main_view, build.model
    main_view.app.error = shown.append  # an error the app would show
    main_view.sidebar.run.clicked.emit()
    main_view.jobs.wait(120, until=ended)
    record = model.runs.records.get(model.study.runs.ids()[0])
    print(record.execution.execution.value, record.transfer.value, shown)
    main_view.jobs.cancel()
    main_view.jobs.wait(30)
    model.close()
"""


@runs
def test_the_minimal_app_starts_a_run_and_gets_its_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The minimal app of the app page runs the solver on Run, and retrieves its results."""
    pytest.importorskip("composeui", reason="the app page's app needs the ui extra")
    monkeypatch.setenv("HOME", str(tmp_path))
    case = tmp_path / "studies" / "plate"  # the app's CASE_FOLDER
    case.mkdir(parents=True)
    shutil.copy(SOLVER, case)
    (case / "case.json").write_text('{"steps": 2, "step_time": 0.1}\n', encoding="utf-8")
    (tmp_path / "minimal_app.py").write_text(
        blocks("docs/user-guide/app.md")[0][1], encoding="utf-8"
    )
    (tmp_path / "drive.py").write_text(_DRIVE_THE_APP, encoding="utf-8")

    try:
        completed = subprocess.run(
            [sys.executable, "drive.py"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    finally:
        _stop_runs(tmp_path)

    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.splitlines()[-1] == "completed retrieved []"
    assert list((case / "results").glob("*/result.json"))


# the blocks that a test runs apart from SAMPLES
_RUN_APART = {
    # the tutorial's whole script: test_the_readme_runs_the_tutorial_s_script
    "README.md": (0,),
    # its six steps make its whole script: test_the_tutorial_steps_make_its_whole_script
    "docs/getting-started.md": (0, 1, 2, 3, 4, 5),
    "docs/user-guide/testing.md": _every("docs/user-guide/testing.md"),
    "docs/user-guide/app.md": (0,),
    # the names of the app layer: tests/test_agent_skill.py
    "docs/_site/skills/composeui-hpc/SKILL.md": (1,),
}


def _pages() -> list[str]:
    found = [DOCS.parent / "README.md", *sorted(DOCS.glob("**/*.md"))]
    return [
        path.relative_to(DOCS.parent).as_posix() for path in found if "_build" not in path.parts
    ]


def test_each_block_runs_or_says_that_it_doesn_t() -> None:
    """Each ``python`` block of the documentation runs in a test, or follows ``<!-- not run -->``.

    A block that doesn't run still parses.
    """
    unrun: list[str] = []
    for page in _pages():
        text = (DOCS.parent / page).read_text(encoding="utf-8")
        ran = {index for sample in SAMPLES if sample.page == page for index in sample.blocks}
        ran |= set(_RUN_APART.get(page, ()))
        for index, (line, _) in enumerate(blocks(page)):
            if index not in ran:
                unrun.append(f"{page}:{line}")
        found = _found(page)
        assert len(_FENCE.findall(text)) == len(found), f"{page} has a python fence out of reach"
        for runs_, line, code in found:
            if not runs_:
                ast.parse(code, filename=f"{page}:{line}")
    assert not unrun, (
        f"these blocks run in no test: mark them <!-- not run --> or add them: {unrun}"
    )
