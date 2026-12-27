"""Sending inputs and retrieving results: file lists, free space, safe unpacking, the queue.

The inputs go to the run folder's ``inputs/`` and ``external/`` (ROADMAP §10, §11). The results
are read from its ``run/``, checked member by member, and unpacked beside their destination
first, in ``.<run folder>.partial/``: a failed retrieval never leaves a file half-written in place.
"""

from __future__ import annotations

import errno
import fnmatch
import itertools
import os
import platform
import re
import shutil
import sys
import tarfile
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Optional, Union

import attrs

from composeui_hpc.runner.model import WINDOWS_DEVICES, WORKING_FOLDER
from composeui_hpc.runner.transport import FileDate, HeldContent, LocalFile
from composeui_hpc.runner.transport.base import relative_name
from composeui_hpc.runner.transport.errors import decode_output

if sys.platform == "darwin":  # pragma: no cover (tested by the job on macOS)
    import fcntl

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Sequence

    from composeui_hpc.runner.model import Attempt, InputPaths
    from composeui_hpc.runner.transport import Transport

INPUTS = PurePosixPath("inputs")
"""The run folder's copy of the input folder."""

EXTERNAL = PurePosixPath("external")
"""The run folder's copy of the inputs from outside the input folder.

The next inputs of a name already there go beside it, to ``external.2/``, ``external.3/``.
"""

RESULTS = WORKING_FOLDER
"""The run folder's working folder: what the command wrote, and its log."""

DEFAULT_EXCLUSIONS = (".git", "__pycache__", "*.pyc", ".*.swp", "*~", ".#*", ".DS_Store")
"""The files never sent: version control, Python's caches, and editors' files."""

SMALL_TRANSFER_BYTES = 5 * 1024 * 1024
"""A transfer this small never waits in the queue (ROADMAP §11)."""

_BYTES_PER_KB = 1024
_GB = 1024**3
# names that Windows refuses: these characters, a reserved device name, a trailing dot or space
_WINDOWS_CHARACTERS = re.compile(r'[<>:"|?*\\\x00-\x1f]')


class InputsError(ValueError):
    """Inputs that can't be sent as they are: missing, or links that lead out of the folder."""

    def __init__(self, problems: Sequence[str]) -> None:
        """Keep each problem, one per input."""
        super().__init__("These inputs can't be sent:\n" + "\n".join(problems))
        self.problems = tuple(problems)


class NotEnoughSpaceError(Exception):
    """Less free space than the files need, on the machine or on this computer."""

    def __init__(self, where: str, needed: int, free: int) -> None:
        """Keep the bytes needed and the bytes free."""
        super().__init__(
            f"Not enough space {where}: {needed / _GB:.1f} GB needed, {free / _GB:.1f} GB free."
        )
        self.needed = needed
        self.free = free


class RetrievalError(Exception):
    """Results that weren't retrieved: nothing was written into their destination."""


class DestinationMissingError(RetrievalError):
    """The destination folder no longer exists: the user chooses where the results go."""


class UnsafeArchiveError(RetrievalError):
    """A member of the received stream that isn't a requested file, such as a link out."""


class PartlyRetrievedError(RetrievalError):
    """Results of which some are in place, and the others couldn't be moved there.

    ``retrieved`` names the files in place, ``missing`` the others: they stay on the machine.
    """

    def __init__(
        self, retrieved: Sequence[PurePosixPath], missing: Sequence[PurePosixPath], reason: str
    ) -> None:
        """Keep the names in place, the names left out, and why the first left out failed."""
        super().__init__(
            f"{len(retrieved)} of {len(retrieved) + len(missing)} results were retrieved. "
            f"These weren't: {', '.join(map(str, missing))}. {reason}"
        )
        self.retrieved = tuple(retrieved)
        self.missing = tuple(missing)


