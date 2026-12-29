"""Keep big inputs in the workspace of a machine, and give them to the next runs.

ComposeUI HPC runs this script as ``python3 -c <this script> <mode> <store> ...``, on the
machine's Python, which can be as old as 3.6 (RHEL 8). It uses the standard library only, no syntax
newer than 3.6, and ASCII only.

    sizes <store> <most bytes>
    take <store> <run folder> <seconds> <study> <send>
    keep <store> <run folder> <seconds> <study> <most bytes> <reserved bytes>
    list <store>
    empty <store>

- ``sizes`` removes the inputs unused for 30 days, then the oldest above the limit. It prints the
  sizes of the others, as a line of JSON: ``{"sizes": [1048576]}``.
- ``take`` copies inputs into the run folder. It reads them on its standard input, as a JSON list of
  ``[SHA-256, name, mode, time]``, and prints the places in this list of those that it copied:
  ``{"taken": [0, 2]}``.
- ``keep`` copies files of the run folder into the store. It reads their names on its standard
  input, as a JSON list.
- ``list`` prints the studies: ``{"studies": [{"key": "<its folder>", "study": "<study>",
  "used": <time>, "files": [[<number>, <bytes>]]}]}``. A file that two studies share has the same
  number in both.
- ``empty`` removes the store.

``sizes``, ``list`` and ``empty`` also remove what a removal that was cut left:
``<store>.removed.<...>``.

``<study>`` is a text that names the study of the run, which this script doesn't read. The store has
a folder for each study, named by the SHA-256 of this text, and the text is in its ``study.json``.
The inputs are beside it, each under the SHA-256 of its content. An input of two studies is one
file, with a hard link in both folders: the removal of a study leaves it to the other. On a file
system without hard links, it stays in the folder of the first one.

No lock protects the store: a copy gets its name once it is whole, it never changes, and it can go
at any moment. ``specs/Inputs.tla`` checks these rules:

- **A run gets a copy, never a hard link:** a command that writes in its input would change the
  inputs of the next runs. On a file system that shares blocks, such as XFS, the copy is instant.
- **A copy is hashed as it is written,** on both ways. One that the disk damaged isn't given, and
  goes; a file that changes while it is kept gets the name of what was copied.
- **``take`` writes in the run folder of its own send only.** When that send loses its connection,
  the next try makes a new folder of the same name. So ``take`` stops once its folder is gone. One
  that starts late finds another ``send_id`` in the folder than its own, and does nothing.
- **A copy never makes its study's folder again.** The user can remove the study while an input is
  copied: the folder is made before the copy, so that this input goes with it.
"""

# Python 3.6 has no "from __future__ import annotations": the annotations come from typing.
import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import sys
import time
from typing import Any, BinaryIO, Callable, Dict, List, Tuple

if sys.platform != "win32":  # ComposeUI HPC reads this module there too, to send it
    import fcntl

UNUSED_DAYS = 30
"""The days after which an input that no run used goes."""

_DAY = 86400
_BLOCK = 1 << 20
_FICLONE = 0x40049409  # the request of Linux that shares the blocks of a file with its copy
_NAME = re.compile(rb"[0-9a-f]{64}")
_SEND_ID = b"send_id"  # the file of the run folder that tells the tries of a send apart
_STUDY = b"study.json"  # the file of a study's folder that names the study
_HALF = b".half-"  # what isn't whole yet


class _StoppedError(Exception):
    """The time is over, or the run folder is gone."""


def _clone(source: BinaryIO, target: BinaryIO) -> bool:
    """Share the blocks of ``source`` with ``target``; return whether the file system can."""
    try:
        fcntl.ioctl(target.fileno(), _FICLONE, source.fileno())
    except OSError:
        return False
    return True


def _copy(source: bytes, target: bytes, check: Callable[[], None]) -> str:
    """Copy ``source`` to ``target``, and return the SHA-256 of what ``target`` holds."""
    digest = hashlib.sha256()
    with open(source, "rb") as reading, open(target, "w+b") as writing:  # noqa: PTH123 (bytes)
        cloned = _clone(reading, writing)
        content = writing if cloned else reading
        while True:
            check()
            block = content.read(_BLOCK)
            if not block:
                return digest.hexdigest()
            digest.update(block)
            if not cloned:
                writing.write(block)


