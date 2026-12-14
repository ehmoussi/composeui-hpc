"""The run folder on a plain machine: its ``request.json``, its wrapper ``run.sh``, its creation.

The run folder is the authority on a run (ROADMAP §10). ``run.sh`` writes the files that the
provider reads: ``boot_id``, ``pid``, ``state``, ``exit_code``, ``cancel_requested`` and
``canceled``. ``holder`` names the computer that holds the run, and ``retrieved`` what was
retrieved, and by which computer.
"""

from __future__ import annotations

import enum
import io
import re
import shlex
import tarfile
import time
from datetime import datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs

from composeui_hpc.runner.model import WORKING_FOLDER, Attempt
from composeui_hpc.runner.serialization import FORMAT_VERSION, to_versioned_json

if TYPE_CHECKING:
    from collections.abc import Mapping

    from composeui_hpc.runner.model import Environment
    from composeui_hpc.runner.transport import Transport

LOG = PurePosixPath("log")
"""The run's log, in its working folder ``run/``: the command's output, as ``run.sh`` writes it.

A retrieval brings it with the other files of ``run/``, to the same name.
"""

KILL_AFTER_S = 30
"""The grace between ``TERM`` and ``KILL`` when the time limit is reached."""

EXIT_NO_RUN_FOLDER = 90
"""The exit code that ``run.sh`` writes when it can't enter the run's working folder."""

EXIT_CANCELED_BEFORE_START = 143
"""The exit code that ``run.sh`` writes when it is canceled before the command starts.

It is the code of a command ended by ``TERM``, as when the cancel reaches the command.
"""

REQUEST_FORMAT = FORMAT_VERSION + 1
"""The newest format of ``request.json``: 2 adds the request's ``label`` and ``input_paths``.

A request that leaves the new fields unset is written in format 1, which an older version reads.
"""

_EXIT_EXISTS = 3  # the exit code of the creation command when the folder exists
_UNIT_NAME = re.compile(r"[A-Za-z0-9_.-]+")


class FolderState(enum.Enum):
    """The ``state`` file of a run folder: sent, running, then ended.

    Its format is the format version of the folder's ``request.json``.
    """

    sent = "sent"
    running = "running"
    ended = "ended"


@attrs.frozen
class RequestFile:
    """What ``request.json`` holds: the attempt, and the computer that started it.

    The run's cores are in its ``cores`` file, written when they are booked.
    """

    attempt: Attempt
    computer: str


def request_format(request_file: RequestFile) -> int:
    """Return the format to write ``request_file`` in: the oldest that holds what it uses."""
    request = request_file.attempt.request
    if request.label is not None or request.input_paths is not None:
        return REQUEST_FORMAT
    return FORMAT_VERSION


@attrs.frozen
class Retrieval:
    """One retrieval of a run's results: the computer, its time, the files now in place.

    The names are relative to the run's working folder, ``run/``.
    """

    computer: str
    retrieved_at: datetime
    files: tuple[PurePosixPath, ...]


@attrs.frozen
class RetrievedFile:
    """What ``retrieved`` holds: each retrieval of the run's results, the oldest first."""

    retrievals: tuple[Retrieval, ...] = ()


class RunFolderError(Exception):
    """The run folder couldn't be made on the machine."""


class RunFolderExistsError(RunFolderError):
    """A run folder with this name exists already: draw a new run ID and try again."""