@attrs.frozen
class ListedFile:
    """A file to send: its path on this computer, its name in the run folder, its size.

    ``kept`` is what was read of it before its send: its content, or its size and date.
    """

    path: Path
    name: PurePosixPath
    size: int
    kept: Optional[Union[HeldContent, FileDate]] = None


@attrs.frozen
class FileList:
    """The files to send, sorted by name, with their total size."""

    files: tuple[ListedFile, ...]

    @property
    def total(self) -> int:
        """Return the size of all the files, in bytes."""
        return sum(file.size for file in self.files)

    def biggest(self, count: int = 10) -> tuple[ListedFile, ...]:
        """Return the ``count`` biggest files, the biggest first, for the dialog."""
        return tuple(sorted(self.files, key=lambda file: (-file.size, file.name))[:count])

    def holding(self, paths: Collection[Path]) -> FileList:
        """Return the list with the content of the files at ``paths``, read now.

        They are sent as they are now, whatever becomes of them before the send. Give small
        files, such as a case file: their content stays in memory until then. Each path is
        that of a file of the list on this computer. Raise ``InputsError`` for a path that the
        list doesn't hold, such as a folder or a file excluded, and for a file that can't be
        read.
        """
        wanted = {_comparable(path): path for path in paths}
        problems: list[str] = []
        files: list[ListedFile] = []
        found: set[Path] = set()
        for file in self.files:
            path = _comparable(file.path)
            held = file
            if path in wanted:
                found.add(path)
                try:
                    held = _held(file)
                except OSError as error:
                    problems.append(f"{file.path}: {error.strerror}")
            files.append(held)
        problems += [
            f"{given}: no file of the inputs to send"
            for path, given in wanted.items()
            if path not in found
        ]
        if problems:
            raise InputsError(problems)
        return FileList(tuple(files))

    def dated(self) -> FileList:
        """Return the list with the size and the date that its files have now.

        A file that changes after that isn't sent: the send fails with ``InputChangedError``.
        The files whose content or date is kept already stay as they are. Raise
        ``InputsError`` for the files that are gone.
        """
        problems: list[str] = []
        files: list[ListedFile] = []
        for file in self.files:
            dated = file
            if file.kept is None:
                try:
                    status = file.path.stat()
                except OSError as error:
                    problems.append(f"{file.path}: {error.strerror}")
                    continue
                date = FileDate(status.st_size, status.st_mtime_ns)
                dated = attrs.evolve(file, size=date.size, kept=date)
            files.append(dated)
        if problems:
            raise InputsError(problems)
        return FileList(tuple(files))

    def local_files(self) -> tuple[LocalFile, ...]:
        """Return the files as the transport sends them."""
        return tuple(LocalFile(file.path, file.name, file.kept) for file in self.files)


def _held(file: ListedFile) -> ListedFile:
    with file.path.open("rb") as stream:
        content = stream.read()
        status = os.fstat(stream.fileno())
    held = HeldContent(content, status.st_mtime_ns, status.st_mode)
    return attrs.evolve(file, size=len(content), kept=held)


@attrs.frozen
class _Exclusions:
    """The exclusions, split once: patterns of a name, and patterns of a path.

    A pattern without ``/`` matches a file's or a folder's name at any depth, such as
    ``__pycache__`` or ``*.pyc``. A pattern with ``/`` matches the path from the input folder,
    such as ``results/*`` or ``mesh/old``. The walk doesn't enter an excluded folder, so the
    files that it holds are excluded with it.
    """

    names: tuple[str, ...]
    paths: tuple[str, ...]

    @classmethod
    def of(cls, patterns: Sequence[str]) -> _Exclusions:
        stripped = [pattern.strip("/") for pattern in patterns]
        return cls(
            tuple(pattern for pattern in stripped if "/" not in pattern),
            tuple(pattern for pattern in stripped if "/" in pattern),
        )

    def match(self, name: str, relative: str) -> bool:
        """Return whether the entry ``name``, at ``relative`` in the input folder, is excluded."""
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in self.names) or any(
            fnmatch.fnmatchcase(relative, pattern) for pattern in self.paths
        )


