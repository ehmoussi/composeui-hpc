"""The big inputs that a machine keeps, so that the next runs don't send them again.

The machine holds them in ``<workspace>/.inputs/``, in a folder for each study, each input under the
SHA-256 of its content (ROADMAP §11). A study is the input folder of its runs, on their computer.
``inputs_remote.py`` works there. A machine that can't keep or give them gets every input, as
before. Only a copy into the run folder without an answer in time fails the send: its next try makes
a new folder.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
from datetime import datetime, timezone
from importlib import resources
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional, TypeVar

import attrs

from composeui_hpc.runner.model import LocalPath
from composeui_hpc.runner.serialization import UnreadableError, from_json, to_json
from composeui_hpc.runner.transfers import FileList, ListedFile
from composeui_hpc.runner.transport import FileDate, HeldContent, Transport
from composeui_hpc.runner.transport.errors import (
    CommandTimeoutError,
    InputChangedError,
    TransportError,
    decode_output,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from composeui_hpc.runner.transport import Completed

_LOGGER = logging.getLogger(__name__)


class KeptInputsError(Exception):
    """The machine can't list the inputs that it keeps."""


KEPT_INPUTS = ".inputs"
"""The folder of the inputs kept, in the workspace: hidden, so that it isn't listed as a run's."""

SMALLEST_KEPT_BYTES = 1024**2
"""The size from which an input is kept: a smaller one is sent faster than it is looked for."""

_BATCH_BYTES = 1024**3  # between two batches, the user sees the progress and can cancel
_SLOWEST = 20 * 1024**2  # bytes a second: a slower disk isn't worth waiting for
_BLOCK = 1024**2

_SCRIPT = (resources.files("composeui_hpc.runner") / "inputs_remote.py").read_text("ascii")


@attrs.frozen
class _Sizes:
    sizes: tuple[int, ...]


@attrs.frozen
class _Taken:
    taken: tuple[int, ...]


@attrs.frozen
class _ListedStudy:
    key: str
    study: str
    used: float
    files: tuple[tuple[int, int], ...]


@attrs.frozen
class _Listed:
    studies: tuple[_ListedStudy, ...]


_Answer = TypeVar("_Answer", _Sizes, _Taken, _Listed)


@attrs.frozen
class KeptStudy:
    """The inputs that a machine keeps for a study: the runs of one input folder.

    ``folder`` is the ``input_folder`` of these runs, on the computer ``computer``, and
    ``last_used`` the last send that used or added an input. ``files`` has the number and the size
    of each input: one that two studies share has the same number in both, and takes its space
    once. ``key`` names the study on the machine.
    """

    key: str
    folder: LocalPath
    computer: str
    last_used: datetime
    files: tuple[tuple[int, int], ...]

    @property
    def size(self) -> int:
        """Return the bytes of its inputs, with those that it shares."""
        return sum(size for _, size in self.files)


def freed_bytes(removed: Iterable[KeptStudy], left: Iterable[KeptStudy]) -> int:
    """Return the space that the removal of studies frees: what they share with ``left`` stays."""
    shared = {file for study in left for file in study.files}
    return sum(size for _, size in {file for study in removed for file in study.files} - shared)


@attrs.frozen
class _KnownFile:
    """An input whose content the machine may have: its SHA-256, its mode and its date."""

    file: ListedFile
    digest: str
    mode: int
    modified: int

    @property
    def size(self) -> int:
        return self.file.size


_File = TypeVar("_File", ListedFile, _KnownFile)


