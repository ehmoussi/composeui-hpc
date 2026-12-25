"""Book a run's cores on the machine: read the bookings, free the stale ones, write the new one.

The companion sends this script on the standard input of a command, which reads it whole, then
runs it under ``flock``, on the machine's Python, which can be as old as 3.6 (RHEL 8). It uses
the standard library only, no syntax newer than 3.6, and ASCII only: ``python3 -c`` reads it in
the machine's encoding.

    python3 -c <this script> <bookings folder> <run folder> <cores wanted> <the machine's cores> \
        <the run's allowed cores> <computer>
    python3 -c <this script> <bookings folder> --count <the machine's cores>

The machine's cores are a core list, or ``all``: the cores that the account's processes may
use, read here at each booking. The run's allowed cores are a core list, or ``all`` for all the
machine's cores: its cores are chosen among those of the machine that it may use.

It prints one line of JSON: ``{"cores": [4, 5], "free": [4, 5, 6, 9]}``, with ``"cores": null``
when the cores wanted aren't free; ``free`` lists the machine's free cores before the booking,
allowed to the run or not. It writes the run's ``cores`` file, in ``taskset`` syntax, before the
booking: ``run.sh`` reads it.

With ``--count``, it books nothing and writes nothing: it prints the machine's cores and those
that no live booking holds, ``{"total": 16, "free": 6}``.
"""

# Python 3.6 has no "from __future__ import annotations": the annotations come from typing.
import json
import os
import sys
import time
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Sequence

if sys.platform != "win32":  # the companion reads this module's constants there too
    import fcntl

FORMAT_VERSION = 1
LAUNCH_GRACE_S = 300
"""How long a booking waits for its ``run.sh`` to write ``pid`` before it can be stale.

After it, the booking stays while ``run.sh`` holds its lock on ``launched``: it is starting. It
counts from the run's last launch: a run booked again keeps its booking, with a new time.

The lock on the bookings is held from the booking until ``pid`` is written: only a launch that
stopped waiting, or a command stopped on the machine, leaves a booking that waits for its ``pid``.
"""

EXIT_NEWER = 3  # the bookings were written by a newer companion
EXIT_STARTED = 4  # the run has been launched already
EXIT_TOO_MANY = 5  # the run takes more cores than the machine has, or than it may use there

ALL_CORES = "all"
COUNT = "--count"


def choose_cores(
    free: Sequence[int], wanted: int, allowed: AbstractSet[int]
) -> Optional[List[int]]:
    """Return the ``wanted`` lowest of the ``free`` cores that are ``allowed``.

    Return ``None`` when too few of them are free.
    """
    usable = sorted(core for core in free if core in allowed)
    if wanted < 1 or len(usable) < wanted:
        return None
    return usable[:wanted]


def parse_cores(text: str) -> List[int]:
    """Return the cores of a list in ``taskset`` syntax, such as ``0-3,8``."""
    cores = []  # type: List[int]
    for item in text.split(","):
        first, _, last = item.partition("-")
        cores.extend(range(int(first), int(last or first) + 1))
    return cores


def format_cores(cores: Sequence[int]) -> str:
    """Return ``cores`` in ``taskset`` syntax, each range as short as it can be."""
    ranges = []  # type: List[str]
    for core in sorted(cores):
        if ranges and core == int(ranges[-1].rpartition("-")[2]) + 1:
            ranges[-1] = ranges[-1].partition("-")[0] + "-" + str(core)
        else:
            ranges.append(str(core))
    return ",".join(ranges)


def _read(path: Path) -> Optional[str]:
    try:
        # Linux can cut a program's name inside a character
        return path.read_text(errors="replace").strip()
    except OSError:
        return None


def _session_goes_on(session: int) -> bool:
    for process in Path("/proc").iterdir():
        if process.name.isdigit():
            stat = _read(process / "stat")
            # the fields after the command's name, which is in parentheses: the state is 1st, the
            # session 4th. A zombie has ended: a container without an init may never reap it.
            # One with several threads computes: only its main thread has ended (the 18th)
            fields = [] if stat is None else stat.rpartition(")")[2].split()
            if fields[3:4] == [str(session)] and (
                fields[0] not in ("Z", "X") or int(fields[17]) > 1
            ):
                return True
    return False


def _alive(folder: Path, pid: int) -> bool:
    """Return whether the run's session goes on: the provider's rule for a ``pid``."""
    try:
        arguments = Path("/proc", str(pid), "cmdline").read_bytes().split(b"\0")
    except OSError:
        return _session_goes_on(pid)
    if arguments == [b""]:  # a zombie: run.sh was killed, and not reaped
        return _session_goes_on(pid)
    script = folder / "run.sh"
    if arguments[1:2] == [os.fsencode(str(script))]:
        return True
    try:  # another computer can name the same folder by another path, such as through a link
        return len(arguments) > 1 and script.samefile(os.fsdecode(arguments[1]))
    except (OSError, ValueError):
        return False