def build_file_list(
    root: Path,
    exclusions: Sequence[str] = (),
    external_inputs: Sequence[Path] = (),
    paths: Optional[InputPaths] = None,
) -> FileList:
    """List the files to send: the input folder, minus the exclusions, plus the external inputs.

    The input folder's files go to ``inputs/``, the external inputs to ``external/``, by name;
    an external folder keeps its tree. The second external input of a name goes to
    ``external.2/<name>``, the third to ``external.3/<name>``; one path given twice is one input.
    With ``paths``, relative to the input folder, only these
    files and folders of it are listed, at the same place under ``inputs/``: the rest of the
    folder isn't read. A link that leads inside its folder is sent as the file it leads to; a
    link out of the folder, a broken link, a missing input and a path that an exclusion leaves
    out are refused, all of them at once, in an ``InputsError``. The default exclusions always
    apply.
    """
    problems: list[str] = []
    files: dict[PurePosixPath, ListedFile] = {}
    if not root.is_dir():
        problems.append(f"{root}: the input folder doesn't exist")
    elif paths is None:
        _walk(root, INPUTS, (*DEFAULT_EXCLUSIONS, *exclusions), files, problems)
    else:
        for path in paths.paths:
            _add_named(root, path, (*DEFAULT_EXCLUSIONS, *exclusions), files, problems)
    for external, place in _external_places(external_inputs).items():
        if external.name in {"", ".."}:
            # its place would be external/.. or external/: out of its own folder on the machine
            problems.append(f"{external}: an external input ends with its own name, not .. or /")
        elif external.is_dir():
            _walk(external, place, DEFAULT_EXCLUSIONS, files, problems)
        elif external.is_file():
            files[place] = ListedFile(external, place, external.stat().st_size)
        else:
            problems.append(f"{external}: the input doesn't exist")
    if problems:
        raise InputsError(problems)
    return FileList(tuple(files[name] for name in sorted(files)))


def machine_path(attempt: Attempt, local_path: str | os.PathLike[str]) -> Optional[PurePosixPath]:
    """Return where a file or a folder of the inputs is on the machine, once ``attempt`` is sent.

    The input folder's files are in ``inputs/`` of the attempt's folder, and the external inputs
    in ``external/<name>/``, or ``external.<n>/<name>/`` for the n-th of a name, as
    ``build_file_list`` lists them with the request's exclusions. Return ``None`` for a path
    that this list leaves out: outside the input folder and the external inputs, above them,
    missing, excluded, or a folder without a file sent. A file taken out of the list that is
    sent, but not out of the request, keeps its path. A file that ``FileList.holding`` keeps, then
    removed, is missing here too: ask for its path before. Raise ``InputsError`` when the inputs
    can't be sent, as ``build_file_list`` does.
    """
    request = attempt.request
    externals = tuple(Path(path) for path in request.external_inputs)
    listed = build_file_list(
        Path(request.input_folder), request.exclusions, externals, request.input_paths
    )
    roots = {INPUTS: _comparable(Path(request.input_folder))} | {
        place: _comparable(external) for external, place in _external_places(externals).items()
    }
    wanted = _comparable(Path(local_path))
    for file in listed.files:
        path = _comparable(file.path)
        if path == wanted:
            return attempt.folder / file.name
        top = file.name.parts[0]
        root = roots[INPUTS if top == INPUTS.name else PurePosixPath(*file.name.parts[:2])]
        # a folder: at or below the file's root, never above it; its name as the list spells it
        if wanted in path.parents and (wanted == root or root in wanted.parents):
            depth = len(path.relative_to(wanted).parts)
            return attempt.folder / file.name.parents[depth - 1]
    return None