@attrs.frozen
class KeptInputs:
    """The inputs that a machine keeps in ``workspace``, up to ``most`` bytes, for one send.

    ``study`` is the ``study_text`` of the run.

    The run folder of the send has ``send_id`` in the file of this name: ``take`` leaves alone the
    folder that another try of the send made under the same name. ``reserved`` are the free bytes
    that the run needs later: no input kept takes them.
    """

    transport: Transport
    workspace: PurePosixPath
    study: str
    most: int
    timeout: float
    reserved: int = 0
    send_id: str = attrs.field(factory=lambda: secrets.token_hex(16))

    def sizes(self, inputs: FileList) -> frozenset[int]:
        """Return the sizes of the inputs kept that ``inputs`` may hold.

        Those unused for long go first, and the oldest above the limit. Without a big input, nothing
        runs on the machine. With a limit of 0, all go.
        """
        if self.most <= 0:
            self.empty()
            return frozenset()
        if all(file.size < SMALLEST_KEPT_BYTES for file in inputs.files):
            return frozenset()
        try:
            answer = self._answer(self._run("sizes", str(self.most)), _Sizes)
        except CommandTimeoutError as error:
            _LOGGER.warning("The inputs kept in %s couldn't be read: %s", self.workspace, error)
            return frozenset()
        return frozenset() if answer is None else frozenset(answer.sizes)

    def empty(self) -> None:
        """Remove the inputs kept; a machine that takes too long is logged."""
        try:
            _failed(self._run("empty"))
        except CommandTimeoutError as error:
            _LOGGER.warning("The inputs kept in %s weren't removed: %s", self.workspace, error)

    def take(
        self,
        folder: PurePosixPath,
        inputs: FileList,
        sizes: frozenset[int],
        progress: Optional[Callable[[int], None]] = None,
    ) -> FileList:
        """Copy the inputs that the machine has into the run ``folder``; return the others.

        Only a file of one of the ``sizes`` is read here, for its SHA-256. ``progress`` gets the
        bytes that are in the run folder. Raise ``InputChangedError`` for a file that no longer has
        its date, and the errors of the connection: the machine may still write in the folder.
        """
        report = progress or _ignore
        known = [
            _known(file, lambda: report(0))
            for file in inputs.files
            if file.size >= SMALLEST_KEPT_BYTES and file.size in sizes
        ]
        taken: set[PurePosixPath] = set()
        done = 0
        for batch in _batches(known):
            size = sum(one.size for one in batch)
            wanted = [
                (one.digest, one.file.name.as_posix(), one.mode, one.modified) for one in batch
            ]
            completed = self._timed(
                "take", folder, self.study, self.send_id, size=size, stdin=wanted
            )
            answer = self._answer(completed, _Taken)
            files = [] if answer is None else [batch[place].file for place in answer.taken]
            taken.update(file.name for file in files)
            done += sum(file.size for file in files)
            report(done)
        return FileList(tuple(file for file in inputs.files if file.name not in taken))

    def keep(
        self,
        folder: PurePosixPath,
        inputs: FileList,
        sent: FileList,
        check: Callable[[], None],
    ) -> None:
        """Keep the big files of ``sent``, which are in the run ``folder``, for the next runs.

        ``inputs`` are all the run's: together, they stay within the limit, the biggest first.
        A failure is logged: the run has its inputs. ``check`` runs before each batch, and can
        raise to stop.
        """
        names = {file.name for file in sent.files}
        room = self.most - sum(
            file.size
            for file in inputs.files
            if file.size >= SMALLEST_KEPT_BYTES and file.name not in names
        )
        chosen: list[ListedFile] = []
        for file in sent.biggest(len(sent.files)):
            if SMALLEST_KEPT_BYTES <= file.size <= room:
                chosen.append(file)
                room -= file.size
        for batch in _batches(chosen):
            check()
            size = sum(file.size for file in batch)
            wanted = [file.name.as_posix() for file in batch]
            try:
                completed = self._timed(
                    "keep",
                    folder,
                    self.study,
                    str(self.most),
                    str(self.reserved),
                    size=size,
                    stdin=wanted,
                )
            except TransportError as error:
                _LOGGER.warning("The inputs in %s weren't kept: %s", folder, error)
                return
            if _failed(completed):
                return

    def _timed(
        self, mode: str, folder: PurePosixPath, *args: str, size: int, stdin: Sequence[object]
    ) -> Completed:
        """Run a mode that copies ``size`` bytes; it stops by itself before this computer gives up.

        So once a ``take`` has answered, nothing writes in the run folder but this send.
        """
        seconds = self.timeout + size / _SLOWEST
        content = to_json(stdin).encode()
        return self._run(mode, str(folder), str(seconds), *args, seconds=seconds, stdin=content)

    def _run(
        self, mode: str, *args: str, seconds: float = 0, stdin: Optional[bytes] = None
    ) -> Completed:
        timeout = seconds + self.timeout
        return self.transport.run(
            _command(self.workspace, mode, *args), timeout=timeout, stdin=stdin
        )

    @staticmethod
    def _answer(completed: Completed, cls: type[_Answer]) -> Optional[_Answer]:
        """Return the answer of the script, or ``None``, logged, when it failed."""
        if _failed(completed):
            return None
        try:
            return _read_answer(completed, cls)
        except UnreadableError as error:
            _LOGGER.warning("The answer about the inputs kept couldn't be read: %s", error)
            return None


