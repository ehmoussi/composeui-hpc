"""What Test connection runs on this computer under Windows: ``runner/check.py`` has the steps."""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Optional

from composeui_hpc.runner.cores import format_cores
from composeui_hpc.runner.model import Command
from composeui_hpc.runner.transport.base import Completed
from composeui_hpc.runner.transport.errors import CommandTimeoutError, TransportError
from composeui_hpc.runner.windows.command import (
    Program,
    find_program,
    merged,
    own_variables,
    read_variables,
    search_path,
    setup_script,
)
from composeui_hpc.runner.windows.folder import patiently

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from typing import BinaryIO

    from composeui_hpc.runner.model import Environment, Machine
    from composeui_hpc.runner.windows.system import Job, System

_FOLDER = "chpc-check-"  # the start of the name of a command's temporary folder
_OLD_S = 24 * 3600.0
_AFTER_END_S = 5.0  # how long Windows may take to end the processes of a job


class _RefusedError(Exception):
    """A command that didn't run: the exit code that a shell gives, and why."""

    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code


class WindowsCommands:
    """The commands of Test connection on this computer: each runs in a job of its own."""

    def __init__(self, machine: Machine, system: System, timeout: float) -> None:
        """Run on ``machine``, this computer; each command has ``timeout`` seconds."""
        self._machine = machine
        self._system = system
        self._timeout = timeout

    def facts(self) -> dict[str, str]:
        """Return the cores and the folders, named as the probe of a Linux machine names them."""
        self._remove_old_folders()
        cores = format_cores(self._system.cores())
        facts = {"online": cores, "allowed": cores}
        for name, path in (
            ("workspace", Path(self._machine.workspace.as_posix())),
            ("tmpdir", self._tmpdir),
        ):
            facts.update(_folder_facts(name, path))
        return facts

    def _remove_old_folders(self) -> None:
        """Remove what an app closed during a test left: its setup's variables can be secret.

        A recent folder can be the one of another app, which tests at the same time.
        """
        with contextlib.suppress(OSError):  # a tmpdir that can't be read: its step says so
            for folder in self._tmpdir.glob(f"{_FOLDER}*"):
                with contextlib.suppress(OSError):
                    if folder.stat().st_mtime < time.time() - _OLD_S:
                        shutil.rmtree(folder)

    @property
    def _tmpdir(self) -> Path:
        return Path(self._machine.tmpdir.as_posix())

    def make_folder(self, environment: Environment) -> str:
        """Return the command that makes the environment's folder, for a terminal."""
        return f'mkdir "{PureWindowsPath(environment.path.as_posix())}"'

    def run(
        self, command: Sequence[str], environment: Optional[Environment], no_folder: int
    ) -> Completed:
        """Run ``command``, after the setup lines of ``environment`` if there is one.

        An empty command checks the environment alone. ``no_folder`` is the code of an
        environment whose folder is missing. Raise ``CommandTimeoutError`` at the timeout, and
        ``TransportError`` when the temporary folder can't be used, such as on a full disk.
        """
        try:
            return self._run_in_folder(command, environment, no_folder)
        except OSError as error:
            raise TransportError(str(error)) from error

    def _run_in_folder(
        self, command: Sequence[str], environment: Optional[Environment], no_folder: int
    ) -> Completed:
        start = time.monotonic()
        folder = Path(tempfile.mkdtemp(prefix=_FOLDER, dir=self._tmpdir))
        try:
            with (folder / "output").open("w+b") as out, (folder / "errors").open("w+b") as errors:
                with self._job() as job:
                    try:
                        code = self._run(job, command, environment, no_folder, (out, errors))
                    except _RefusedError as error:
                        code = error.code
                        errors.seek(0, os.SEEK_END)
                        errors.write(f"{error}\n".encode())
                out.seek(0)
                errors.seek(0)
                return Completed(
                    argv=tuple(command),
                    returncode=code,
                    stdout=out.read(),
                    stderr=errors.read(),
                    duration=time.monotonic() - start,
                )
        finally:
            # Windows lets the files of a process go a moment after its end
            with contextlib.suppress(OSError):
                patiently(lambda: shutil.rmtree(folder), _AFTER_END_S)

    @contextlib.contextmanager
    def _job(self) -> Iterator[Job]:
        """Give a job, and end it: what a command left would hold its folder."""
        job = self._system.new_job(self._system.cores())
        try:
            yield job
        finally:
            job.end()
            until = time.monotonic() + _AFTER_END_S
            while job.count() and time.monotonic() < until:
                time.sleep(0.01)  # pragma: no cover (only when a process takes a moment to end)
            job.close()

    def _run(
        self,
        job: Job,
        command: Sequence[str],
        environment: Optional[Environment],
        no_folder: int,
        outputs: tuple[BinaryIO, BinaryIO],
    ) -> int:
        variables = own_variables()
        out, errors = outputs
        folder = Path(out.name).parent
        until = time.monotonic() + self._timeout

        def end_of(program: Program, output: BinaryIO) -> int:
            try:
                started = job.start(program, variables, folder, output, errors)
            except (OSError, ValueError) as error:
                raise _RefusedError(126, f"{program.path}: {error}") from error
            started.resume()
            code = started.ended(max(until - time.monotonic(), 0))
            if code is None:
                raise CommandTimeoutError(command or (str(program.path),), self._timeout)
            return code

        if environment is not None:
            if environment.setup:
                script, left = folder / "setup.cmd", folder / "setup.variables"
                script.write_bytes(setup_script(environment.setup, left))
                # not the command's output: a version is read there
                code = end_of(Program(script), errors)
                found = read_variables(left)
                if found is None:
                    why = (
                        f"The setup lines ended before their last one (exit code {code}). A line "
                        'that runs a batch file starts with "call".'
                    )
                    raise _RefusedError(code or 1, why)
                variables = found
            if not Path(environment.path.as_posix()).is_dir():
                return no_folder
            variables = _with_path(variables, search_path(environment))
        if not command:
            return 0
        try:
            program = find_program(Command(command[0], tuple(command[1:])), variables, folder)
        except FileNotFoundError as error:
            raise _RefusedError(127, str(error)) from error
        return end_of(program, out)


def _with_path(variables: Mapping[str, str], first: str) -> dict[str, str]:
    path = os.pathsep.join(filter(None, (first, variables.get("PATH", ""))))
    return merged(variables, {"PATH": path})


def _folder_facts(name: str, path: Path) -> dict[str, str]:
    """Make the folder ``path``, write a file there, and tell what came of it."""
    facts = {f"{name}_writable": "1"}
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(prefix=".chpc-check.", dir=path):
            pass
    except OSError as error:
        facts = {f"{name}_writable": "0", f"{name}_error": str(error)}
    with contextlib.suppress(OSError):
        facts[f"{name}_free_kb"] = str(shutil.disk_usage(path).free // 1024)
    return facts