def _external_places(externals: Sequence[Path]) -> dict[Path, PurePosixPath]:
    """Return the place in the run folder of each external input, by its path.

    The first of a name goes to ``external/<name>``, the next to ``external.2/<name>``, and so
    on. A path given twice, written the same way, is one input: ``a/link/../b`` may be another
    folder than ``a/b``, and goes to its own place.
    """
    places: dict[Path, PurePosixPath] = {}
    count: dict[str, int] = {}
    for external in externals:
        if external in places:
            continue
        count[external.name] = count.get(external.name, 0) + 1
        number = count[external.name]
        top = EXTERNAL if number == 1 else EXTERNAL.with_name(f"{EXTERNAL.name}.{number}")
        places[external] = top / external.name
    return places


def _comparable(path: Path) -> Path:
    """Return ``path`` absolute and normalized, links kept: a link is sent under its own name.

    Windows compares paths without their case.
    """
    return Path(os.path.normcase(os.path.normpath(path.absolute())))


_TOP = PurePosixPath()  # where a walk of a whole folder starts in it


def _add_named(
    root: Path,
    path: PurePosixPath,
    patterns: Sequence[str],
    files: dict[PurePosixPath, ListedFile],
    problems: list[str],
) -> None:
    """Add the file or the folder at ``path`` in the input folder ``root``, as its walk would."""
    local = root.joinpath(*path.parts)
    exclusions = _Exclusions.of(patterns)
    # the path itself, or a folder that holds it: the walk of the whole folder would skip it
    for depth in range(1, len(path.parts) + 1):
        part = PurePosixPath(*path.parts[:depth])
        if exclusions.match(part.name, part.as_posix()):
            problems.append(f"{local}: an exclusion leaves it out, or a folder that holds it")
            return
    if not os.path.lexists(local):
        problems.append(f"{local}: the input doesn't exist")
        return
    # a link on the way, such as a folder that holds the path, can lead out too
    target = Path(os.path.realpath(local))
    if not _inside(target, Path(os.path.realpath(root))):
        problems.append(f"{local}: a link that leads out of its folder, to {target}")
    elif local.is_dir():
        _walk(local, INPUTS, patterns, files, problems, top=root, start=path)
        if not any(name.is_relative_to(INPUTS / path) for name in files):
            # such as emptied by an exclusion of its files: nothing of it would be sent
            problems.append(f"{local}: a folder of the inputs that holds no file to send")
    elif local.is_file():
        files[INPUTS / path] = ListedFile(local, INPUTS / path, local.stat().st_size)
    else:
        problems.append(f"{local}: a link to nothing, or no file nor folder")