def _remove(path: bytes) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)  # noqa: PTH108 (bytes)


def _own(name: bytes) -> bytes:
    """Return ``name``, for what isn't whole yet, as no other script on any node writes it."""
    return b"%s%s-%d" % (name, os.fsencode(os.uname().nodename), os.getpid())


def _scan(folder: bytes) -> "List[os.DirEntry[bytes]]":
    try:
        return list(os.scandir(folder))
    except OSError:
        return []


def _studies(store: bytes) -> List[bytes]:
    """Return the folder of each study."""
    return sorted(entry.path for entry in _scan(store) if _NAME.fullmatch(entry.name))


def _folder(store: bytes, study: str) -> bytes:
    """Return the path of the folder of ``study``."""
    name = hashlib.sha256(study.encode()).hexdigest()
    return os.path.join(store, name.encode())  # noqa: PTH118 (bytes)


def _make_study(store: bytes, study: str) -> None:
    """Make the folder of ``study`` if it is missing, and note that it is used now.

    It gets its name with ``study.json`` in it, so that no folder is without; a damaged one is
    written again. The time of this file is that of the study's last use. A script makes the folder
    once, before its first copy: the user can remove the study during the others.
    """
    folder, text = _folder(store, study), study.encode()
    named = os.path.join(folder, _STUDY)  # noqa: PTH118 (bytes)
    there = b""
    with contextlib.suppress(OSError), open(named, "rb") as reading:  # noqa: PTH123 (bytes)
        there = reading.read()
    if there != text:
        new = os.path.join(store, _own(_HALF))  # noqa: PTH118 (bytes)
        os.makedirs(new, exist_ok=True)  # noqa: PTH103 (bytes)
        with open(os.path.join(new, _STUDY), "wb") as writing:  # noqa: PTH118, PTH123 (bytes)
            writing.write(text)
        try:
            os.rename(new, folder)  # noqa: PTH104 (bytes)
        except OSError:  # it is there: another send made it meanwhile, or its file is damaged
            with contextlib.suppress(OSError):
                os.replace(os.path.join(new, _STUDY), named)  # noqa: PTH105, PTH118 (bytes)
            shutil.rmtree(os.fsdecode(new), ignore_errors=True)
    os.utime(named)


def _entries(store: bytes) -> List[Tuple[float, int, List[bytes]]]:
    """Return the time of the last use, the size and the paths of each input kept.

    What a script that was killed left half made goes after a day.
    """
    found = {}  # type: Dict[Tuple[int, int], Tuple[float, int, List[bytes]]]
    for entry in _scan(store) + [one for study in _studies(store) for one in _scan(study)]:
        # another send can remove it meanwhile
        with contextlib.suppress(OSError):
            status = entry.stat(follow_symlinks=False)
            if entry.name.startswith(_HALF):
                if status.st_mtime < time.time() - _DAY:
                    _remove(entry.path)
                    shutil.rmtree(os.fsdecode(entry.path), ignore_errors=True)
            elif _NAME.fullmatch(entry.name) and entry.is_file(follow_symlinks=False):
                file = (status.st_dev, status.st_ino)
                found.setdefault(file, (status.st_mtime, status.st_size, []))[2].append(entry.path)
    return list(found.values())


def _surplus(store: bytes, most: int) -> Tuple[int, int, List[bytes]]:
    """Return what goes: the inputs unused for long, then the oldest above ``most`` bytes.

    These are the bytes that stay, the bytes that go, and the paths that go.
    """
    entries = sorted(_entries(store))
    stay, gone = sum(size for _, size, _ in entries), 0
    paths = []
    for used, size, links in entries:
        if stay <= most and used >= time.time() - UNUSED_DAYS * _DAY:
            break
        paths.extend(links)
        stay, gone = stay - size, gone + size
    return stay, gone, paths