def run_script(
    request_file: RequestFile,
    environment: Environment,
    tmpdir: PurePosixPath,
) -> str:
    """Return the text of ``run.sh``, the wrapper that runs the attempt's command under its caps.

    The command runs in the folder's ``run/``, with its output in ``run/log``, under
    ``timeout`` for a time limit, ``systemd-run`` for a memory limit, and ``taskset`` for the
    cores of the folder's ``cores`` file. The environment's setup lines are
    trusted (ROADMAP §15) and run as given.
    """
    attempt = request_file.attempt
    folder = attempt.folder
    if not folder.is_absolute():
        msg = f"A run folder must be an absolute path: {folder}"
        raise ValueError(msg)
    resources = attempt.request.resources
    command = attempt.request.command
    caps: list[str] = []
    limit_at: list[str] = []
    if resources.time_limit_s is not None:
        caps.append(f"timeout --kill-after={KILL_AFTER_S} {resources.time_limit_s}")
        limit_at.append(
            f"chpc_limit_at=$(($(cut -d. -f1 /proc/uptime) + {resources.time_limit_s}))"
        )
    if resources.memory_mb is not None:
        unit = f"chpc-{attempt.run_id}-{attempt.number}"
        if not _UNIT_NAME.fullmatch(unit):
            msg = f"A run ID must hold letters, digits, '_', '.' and '-' only: {attempt.run_id}"
            raise ValueError(msg)
        # Without MemorySwapMax=0, a run past MemoryMax goes on in the swap, and is never
        # killed: the cap would only slow it down.
        caps.append(
            f"systemd-run --user --scope --quiet --unit={unit} \\\n"
            f"    -p MemoryMax={resources.memory_mb}M -p MemorySwapMax=0 --"
        )
    # booked after run.sh was written: the booking writes the cores file
    caps.append('taskset -c "$(cat "$chpc_dir/cores")"')
    caps.append(shlex.join([command.program, *command.arguments]))
    bin_folder = shlex.quote(str(environment.path / "bin"))
    lines = [
        "#!/bin/sh",
        f"# composeui-hpc wrapper, format {FORMAT_VERSION}",
        "umask 077",
        f"chpc_dir={shlex.quote(str(folder))}",
        # Each file is written beside, then moved: a reader never sees it empty.
        (
            'chpc_put() { echo "$2" > "$chpc_dir/$1.tmp" && '
            'mv -f "$chpc_dir/$1.tmp" "$chpc_dir/$1"; }'
        ),
        # canceled says that the cancel reached the run before its command ended: a cancel
        # that comes later leaves the exit code alone (chpc_on_signal decides). It is written
        # before exit_code, so that a reader that finds exit_code finds it too.
        "chpc_finish() {",
        '  [ -z "$chpc_cancel" ] || chpc_put canceled 1',
        f'  chpc_put exit_code "$1"; chpc_put state {FolderState.ended.value}',
        "}",
        # sh runs no EXIT trap when a signal kills it: the signal is trapped, and the handler
        # marks the cancel, so that the command never starts after it. Once the command is
        # reaped, the signal came after its end: the handler leaves the verdict alone, and never
        # signals the child's pid, which another process may have taken. kill fails on a reaped
        # child: a signal between the reap and chpc_ended=1 comes after the end too.
        # From chpc_limit_at on, timeout has sent its TERM: it ends the command, and a cancel
        # is ignored. timeout's codes can't tell: uutils' gives 124 for a TERM it forwards
        # too, and KILLs at once on a second signal. chpc_limit_at is in seconds since the
        # boot, read after the fork: timeout starts its clock later, never earlier.
        "chpc_cancel=",
        "chpc_child=",
        "chpc_ended=",
        "chpc_limit_at=",
        "chpc_on_signal() {",
        '  touch "$chpc_dir/cancel_requested"',
        '  [ -z "$chpc_ended" ] || return 0',
        '  if [ -z "$chpc_child" ]; then chpc_cancel=1',
        (
            '  elif [ -n "$chpc_limit_at" ] && '
            '[ "$(cut -d. -f1 /proc/uptime)" -ge "$chpc_limit_at" ]; then :'
        ),
        '  elif kill -TERM "$chpc_child" 2>/dev/null; then chpc_cancel=1',
        "  fi",
        "}",
        "trap chpc_on_signal TERM INT HUP",
        # pid is written under the run folder's lock, which a removal holds: the removal finds
        # pid, or run.sh finds the folder gone and starts nothing. Without command, a lock file
        # that can't be opened, in a folder gone, would end sh with its own code.
        (
            f'command exec 9>> "$chpc_dir/lock" && flock 9 && [ -e "$chpc_dir/request.json" ] '
            f"|| exit {EXIT_NO_RUN_FOLDER}"
        ),
        # boot_id first: a reader that finds pid finds the boot it belongs to. run.sh is the
        # session's leader, started by setsid: its pid is the session's.
        'chpc_put boot_id "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)"',
        "chpc_put pid $$",
        # the lock is closed before the command: a run holds no lock while it runs
        "exec 9>&-",
        (
            f'cd "$chpc_dir/run" || {{ chpc_finish {EXIT_NO_RUN_FOLDER}; '
            f"exit {EXIT_NO_RUN_FOLDER}; }}"
        ),
        f'exec >> "$chpc_dir/run/{LOG}" 2>&1',
        f"chpc_put state {FolderState.running.value}",
        "",
        "# the environment's setup lines, as given (trusted)",
        *environment.setup,
        "",
        (
            f"export OMP_NUM_THREADS={resources.threads} TMPDIR={shlex.quote(str(tmpdir))} "
            f'PATH={bin_folder}:"$PATH"'
        ),
        # The MPI libraries' own binding would move the ranks off the run's cores. Open MPI 5
        # binds in its launcher, PRRTE, which reads only its own variable.
        "export OMPI_MCA_hwloc_base_binding_policy=none HYDRA_BIND=none",
        "export PRTE_MCA_hwloc_default_binding_policy=none",
        "",
        # A cancel that found no pid could only leave cancel_requested: it is read here.
        'if [ -n "$chpc_cancel" ] || [ -e "$chpc_dir/cancel_requested" ]; then',
        (
            f"  chpc_cancel=1; chpc_finish {EXIT_CANCELED_BEFORE_START}; "
            f"exit {EXIT_CANCELED_BEFORE_START}"
        ),
        "fi",
        # timeout, GNU's or uutils', puts itself in a process group of its own: the command runs
        # in the background, and the trap forwards TERM to it.
        " \\\n  ".join(caps) + " </dev/null &",
        "chpc_child=$!",
        *limit_at,
        '[ -z "$chpc_cancel" ] || kill -TERM "$chpc_child" 2>/dev/null',
        # A trapped signal interrupts wait: wait again until the command has ended.
        'wait "$chpc_child"; chpc_code=$?',
        'while kill -0 "$chpc_child" 2>/dev/null; do wait "$chpc_child"; chpc_code=$?; done',
        "chpc_ended=1",
        'chpc_finish "$chpc_code"',
    ]
    return "\n".join(lines) + "\n"