def _walk(  # noqa: PLR0913 (where the walk starts in its folder are keyword arguments)
    root: Path,
    prefix: PurePosixPath,
    patterns: Sequence[str],
    files: dict[PurePosixPath, ListedFile],
    problems: list[str],
    *,
    top: Optional[Path] = None,
    start: PurePosixPath = _TOP,
) -> None:
    """Add the files under ``root``, following the links that stay inside ``top``, or ``root``.

    ``start`` is the path of ``root`` in ``top``: the exclusions match from ``top``, and the
    files are named ``prefix / start / ...``. A folder reached through a link is listed again
    under the link's name. A link to a folder that holds it would never end: it is skipped.
    """
    # os.scandir keeps what the folder's listing tells of each entry: on Windows, its type and
    # its size, without a stat or an open per file. Only a link needs its real path.
    exclusions = _Exclusions.of(patterns)
    real_root = Path(os.path.realpath(root if top is None else top))
    # the folders that hold root in top: a link inside it to one of them would list them again
    above = frozenset(
        Path(os.path.realpath(real_root.joinpath(*start.parts[:depth])))
        for depth in range(len(start.parts))
    )
    stack: list[tuple[Path, PurePosixPath, frozenset[Path]]] = [(root, start, above)]
    while stack:
        folder, folder_name, holders = stack.pop()
        real = Path(os.path.realpath(folder))
        if real in holders:
            continue
        with os.scandir(folder) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
        for entry in entries:
            relative = folder_name / entry.name
            if exclusions.match(entry.name, relative.as_posix()):
                continue
            path = folder / entry.name
            if entry.is_symlink():
                target = Path(os.path.realpath(path))
                if not _inside(target, real_root):
                    problems.append(f"{path}: a link that leads out of its folder, to {target}")
                    continue
            if entry.is_dir():
                stack.append((path, relative, holders | {real}))
            elif entry.is_file():
                files[prefix / relative] = ListedFile(path, prefix / relative, entry.stat().st_size)
            elif entry.is_symlink():
                problems.append(f"{path}: a link to nothing")
            # sockets, pipes and devices are no inputs


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def check_free_space(
    transport: Transport, folder: PurePosixPath, needed: int, *, timeout: float
) -> None:
    """Raise ``NotEnoughSpaceError`` when ``folder`` on the machine has less than ``needed`` free.

    Raise ``OSError``, with ``df``'s error output, when the free space can't be read.
    """
    completed = transport.run(["df", "-Pk", "--", folder.as_posix()], timeout=timeout)
    lines = decode_output(completed.stdout).splitlines()
    fields = lines[1].split() if completed.returncode == 0 and len(lines) > 1 else []
    if len(fields) < 4 or not fields[3].isdigit():  # noqa: PLR2004 (df -P's fourth column)
        msg = f"The free space of {folder} couldn't be read: {decode_output(completed.stderr)}"
        raise OSError(msg)
    free = int(fields[3]) * _BYTES_PER_KB
    if free < needed:
        where = f"in {folder}"
        raise NotEnoughSpaceError(where, needed, free)


@attrs.frozen
class RemoteFile:
    """A result on the machine: its name in the run's working folder, and its size."""

    name: PurePosixPath
    size: int


# Each regular file under run/, as "<size> <name>\0": a name may hold any byte but NUL.
_LIST = r"""cd "$1" || exit 1
find . -type f -printf '%s %P\0'
"""


def list_results(
    transport: Transport, folder: PurePosixPath, *, timeout: float
) -> tuple[RemoteFile, ...]:
    """Return the files that the run wrote in its working folder, sorted by name.

    Raise ``OSError`` when they can't be listed, such as when the run folder is gone.
    """
    completed = transport.run(
        ["sh", "-c", _LIST, "sh", (folder / RESULTS).as_posix()], timeout=timeout
    )
    if completed.returncode != 0:
        msg = f"The results in {folder} couldn't be listed: {decode_output(completed.stderr)}"
        raise OSError(msg)
    return parse_listing(completed.stdout)


def parse_listing(listing: bytes) -> tuple[RemoteFile, ...]:
    """Return the files of a listing, each ``<size> <name>`` and a NUL, sorted by name."""
    files = []
    for entry in listing.split(b"\0"):
        size, _, name = entry.partition(b" ")
        if size.isdigit() and name:
            files.append(RemoteFile(PurePosixPath(os.fsdecode(name)), int(size)))
    return tuple(sorted(files, key=lambda file: file.name))


def name_problem(name: PurePosixPath, *, windows: bool = sys.platform == "win32") -> Optional[str]:
    """Return why ``name`` can't be written on this computer, or ``None``.

    On Windows, ``a:b.txt``, ``NUL`` or ``notes.`` are refused: the app lists them, and
    retrieves the others.
    """
    try:
        relative_name(name)
    except ValueError as error:
        return str(error)
    if not windows:
        return None
    for part in name.parts:
        if _WINDOWS_CHARACTERS.search(part):
            return f'Windows refuses the characters <>:"|?*\\ in a name: {name}'
        if part.split(".")[0].upper() in WINDOWS_DEVICES:
            return f"Windows keeps the name {part.split('.')[0]} for a device: {name}"
        if part.endswith((".", " ")):
            return f"Windows refuses a name that ends with a dot or a space: {name}"
    return None


