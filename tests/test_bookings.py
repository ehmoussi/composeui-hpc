"""Core bookings: the script under ``flock`` on the machine, and the queue of waiting runs.

The bookings run through each transport, in real processes: each booking is its own ``flock``
and ``python3``, as two apps' bookings are. ``HOME`` points at the test's folder, where the
bookings land.
"""

from __future__ import annotations

import ast
import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any, Union

import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from composeui_hpc.runner import bookings_remote
from composeui_hpc.runner.bookings import (
    BOOKINGS_FOLDER,
    Booked,
    Booking,
    BookingError,
    CoreCount,
    NoFreeCores,
    WaitingRun,
    book_cores,
    count_cores,
    move_to_front,
    next_runs,
)
from composeui_hpc.runner.cores import format_cores, parse_cores
from composeui_hpc.runner.model import ALL_CORES, AllCores
from tests.conftest import remote_path

if sys.platform == "linux":
    import fcntl

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from composeui_hpc.runner.transport import Transport

# A skip of the whole module, before the module reads /proc and uses fcntl.
if sys.platform != "linux":
    pytest.skip("flock, python3 on the machine, and /proc", allow_module_level=True)

SIXTEEN = tuple(range(16))
DEADLINE_S = 30
BOOT_ID = Path("/proc/sys/kernel/random/boot_id").read_text().strip()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point ``HOME`` at the test's folder: the machine's bookings land there."""
    folder = tmp_path / "home"
    folder.mkdir()
    monkeypatch.setenv("HOME", str(folder))
    return folder


def _bookings(home: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((home / BOOKINGS_FOLDER / "bookings.json").read_text())
    return data


def _run_folder(tmp_path: Path, name: str) -> Path:
    folder = tmp_path / "workspace" / name
    folder.mkdir(parents=True)
    return folder


def _book(
    transport: Transport,
    folder: Path,
    wanted: int,
    cores: Union[tuple[int, ...], AllCores] = SIXTEEN,
) -> Booking:
    return book_cores(
        transport, remote_path(folder), wanted, cores, computer="laptop", timeout=DEADLINE_S
    )


# ---------------------------------------------------------------------------------------------
# The script on the machine


def test_the_script_runs_on_python_3_6() -> None:
    """RHEL 8's python3 is 3.6: no syntax newer than it, no annotations from __future__."""
    source = Path(bookings_remote.__file__).read_text()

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


@given(free=st.lists(st.integers(0, 15), unique=True, max_size=16), wanted=st.integers(0, 17))
def test_the_lowest_free_cores_are_chosen(free: list[int], wanted: int) -> None:
    """``wanted`` cores, the lowest of the free ones, or none when too few are free."""
    chosen = bookings_remote.choose_cores(free, wanted)

    if 1 <= wanted <= len(free):
        assert chosen == sorted(free)[:wanted]
    else:
        assert chosen is None


# ---------------------------------------------------------------------------------------------
# Booking through the transport


