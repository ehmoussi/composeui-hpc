"""Run a run's command on the machine, and end it at its time limit or by a cancel.

The run folder holds this script as ``watch.py``. ``run.sh`` runs it on the machine's Python, which
can be as old as 3.6 (RHEL 8). It uses the standard library only, no syntax newer than 3.6, and
ASCII only.

    python3 -I -S <run folder>/watch.py <time limit in seconds, or -> <grace in seconds> \
        <the pid of run.sh> \
        <the command's LD_LIBRARY_PATH, as LD_LIBRARY_PATH=..., or nothing> \
        <its LD_PRELOAD, the same> <command>...

While it lives, it alone sends ``TERM`` to the command, and decides how the run ended: what comes
first, a cancel (``TERM``) or the time limit, sends ``TERM`` to the command, once, as a second one
would break the save of a solver. After the time limit and the grace, ``KILL``, also after a cancel,
whose own ``KILL`` may never come. A shell can't do it: a signal that comes as a trap of ``dash``
runs changes the result of its commands.

It makes ``term_sending`` just before its ``TERM``, and ``term_sent`` just after: once it was
killed, ``run.sh`` or a cancel then sends no second one during the save. It removes both once the
command has ended: what the command left got none. It writes ``out_of_memory``, ``canceled`` or
``time_limit_reached`` if they apply, then ``command_ended``, and exits with the same code. It
outlives a ``run.sh`` that was killed: it then ends what the command left too.

On a SLURM cluster, ``slurm`` stands in the place of the pid of ``run.sh``, and this script leads a
session of its own. A cancel is then ``USR1``. A ``TERM`` is SLURM's, which sent one to the command
too: this script sends none. Once what the command left has ended, it writes ``exit_code`` itself:
the code, then ``cancel``, ``limit`` or ``slurm`` for what ended the command, or ``-``. It writes
the same line in ``command_ended`` before, for when the job is killed meanwhile.
"""

# Python 3.6 has no "from __future__ import annotations": the annotations come from typing.
import contextlib
import os
import signal
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

EXIT_CANCELED = 143  # a cancel came before the command started
EXIT_TIME_LIMIT = 124
LEFT_GRACE_S = 5  # what a command that ended by itself left has this time to end, as in run.sh
# the end of the command can free the disk that was full: without its mark, the run would show as
# failed
MARK_S = 5.0
TERM_SENDING = "term_sending"  # made just before a TERM: alone, it may have been sent
TERM_SENT = "term_sent"  # the file that says that what goes on got its TERM
LONGEST_WAIT_S = 86400.0  # a wait longer than the system's clock can hold is refused
SLURM = "slurm"
# the signals that wait() takes. main() adds those that Windows, where the app imports this, hasn't
TAKEN = {signal.SIGTERM}


def put(folder: Path, name: str, text: object, seconds: float = 0.0) -> None:
    """Write a file of the run folder beside, then move it.

    A full disk refuses it: it is tried again for ``seconds``. The run then ends all the same, and
    its code is this script's.
    """
    beside = folder / (name + ".tmp")
    until = time.monotonic() + seconds
    while True:
        with contextlib.suppress(OSError):
            beside.write_text("{}\n".format(text), "ascii")
            beside.replace(folder / name)
            return
        if time.monotonic() >= until:
            return
        time.sleep(0.1)


def killed_for_memory(folder: Path) -> bool:
    """Return whether the kernel killed a process of the run's cgroup for its memory limit."""
    try:
        cgroup = Path((folder / "cgroup").read_text("utf-8").rstrip("\n"))
        lines = (cgroup / "memory.events").read_text("ascii").splitlines()
    except (OSError, ValueError):
        return False
    return any(line.startswith("oom_kill ") and line != "oom_kill 0" for line in lines)


