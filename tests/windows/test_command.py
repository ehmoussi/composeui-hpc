"""The command line of a run on Windows: pure functions, on each system."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from composeui_hpc.runner.model import Command
from composeui_hpc.runner.windows.command import (
    Program,
    batch_problem,
    command_line,
    find_program,
    parse_variables,
)

_SHELL = r"C:\Windows\System32\cmd.exe"


def test_a_program_gets_its_arguments_quoted_as_windows_reads_them() -> None:
    """Without ``cmd.exe``: none of its signs has a meaning."""
    program = Program(Path("solver.exe"), ("a b", 'say "hi"', "%PATH%", "x&y"))

    application, line = command_line(program, _SHELL)

    assert application == "solver.exe"
    assert line == r'solver.exe "a b" "say \"hi\"" %PATH% x&y'


def test_a_batch_file_goes_through_cmd_with_each_word_in_quotes() -> None:
    """Between quotes, ``&`` runs nothing. A last backslash can't hold back the quote."""
    program = Program(Path("solve.BAT"), ("x&y", "out\\"))

    application, line = command_line(program, _SHELL)

    assert application == _SHELL
    assert line == f'"{_SHELL}" /d /s /c ""solve.BAT" "x&y" "out\\\\""'


@pytest.mark.parametrize("argument", ['a" & del *', "%PATH%", "one\ntwo"])
def test_a_batch_file_refuses_what_cmd_reads_in_quotes(argument: str) -> None:
    """The request is refused before the send, and again before the start."""
    assert batch_problem("solver.exe", (argument,)) is None
    assert repr(argument) in (batch_problem("solve.cmd", (argument,)) or "")
    with pytest.raises(ValueError, match="another meaning"):
        command_line(Program(Path("solve.cmd"), (argument,)), _SHELL)


@pytest.mark.skipif(sys.platform != "win32", reason="how Windows cuts a line")
@given(st.lists(st.text(st.characters(codec="utf-8", exclude_characters="\0")), max_size=4))
@example(['a\\" b\\', ""])
def test_windows_cuts_the_line_into_the_same_arguments(arguments: list[str]) -> None:
    """By its own function, which most programs follow."""
    if sys.platform == "win32":
        _, line = command_line(Program(Path("solver.exe"), tuple(arguments)), _SHELL)
        cut = ctypes.WinDLL("shell32").CommandLineToArgvW
        cut.restype = ctypes.POINTER(ctypes.c_wchar_p)
        count = ctypes.c_int()
        words = cut(ctypes.c_wchar_p(line), ctypes.byref(count))
        assert words[1 : count.value] == arguments
        assert subprocess.list2cmdline(["solver.exe", *arguments]) == line


def test_a_program_is_found_in_the_environment_first(tmp_path: Path) -> None:
    """By its name in the ``PATH`` of the run, or by its path from the working folder."""
    name = "solver.exe"
    for folder in ("bin", "run"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).touch(0o755)
    environment = {"PATH": str(tmp_path / "bin")}

    named = find_program(Command(name, ("1",)), environment, tmp_path / "run")
    local = find_program(Command(f"./{name}"), environment, tmp_path / "run")

    assert named == Program(tmp_path / "bin" / name, ("1",))
    assert local.path == tmp_path / "run" / name


def test_a_bare_name_never_finds_the_folder_that_the_app_was_started_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The user starts the app from another version's folder: Test connection would read it."""
    for folder, name in (("2.0", "solve.exe"), ("linux", "solve"), ("1.0", "solve.exe")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).touch(0o755)
    monkeypatch.chdir(tmp_path / "2.0")
    folders = (".", str(tmp_path / "linux"), str(tmp_path / "1.0"))  # a script of Linux first
    environment = {"PATH": os.pathsep.join(folders), "PATHEXT": ".COM;.EXE"}

    for name in ("solve", "solve.exe"):
        found = find_program(Command(name), environment, tmp_path / "run")
        assert found.path == tmp_path / "1.0" / "solve.exe"


def test_a_path_without_its_suffix_finds_the_program(tmp_path: Path) -> None:
    """As a bare name does, and as ``cmd.exe`` does."""
    for name in ("solve", "solve.exe", "solve.exe.exe"):  # the first: a script of Linux
        (tmp_path / name).touch(0o755)
    environment = {"PATH": "", "PATHEXT": ".COM;.EXE"}

    for name in ("./solve", "./solve.exe"):
        found = find_program(Command(name), environment, tmp_path)
        assert found.path == tmp_path / "solve.exe"


def test_the_variables_of_cmd_keep_their_lines_and_their_signs() -> None:
    """A value can hold ``=`` and new lines. The hidden names of ``cmd.exe`` are left out."""
    text = "\ufefflost\r\n=C:=C:\\\r\nPath=C:\\a;C:\\b\r\nFLAGS=-x=1\r\nmore\r\n"

    assert parse_variables(text) == {"PATH": "C:\\a;C:\\b", "FLAGS": "-x=1\nmore"}