def _answer(found: Dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(found) + "\n")


def _remove_leftovers(store: bytes) -> None:
    """Remove what ``remove_kept_inputs`` of the provider left when it was cut."""
    workspace, name = os.path.split(store)
    with contextlib.suppress(OSError):
        for entry in os.listdir(workspace):  # noqa: PTH208 (bytes)
            if entry.startswith(name + b".removed."):
                path = os.path.join(workspace, entry)  # noqa: PTH118 (bytes)
                shutil.rmtree(os.fsdecode(path), ignore_errors=True)


def _remove_study(store: bytes, study: bytes) -> None:
    """Remove a study's folder, or the store, renamed first: a copy that goes on leaves nothing."""
    gone = _own(store + b".removed.")
    with contextlib.suppress(OSError):
        os.rename(study, gone)  # noqa: PTH104 (bytes)
        shutil.rmtree(os.fsdecode(gone), ignore_errors=True)


def _remove_empty_studies(store: bytes) -> None:
    """Remove the studies without inputs, but a recent one: a copy can be going on for it."""
    for study in _studies(store):
        with contextlib.suppress(OSError):
            used = os.stat(os.path.join(study, _STUDY)).st_mtime  # noqa: PTH116, PTH118 (bytes)
            if used < time.time() - _DAY and os.listdir(study) == [_STUDY]:  # noqa: PTH208 (bytes)
                _remove_study(store, study)
    with contextlib.suppress(OSError):  # it has other studies
        os.rmdir(store)  # noqa: PTH106 (bytes)


def empty(store: bytes) -> None:
    """Remove the store, with what a removal that was cut left."""
    _remove_study(store, store)
    _remove_leftovers(store)


def sizes(store: bytes, most: int) -> None:
    """Remove what goes, and print the sizes of the inputs kept."""
    _remove_leftovers(store)
    for path in _surplus(store, most)[2]:
        _remove(path)
    _remove_empty_studies(store)
    _answer({"sizes": sorted({size for _, size, _ in _entries(store)})})


def list_studies(store: bytes) -> None:
    """Print the studies that have inputs, with their files."""
    _remove_leftovers(store)
    _remove_empty_studies(store)
    files = {}  # type: Dict[bytes, List[List[int]]]
    for number, (_, size, links) in enumerate(_entries(store)):
        for link in links:
            files.setdefault(os.path.dirname(link), []).append([number, size])  # noqa: PTH120
    studies = []
    for study in sorted(files):
        # the user can remove it meanwhile
        with contextlib.suppress(OSError):
            with open(os.path.join(study, _STUDY), "rb") as reading:  # noqa: PTH118, PTH123 (bytes)
                text = reading.read().decode("ascii", "replace")
                used = os.fstat(reading.fileno()).st_mtime
            key = os.path.basename(study).decode()  # noqa: PTH119 (bytes)
            studies.append({"key": key, "study": text, "used": used, "files": files[study]})
    _answer({"studies": studies})


def _links(store: bytes, own: bytes, name: bytes) -> List[bytes]:
    """Return the paths of the input ``name``, that of the study's folder ``own`` first."""
    folders = [own] + [study for study in _studies(store) if study != own]
    paths = [os.path.join(folder, name) for folder in folders]  # noqa: PTH118 (bytes)
    return [path for path in paths if os.path.exists(path)]  # noqa: PTH110 (bytes)


def _give(links: List[bytes], own: bytes, wanted: List[Any], check: Callable[[], None]) -> bool:
    """Copy an input, which ``links`` are the paths of, into the run folder, the current one.

    Return whether the run has it. It then has a link in ``own`` too, the folder of its study.
    """
    digest, text, mode, modified = wanted
    name = text.encode("utf-8", "surrogateescape")
    whole = False
    try:
        check()
        os.makedirs(os.path.dirname(name) or b".", exist_ok=True)  # noqa: PTH103, PTH120
        if _copy(links[0], name, check) == digest:
            os.chmod(name, mode)  # noqa: PTH101 (bytes)
            os.utime(name, (modified, modified))
            whole = True
        else:
            # the disk damaged it, but not the copy that another study has of its own
            for link in [link for link in links if os.path.samefile(link, links[0])]:  # noqa: PTH121
                _remove(link)
    except OSError:
        pass  # it went meanwhile, or the disk is full: the file is sent
    finally:
        if not whole:
            _remove(name)
    if whole:
        with contextlib.suppress(OSError):
            os.utime(links[0])  # used now
            os.link(links[0], os.path.join(own, digest.encode()))  # noqa: PTH118 (bytes)
    return whole