def test_a_booking_takes_the_lowest_free_cores_and_writes_them_for_run_sh(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """The cores file holds them in taskset syntax; the booking says which run and computer."""
    first, second = _run_folder(tmp_path, "first"), _run_folder(tmp_path, "second")

    assert _book(transport, first, 4, (2, 3, 4, 5, 6, 8)) == Booked((2, 3, 4, 5), 6)
    assert _book(transport, second, 2, (2, 3, 4, 5, 6, 8)) == Booked((6, 8), 2)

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

    assert _book(transport, first, 1, ALL_CORES) == Booked((allowed[0],), len(allowed))
    assert _book(transport, second, len(allowed), ALL_CORES) == NoFreeCores(len(allowed) - 1)


def test_a_run_that_doesn_t_fit_waits_and_books_nothing(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """The answer says how many cores are free; no cores file is written."""
    _book(transport, _run_folder(tmp_path, "big"), 14)
    waiting = _run_folder(tmp_path, "waiting")

    assert _book(transport, waiting, 4) == NoFreeCores(2)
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

    assert answers == [Booked((0,), 16)]


def _wait_for_waiting_flock(lock: Path) -> None:
    """Wait until a ``flock`` process waits on ``lock``."""
    deadline = time.monotonic() + DEADLINE_S
    pattern = f"flock -- {lock}"
    while subprocess.run(["pgrep", "-f", pattern], capture_output=True, check=False).returncode:  # noqa: S603, S607
        if time.monotonic() > deadline:
            msg = f"no flock waits on {lock}"
            raise AssertionError(msg)
        time.sleep(0.02)


@pytest.fixture
def start_run() -> Iterator[Callable[[Path, str], None]]:
    """Return a function that starts ``script`` as a run folder's ``run.sh``, in its session.

    The session is killed at the end of the test, whatever is left in it.
    """
    sessions: list[int] = []

    def start(folder: Path, script: str) -> None:
        (folder / "run.sh").write_text(script)
        process = subprocess.Popen(["sh", str(folder / "run.sh")], start_new_session=True)  # noqa: S603, S607
        sessions.append(process.pid)
        (folder / "pid").write_text(f"{process.pid}\n")
        (folder / "boot_id").write_text(f"{BOOT_ID}\n")
        if script.endswith("exit\n"):
            process.wait()  # run.sh alone is gone; what it started goes on

    yield start
    for session in sessions:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(session, signal.SIGKILL)


def test_the_bookings_of_runs_that_ended_are_freed(
    transport: Transport, home: Path, tmp_path: Path, start_run: Callable[[Path, str], None]
) -> None:
    """A booking is freed when its run is proven gone, and kept while it may go on.

    Freed: an exit code, a folder gone, a process gone, a pid unreadable, another boot, a pid
    given again to another process, no start in time. Kept: a run that goes on, a run whose
    run.sh alone was killed, and a run that hasn't written its pid yet.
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
            "alive",
            "orphan",
            "starting",
        )
    }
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
    start_run(folders["orphan"], "sleep 600 &\nexit\n")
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

    answer = _book(transport, _run_folder(tmp_path, "new"), 7, tuple(range(10)))

    # the kept bookings hold cores 6, 7 and 8
    assert answer == Booked((0, 1, 2, 3, 4, 5, 9), 7)
    kept = [booking["folder"] for booking in _bookings(home)["bookings"]]
    assert kept[:-1] == [str(folders[name]) for name in ("alive", "orphan", "starting")]


def test_a_run_booked_again_keeps_its_cores(
    transport: Transport, home: Path, tmp_path: Path
) -> None:
    """A second launch of a run, such as a retry after a drop, gets the cores of the first.

    Lower cores are free by then: new ones would leave the first launch's run.sh reading cores
    that its booking no longer holds.
    """
    first, run = _run_folder(tmp_path, "first"), _run_folder(tmp_path, "run")
    _book(transport, first, 2)
    assert _book(transport, run, 2) == Booked((2, 3), 14)
    (first / "exit_code").write_text("0\n")

    assert _book(transport, run, 2) == Booked((2, 3), 16)
    assert (run / "cores").read_text() == "2-3\n"
    assert [booking["folder"] for booking in _bookings(home)["bookings"]] == [str(run)]


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ("newer", "newer version of the companion"),
        ("started", "has started already"),
        ("too many", "takes 17 cores, and the machine has 16"),
    ],
)
def test_a_booking_that_can_t_be_made_is_an_error(
    transport: Transport, home: Path, tmp_path: Path, setup: str, message: str
) -> None:
    """A newer companion's bookings are left alone; a run that was launched isn't booked again.

    A run bigger than the machine would wait forever: it is refused.
    """
    folder = _run_folder(tmp_path, "run-1")
    if setup == "newer":
        (home / BOOKINGS_FOLDER).mkdir(parents=True)
        (home / BOOKINGS_FOLDER / "bookings.json").write_text('{"format_version": 2}')
    elif setup == "started":
        (folder / "launched").touch()

    with pytest.raises(BookingError, match=message):
        _book(transport, folder, 17 if setup == "too many" else 1)


@pytest.mark.parametrize(
    ("python3", "message"),
    [
        ('echo "Welcome to the server"; exec {python} "$@"', "not valid JSON"),
        ("""echo '{{"cores": "0-3", "free": 2}}'""", r"\$\.cores"),
        ("""echo '{{"cores": [0], "free": "2"}}'""", r"\$\.free"),
        ("""echo '{{"cores": [], "free": 2}}'""", "'cores' must be >= 1"),
        ("""echo '{{"cores": null, "free": -1}}'""", "'free' must be >= 0"),
    ],
    ids=["a line before the answer", "cores as text", "free as text", "no cores", "free below 0"],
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


# ---------------------------------------------------------------------------------------------
# The queue of waiting runs


def test_a_small_run_passes_a_big_one_and_start_next_moves_a_run_first() -> None:
    """The waiting runs that fit start in line order, so that cores aren't left idle."""
    queue = (WaitingRun("big", 8), WaitingRun("small", 2), WaitingRun("medium", 4))

    assert [run.key for run in next_runs(queue, 6)] == ["small", "medium"]
    assert [run.key for run in next_runs(queue, 8)] == ["big"]
    assert [run.key for run in move_to_front(queue, "medium")] == ["medium", "big", "small"]
    assert next_runs(queue, 1) == ()


_QUEUE = st.lists(
    st.builds(WaitingRun, key=st.sampled_from("abcdef"), cores=st.integers(1, 8)),
    max_size=6,
    unique_by=lambda run: run.key,
)


@given(queue=_QUEUE, free=st.integers(0, 16))
@example(queue=[WaitingRun("a", 8), WaitingRun("b", 2)], free=6)
def test_the_runs_that_start_fit_and_no_run_left_out_would_fit(
    queue: list[WaitingRun], free: int
) -> None:
    """They take at most the free cores, in line order; no run left out fits in what is left."""
    starting = next_runs(queue, free)

    left = free - sum(run.cores for run in starting)
    assert left >= 0
    assert [run for run in queue if run in starting] == list(starting)
    assert all(run.cores > left for run in queue if run not in starting)


def test_start_next_keeps_the_others_in_order() -> None:
    """Moving a run first doesn't reorder the rest; an unknown key changes nothing."""
    queue = tuple(WaitingRun(key, 1) for key in "abcd")

    assert [run.key for run in move_to_front(queue, "c")] == ["c", "a", "b", "d"]
    assert move_to_front(queue, "z") == queue
