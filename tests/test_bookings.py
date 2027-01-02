"""Core bookings: the script under ``flock`` on the machine, and the queue of waiting runs.

The bookings run through each transport, in real processes: each booking is its own ``flock``
and ``python3``, as two apps' bookings are. ``HOME`` points at the test's folder, where the
bookings land.
"""

from __future__ import annotations

import ast
import contextlib
import errno
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Union

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from typing_extensions import override

from composeui_hpc.runner import bookings_remote
from composeui_hpc.runner.bookings import (
    BOOKINGS_FOLDER,
    Booked,
    Booking,
    BookingError,
    CoreCount,
    NoFreeCores,
    book_cores,
    count_cores,
)
from composeui_hpc.runner.cores import format_cores, parse_cores
from composeui_hpc.runner.model import ALL_CORES, AllCores
from composeui_hpc.runner.transport import CommandTimeoutError, LocalTransport
from tests.conftest import MAIN_THREAD_ENDED, has_waiter, remote_path

if sys.platform == "linux":
    import fcntl
    import termios

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Sequence

    from composeui_hpc.runner.transport import Completed, Transport

# A skip of the whole module, before the module reads /proc and uses fcntl.
if sys.platform != "linux":
    pytest.skip("flock, python3 on the machine, and /proc", allow_module_level=True)

SIXTEEN = tuple(range(16))
DEADLINE_S = 30
BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``HOME`` at the machine's folder, as the fake ``ssh`` does: the bookings land there."""
    folder = tmp_path / "machine"
    folder.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(folder))
    return folder


def _bookings(home: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((home / BOOKINGS_FOLDER / "bookings.json").read_text())
    return data


def _run_folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / "workspace" / name
    folder.mkdir(parents=True)
    return folder


def _book(  # noqa: PLR0913 (as book_cores)
    transport: Transport,
    folder: Path,
    wanted: int,
    cores: Union[tuple[int, ...], AllCores] = SIXTEEN,
    *,
    allowed: Optional[tuple[int, ...]] = None,
    then: Sequence[str] = ("true",),
) -> Booking:
    # then: the run's start. Most of these tests write the files of run.sh themselves
    return book_cores(
        transport,
        remote_path(folder),
        wanted,
        cores,
        computer="laptop",
        timeout=DEADLINE_S,
        then=then,
        allowed=allowed,
    )


# ---------------------------------------------------------------------------------------------
# The script on the machine


def test_the_script_runs_on_python_3_6() -> None:
    """RHEL 8's python3 is 3.6: no syntax newer than it, no annotations from __future__.

    It is ASCII: ``python3 -c`` reads it in the machine's encoding.
    """
    source = Path(bookings_remote.__file__).read_text(encoding="ascii")

    tree = ast.parse(source, feature_version=(3, 6))

    assert not any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__" for node in tree.body
    )


@given(cores=st.sets(st.integers(0, 70), min_size=1, max_size=20))
@example(cores={0, 1, 2, 4, 6, 7})
def test_the_script_reads_and_writes_core_lists_as_the_runner_does(cores: set[int]) -> None:
    """The bookings and the cores file use taskset syntax, as machines.json does."""
    text = format_cores(cores)

    assert bookings_remote.format_cores(sorted(cores)) == text
    assert bookings_remote.parse_cores(text) == list(parse_cores(text))


@given(
    free=st.lists(st.integers(0, 15), unique=True, max_size=16),
    wanted=st.integers(0, 17),
    allowed=st.sets(st.integers(0, 15)),
)
@example(free=[0, 1, 5, 6], wanted=2, allowed={5, 6, 7})
def test_the_lowest_free_allowed_cores_are_chosen(
    free: list[int], wanted: int, allowed: set[int]
) -> None:
    """``wanted`` cores, the lowest of the free ones allowed, or none when too few of them are."""
    chosen = bookings_remote.choose_cores(free, wanted, allowed)

    usable = [core for core in range(16) if core in free and core in allowed]
    if 1 <= wanted <= len(usable):
        assert chosen == usable[:wanted]
    else:
        assert chosen is None


# ---------------------------------------------------------------------------------------------
# Booking through the transport