def take(store: bytes, folder: bytes, end: float, study: str, send: str) -> None:
    """Copy the inputs of the standard input into the run folder, but those that aren't whole.

    Those of another study get a link in the folder of ``study``.
    """
    mask = os.umask(0o077)
    os.chdir(folder)
    here = os.stat(b".")  # noqa: PTH116 (bytes)
    with open(_SEND_ID) as mine:  # noqa: PTH123 (bytes)
        if mine.read() != send:  # this script started late: the folder is the next try's
            _answer({"taken": []})
            return

    def check() -> None:
        try:
            there = os.stat(folder)  # noqa: PTH116 (bytes)
        except OSError:
            raise _StoppedError from None
        if (there.st_dev, there.st_ino) != (here.st_dev, here.st_ino) or time.monotonic() > end:
            raise _StoppedError

    own, is_made = _folder(store, study), False
    taken = []
    with contextlib.suppress(_StoppedError):
        for place, (digest, name, mode, modified) in enumerate(json.load(sys.stdin)):
            links = _links(store, own, digest.encode())
            if links and not is_made:
                is_made = True
                with contextlib.suppress(OSError):  # the run gets its copy all the same
                    _make_study(store, study)
            if links and _give(links, own, [digest, name, mode & ~mask, modified], check):
                taken.append(place)
    _answer({"taken": taken})


def keep(  # noqa: PLR0913, PLR0917 (the arguments of the command)
    store: bytes, folder: bytes, end: float, study: str, most: int, reserved: int
) -> None:
    """Copy the files of the standard input into the folder of ``study``, within the limit.

    The store never takes more space than it leaves free on the disk, without the bytes
    ``reserved`` for what the run copies at its start. When the disk or the
    account's quota is full all the same, the whole store goes: the runs' results come first.
    """
    os.umask(0o077)
    own, is_made = _folder(store, study), False
    half = os.path.join(own, _own(_HALF))  # noqa: PTH118 (bytes)

    def check() -> None:
        if time.monotonic() > end:
            raise _StoppedError

    for text in json.load(sys.stdin):
        source = os.path.join(folder, text.encode("utf-8", "surrogateescape"))  # noqa: PTH118
        try:
            size = os.stat(source).st_size  # noqa: PTH116 (bytes)
            stay, gone, paths = _surplus(store, most - size)
            free = shutil.disk_usage(os.fsdecode(folder)).free - reserved
            if stay + size > free + gone - size:
                continue
            for path in paths:
                _remove(path)
            if not is_made:
                _make_study(store, study)
                is_made = True
            name = _copy(source, half, check).encode()
            os.replace(half, os.path.join(own, name))  # noqa: PTH105, PTH118 (bytes)
        except _StoppedError:
            break
        except OSError as error:
            if error.errno in (errno.ENOSPC, errno.EDQUOT):
                empty(store)
                break
            continue  # such as a file that can't be read
        finally:
            _remove(half)


def main(argv: List[str]) -> None:
    """Run the mode that ``argv`` names."""
    mode, store = argv[0], os.fsencode(argv[1])
    if mode == "sizes":
        sizes(store, int(argv[2]))
    elif mode == "list":
        list_studies(store)
    elif mode == "empty":
        empty(store)
    else:
        folder, end = os.fsencode(argv[2]), time.monotonic() + float(argv[3])
        if mode == "take":
            take(store, folder, end, argv[4], argv[5])
        else:
            keep(store, folder, end, argv[4], int(argv[5]), int(argv[6]))


if __name__ == "__main__":
    main(sys.argv[1:])
