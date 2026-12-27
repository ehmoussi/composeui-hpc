"""Runs of this computer under Windows: their start, their end, and what kills them.

They run with the real calls of Windows there, and with the fake ones on Linux.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, cast

import pytest
from typing_extensions import Buffer, override

from composeui_hpc.runner.bookings import BookingError, CoreCount
from composeui_hpc.runner.model import (
    EarlierInput,
    ExecutionState,
    Local,
    MemoryCap,
    Resources,
)
from composeui_hpc.runner.providers import (
    LOG_GONE,
    ProviderError,
    RequestRefusedError,
    WaitingForCoresError,
)
from composeui_hpc.runner.serialization import to_json
from composeui_hpc.runner.windows import folder
from composeui_hpc.runner.windows import main as main_module
from composeui_hpc.runner.windows import provider as provider_module
from composeui_hpc.runner.windows import watcher as watcher_module
from composeui_hpc.runner.windows.bookings import bookings_folder
from composeui_hpc.runner.windows.folder import PID, claimed, goes_on
from composeui_hpc.runner.windows.system import ProcessId, Way, this_system
from composeui_hpc.runner.windows.watcher import Launch
from tests.contract.runs import DEADLINE_S, folder_of, wait_for_state
from tests.windows.fake import FakeJob, FakeSystem
from tests.windows.machine import (
    SOLVER,
    attempt_of,
    let_end,
    log_of,
    started,
    wait_for_the_last_file,
    wait_until,
    windows_provider,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from composeui_hpc.runner.model import RunRef, RunState
    from composeui_hpc.runner.windows.provider import WindowsProvider
    from composeui_hpc.runner.windows.system import System

#: more than a solver of the tests takes to save on a slow computer
_TIME_TO_SAVE_S = 10

fake_only = pytest.mark.skipif(sys.platform != "linux", reason="a fake watcher obeys the test")


def _end(provider: WindowsProvider, ref: RunRef) -> RunState:
    return provider.wait(ref, poll=0.02, timeout=DEADLINE_S)


def _silent(_: System, __: Launch) -> None:
    """End without a word."""


def _full_disk(*_: object) -> None:
    raise OSError(28, "No space left on device")


def _watcher(ref: RunRef) -> ProcessId:
    process = ProcessId.read((folder_of(ref) / PID).read_text())
    assert process is not None
    return process


# the start


def test_a_command_gets_its_threads_its_temporary_folder_and_the_environment_s_programs(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """What the user chose reaches the solver, and its log keeps its text."""
    attempt = attempt_of(
        provider, "print", "OMP_NUM_THREADS", "TEMP", "PATH", resources=Resources(threads=2)
    )

    ref = provider.start(attempt)

    assert _end(provider, ref).execution is ExecutionState.completed
    lines = log_of(ref).splitlines()
    root = tmp_path / "machine"
    assert lines[0] == "OMP_NUM_THREADS=2"
    assert lines[1] == f"TEMP={root}"
    assert lines[2].startswith(f"PATH={root / 'solver' / 'bin'}")


def test_a_memory_limit_is_said_uncapped(provider: WindowsProvider) -> None:
    """Windows would refuse the memory to the solver, not end it: the run says it has no cap."""
    ref = provider.start(attempt_of(provider, "0", resources=Resources(memory_mb=100)))

    assert _end(provider, ref).memory_cap is MemoryCap.uncapped


def test_the_setup_lines_leave_their_variables_to_the_command(
    system: System, tmp_path: Path
) -> None:
    """Lines of ``cmd.exe``, as in the solver's own documentation; their output is in the log."""
    provider = windows_provider(
        tmp_path / "machine", system, setup=("echo prêt", "set SOLVER_LICENSE=27000@é")
    )

    ref = provider.start(attempt_of(provider, "print", "SOLVER_LICENSE"))

    assert _end(provider, ref).execution is ExecutionState.completed
    assert "prêt" in log_of(ref)
    assert list(folder_of(ref).glob("setup.variables")) == []