def command_environment(loader: List[str]) -> Dict[bytes, bytes]:
    """Return the environment that ``run.sh`` gives the command.

    Python 3.7 and newer set ``LC_CTYPE`` in their own as they start, in the locale ``C``: the one
    of the start, which ``/proc`` keeps, lacks it.
    """
    given = Path("/proc/self/environ").read_bytes().split(b"\0")
    environment = dict(item.split(b"=", 1) for item in given if b"=" in item)
    for name in (b"LD_LIBRARY_PATH", b"LD_PRELOAD"):
        environment.pop(name, None)
    for item in filter(None, loader):
        name, value = os.fsencode(item).split(b"=", 1)
        environment[name] = value
    return environment


def start(command: List[str], loader: List[str]) -> int:
    """Start the command in a process group of its own, and return its pid.

    A ``kill 0`` in a script then reaches the command's processes only. ``loader`` holds the
    variables of the system's loader that the command gets, as ``NAME=value``.
    """
    child = os.fork()
    if child:
        return child
    status = 126
    try:
        os.setpgid(0, 0)
        # Python ignores these two as it starts: the command would too
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        signal.signal(signal.SIGXFSZ, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_UNBLOCK, TAKEN)
        # the command of the run, without a shell
        os.execvpe(command[0], command, command_environment(loader))  # noqa: S606
    except OSError as error:
        if isinstance(error, FileNotFoundError):
            status = 127
        os.write(2, "{}: {}\n".format(command[0], error.strerror).encode("utf-8", "replace"))
    finally:
        os._exit(status)


def tell(child: int, folder: Path) -> None:
    """Send ``TERM`` to the command, and note it for when this script is killed."""
    note(folder, TERM_SENDING)
    os.kill(child, signal.SIGTERM)
    note(folder, TERM_SENT)


def note(folder: Path, name: str) -> None:
    """Make an empty file: a full disk still takes it."""
    with contextlib.suppress(OSError):
        (folder / name).touch()


def wait(  # noqa: C901 (the signals are taken in one loop)
    child: int, folder: Path, limit: Optional[float], grace: float, *, slurm: bool
) -> Tuple[int, Optional[str]]:
    """Wait for the command, and end it if asked: return its code, and what ended it.

    The signals are blocked: they wait here to be taken, one at a time, and none is lost.
    """
    asks = signal.SIGUSR1 if slurm else signal.SIGTERM
    ended_by = None  # type: Optional[str]
    due = None if limit is None else time.monotonic() + limit
    killing = False
    while True:
        left = LONGEST_WAIT_S if due is None else due - time.monotonic()
        got = signal.sigtimedwait(TAKEN, min(max(left, 0.0), LONGEST_WAIT_S))
        # first: a command that has ended keeps its own end
        pid, status = os.waitpid(child, os.WNOHANG)
        if pid:
            break
        if got is not None and got.si_signo == asks:
            if slurm and signal.SIGTERM in signal.sigpending():
                # SLURM's TERM waits behind this signal: the command got its own already
                ended_by = ended_by or SLURM
            if ended_by is None:
                ended_by = "cancel"
                tell(child, folder)
        elif got is not None and got.si_signo == signal.SIGTERM:
            ended_by = ended_by or SLURM
        elif due is not None and time.monotonic() >= due:
            if killing:
                os.kill(child, signal.SIGKILL)
                due = None
                continue
            killing = True
            due = time.monotonic() + grace
            if ended_by is None:
                ended_by = "limit"
                tell(child, folder)
    if slurm and status and ended_by is None:
        # SLURM's TERM ended the command, and came here at the same moment
        if got is None or got.si_signo != signal.SIGTERM:
            got = signal.sigtimedwait({signal.SIGTERM}, 0)
        ended_by = None if got is None else SLURM
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status), ended_by
    return os.WEXITSTATUS(status), ended_by


