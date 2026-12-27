"""The inputs from earlier runs on Windows: whether they can be copied, and their copy."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from composeui_hpc.runner.providers.shared import read_request
from composeui_hpc.runner.runfolder import RequestFile
from composeui_hpc.runner.transfers import RESULTS
from composeui_hpc.runner.windows.folder import PID, copy_file, files_of, goes_on, is_link, read

if TYPE_CHECKING:
    from collections.abc import Callable

    from composeui_hpc.runner.model import EarlierInput
    from composeui_hpc.runner.windows.system import System


class EarlierError(Exception):
    """An input from an earlier run that can't be copied: why."""


class EarlierGoneError(EarlierError):
    """The earlier run's folder is gone."""


class CopyStoppedError(Exception):
    """The copy was stopped by a cancel."""


def check_earlier(system: System, earlier: EarlierInput) -> Path:
    """Return the file or the folder to copy, or raise ``EarlierError`` with the reason.

    The earlier run has ended, and no link is on the way, nor in what is copied: a copy that
    follows a link would bring files from elsewhere.
    """
    folder, name = Path(earlier.folder.as_posix()), earlier.folder.name
    if not folder.is_dir():
        msg = f"The earlier run {name} is no longer on the machine."
        raise EarlierGoneError(msg)
    text = read(folder / "request.json")
    if text is None or not isinstance(read_request(b"+" + text.encode()), RequestFile):
        msg = f"The folder {folder} is no run of this version."
        raise EarlierError(msg)
    if not (folder / "exit_code").exists():
        if not (folder / PID).exists():
            msg = f"The earlier run {name} hasn't run."
            raise EarlierError(msg)
        if goes_on(system, folder):
            msg = f"The earlier run {name} goes on: wait for its end."
            raise EarlierError(msg)
    return _inside(folder / RESULTS, earlier)


def _inside(path: Path, earlier: EarlierInput) -> Path:
    """Return the input in ``path``, the earlier run's working folder, if no link is there."""
    name = earlier.folder.name
    for part in earlier.path.parts:
        path /= part
        if not path.exists() and not path.is_symlink():
            msg = f"The earlier run {name} has no {earlier.path}."
            raise EarlierError(msg)
        if is_link(path):
            msg = f"{earlier.path} of the earlier run {name} goes through a link."
            raise EarlierError(msg)
    if path.is_dir():
        for entry in path.rglob("*"):
            if is_link(entry):
                msg = f"{earlier.path} of the earlier run {name} holds a link: {entry}"
                raise EarlierError(msg)
    return path


def earlier_size(path: Path) -> int:
    """Return the bytes that the copy of ``path`` takes."""
    return sum(file.stat().st_size for file in (files_of(path) if path.is_dir() else (path,)))


def copy_earlier(
    system: System, earlier: EarlierInput, target: Path, asked: Callable[[], bool]
) -> None:
    """Copy an input from an earlier run to ``target``, unless ``asked`` says to stop."""
    source = check_earlier(system, earlier)

    def go_on(_: int = 0) -> None:
        if asked():
            raise CopyStoppedError

    if source.is_dir():
        target.mkdir(parents=True, exist_ok=True)
        for folder in sorted(entry for entry in source.rglob("*") if entry.is_dir()):
            (target / folder.relative_to(source)).mkdir(exist_ok=True)
        files = [(file, target / file.relative_to(source)) for file in files_of(source)]
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        files = [(source, target)]
    for file, copy in files:
        go_on()
        copy_file(file, copy, go_on)
    # a removal moves the folder first: still there, nothing went during the copy
    if not Path(earlier.folder.as_posix()).is_dir():
        msg = f"The earlier run {earlier.folder.name} was removed during the copy."
        raise EarlierGoneError(msg)