def _command(workspace: PurePosixPath, mode: str, *args: str) -> list[str]:
    return ["python3", "-c", _SCRIPT, mode, str(workspace / KEPT_INPUTS), *args]


def _read_answer(completed: Completed, cls: type[_Answer]) -> _Answer:
    # the account's shell startup files may print lines before it
    return from_json(decode_output(completed.stdout).strip().rpartition("\n")[2], cls)


def read_studies(
    transport: Transport, workspace: PurePosixPath, timeout: float
) -> tuple[KeptStudy, ...]:
    """Return the studies whose inputs the machine keeps, the last used first.

    One that can't be read is left out, and logged. Raise ``KeptInputsError`` when the machine
    can't list them, and the errors of the connection.
    """
    completed = transport.run(_command(workspace, "list"), timeout=timeout)
    if completed.returncode != 0:
        raise KeptInputsError(decode_output(completed.stderr))
    try:
        listed = _read_answer(completed, _Listed)
    except UnreadableError as error:
        raise KeptInputsError(str(error)) from error
    studies = [study for study in map(_read_study, listed.studies) if study is not None]
    return tuple(sorted(studies, key=lambda study: study.last_used, reverse=True))


def _failed(completed: Completed) -> bool:
    if completed.returncode == 0:
        return False
    _LOGGER.warning("The inputs kept can't be used: %s", decode_output(completed.stderr))
    return True


def study_text(folder: LocalPath, computer: str) -> str:
    """Return what names a study on the machine: in ASCII, whatever the machine's encoding."""
    return json.dumps({"computer": computer, "folder": folder}, sort_keys=True)


def _read_study(listed: _ListedStudy) -> Optional[KeptStudy]:
    """Return the study, or ``None``, logged, when its file can't be read."""
    try:
        named = json.loads(listed.study)
        folder, computer = LocalPath(str(named["folder"])), str(named["computer"])
    except (ValueError, KeyError, TypeError) as error:
        _LOGGER.warning("The study of the inputs in %s can't be read: %r", listed.key, error)
        return None
    used = datetime.fromtimestamp(listed.used, timezone.utc)
    return KeptStudy(listed.key, folder, computer, used, listed.files)


def _ignore(_done: int) -> None:
    """Take the progress of a caller that wants none."""


def _batches(files: Sequence[_File]) -> list[list[_File]]:
    batches: list[list[_File]] = []
    size = _BATCH_BYTES
    for file in files:
        if size + file.size > _BATCH_BYTES:
            batches.append([])
            size = 0
        batches[-1].append(file)
        size += file.size
    return batches


def _known(file: ListedFile, check: Callable[[], None]) -> _KnownFile:
    """Hash ``file`` as it is sent. ``check`` runs at each block, and can raise to stop."""
    kept = file.kept
    if isinstance(kept, HeldContent):
        digest = hashlib.sha256(kept.content).hexdigest()
        return _KnownFile(file, digest, kept.mode & 0o7777, kept.modified_ns // 10**9)
    hashed = hashlib.sha256()
    try:
        with file.path.open("rb") as content:
            before = os.fstat(content.fileno())
            while block := content.read(_BLOCK):
                check()
                hashed.update(block)
            after = os.fstat(content.fileno())
    except FileNotFoundError as error:
        raise InputChangedError(file.path) from error
    date = FileDate(before.st_size, before.st_mtime_ns)
    if FileDate(after.st_size, after.st_mtime_ns) != date or (kept is not None and kept != date):
        raise InputChangedError(file.path)
    return _KnownFile(
        file, hashed.hexdigest(), before.st_mode & 0o7777, before.st_mtime_ns // 10**9
    )