def others() -> List[int]:
    """Return the other processes of the run's session that go on. A zombie has ended.

    On SLURM, a parent in the session is a python3 that is a script: it waits for this one.
    """
    found = []
    parent = os.getppid() if sys.argv[3] == SLURM else None
    session = os.getsid(0)
    for process in Path("/proc").iterdir():
        if not process.name.isdigit() or int(process.name) in (os.getpid(), parent):
            continue
        fields = [b"X"]
        with contextlib.suppress(OSError):  # it has just ended
            fields = (process / "stat").read_bytes().rpartition(b")")[2].split()
        if fields[0] == b"X":
            continue
        # a process whose main thread alone has ended is a zombie with other threads
        goes_on = fields[0] != b"Z" or int(fields[17]) > 1
        if int(fields[3]) == session and goes_on:
            found.append(int(process.name))
    return found


def end_left(folder: Path, grace: float, *, told: bool = False) -> None:
    """End what the command left, in the place of a ``run.sh`` that was killed, and on SLURM.

    As there: 1 s to end alone, ``TERM``, then ``KILL``, ``grace`` seconds after the start. What
    SLURM ``told`` to end got its ``TERM`` already.
    """
    wait_for_others(1.0)
    for number in (signal.SIGTERM, signal.SIGKILL):
        left = [] if told and number == signal.SIGTERM else others()
        if left:
            note(folder, TERM_SENDING)
        for pid in left:
            with contextlib.suppress(OSError):  # it has just ended
                os.kill(pid, number)
        if left:
            note(folder, TERM_SENT)
        wait_for_others(grace - 1.0)


def wait_for_others(seconds: float) -> None:
    """Wait until the session's other processes have ended, for ``seconds`` at most."""
    until = time.monotonic() + seconds
    while others() and time.monotonic() < until:
        time.sleep(0.1)


def main() -> int:
    """Run the command, write how it ended, and return its code."""
    # taken by wait() only, from here on. A TERM that came before has ended this script: run.sh
    # then finds no command_ended, and the command never started
    slurm = sys.argv[3] == SLURM
    TAKEN.update({signal.SIGCHLD, signal.SIGUSR1} if slurm else {signal.SIGCHLD})
    signal.pthread_sigmask(signal.SIG_BLOCK, TAKEN)
    # where the parent ignored it, the kernel would reap the command, and its code be lost
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    folder = Path(sys.argv[0]).parent
    limit = None if sys.argv[1] == "-" else float(sys.argv[1])
    grace = float(sys.argv[2])
    # a python3 that is a script can stand between run.sh and this script: TERM comes to this pid.
    # Written before the look for cancel_requested, which a cancel makes before it reads the pid:
    # one of the two finds the other
    put(folder, "watch_pid", os.getpid())
    # run.sh writes it before it sends TERM: a TERM lost before this script started is found here
    if (folder / "cancel_requested").exists():
        code, ended_by = EXIT_CANCELED, "cancel"  # type: int, Optional[str]
    else:
        code, ended_by = wait(start(sys.argv[6:], sys.argv[4:6]), folder, limit, grace, slurm=slurm)
        for name in (TERM_SENT, TERM_SENDING):
            with contextlib.suppress(OSError):  # none was sent
                (folder / name).unlink()
        # before command_ended: a reader that finds it finds them too
        if killed_for_memory(folder):
            put(folder, "out_of_memory", 1, MARK_S)
    if slurm:
        code = EXIT_TIME_LIMIT if ended_by == "limit" else code
        end = "{} {}".format(code, ended_by or "-")
        put(folder, "command_ended", end, MARK_S)
        end_left(folder, LEFT_GRACE_S if ended_by is None else grace, told=ended_by == SLURM)
        put(folder, "exit_code", end, MARK_S)
        put(folder, "state", "ended", MARK_S)
        return code
    if ended_by == "limit":
        code = EXIT_TIME_LIMIT  # whatever the command's: it can end with 0 once it has saved
        # a command can end with 124 by itself
        put(folder, "time_limit_reached", 1, MARK_S)
    if ended_by == "cancel":
        put(folder, "canceled", 1, MARK_S)
    put(folder, "command_ended", code)
    # run.sh was killed. It is the parent, unless python3 is a script that starts Python
    if int(sys.argv[3]) not in others():
        end_left(folder, LEFT_GRACE_S if ended_by is None else grace)
    return code


if __name__ == "__main__":
    sys.exit(main())