def app_files(files: Mapping[str, bytes]) -> dict[PurePosixPath, bytes]:
    """Return the app's files of a run by their path in its working folder ``run/``.

    Raise ``ValueError`` for a path that would leave ``run/`` or overwrite the run's log: an
    empty or absolute path, one with ``..``, a backslash or a NUL, ``log`` or a path under it,
    two names of one path, or a file that is the folder of another.
    """
    checked: dict[PurePosixPath, bytes] = {}
    for name, data in files.items():
        path = PurePosixPath(name)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or "\0" in name
            or path.parts[0] == LOG.name
        ):
            msg = (
                f"An app's file must be a path in the run's working folder, other than its log "
                f"{LOG}: {name!r}"
            )
            raise ValueError(msg)
        if path in checked:
            msg = f"Two of the app's files have the path {path}."
            raise ValueError(msg)
        checked[path] = data
    for path in checked:
        folder = next((parent for parent in path.parents if parent in checked), None)
        if folder is not None:
            msg = f"The app's file {folder} is also the folder of {path}."
            raise ValueError(msg)
    return checked


# mkdir without -p fails when the folder exists: two runs with the same ID never share it.
_CREATE = f"""umask 077
if ! mkdir -- "$1"; then
  [ -e "$1" ] && exit {_EXIT_EXISTS}
  exit 1
fi
mkdir -- "$1/run" && tar -x -f - -C "$1" || {{ rm -rf -- "$1"; exit 1; }}
"""


def create_run_folder(
    transport: Transport,
    request_file: RequestFile,
    script: str,
    *,
    timeout: float,
    files: Optional[Mapping[PurePosixPath, bytes]] = None,
) -> None:
    """Make the attempt's run folder, with ``run/``, ``holder``, ``request.json`` and ``run.sh``.

    ``files`` are the app's files, by their path in ``run/``, as ``app_files`` checks them. The
    computer that starts the run holds it. The folder is readable by the account only. Raise
    ``RunFolderExistsError`` when the folder exists, and ``RunFolderError`` when it can't be
    made; a folder half made is removed.
    """
    folder = request_file.attempt.folder
    if not folder.is_absolute():
        msg = f"A run folder must be an absolute path: {folder}"
        raise ValueError(msg)
    members = {(WORKING_FOLDER / name).as_posix(): data for name, data in (files or {}).items()}
    members.update(
        {
            # before request.json: a run folder with a request.json has its holder
            "holder": f"{request_file.computer}\n".encode(),
            "request.json": (
                to_versioned_json(request_file, request_format(request_file)) + "\n"
            ).encode(),
            "run.sh": script.encode(),
        }
    )
    completed = transport.run(
        ["sh", "-c", _CREATE, "sh", str(folder)], timeout=timeout, stdin=_tar(members)
    )
    if completed.returncode == _EXIT_EXISTS:
        msg = f"The run folder exists already: {folder}"
        raise RunFolderExistsError(msg)
    if completed.returncode != 0:
        error = completed.stderr.decode(errors="replace").strip()
        msg = f"The run folder {folder} couldn't be made: {error}"
        raise RunFolderError(msg)


def _tar(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o600
            member.mtime = int(time.time())  # tar warns on a time stamp of 1970
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue()