def retrieve(  # noqa: PLR0913 (each setting is a keyword argument)
    transport: Transport,
    folder: PurePosixPath,
    files: Sequence[RemoteFile],
    destination: Path,
    run_id: str,
    *,
    windows: bool = sys.platform == "win32",
    progress: Optional[Callable[[int], None]] = None,
    wrapper: Sequence[str] = (),
) -> None:
    """Retrieve ``files`` from the run's working folder into ``destination``.

    ``wrapper`` runs the remote ``tar``, as in ``Transport.receive_tar``.

    The files are unpacked into ``destination/.<run-id>.partial/``, each member checked first,
    then moved into place. Before the move, a failure removes the partial folder, and nothing in
    ``destination`` changes. Raise ``DestinationMissingError`` when ``destination`` is gone,
    ``NotEnoughSpaceError`` when this computer lacks the space, ``UnsafeArchiveError`` for a
    member that isn't a requested file, and ``RetrievalError`` on a Python that can't unpack
    safely, or for a result whose place a folder or a file of ``destination`` takes. Raise
    ``PartlyRetrievedError`` when a move fails, such as on a file that another program holds
    open on Windows: the files moved before it stay in place.
    """
    if not hasattr(tarfile, "data_filter"):  # pragma: no cover (the CI job on 3.9.16)
        msg = (
            f"Python {platform.python_version()} can't unpack results safely. Use Python 3.9.17, "
            "3.10.12, 3.11.4 or a later release of the same series, or Python 3.12 or newer."
        )
        raise RetrievalError(msg)

    def fill(partial: Path) -> None:
        names = [file.name for file in files]
        if names:
            transport.receive_tar(
                names,
                folder / RESULTS,
                lambda stream: _unpack(stream, partial, set(names)),
                progress,
                wrapper=wrapper,
            )

    place_results(files, destination, run_id, fill, windows=windows)


def place_results(
    files: Sequence[RemoteFile],
    destination: Path,
    run_id: str,
    fill: Callable[[Path], None],
    *,
    windows: bool = sys.platform == "win32",
) -> None:
    """Let ``fill`` write ``files`` into a partial folder, then move them into ``destination``.

    The names, the space and the places are checked first. It raises as ``retrieve`` does.
    """
    names = [file.name for file in files]
    partial = destination / f".{run_id}.partial"
    for name in names:
        problem = name_problem(name, windows=windows)
        if problem is None and name.parts[0] == partial.name:
            problem = f"the name of the folder that results are unpacked into: {name}"
        if problem is not None:
            raise UnsafeArchiveError(problem)
    if not destination.is_dir():
        msg = f"The destination of the results no longer exists: {destination}"
        raise DestinationMissingError(msg)
    for name in names:
        _check_place(destination, name)
    needed = sum(file.size for file in files)
    free = shutil.disk_usage(destination).free
    if free < needed:
        where = f"in {destination}"
        raise NotEnoughSpaceError(where, needed, free)
    if partial.exists():  # a retrieval that failed before: the companion made it
        shutil.rmtree(partial)
    partial.mkdir()
    try:
        fill(partial)
        _move_into_place(partial, destination, names)
    finally:
        shutil.rmtree(partial, ignore_errors=True)


def _check_place(destination: Path, name: PurePosixPath) -> None:
    """Raise ``RetrievalError`` when a folder or a file of ``destination`` takes ``name``'s place.

    A folder can't be replaced by a file, and a file can't hold a folder.
    """
    target = destination.joinpath(*name.parts)
    taken = target if target.is_dir() else None
    for parent in name.parents:  # up to ``destination`` itself, which is a folder
        place = destination.joinpath(*parent.parts)
        if place.exists() and not place.is_dir():
            taken = place
    if taken is not None:
        what = "folder" if taken.is_dir() else "file"
        msg = f"The {what} {taken} takes the place of the result {name}. Nothing was retrieved."
        raise RetrievalError(msg)


