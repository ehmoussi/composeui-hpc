"""The command line of a run on Windows: the program found, and its arguments quoted.

A program gets one line, which it cuts into arguments itself: most follow the rules of
``list2cmdline``. A batch file goes through ``cmd.exe``, which reads the line first: an argument
that could end its quotes there is refused.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Optional

import attrs

from composeui_hpc.runner.windows.packaged import without_package

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from composeui_hpc.runner.model import Command, Environment

_BATCH = (".bat", ".cmd")
# a quote ends the argument's own, a % names a variable, and a new line ends the command
_REFUSED = '"%\r\n\0'


@attrs.frozen
class Program:
    """A program to start: its file, and its arguments."""

    path: Path
    arguments: tuple[str, ...] = ()

    @property
    def is_batch(self) -> bool:
        """Whether ``cmd.exe`` runs it."""
        return self.path.suffix.lower() in _BATCH


def batch_problem(program: str, arguments: Sequence[str]) -> Optional[str]:
    """Return why a batch file can't get these arguments, or ``None``, also for no batch file."""
    if Path(program).suffix.lower() not in _BATCH:
        return None
    for text in (program, *arguments):
        if any(character in text for character in _REFUSED):
            return (
                f"The batch file {program} can't get {text!r}: Windows gives a quote, a % or a new "
                "line in it another meaning."
            )
    return None


def command_line(program: Program, shell: str) -> tuple[str, str]:
    """Return the file that Windows starts for ``program``, and its whole line.

    ``shell`` is ``cmd.exe``. Raise ``ValueError`` for what ``batch_problem`` refuses.
    """
    path = str(program.path)
    if not program.is_batch:
        return path, subprocess.list2cmdline([path, *program.arguments])
    problem = batch_problem(path, program.arguments)
    if problem is not None:
        raise ValueError(problem)
    # /s: cmd removes the first and the last quote, and keeps those between them
    words = " ".join(_quoted(word) for word in (path, *program.arguments))
    return shell, f'"{shell}" /d /s /c "{words}"'


def _quoted(word: str) -> str:
    """Quote ``word`` always: between quotes, ``cmd.exe`` gives ``&`` or ``|`` no meaning."""
    # the program that the batch file calls would read \" as a quote
    end = len(word) - len(word.rstrip("\\"))
    return '"' + word + "\\" * end + '"'


def find_program(command: Command, environment: Mapping[str, str], folder: Path) -> Program:
    """Return the program of ``command``, found in the ``PATH`` of ``environment``.

    A name with a folder in it is a path, from ``folder``, the run's working folder. Raise
    ``FileNotFoundError`` when nothing has this name.
    """
    name = command.program
    suffixes = [suffix for suffix in environment.get("PATHEXT", "").lower().split(";") if suffix]
    names = [*(name + suffix for suffix in suffixes), name]
    if Path(name).suffix.lower() in suffixes:
        names.reverse()
    if os.path.dirname(name):  # noqa: PTH120 (Path removes the ./ of ./solver)
        folders = [folder]
    else:
        # never "." or "bin": for a bare name, Windows looks in this process's working folder first
        path = environment.get("PATH", "").split(os.pathsep)
        folders = [entry for entry in map(Path, path) if entry.root]
        if suffixes and names[-1] == name:
            names.pop()  # a script of Linux, which Windows can't start
    places = (str(place / named) for place in folders for named in names)
    found = next(filter(None, map(shutil.which, places)), None)
    if found is None:
        msg = f"{command.program}: not found in the environment's PATH"
        raise FileNotFoundError(msg)
    return Program(Path(found), command.arguments)


def merged(environment: Mapping[str, str], changes: Mapping[str, str]) -> dict[str, str]:
    """Return ``environment`` with ``changes``: the names of Windows ignore the case."""
    result = {name.upper(): value for name, value in environment.items()}
    result.update({name.upper(): value for name, value in changes.items()})
    return result


def own_variables() -> dict[str, str]:
    """Return this process's variables, for a command that has another Python than its own."""
    variables = merged(without_package(os.environ), {})
    # what tells a Python of a virtual environment where it is
    variables.pop("__PYVENV_LAUNCHER__", None)
    return variables


def search_path(environment: Environment) -> str:
    """Return what comes first on the ``PATH`` in ``environment``: its ``bin``, then its folder.

    Many programs of Windows are at the root of their folder.
    """
    root = Path(environment.path.as_posix())
    return os.pathsep.join((str(root / "bin"), str(root)))


def setup_script(setup: Sequence[str], variables: Path) -> bytes:
    """Return the batch file that runs the ``setup`` lines, then writes their variables."""
    # the lines leave their variables in a cmd of their own: a second one, started by it,
    # prints them in UTF-16. The first would print the lines' own output so too
    lines = (
        "@echo off",
        "chcp 65001 >nul",
        *setup,
        f'cmd /u /d /c set > "{variables}"',
    )
    return "".join(f"{line}\r\n" for line in lines).encode()


def read_variables(file: Path) -> Optional[dict[str, str]]:
    """Return the variables that the setup lines left in ``file``, and remove it.

    Return ``None`` when a line ended the setup before.
    """
    try:
        return parse_variables(file.read_text("utf-16-le"))
    except FileNotFoundError:
        return None
    finally:
        with contextlib.suppress(OSError):
            file.unlink()  # it can hold secrets of the environment


def parse_variables(text: str) -> dict[str, str]:
    """Return the variables that the ``set`` of ``cmd.exe`` printed, by their upper-case name.

    A line without a ``=`` goes on with the value of the line before.
    """
    found: dict[str, str] = {}
    last: Optional[str] = None
    for line in text.lstrip("\ufeff").splitlines():
        name, equals, value = line.partition("=")
        if equals and name:
            last = name.upper()
            found[last] = value
        elif last is not None:
            found[last] += "\n" + line
    return found