def test_a_setup_line_that_ends_the_setup_ends_the_run(system: System, tmp_path: Path) -> None:
    """The command never starts without what it needs, and the log says why."""
    provider = windows_provider(tmp_path / "machine", system, setup=("exit /b 5",))

    ref = provider.start(attempt_of(provider, "0"))

    state = _end(provider, ref)
    assert state.execution is ExecutionState.failed
    assert state.reason == "The environment's setup lines ended the run: see the log."
    assert "exit code 5" in log_of(ref)


def test_a_command_that_is_not_found_fails_with_its_name(provider: WindowsProvider) -> None:
    """A wrong environment, or a solver that isn't installed: the log names the program."""
    ref = provider.start(attempt_of(provider, program="no-such-solver"))

    assert _end(provider, ref).exit_code == watcher_module.EXIT_NOT_FOUND
    assert "no-such-solver: not found" in log_of(ref)


def test_a_file_that_is_no_program_fails_with_the_reason(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """Windows can't start it: the run ends at once, and its cores come back."""
    broken = tmp_path / "broken.exe"
    broken.write_text("not a program")
    if sys.platform != "win32":
        broken.chmod(0o755)  # found, then refused by the kernel, as by Windows

    ref = provider.start(attempt_of(provider, program=str(broken)))

    assert _end(provider, ref).exit_code == watcher_module.EXIT_NOT_RUN
    assert "broken.exe" in log_of(ref)
    count = provider.free_cores()
    assert count.free == count.total


@pytest.mark.parametrize(("damage", "code"), [("run", 90), ("start.json", 126)])
def test_a_damaged_run_folder_ends_the_run(
    provider: WindowsProvider, damage: str, code: int
) -> None:
    """A run always ends with a code, and frees its cores."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    path = Path(attempt.folder.as_posix()) / damage
    if path.is_dir():
        path.rmdir()
    else:
        path.write_text("{")

    ref = provider.launch(attempt)

    assert _end(provider, ref).exit_code == code


def test_a_run_waits_for_its_cores_then_takes_those_of_a_run_that_ended(
    system: System, tmp_path: Path
) -> None:
    """Two apps, or two runs, never compute on the same core."""
    core = system.cores()[0]
    provider = windows_provider(tmp_path / "machine", system, local=Local(cores=(core,)))
    assert provider.cores() == 1
    first = started(provider, "save", run_id="first")
    second = attempt_of(provider, "0", run_id="second")

    with pytest.raises(WaitingForCoresError) as waits:
        provider.start(second)
    assert waits.value.free == ()
    assert provider.free_cores() == CoreCount(total=1, free=0)
    assert provider.states([waits.value.ref])[waits.value.ref].execution is (
        ExecutionState.waiting_for_cores
    )

    let_end(first)
    _end(provider, first)
    ref = provider.launch(second)

    assert _end(provider, ref).cores == str(core)


def test_two_launches_of_one_run_at_once_start_it_once(provider: WindowsProvider) -> None:
    """Two apps of this computer that launch the same waiting run: one is refused."""
    attempt = attempt_of(provider, "save")
    provider.send(attempt)

    def launch(_: int) -> str:
        try:
            provider.launch(attempt)
        except BookingError as error:
            return str(error)
        return "started"

    with ThreadPoolExecutor() as pool:
        answers = sorted(pool.map(launch, range(3)))

    refused = "The run has started already: it is never launched twice."
    assert answers == [refused, refused, "started"]


def test_a_request_that_no_wait_can_satisfy_is_refused(system: System, tmp_path: Path) -> None:
    """More cores than there are, or cores that this computer doesn't have."""
    many = Resources(threads=len(system.cores()) + 1)
    provider = windows_provider(tmp_path / "machine", system)
    with pytest.raises(RequestRefusedError, match="Ask for fewer threads"):
        provider.send(attempt_of(provider, "0", resources=many))

    elsewhere = windows_provider(tmp_path / "machine", system, local=Local(cores=(63, 64)))
    with pytest.raises(RequestRefusedError, match="aren't cores of this computer"):
        elsewhere.check(attempt_of(elsewhere, "0").request)


def test_a_launch_refuses_more_cores_than_the_machine_has_now(
    system: System, tmp_path: Path
) -> None:
    """The machine's settings changed since the send: the run says why it doesn't start."""
    core = system.cores()[0]
    provider = windows_provider(tmp_path / "machine", system)
    attempt = attempt_of(provider, "0", resources=Resources(allowed_cores=(core,)))
    provider.send(attempt)
    changed = windows_provider(tmp_path / "machine", system, local=Local(cores=(core + 1,)))

    with pytest.raises(BookingError, match="may use only 0"):
        changed.launch(attempt)

    ref = attempt_ref(provider, attempt.run_id)
    assert "may use only 0" in (provider.states([ref])[ref].reason or "")


def attempt_ref(provider: WindowsProvider, run_id: str) -> RunRef:
    """Return where a run of the provider is."""
    (stored,) = [run for run in provider.stored_runs().runs if run.attempt.run_id == run_id]
    return stored.ref


def test_a_batch_file_with_a_quote_in_an_argument_is_refused(provider: WindowsProvider) -> None:
    """``cmd.exe`` could run the rest of the argument as a command."""
    attempt = attempt_of(provider, 'case" & del *', program="solver.bat")

    with pytest.raises(RequestRefusedError, match="another meaning"):
        provider.send(attempt)


def test_a_packaged_app_is_told_that_it_can_t_run_here_yet(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Started again to watch a run, it would open a second window."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    with pytest.raises(RequestRefusedError, match="packaged app"):
        provider.check(attempt_of(provider, "0").request)


def test_bookings_held_or_damaged_say_so(provider: WindowsProvider, tmp_path: Path) -> None:
    """Another program holds the lock, or the file can't be read: no run starts on taken cores."""
    provider.timeout = 0.1
    bookings = tmp_path / ".local" / "state" / "composeui-hpc"
    bookings.mkdir(parents=True)
    with claimed(bookings / "bookings.lock", 1), pytest.raises(BookingError, match="holds"):
        provider.free_cores()

    (bookings / "bookings.json").write_text("{")
    with pytest.raises(BookingError, match="remove the file"):
        provider.free_cores()


# the end


def test_a_cancel_lets_the_solver_save_then_keeps_its_end(provider: WindowsProvider) -> None:
    """It asks once: the solver ends by itself, with its results."""
    provider.cancel_grace = _TIME_TO_SAVE_S
    ref = started(provider, "save")

    provider.cancel(ref)

    assert (folder_of(ref) / "run" / "saved.txt").read_text() == "saved"
    state = provider.states([ref])[ref]
    assert state.execution is ExecutionState.completed  # its own code, 0, says that it is whole
    provider.cancel(ref)
    assert provider.states([ref])[ref] == state


def test_a_cancel_ends_a_solver_that_ignores_it_after_the_grace(provider: WindowsProvider) -> None:
    """The run is ``canceled``, and its cores come back."""
    ref = started(provider, "deaf")

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    count = provider.free_cores()
    assert count.free == count.total


def test_a_solver_under_a_program_that_ends_first_has_the_grace_too(
    provider: WindowsProvider,
) -> None:
    """As under a batch file: ``cmd.exe`` ends at once, and the solver saves meanwhile."""
    provider.cancel_grace = _TIME_TO_SAVE_S
    ref = provider.start(attempt_of(provider, "under"))
    wait_until((folder_of(ref) / "run" / "both").exists)

    provider.cancel(ref)

    assert (folder_of(ref) / "run" / "saved.txt").exists()
    assert provider.states([ref])[ref].execution is ExecutionState.canceled


def test_a_run_that_no_computer_holds_is_canceled_by_any(provider: WindowsProvider) -> None:
    """Its ``holder`` was lost with the disk's last bytes: the user can still end it."""
    ref = started(provider, "deaf")
    (folder_of(ref) / "holder").unlink()

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled


def test_a_run_canceled_before_its_launch_never_computes(provider: WindowsProvider) -> None:
    """The cancel found no watcher: one that starts later reads the mark first."""
    attempt = attempt_of(provider, "save")
    provider.send(attempt)
    ref = attempt_ref(provider, "run-1")

    provider.cancel(ref)
    assert provider.states([ref])[ref].execution is ExecutionState.canceled
    provider.launch(attempt)

    assert _end(provider, ref).execution is ExecutionState.canceled
    assert "Canceled before the command started." in log_of(ref)
    assert not (folder_of(ref) / "run" / "ready").exists()


def test_a_cancel_ends_the_setup_lines_too(system: System, tmp_path: Path) -> None:
    """A slow setup, such as a license that doesn't answer: the command never starts."""
    provider = windows_provider(
        tmp_path / "machine", system, setup=(f'"{sys.executable}" "{SOLVER}" "deaf"',)
    )
    ref = started(provider, "0")

    provider.cancel(ref)

    assert provider.states([ref])[ref].execution is ExecutionState.canceled


def test_the_time_limit_lets_the_solver_save_then_says_timeout(
    provider: WindowsProvider, system: System
) -> None:
    """Even when the solver ends with 0 once it has saved."""
    # long enough for a slow computer to start the solver
    ref = provider.start(attempt_of(provider, "save", resources=Resources(time_limit_s=8)))
    wait_until((folder_of(ref) / "run" / "ready").exists)
    if isinstance(system, FakeSystem):
        system.ahead = 8

    state = _end(provider, ref)

    assert state.execution is ExecutionState.timeout
    assert (folder_of(ref) / "run" / "saved.txt").exists()


@fake_only
def test_a_start_that_windows_forbids_says_why(
    provider: WindowsProvider, system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A policy blocks this Python: the reason stays with the run, for every app."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)

    def forbidden(*_: object) -> None:
        raise OSError(1260, "This program is blocked by group policy")

    monkeypatch.setattr(system, "start_watcher", forbidden)
    with pytest.raises(ProviderError, match="blocked by group policy"):
        provider.launch(attempt)

    ref = attempt_ref(provider, "run-1")
    assert "blocked by group policy" in (provider.states([ref])[ref].reason or "")


def test_a_cancel_that_the_disk_refuses_says_so(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run goes on: the user can cancel it again."""
    ref = started(provider, "deaf")
    with monkeypatch.context() as patch:
        patch.setattr(provider_module, "put", _full_disk)
        with pytest.raises(ProviderError, match="couldn't be asked to stop"):
            provider.cancel(ref)
    assert provider.states([ref])[ref].execution is ExecutionState.running

    provider.cancel(ref)


@fake_only
def test_the_computer_stays_awake_during_a_run(
    provider: WindowsProvider, system: FakeSystem
) -> None:
    """A night's run would stop with the computer's sleep."""
    ref = started(provider, "save")

    assert system.watchers[_watcher(ref)].keeps_awake
    let_end(ref)
    _end(provider, ref)


def test_what_the_command_left_is_ended_with_it(provider: WindowsProvider) -> None:
    """It would compute beside the next run on its cores."""
    ref = provider.start(attempt_of(provider, "leave"))

    assert _end(provider, ref).execution is ExecutionState.completed
    assert "The run left programs in the background" in log_of(ref)
    count = provider.free_cores()
    assert count.free == count.total


def test_a_watcher_killed_ends_its_run(provider: WindowsProvider, system: System) -> None:
    """Windows ends the command with it. A cancel that comes after leaves the run as it is."""
    ref = started(provider, "deaf")

    system.kill(_watcher(ref))

    state = wait_for_state(provider, ref, ExecutionState.machine_stopped)
    assert "process is gone" in (state.reason or "")
    count = provider.free_cores()
    assert count.free == count.total
    provider.cancel(ref)
    assert not (folder_of(ref) / "cancel_requested").exists()


@fake_only
def test_a_command_that_outlives_its_watcher_keeps_its_cores_until_its_end(
    provider: WindowsProvider, system: FakeSystem
) -> None:
    """Windows ends the job a moment after the watcher: no other run takes the cores before."""
    ref = started(provider, "deaf")
    system.jobs_end.clear()

    system.kill(_watcher(ref))

    assert provider.states([ref])[ref].execution is ExecutionState.running
    assert provider.free_cores().free == 1
    with ThreadPoolExecutor() as pool:
        cancel = pool.submit(provider.cancel, ref)
        wait_until((folder_of(ref) / "cancel_requested").exists)
        system.jobs_end.set()
        cancel.result(DEADLINE_S)
    assert provider.free_cores().free == 2


@fake_only
def test_a_cancel_kills_a_watcher_that_hangs(
    provider: WindowsProvider, system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as one that the user suspended: the run ends, and says ``canceled``."""
    monkeypatch.setattr(provider_module, "KILL_AFTER_S", 0)
    monkeypatch.setattr(provider_module, "HUNG_AFTER_S", 0)
    ref = started(provider, "deaf")
    system.watchers[_watcher(ref)].hangs.set()

    provider.cancel(ref)

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.canceled, 137)
    assert provider.free_cores().free == 2


@fake_only
def test_a_job_that_windows_does_not_end_makes_the_cancel_fail(
    provider: WindowsProvider, system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run still computes: nothing says that it has ended."""
    for name in ("KILL_AFTER_S", "HUNG_AFTER_S"):
        monkeypatch.setattr(provider_module, name, 0)
    monkeypatch.setattr(provider_module, "_AFTER_KILL_S", 0.1)
    ref = started(provider, "deaf")
    system.watchers[_watcher(ref)].hangs.set()
    system.jobs_end.clear()

    with pytest.raises(ProviderError, match="Windows didn't end it"):
        provider.cancel(ref)
    system.jobs_end.set()

    assert not (folder_of(ref) / "exit_code").exists()


@fake_only
def test_a_watcher_killed_once_the_command_ended_keeps_its_code(
    provider: WindowsProvider, system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The end of the command was written: the cancel that finds it writes the same."""
    for name in ("KILL_AFTER_S", "HUNG_AFTER_S"):
        monkeypatch.setattr(provider_module, name, 0)
    ref = provider.start(attempt_of(provider, "leave"))
    wait_until((folder_of(ref) / "command_ended").exists)
    system.watchers[_watcher(ref)].hangs.set()

    provider.cancel(ref)

    state = provider.states([ref])[ref]
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)


def test_a_crash_gives_the_error_of_windows(provider: WindowsProvider) -> None:
    """An access violation reads better in hexadecimal, as Windows' own documentation has it."""
    ref = provider.start(attempt_of(provider, "3"))
    _end(provider, ref)
    (folder_of(ref) / "exit_code").write_text("3221225477\n")

    assert provider.states([ref])[ref].reason == "The command crashed: Windows error 0xC0000005."


# how the watcher starts


@fake_only
def test_a_watcher_leaves_the_app_s_job_in_the_first_way_that_works(
    provider: WindowsProvider, system: FakeSystem
) -> None:
    """A terminal or an editor that ends its programs with it doesn't end the run."""
    system.refused = (Way.detached,)
    system.ways = (Way.service,)

    ref = started(provider, "save")

    assert system.asked == [Way.detached, Way.service]
    assert provider.states([ref])[ref].reason is None


@fake_only
def test_a_run_that_can_t_leave_the_app_s_job_says_that_it_ends_with_it(
    provider: WindowsProvider, system: FakeSystem
) -> None:
    """It starts all the same: the user knows to keep the app open."""
    system.ways = ()

    ref = started(provider, "save")

    assert system.asked == list(Way)
    assert "when the app that started it closes" in (provider.states([ref])[ref].reason or "")


@fake_only
def test_a_watcher_that_windows_refuses_says_so(
    provider: WindowsProvider, system: FakeSystem
) -> None:
    """No way works: the run waits, and can be launched again."""
    system.refused = tuple(Way)

    with pytest.raises(ProviderError, match="Windows refuses to start its watcher"):
        provider.start(attempt_of(provider, "0"))


@fake_only
def test_a_watcher_that_never_answers_leaves_the_run_as_it_is(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It ended without a word, or is slow: the message says which, and the run can start later."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    monkeypatch.setattr("tests.windows.fake.watch", _silent)
    with pytest.raises(ProviderError, match="ended before it started"):
        provider.launch(attempt)
    ref = attempt_ref(provider, "run-1")
    assert "antivirus" in (provider.states([ref])[ref].reason or "")

    gate = threading.Event()

    def slow(_: System, __: Launch) -> None:
        gate.wait(DEADLINE_S)

    monkeypatch.setattr("tests.windows.fake.watch", slow)
    provider.timeout = 0.05
    with pytest.raises(ProviderError, match="it still may"):
        provider.launch(attempt)
    gate.set()


@fake_only
def test_a_disk_that_refuses_the_pid_starts_nothing(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run waits without its cores, says why, and starts at the next launch."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)

    def full(path: Path, text: str) -> None:
        if path.name == PID:
            raise OSError(28, "No space left on device")
        folder.put(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(watcher_module, "put", full)
        with pytest.raises(BookingError, match="No space left"):
            provider.launch(attempt)

    ref = attempt_ref(provider, "run-1")
    assert "No space left" in (provider.states([ref])[ref].reason or "")
    assert provider.free_cores().free == 2
    provider.launch(attempt)
    assert _end(provider, ref).execution is ExecutionState.completed


# the log


class _Received(io.RawIOBase):
    """What a stream of the log gave so far."""

    def __init__(self) -> None:
        super().__init__()
        self.data = b""

    @override
    def writable(self) -> bool:
        return True

    @override
    def write(self, b: Buffer, /) -> int:
        self.data += bytes(b)
        return len(bytes(b))


def _follow(argv: tuple[str, ...], system: System, received: _Received) -> int:
    """Run the command of ``follow_log``, or what it does where its Windows is a fake."""
    if sys.platform != "win32":
        run, offset = argv[-2:]
        there = watcher_module.follow_log(
            system, Path(run), int(offset), cast("BinaryIO", received)
        )
        return 0 if there else LOG_GONE
    with subprocess.Popen(argv, stdout=subprocess.PIPE, bufsize=0) as process:  # noqa: S603
        assert process.stdout is not None
        while True:
            part = process.stdout.read(1000)
            if not part:
                break
            received.write(part)
    return process.returncode


def test_the_log_streams_until_the_run_ends(provider: WindowsProvider, system: System) -> None:
    """The command that ``follow_log`` gives works from any folder, and starts at a byte."""
    ref = provider.start(attempt_of(provider, "say"))
    wait_until((folder_of(ref) / "run" / "ready").exists)
    received = _Received()

    with ThreadPoolExecutor() as pool:
        follow = pool.submit(_follow, provider.follow_log(ref, offset=3), system, received)
        wait_until(lambda: received.data == b"st\n")
        let_end(ref)

        assert follow.result(DEADLINE_S) == 0
    assert received.data == b"st\nlast\n"
    with pytest.raises(ValueError, match="counts bytes"):
        provider.follow_log(ref, offset=-1)


def test_a_log_whose_folder_is_gone_ends_with_its_code(
    provider: WindowsProvider, system: System
) -> None:
    """The view that follows it knows that no more comes."""
    ref = provider.start(attempt_of(provider, "0"))
    _end(provider, ref)
    provider.remove(ref)

    assert _follow(provider.follow_log(ref), system, _Received()) == LOG_GONE


def test_the_states_of_a_state_file_that_can_t_be_read_leave_the_others(
    provider: WindowsProvider,
) -> None:
    """A file of a newer version hides its own run only."""
    good, bad = (provider.start(attempt_of(provider, "0", run_id=name)) for name in ("a", "b"))
    for ref in (good, bad):
        wait_for_the_last_file(ref)
    (folder_of(bad) / "state").write_text("newer")

    assert set(provider.states([good, bad])) == {good}


# the program that an app starts


def test_the_program_started_watches_a_run_or_follows_its_log(
    provider: WindowsProvider, system: System, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Its first argument says which. A watcher leaves the folder that the app works in."""
    ref = provider.start(attempt_of(provider, "0"))
    _end(provider, ref)
    monkeypatch.chdir(tmp_path)
    watched: list[Launch] = []

    def note(_: System, launch: Launch) -> None:
        watched.append(launch)

    monkeypatch.setattr(main_module, "watch", note)
    launch = Launch(folder="C:/runs/a", cores=None, computer="laptop", answer="a", seconds=1)

    assert main_module.main([main_module.WATCH, to_json(launch)], system) == 0
    assert watched == [launch]
    assert Path.cwd() == bookings_folder()
    follow = [main_module.FOLLOW, str(folder_of(ref)), "0"]
    assert main_module.main(follow, system) == 0
    assert main_module.main([*follow[:1], str(tmp_path / "gone"), "0"], system) == LOG_GONE


@fake_only
def test_only_windows_has_its_calls() -> None:
    """Elsewhere, no app reaches them: ``provider_for`` gives the plain provider."""
    with pytest.raises(OSError, match="Only Windows"):
        this_system()


def test_a_damaged_request_refuses_the_launch_with_its_reason(provider: WindowsProvider) -> None:
    """The watcher answers, rather than end without a word."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    path = folder_of(attempt_ref(provider, "run-1")) / "request.json"
    path.write_text("{")
    with pytest.raises(BookingError):
        provider.launch(attempt)

    path.unlink()
    with pytest.raises(BookingError, match="removed as it started"):
        provider.launch(attempt)


@fake_only
def test_a_cancel_during_the_copy_of_an_earlier_input_stops_it(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A big result can take minutes to copy: the user doesn't wait for its end."""
    earlier = provider.start(attempt_of(provider, "0", run_id="earlier"))
    _end(provider, earlier)
    (folder_of(earlier) / "run" / "base").write_bytes(bytes(3 << 20))
    asked = (EarlierInput(folder=earlier.folder, path=PurePosixPath("base")),)
    attempt = attempt_of(provider, "save", earlier=asked)
    provider.send(attempt)
    ref = attempt_ref(provider, "run-1")

    def canceled(source: Path, target: Path, moved: Callable[[int], None]) -> None:
        def once_begun(size: int) -> None:
            (folder_of(ref) / "cancel_requested").write_text("1")
            moved(size)

        folder.copy_file(source, target, once_begun)

    monkeypatch.setattr("composeui_hpc.runner.windows.earlier.copy_file", canceled)

    provider.launch(attempt)

    assert _end(provider, ref).execution is ExecutionState.canceled
    copy = folder_of(ref) / "earlier" / "earlier" / "base"
    assert copy.stat().st_size < 3 << 20


def test_the_results_of_a_run_whose_watcher_was_killed_can_be_an_input(
    provider: WindowsProvider, system: System
) -> None:
    """It has no ``exit_code``, and nothing writes in it any more."""
    earlier = started(provider, "deaf", run_id="earlier")
    (folder_of(earlier) / "run" / "base").write_text("base")
    system.kill(_watcher(earlier))
    wait_for_state(provider, earlier, ExecutionState.machine_stopped)
    asked = (EarlierInput(folder=earlier.folder, path=PurePosixPath("base")),)

    ref = provider.start(attempt_of(provider, "0", earlier=asked))

    assert _end(provider, ref).execution is ExecutionState.completed
    assert (folder_of(ref) / "earlier" / "earlier" / "base").read_text() == "base"


@fake_only
def test_a_hung_watcher_whose_pid_is_damaged_leaves_the_run_going(
    provider: WindowsProvider, system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing says which process to end: the cancel says that the run goes on."""
    for name in ("KILL_AFTER_S", "HUNG_AFTER_S"):
        monkeypatch.setattr(provider_module, name, 0)
    monkeypatch.setattr(provider_module, "_AFTER_KILL_S", 0.1)
    ref = started(provider, "deaf")
    watcher = _watcher(ref)
    system.watchers[watcher].hangs.set()
    (folder_of(ref) / PID).write_text("")

    with pytest.raises(ProviderError, match="Windows didn't end it"):
        provider.cancel(ref)

    assert not (folder_of(ref) / "exit_code").exists()
    system.kill(watcher)


@fake_only
def test_an_earlier_run_removed_during_its_copy_ends_the_run(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy can lack files: the run says so rather than compute on them."""
    earlier = provider.start(attempt_of(provider, "0", run_id="earlier"))
    wait_for_the_last_file(earlier)
    (folder_of(earlier) / "run" / "base").write_text("base")

    def removed(_: Path, target: Path, __: object) -> None:
        shutil.rmtree(folder_of(earlier))
        target.touch()

    monkeypatch.setattr("composeui_hpc.runner.windows.earlier.copy_file", removed)
    asked = (EarlierInput(folder=earlier.folder, path=PurePosixPath("base")),)
    ref = provider.start(attempt_of(provider, "0", earlier=asked))

    assert _end(provider, ref).execution is ExecutionState.failed
    assert "was removed during the copy" in log_of(ref)


@fake_only
def test_a_cancel_whose_grace_can_t_be_read_gives_the_usual_one(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file that another version wrote: the solver still has the time to save."""
    monkeypatch.setattr(watcher_module, "KILL_AFTER_S", 5)
    ref = started(provider, "save")

    (folder_of(ref) / "cancel_requested").write_text("soon")

    assert _end(provider, ref).execution is ExecutionState.completed
    assert (folder_of(ref) / "run" / "saved.txt").exists()


@fake_only
def test_the_run_ends_once_windows_has_ended_what_it_left(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its cores come back when nothing computes on them any more, not before."""
    monkeypatch.setattr(watcher_module, "LEFT_GRACE_S", 0)
    slow, ends, counts = threading.Event(), FakeJob.end, FakeJob.count
    counted: list[int] = []

    def refused(_: FakeJob) -> None:
        slow.set()

    def count(job: FakeJob) -> int:
        number = counts(job)
        if slow.is_set():
            counted.append(number)
        return number

    monkeypatch.setattr(FakeJob, "end", refused)
    monkeypatch.setattr(FakeJob, "count", count)
    ref = provider.start(attempt_of(provider, "leave"))
    wait_until(lambda: len(counted) > 1)  # after the job's end, it waits
    assert counted[0] > 0
    assert not (folder_of(ref) / "exit_code").exists()

    monkeypatch.setattr(FakeJob, "end", ends)
    (folder_of(ref) / "run" / "end").touch()

    assert _end(provider, ref).execution is ExecutionState.completed


@fake_only
def test_the_end_of_a_cancel_that_the_disk_refuses_says_so(
    provider: WindowsProvider, system: FakeSystem, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run has ended: only its files couldn't say how."""
    for name in ("KILL_AFTER_S", "HUNG_AFTER_S"):
        monkeypatch.setattr(provider_module, name, 0)
    ref = started(provider, "deaf")
    system.watchers[_watcher(ref)].hangs.set()

    def full(path: Path, text: str) -> None:
        if path.name == "canceled":
            raise OSError(28, "No space left on device")
        folder.put(path, text)

    monkeypatch.setattr(provider_module, "put", full)
    with pytest.raises(ProviderError, match="its end couldn't be written"):
        provider.cancel(ref)


def test_a_run_removed_during_its_cancel_stays_so(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another app of the computer removed it: there is nothing left to cancel."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    ref = attempt_ref(provider, "run-1")

    def removed(path: Path, text: str) -> None:
        shutil.rmtree(path.parent)
        folder.put(path, text)

    monkeypatch.setattr(provider_module, "put", removed)
    provider.cancel(ref)

    assert not folder_of(ref).exists()


@fake_only
@pytest.mark.parametrize("how", ["ended", "removed"])
def test_a_watcher_that_ends_as_the_cancel_gives_up_keeps_its_own_end(
    provider: WindowsProvider,
    system: FakeSystem,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
) -> None:
    """The cancel writes nothing over it."""
    for name in ("KILL_AFTER_S", "HUNG_AFTER_S"):
        monkeypatch.setattr(provider_module, name, 0)
    ref = started(provider, "deaf")
    kill = system.kill

    def late(process: ProcessId) -> None:
        kill(process)
        wait_until(lambda: not goes_on(system, folder_of(ref)))
        if how == "ended":
            (folder_of(ref) / "exit_code").write_text("3\n")
        else:
            shutil.rmtree(folder_of(ref))

    monkeypatch.setattr(system, "kill", late)
    provider.cancel(ref)

    if how == "ended":
        assert provider.states([ref])[ref].exit_code == 3
    assert not (folder_of(ref) / "canceled").exists()