def _move_into_place(partial: Path, destination: Path, names: Sequence[PurePosixPath]) -> None:
    """Move each file from ``partial`` into ``destination``, over an older copy."""
    for index, name in enumerate(names):
        target = destination.joinpath(*name.parts)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            partial.joinpath(*name.parts).replace(target)
        except OSError as error:
            raise PartlyRetrievedError(names[:index], names[index:], str(error)) from error


def sync_files(
    files: Iterable[tuple[Path, Path]], *, windows: bool = sys.platform == "win32"
) -> None:
    """Put files on this computer's disk, so that a power cut keeps them.

    Each comes with a folder above it: the folders from the file up to that one are put there
    too, except on Windows, which can't. Raise ``OSError`` when the disk refuses, but for the
    folders of a file system that has no such request, as some shared ones.
    """
    folders: set[Path] = set()
    for path, root in files:
        _sync(path, os.O_RDWR if windows else os.O_RDONLY)  # Windows refuses it read-only
        folders.add(root)
        folders.update(itertools.takewhile(root.__ne__, path.parents))
    if not windows:
        for folder in folders:
            _sync_folder(folder)


#: the errors of a file system without the request, as some shared ones. macOS has two numbers for
#: "not supported"
_NO_SYNC = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})


def _sync_folder(folder: Path) -> None:
    try:
        _sync(folder, os.O_RDONLY)
    except OSError as error:
        if error.errno not in _NO_SYNC:
            raise


def _sync(path: Path, flags: int) -> None:
    fd = os.open(path, flags)
    try:
        os.fsync(fd)
        if sys.platform == "darwin":  # pragma: no cover (tested by the job on macOS)
            # fsync leaves the content in the disk's own cache there
            try:
                fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
            except OSError as error:
                if error.errno not in {*_NO_SYNC, errno.ENOTTY}:
                    raise
    finally:
        os.close(fd)


def _unpack(stream: BinaryIO, partial: Path, expected: set[PurePosixPath]) -> None:
    """Unpack the requested files of ``stream`` into ``partial``, each member checked first."""
    unpacked: set[PurePosixPath] = set()
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            # the requested names were checked: a member is one of them, unpacked once
            name = PurePosixPath(member.name)
            problem: Optional[str] = None
            if name not in expected or name in unpacked:
                problem = "a file that wasn't requested, or twice"
            elif member.islnk() and PurePosixPath(member.linkname) not in unpacked:
                problem = f"a link to {member.linkname}, which isn't a file received before"
            elif not (member.isfile() or member.islnk()):
                problem = "not a regular file"
            if problem is not None:
                msg = f"The results hold {member.name!r}: {problem}. Nothing was retrieved."
                raise UnsafeArchiveError(msg)
            archive.extract(member, partial, filter="data")
            unpacked.add(name)
    if expected - unpacked:
        missing = ", ".join(sorted(map(str, expected - unpacked)))
        msg = f"The results stream lacks: {missing}. Nothing was retrieved."
        raise UnsafeArchiveError(msg)


@attrs.frozen
class QueuedTransfer:
    """A transfer waiting or running: its key, its machine, its size in bytes."""

    key: str
    machine: str
    size: int


def next_transfers(
    waiting: Sequence[QueuedTransfer], running: Collection[QueuedTransfer]
) -> tuple[QueuedTransfer, ...]:
    """Return the waiting transfers to start now, in their order.

    One transfer at a time per machine, in the order of ``waiting``; machines transfer in
    parallel. A transfer under ``SMALL_TRANSFER_BYTES`` never waits, and never holds a machine.
    """
    busy = {transfer.machine for transfer in running if transfer.size >= SMALL_TRANSFER_BYTES}
    starting = []
    for transfer in waiting:
        if transfer.size < SMALL_TRANSFER_BYTES:
            starting.append(transfer)
        elif transfer.machine not in busy:
            busy.add(transfer.machine)
            starting.append(transfer)
    return tuple(starting)