def _is_starting(folder: Path) -> bool:
    """Return whether a ``run.sh`` that has no ``pid`` yet is seen alive.

    It holds the lock that its launch took on ``launched``, and the kernel frees it when it dies. A
    lock that can't be seen says no: version 0.1.0 takes none, and another node of a cluster may
    not show it. A start that died there would else keep its cores for ever.
    """
    try:
        with (folder / "launched").open() as launched:
            # shared, as the look of START_DIED: two looks at once don't take each other for a start
            fcntl.flock(launched, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        pass
    return False


def is_stale(booking: Dict[str, Any], boot: Optional[str], now: float) -> bool:
    """Return whether ``booking``'s run has ended: its cores are free again."""
    folder = Path(booking["folder"])
    if not folder.is_dir() or (folder / "exit_code").exists():
        return True
    pid = _read(folder / "pid")
    if pid is None:  # run.sh hasn't started: it may still, unless its launch removed the cores
        if not (folder / "cores").exists():
            return True
        if now - float(booking["booked_at"]) <= LAUNCH_GRACE_S or _is_starting(folder):
            return False
        pid = _read(folder / "pid")  # run.sh frees the lock once it has written it
    if pid is None or not pid.isdigit() or int(pid) == 0:
        return True
    if _read(folder / "boot_id") != boot:  # the machine restarted since
        return True
    return not _alive(folder, int(pid))


def _write(path: Path, text: str) -> None:
    """Write ``path`` beside, then move it: a reader never sees half of it."""
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def _load(path: Path) -> Optional[Dict[str, Any]]:
    """Return the bookings, or ``None`` for those of a newer companion, which are left alone.

    A damaged file is left alone too, and ends the script: without it, another run could take the
    cores of one that goes on.
    """
    if not path.exists():
        return {"format_version": FORMAT_VERSION, "bookings": []}
    why = "it holds no bookings"
    data: Any = None
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        why = str(error)
    if isinstance(data, dict) and isinstance(data.get("format_version"), int):
        if data["format_version"] > FORMAT_VERSION:
            sys.stderr.write("The bookings were written by a newer version of the companion.\n")
            return None
        bookings = data.get("bookings")
        if isinstance(bookings, list) and all(
            isinstance(booking, dict) and {"folder", "cores", "booked_at"} <= set(booking)
            for booking in bookings
        ):
            return data
    return sys.exit(
        "The bookings in {} can't be read: {}. Once none of your runs is running on this "
        "machine, remove the file.".format(path, why)
    )


def _machine(machine_cores: str) -> List[int]:
    """Return the machine's cores: its list, or those that the account's processes may use."""
    if machine_cores == ALL_CORES:
        return sorted(os.sched_getaffinity(0))
    return parse_cores(machine_cores)


def _live(bookings: List[Dict[str, Any]], now: float) -> List[Dict[str, Any]]:
    boot = _read(Path("/proc/sys/kernel/random/boot_id"))
    return [booking for booking in bookings if not is_stale(booking, boot, now)]


def count(state: str, machine_cores: str) -> int:
    """Print the machine's cores and the free ones, without a booking; return the exit code."""
    data = _load(Path(state, "bookings.json"))
    if data is None:
        return EXIT_NEWER
    booked = {
        core
        for booking in _live(data["bookings"], time.time())
        for core in parse_cores(booking["cores"])
    }
    machine = _machine(machine_cores)
    free = [core for core in machine if core not in booked]
    sys.stdout.write(json.dumps({"total": len(machine), "free": len(free)}) + "\n")
    return 0


def main(argv: List[str]) -> int:
    """Book the cores of a run, and print them; return the script's exit code."""
    if argv[1:2] == [COUNT]:
        return count(argv[0], argv[2])
    state, folder, wanted, machine_cores, allowed_cores, computer = argv
    path = Path(state, "bookings.json")
    data = _load(path)
    if data is None:
        return EXIT_NEWER
    if Path(folder, "launched").exists():
        sys.stderr.write("The run has started already: it is never launched twice.\n")
        return EXIT_STARTED
    now = time.time()
    kept = _live(data["bookings"], now)
    booked = {core for booking in kept for core in parse_cores(booking["cores"])}
    machine = _machine(machine_cores)
    free = [core for core in machine if core not in booked]
    allowed = set(machine)
    if allowed_cores != ALL_CORES:
        allowed.intersection_update(parse_cores(allowed_cores))
    own = [booking for booking in kept if booking["folder"] == folder]
    if own:
        # booked by a launch that didn't get to start run.sh, or that goes on elsewhere: the
        # same cores, so that the cores file and the booking still agree. Its run.sh has the whole
        # grace again: with the first launch's time, another run could take the cores as it starts
        own[0]["booked_at"] = now
        cores = parse_cores(own[0]["cores"])
        free.extend(cores)
        chosen = cores  # type: Optional[List[int]]
    elif int(wanted) > len(machine):
        sys.stderr.write(
            "The run takes {} cores, and the machine has {}. Ask for fewer threads or "
            "ranks.\n".format(wanted, len(machine))
        )
        return EXIT_TOO_MANY
    elif int(wanted) > len(allowed):
        sys.stderr.write(
            "The run takes {} cores, and may use only {} of the machine's cores: {}. Allow "
            "other cores, or ask for fewer threads or ranks.\n".format(
                wanted, len(allowed), format_cores(sorted(allowed)) if allowed else "none"
            )
        )
        return EXIT_TOO_MANY
    else:
        chosen = choose_cores(free, int(wanted), allowed)
        if chosen is not None:
            # the cores file first: a booking always has it
            _write(Path(folder, "cores"), format_cores(chosen) + "\n")
            kept.append(
                {
                    "folder": folder,
                    "cores": format_cores(chosen),
                    "computer": computer,
                    "booked_at": now,
                }
            )
    answer = {"cores": chosen, "free": sorted(free)}
    bookings = {"format_version": FORMAT_VERSION, "bookings": kept}
    _write(path, json.dumps(bookings, indent=2) + "\n")
    sys.stdout.write(json.dumps(answer) + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except OSError as error:  # such as a full disk: a user reads the reason, not a traceback
        reason = error.strerror or str(error)
        sys.exit(reason if error.filename is None else "{}: {}".format(error.filename, reason))