def test_a_booking_takes_the_lowest_free_cores_and_writes_them_for_run_sh(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """The cores file holds them in taskset syntax; the booking says which run and computer."""
    first, second = _run_folder(tmp_path, "first"), _run_folder(tmp_path, "second")

    machine = (2, 3, 4, 5, 6, 8)
    assert _book(transport, first, 4, machine) == Booked((2, 3, 4, 5), machine)
    assert _book(transport, second, 2, machine) == Booked((6, 8), (6, 8))

    assert (second / "cores").read_text() == "6,8\n"
    data = _bookings(home)
    assert data["format_version"] == 1
    assert [
        (booking["folder"], booking["cores"], booking["computer"]) for booking in data["bookings"]
    ] == [(str(first), "2-5", "laptop"), (str(second), "6,8", "laptop")]
    assert (home / BOOKINGS_FOLDER).stat().st_mode & 0o077 == 0


@pytest.mark.usefixtures("home")
def test_all_cores_are_those_the_account_may_use_on_the_machine(
    transport: Transport, tmp_path: Path
) -> None:
    """``ALL_CORES`` books among the cores that the machine's processes may use, read there."""
    allowed = sorted(os.sched_getaffinity(0))  # the fake machine's processes are this test's
    first, second = _run_folder(tmp_path, "first"), _run_folder(tmp_path, "second")

    assert _book(transport, first, 1, ALL_CORES) == Booked((allowed[0],), tuple(allowed))
    assert _book(transport, second, len(allowed), ALL_CORES) == NoFreeCores(tuple(allowed[1:]))


def test_a_run_that_doesn_t_fit_waits_and_books_nothing(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """The answer says which cores are free; no cores file is written."""
    _book(transport, _run_folder(tmp_path, "big"), 14)
    waiting = _run_folder(tmp_path, "waiting")

    assert _book(transport, waiting, 4) == NoFreeCores((14, 15))
    assert not (waiting / "cores").exists()
    assert len(_bookings(home)["bookings"]) == 1


def test_a_booking_takes_the_allowed_cores_while_lower_cores_are_free(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """The lowest free cores among those that the run may use; the others stay free."""
    del home
    run = _run_folder(tmp_path, "run")

    assert _book(transport, run, 2, allowed=(8, 9, 10, 11)) == Booked((8, 9), SIXTEEN)
    assert (run / "cores").read_text() == "8-9\n"


def test_a_run_waits_while_its_allowed_cores_are_booked_and_others_are_free(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """Too few of the run's allowed cores are free: it waits, and books nothing."""
    _book(transport, _run_folder(tmp_path, "first"), 2, allowed=(8, 9))
    waiting = _run_folder(tmp_path, "waiting")

    answer = _book(transport, waiting, 2, allowed=(8, 9, 10))

    assert answer == NoFreeCores(tuple(core for core in SIXTEEN if core not in {8, 9}))
    assert not (waiting / "cores").exists()
    assert len(_bookings(home)["bookings"]) == 1


def test_twenty_bookings_at_once_never_share_a_core(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """Twenty runs of one core on sixteen: sixteen get a core each, four wait.

    Each booking is its own ``flock`` and ``python3`` process; the threads only start them.
    """
    del home
    folders = [_run_folder(tmp_path, f"run-{index}") for index in range(20)]

    def book_one(folder: Path) -> Booking:
        return _book(transport, folder, 1)

    with ThreadPoolExecutor(max_workers=20) as pool:
        answers = list(pool.map(book_one, folders))

    booked = [core for answer in answers if isinstance(answer, Booked) for core in answer.cores]
    assert sorted(booked) == list(SIXTEEN)
    assert sum(isinstance(answer, NoFreeCores) for answer in answers) == 4


def test_a_booking_waits_for_the_lock(transport: Transport, home: Path, tmp_path: Path) -> None:
    """Another app holds the lock: the booking waits, and books once the lock is free."""
    state = home / BOOKINGS_FOLDER
    state.mkdir(parents=True)
    folder = _run_folder(tmp_path, "run-1")
    answers: list[Booking] = []
    with (state / "bookings.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        thread = threading.Thread(target=lambda: answers.append(_book(transport, folder, 1)))
        thread.start()
        try:
            _wait_for_waiting_flock(state / "bookings.lock")
            assert not (state / "bookings.json").exists()
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
        thread.join(DEADLINE_S)

    assert answers == [Booked((0,), SIXTEEN)]


class _Recording(LocalTransport):
    """Keeps the command that it is given, with its standard input, and runs nothing."""

    command: Sequence[str] = ()
    stdin: bytes = b""

    @override
    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        self.command, self.stdin = command, stdin or b""
        raise CommandTimeoutError(command, timeout)


@contextlib.contextmanager
def _launching(folder: Path) -> Generator[tuple[subprocess.Popen[bytes], bytes]]:
    """Start the command that books a core for ``folder``, then creates its file ``started``.

    Give it with the script that it waits for on its standard input. It is killed at the end.
    """
    transport = _Recording()
    with pytest.raises(CommandTimeoutError):
        _book(transport, folder, 1, then=("touch", str(folder / "started")))
    process = subprocess.Popen(transport.command, stdin=subprocess.PIPE, stdout=subprocess.PIPE)  # noqa: S603 (the runner's own command)
    try:
        yield process, transport.stdin
    finally:
        process.kill()
        process.wait()
        for pipe in (process.stdin, process.stdout):
            if pipe is not None:
                pipe.close()


@pytest.mark.parametrize("cut", ["in a function", "before its last lines"])
def test_a_booking_cut_while_it_is_sent_holds_nobody_back(
    home: Path, tmp_path: Path, cut: str
) -> None:
    """A computer sleeps as it sends the script: another one books, and the cut one never does.

    The part of the script that came is read, so the machine waits for the rest: a command that
    took the lock before would hold it now. Cut before its last lines, the script is valid, and
    ends without an error: the run doesn't start either.
    """
    folder = _run_folder(tmp_path, "cut")
    with _launching(folder) as (asleep, script):
        assert asleep.stdin is not None
        end = len(script) // 2 if cut == "in a function" else script.index(b"if __name__")
        asleep.stdin.write(script[:end])
        asleep.stdin.flush()
        _wait_for_empty_pipe(asleep.stdin.fileno())

        other = _book(LocalTransport(), _run_folder(tmp_path, "other"), 1)

        asleep.communicate(timeout=DEADLINE_S)  # the connection ends: so does the script
    assert other == Booked((0,), SIXTEEN)
    assert not (folder / "started").exists()
    assert not (folder / "cores").exists()
    assert len(_bookings(home)["bookings"]) == 1


def test_a_run_starts_after_its_connection_has_ended(home: Path, tmp_path: Path) -> None:
    """The machine has the whole script, and nobody reads its answer: the run still starts."""
    state = home / BOOKINGS_FOLDER
    state.mkdir(parents=True)
    folder = _run_folder(tmp_path, "run-1")
    with _launching(folder) as (process, script):
        assert process.stdin is not None
        assert process.stdout is not None
        with (state / "bookings.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process.stdin.write(script)
            process.stdin.close()
            _wait_for_waiting_flock(state / "bookings.lock")
            process.stdout.close()
        process.wait(DEADLINE_S)

    assert (folder / "cores").read_text() == "0\n"
    assert (folder / "started").exists()


def test_a_booking_whose_command_is_killed_keeps_the_lock_until_its_script_ends(
    home: Path, tmp_path: Path, on_path: Callable[[str, str], None]
) -> None:
    """A command past its timeout is killed on this computer, and its script goes on.

    Another booking between the script's read and its write would be lost.
    """
    reached, gate = tmp_path / "reached", tmp_path / "gate"
    on_path(
        "python3",
        f"touch {reached}\nwhile [ ! -e {gate} ]; do sleep 0.02; done\n"
        f'exec {sys.executable} "$@"\n',
    )
    folder = _run_folder(tmp_path, "run-1")
    try:
        with _launching(folder) as (process, script):
            assert process.stdin is not None
            process.stdin.write(script)
            process.stdin.close()
            _wait_until(reached.exists, "the script never started")
            process.kill()
            process.wait(DEADLINE_S)
            with (home / BOOKINGS_FOLDER / "bookings.lock").open("a") as lock:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                gate.touch()
                fcntl.flock(lock, fcntl.LOCK_EX)  # the script's end frees it
                assert (folder / "cores").exists()
    finally:
        gate.touch()


def _wait_for_empty_pipe(pipe: int) -> None:
    """Wait until the process at the other end of ``pipe`` has read all that was written."""
    _wait_until(
        lambda: not int.from_bytes(fcntl.ioctl(pipe, termios.FIONREAD, bytes(4)), sys.byteorder),
        "the command never read its standard input",
    )


def _wait_for_waiting_flock(lock: Path) -> None:
    """Wait until a process waits for ``lock``."""
    _wait_until(lambda: has_waiter(lock), f"no flock waits on {lock}")


def _wait_until(happened: Callable[[], bool], message: str) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not happened():
        if time.monotonic() > deadline:
            raise AssertionError(message)
        time.sleep(0.02)


@pytest.fixture
def start_run() -> Iterator[Callable[[Path, str], None]]:
    """Return a function that starts ``script`` as a run folder's ``run.sh``, in its session.

    The session is killed at the end of the test, whatever is left in it.
    """
    sessions: list[subprocess.Popen[bytes]] = []  # held: Python reaps those it forgets

    def start(folder: Path, script: str) -> None:
        (folder / "run.sh").write_text(script)
        process = subprocess.Popen(["sh", str(folder / "run.sh")], start_new_session=True)  # noqa: S603, S607
        sessions.append(process)
        (folder / "pid").write_text(f"{process.pid}\n")
        (folder / "boot_id").write_text(f"{BOOT_ID}\n")
        if script.endswith("exit\n"):
            process.wait()  # run.sh alone is gone; what it started goes on

    yield start
    for session in sessions:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(session.pid, signal.SIGKILL)
        session.wait()


def test_the_bookings_of_runs_that_ended_are_freed(
    transport: Transport, home: Path, tmp_path: Path, start_run: Callable[[Path, str], None]
) -> None:
    """A booking is freed when its run is proven gone, and kept while it may go on.

    Freed: an exit code, a folder gone, a process gone, a pid unreadable, another boot, a pid
    given again to another process, no start in time, a start that failed (no cores file). Kept:
    a run that goes on, also one started by another path of its folder, a run whose run.sh alone
    was killed, and a run that hasn't written its pid yet. A run.sh that was killed and that nothing
    reaps, as in a container without an init, counts as gone in both cases.
    A process whose main thread alone has ended goes on, though Linux shows it as a zombie.
    """
    folders = {
        name: _run_folder(tmp_path, name)
        for name in (
            "ended",
            "gone-process",
            "bad-pid",
            "rebooted",
            "reused",
            "never-started",
            "start-failed",
            "alive",
            "orphan",
            "starting",
            "linked",
            "unreaped",
            "threads",
            "unreaped-dead",
        )
    }
    for name in ("never-started", "starting"):
        (folders[name] / "cores").write_text("0\n")
    (folders["ended"] / "exit_code").write_text("0\n")
    (folders["gone-process"] / "pid").write_text("99999999\n")  # past the largest Linux pid
    (folders["gone-process"] / "boot_id").write_text(f"{BOOT_ID}\n")
    (folders["bad-pid"] / "pid").write_text("x\n")
    start_run(folders["rebooted"], "sleep 600\n")
    (folders["rebooted"] / "boot_id").write_text("another boot\n")
    start_run(folders["alive"], "sleep 600\n")
    # its pid is now another run's process: Linux gave it again
    (folders["reused"] / "pid").write_text((folders["alive"] / "pid").read_text())
    (folders["reused"] / "boot_id").write_text(f"{BOOT_ID}\n")
    (folders["reused"] / "run.sh").write_text("sleep 600\n")
    start_run(folders["orphan"], "sleep 600 &\nexit\n")
    (tmp_path / "link").symlink_to(tmp_path / "workspace")
    start_run(tmp_path / "link" / "linked", "sleep 600\n")
    start_run(folders["unreaped"], "sleep 600 &\nkill -KILL $$\n")
    start_run(folders["unreaped-dead"], "kill -KILL $$\n")
    program = shlex.join([sys.executable, "-c", MAIN_THREAD_ENDED, str(tmp_path / "ready")])
    start_run(folders["threads"], f"{program} &\nkill -KILL $$\n")
    _wait_until((tmp_path / "ready").exists, "the main thread hasn't ended")
    for name in ("unreaped", "threads", "unreaped-dead"):
        pid = int((folders[name] / "pid").read_text())
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
    now = time.time()
    booked_at = dict.fromkeys(folders, now)
    booked_at["never-started"] = now - bookings_remote.LAUNCH_GRACE_S - 60
    entries = [(str(folder), name) for name, folder in folders.items()]
    entries.append((str(tmp_path / "workspace" / "gone"), "gone"))
    state = home / BOOKINGS_FOLDER
    state.mkdir(parents=True)
    (state / "bookings.json").write_text(
        json.dumps(
            {
                "format_version": 1,
                "bookings": [
                    {
                        "folder": folder,
                        "cores": str(index),
                        "computer": "desk",
                        "booked_at": booked_at.get(name, now),
                    }
                    for index, (folder, name) in enumerate(entries)
                ],
            }
        )
    )

    answer = _book(transport, _run_folder(tmp_path, "new"), 9, tuple(range(15)))

    # the kept bookings hold cores 7 to 12
    assert answer == Booked((0, 1, 2, 3, 4, 5, 6, 13, 14), (0, 1, 2, 3, 4, 5, 6, 13, 14))
    kept = [booking["folder"] for booking in _bookings(home)["bookings"]]
    live = ("alive", "orphan", "starting", "linked", "unreaped", "threads")
    assert kept[:-1] == [str(folders[name]) for name in live]


def test_a_run_booked_again_keeps_its_cores(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """A second launch of a run, such as a retry after a drop, gets the cores of the first.

    Lower cores are free by then: new ones would leave the first launch's run.sh reading cores
    that its booking no longer holds.
    """
    first, run = _run_folder(tmp_path, "first"), _run_folder(tmp_path, "run")
    _book(transport, first, 2)
    assert _book(transport, run, 2) == Booked((2, 3), tuple(range(2, 16)))
    (first / "exit_code").write_text("0\n")

    assert _book(transport, run, 2) == Booked((2, 3), SIXTEEN)
    assert (run / "cores").read_text() == "2-3\n"
    assert [booking["folder"] for booking in _bookings(home)["bookings"]] == [str(run)]


def test_a_run_booked_again_has_the_whole_grace_to_start(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """Its booking counts from its last launch: another run can't take its cores as it starts.

    The first launch is older than the grace by then, and the second one isn't.
    """
    run, other = _run_folder(tmp_path, "run"), _run_folder(tmp_path, "other")
    _book(transport, run, 1, (0,))
    _age_the_bookings(home, bookings_remote.LAUNCH_GRACE_S - 60)

    assert _book(transport, run, 1, (0,)) == Booked((0,), (0,))
    _age_the_bookings(home, 120)

    assert _book(transport, other, 1, (0,)) == NoFreeCores(())


@pytest.mark.parametrize(
    ("launched", "lock", "kept"),
    [
        (os.uname().nodename, fcntl.LOCK_EX, True),
        (os.uname().nodename, fcntl.LOCK_SH, False),
        (os.uname().nodename, None, False),
        ("another-node", None, False),
        ("", None, False),
    ],
    ids=["alive", "died, looked at", "died", "unseen on another node", "version 0.1.0"],
)
def test_a_start_past_the_grace_keeps_its_cores_while_it_is_seen_alive(  # noqa: PLR0913 (fixtures)
    transport: Transport,
    home: Path,
    tmp_path: Path,
    *,
    launched: str,
    lock: Optional[int],
    kept: bool,
) -> None:
    """No launch waits for its ``pid`` any more, and it can still come: run.sh holds the lock.

    A check that looks at the lock shares it: it is no start. Where no lock is seen, the time
    decides alone.
    """
    run, other = _run_folder(tmp_path, "run"), _run_folder(tmp_path, "other")
    _book(transport, run, 1, (0,))
    _age_the_bookings(home, bookings_remote.LAUNCH_GRACE_S + 60)
    (run / "launched").write_text(launched)

    with (run / "launched").open() as file:
        if lock is not None:
            fcntl.flock(file, lock)
        answer = _book(transport, other, 1, (0,))

    assert answer == (NoFreeCores(()) if kept else Booked((0,), (0,)))


def test_a_start_whose_lock_can_t_be_read_has_the_grace_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It says nothing of the start: one that died would hold its cores for ever."""
    folder = _run_folder(tmp_path, "run")
    (folder / "cores").write_text("0\n")
    (folder / "launched").touch()

    def no_locks(_file: object, _operation: int) -> None:
        raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))

    monkeypatch.setattr(fcntl, "flock", no_locks)
    grace = bookings_remote.LAUNCH_GRACE_S

    assert not bookings_remote.is_stale({"folder": str(folder), "booked_at": 0}, BOOT_ID, grace)
    assert bookings_remote.is_stale({"folder": str(folder), "booked_at": 0}, BOOT_ID, grace + 1)


def test_a_pid_written_during_the_look_keeps_the_cores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start_run: Callable[[Path, str], None]
) -> None:
    """run.sh writes ``pid``, then frees the lock: a free lock doesn't say yet that it died."""
    folder = _run_folder(tmp_path, "run")
    (folder / "cores").write_text("0\n")
    (folder / "launched").touch()

    def started_meanwhile(_file: object, _operation: int) -> None:
        start_run(folder, "sleep 600\n")

    monkeypatch.setattr(fcntl, "flock", started_meanwhile)
    now = bookings_remote.LAUNCH_GRACE_S + 1

    assert not bookings_remote.is_stale({"folder": str(folder), "booked_at": 0}, BOOT_ID, now)


def _age_the_bookings(home: Path, seconds: float) -> None:
    """Make each booking ``seconds`` older, as if that time had passed."""
    data = _bookings(home)
    for booking in data["bookings"]:
        booking["booked_at"] -= seconds
    (home / BOOKINGS_FOLDER / "bookings.json").write_text(json.dumps(data))


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("newer", "newer version of the companion"),
        (
            "damaged",
            r"booked: The bookings in /\S+/bookings\.json can't be read: .* remove the file\.\Z",
        ),
        ("empty", r"bookings\.json can't be read: .* remove the file\.\Z"),
        ("no-bookings", r"bookings\.json can't be read: it holds no bookings\. .* the file\.\Z"),
        ("a-list", r"bookings\.json can't be read: it holds no bookings\. .* the file\.\Z"),
        ("no-version", r"bookings\.json can't be read: it holds no bookings\. .* the file\.\Z"),
        ("no-booking", r"bookings\.json can't be read: it holds no bookings\. .* the file\.\Z"),
        ("started", "has started already"),
        ("too many", "takes 17 cores, and the machine has 16"),
        ("too few allowed", "takes 2 cores, and may use only 1 of the machine's cores: 15"),
        ("none allowed", "takes 2 cores, and may use only 0 of the machine's cores: none"),
    ],
)
def test_a_booking_that_can_t_be_made_is_an_error(
    transport: Transport, home: Path, tmp_path: Path, setup: str, message: str
) -> None:
    """A newer companion's bookings are left alone; a run that was launched isn't booked again.

    Damaged bookings are left alone too: only the user knows which runs go on.

    A run bigger than the machine, or than the machine's cores that it may use, such as on a
    machine that lost cores since its request was checked, would wait forever: it is refused.
    """
    damaged = {
        "damaged": '{"format_version": 1, "book',
        "empty": "",
        "no-bookings": '{"format_version": 1}',
        "a-list": "[]",
        "no-version": '{"format_version": null, "bookings": []}',
        "no-booking": '{"format_version": 1, "bookings": [1]}',
    }
    folder = _run_folder(tmp_path, "run-1")
    if setup == "newer":
        (home / BOOKINGS_FOLDER).mkdir(parents=True)
        (home / BOOKINGS_FOLDER / "bookings.json").write_text('{"format_version": 2}')
    elif setup in damaged:
        (home / BOOKINGS_FOLDER).mkdir(parents=True)
        (home / BOOKINGS_FOLDER / "bookings.json").write_text(damaged[setup])
    elif setup == "started":
        (folder / "launched").touch()

    wanted = {"too many": 17, "too few allowed": 2, "none allowed": 2}.get(setup, 1)
    allowed = {"too few allowed": (15, 16, 17), "none allowed": (16, 17)}.get(setup)
    with pytest.raises(BookingError, match=message):
        _book(transport, folder, wanted, allowed=allowed)


@pytest.mark.usefixtures("home")
def test_a_booking_on_a_full_disk_is_an_error_that_says_so_in_one_line(
    transport: Transport, tmp_path: Path
) -> None:
    """The attempt's details show the message: the system's reason, not the script's traceback.

    It names the file when the system does, such as for a run folder that is gone.
    """
    folder = _run_folder(tmp_path, "run-1")
    (folder / "cores.tmp").symlink_to("/dev/full")
    gone = folder.with_name("gone")

    with pytest.raises(BookingError) as full:
        _book(transport, folder, 1)
    with pytest.raises(BookingError) as missing:
        _book(transport, gone, 1)

    assert str(full.value) == (
        f"The cores of {remote_path(folder)} couldn't be booked: No space left on device"
    )
    assert str(missing.value) == (
        f"The cores of {remote_path(gone)} couldn't be booked: "
        f"{remote_path(gone)}/cores.tmp: No such file or directory"
    )


@pytest.mark.parametrize(
    ("python3", "message"),
    [
        ('echo "Welcome to the server"; exec {python} "$@"', "not valid JSON"),
        ("""echo '{{"cores": "0-3", "free": [2]}}'""", r"\$\.cores"),
        ("""echo '{{"cores": [0], "free": "2"}}'""", r"\$\.free"),
        ("""echo '{{"cores": [], "free": [2]}}'""", "'cores' must be >= 1"),
    ],
    ids=["a line before the answer", "cores as text", "free as text", "no cores"],
)
@pytest.mark.usefixtures("home")
def test_an_answer_that_can_t_be_read_is_a_booking_error(
    transport: Transport,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    python3: str,
    message: str,
) -> None:
    """Output before the answer, such as from ``~/.bashrc``, or a malformed answer: no cores."""
    on_path("python3", python3.format(python=sys.executable) + "\n")

    with pytest.raises(BookingError, match=message) as raised:
        _book(transport, _run_folder(tmp_path, "run-1"), 1)

    assert "~/.bashrc" in str(raised.value)


def test_a_count_gives_the_free_cores_and_books_nothing(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """A live booking's cores aren't free, a stale one's are, and the bookings stay as they were."""
    first = _run_folder(tmp_path, "first")
    _book(transport, first, 4)  # cores 0-3, live: booked just now, waiting for its run.sh
    before = (home / BOOKINGS_FOLDER / "bookings.json").read_bytes()
    allowed = set(os.sched_getaffinity(0))  # the fake machine's processes are this test's

    assert count_cores(transport, SIXTEEN, timeout=DEADLINE_S) == CoreCount(16, 12)
    assert count_cores(transport, ALL_CORES, timeout=DEADLINE_S) == CoreCount(
        len(allowed), len(allowed - {0, 1, 2, 3})
    )
    shutil.rmtree(first)  # its folder is gone: the booking is stale
    assert count_cores(transport, SIXTEEN, timeout=DEADLINE_S) == CoreCount(16, 16)
    assert (home / BOOKINGS_FOLDER / "bookings.json").read_bytes() == before


@pytest.mark.parametrize(
    ("python3", "message"),
    [
        ('echo "Welcome to the server"; exec {python} "$@"', "not valid JSON"),
        ("""echo '{{"total": 2, "free": 3}}'""", "3 cores free, more than the machine's 2"),
        ("exit 1", "couldn't be counted"),
    ],
    ids=["a line before the answer", "more free than total", "the script fails"],
)
@pytest.mark.usefixtures("home")
def test_a_count_that_can_t_be_read_is_a_booking_error(
    transport: Transport, on_path: Callable[[str, str], None], python3: str, message: str
) -> None:
    """Output before the answer, a count that can't be true, or a failure: no count."""
    on_path("python3", python3.format(python=sys.executable) + "\n")

    with pytest.raises(BookingError, match=message):
        count_cores(transport, SIXTEEN, timeout=DEADLINE_S)
