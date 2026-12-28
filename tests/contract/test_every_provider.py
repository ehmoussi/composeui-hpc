"""The contract that each provider keeps, whatever its machine runs on.

These tests use the ``Provider`` protocol and the run folder alone: what is specific to ``run.sh``
is in ``test_provider.py``.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import attrs
import pytest

from composeui_hpc.runner.bookings import (
    BookingError,
)
from composeui_hpc.runner.model import (
    ExecutionState,
    Resources,
    RunRef,
    RunState,
)
from composeui_hpc.runner.providers import (
    Provider,
    ProviderError,
    RemoteCopyGoneError,
    StoredRuns,
)
from composeui_hpc.runner.runfolder import (
    REQUEST_FORMAT,
    RequestFile,
    RunFolderError,
)
from composeui_hpc.runner.serialization import (
    from_versioned_json,
)
from composeui_hpc.runner.transfers import (
    FileList,
    ListedFile,
    NotEnoughSpaceError,
    RemoteFile,
)
from tests.contract.conftest import plain_provider, slurm_provider
from tests.contract.runs import (
    DEADLINE_S,
    GATE,
    OBSERVED_AT,
    booked,
    ended_run,
    folder_of,
    make_attempt,
    start,
    wait_for_state,
)
from tests.windows.machine import own_windows, windows_provider

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.skipif(
    sys.platform not in {"linux", "win32"},
    reason="run.sh needs setsid, GNU tail and timeout, and /proc",
)

#: Linux has the calls of Windows too, by a fake
KINDS = ["windows"] if sys.platform == "win32" else ["local", "ssh", "slurm", "windows"]


@pytest.fixture(params=KINDS)
def provider(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Provider]:
    """Return a provider of each kind; end each run that it started, after the test."""
    if request.param == "slurm":
        root = request.getfixturevalue("fake_ssh")
        with slurm_provider(root, tmp_path / "slurm") as (cluster, _):
            yield cluster
        return
    if request.param != "windows":
        with plain_provider(request, tmp_path, monkeypatch) as plain:
            yield plain
        return
    with own_windows(tmp_path, monkeypatch) as system:
        yield windows_provider(tmp_path / "machine", system)


def test_a_new_attempt_is_the_first_of_a_new_run_in_the_workspace(
    provider: Provider,
) -> None:
    """Its run ID comes from the provider's clock; two runs of one second get two IDs."""
    request = make_attempt(provider).request

    first = provider.new_attempt(request)
    second = provider.new_attempt(request)

    assert first.number == 1
    assert first.request == request
    assert first.run_id.startswith(f"{OBSERVED_AT:%Y%m%d-%H%M%S}-")
    assert first.folder == provider.machine.workspace / first.run_id
    assert second.run_id != first.run_id
    labelled = provider.new_attempt(attrs.evolve(request, label="beam"))
    assert labelled.run_id.startswith(f"beam-{OBSERVED_AT:%Y%m%d-%H%M%S}-")


@pytest.mark.parametrize(
    ("solver_args", "execution", "exit_code"),
    [((), ExecutionState.completed, 0), (("--exit-code", "3"), ExecutionState.failed, 3)],
)
def test_wait_returns_the_state_once_the_run_has_ended(
    provider: Provider,
    solver_args: tuple[str, ...],
    execution: ExecutionState,
    exit_code: int,
) -> None:
    """The first state that no longer changes, the exit code with it."""
    request = make_attempt(provider, "--step-time", "0.1", *solver_args).request
    attempt = provider.new_attempt(request)
    ref = provider.start(attempt)

    state = provider.wait(ref, poll=0.02, timeout=DEADLINE_S)

    assert state.execution is execution
    assert state.exit_code == exit_code


def test_wait_for_a_run_folder_gone_gives_unknown_at_once(provider: Provider) -> None:
    """A removed run never ends: ``wait`` says so rather than wait for ever."""
    gone = RunRef("server", provider.machine.workspace / "gone")

    assert provider.wait(gone, timeout=DEADLINE_S).execution is ExecutionState.unknown


def test_wait_goes_on_while_the_state_of_the_run_can_t_be_read(provider: Provider) -> None:
    """A state that can't be read isn't an end: the timeout says that none was seen."""
    ref = ended_run(provider)
    (folder_of(ref) / "exit_code").write_text("x\ty\n")

    with pytest.raises(TimeoutError, match="Last state seen: nothing"):
        provider.wait(ref, poll=0.02, timeout=0.1)


def test_request_json_names_the_computer_that_started_the_run(provider: Provider) -> None:
    """Another computer that finds the run reads who started it, and the attempt."""
    attempt = make_attempt(provider)

    provider.start(attempt)

    request_json = (folder_of(RunRef("server", attempt.folder)) / "request.json").read_text()
    assert from_versioned_json(request_json, RequestFile, REQUEST_FORMAT) == RequestFile(
        attempt, "laptop"
    )


def test_a_failed_command_gives_its_exit_code(provider: Provider) -> None:
    """A command that exits with 3 is ``failed``, with its code and a reason that says it."""
    ref = start(provider, "--exit-code", "3")

    state = wait_for_state(provider, ref, ExecutionState.failed)

    assert state.exit_code == 3
    assert state.reason is not None
    assert "3" in state.reason


@pytest.mark.parametrize("provider", KINDS[:1], indirect=True)
@pytest.mark.parametrize(
    "names",
    [
        ("",),
        ("/etc/x",),
        ("../x",),
        ("a/../../x",),
        ("log",),
        ("log/x",),
        ("log\0x",),
        ("a\\b",),
        ("a", "./a"),
        ("a/b", "a"),
    ],
)
def test_an_app_s_file_outside_the_working_folder_is_refused_before_the_send(
    provider: Provider, names: tuple[str, ...]
) -> None:
    """No path leaves ``run/`` or takes the log's place, and none is given twice.

    Nor is a file the folder of another: ``tar`` would fail on the machine, after the folder.
    """
    with pytest.raises(ValueError, match="app's file"):
        provider.send(make_attempt(provider), files=dict.fromkeys(names, b""))

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_inputs_bigger_than_the_free_space_make_no_run_folder(
    provider: Provider, tmp_path: Path
) -> None:
    """The refusal gives both sizes, before anything is made on the machine."""
    (tmp_path / "case.json").write_text("{}")
    inputs = FileList(
        (ListedFile(tmp_path / "case.json", PurePosixPath("inputs/case.json"), 10**18),)
    )

    with pytest.raises(NotEnoughSpaceError, match="GB needed"):
        provider.send(make_attempt(provider), inputs=inputs)

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_a_run_sent_waits_unlaunched_until_launch_starts_it(provider: Provider) -> None:
    """``send`` books and starts nothing: the app decides when the run starts."""
    attempt = make_attempt(provider)
    ref = RunRef(provider.machine.name, attempt.folder)

    provider.send(attempt)

    assert provider.states([ref])[ref].execution is ExecutionState.waiting_for_cores
    assert not (folder_of(ref) / "cores").exists()
    assert provider.launch(attempt) == ref
    wait_for_state(provider, ref, ExecutionState.completed)


def test_a_run_that_has_started_is_never_launched_again(provider: Provider) -> None:
    """A second launch would run the command twice: its booking refuses it."""
    attempt = make_attempt(provider, "--wait-for", f"../{GATE}")
    provider.start(attempt)

    with pytest.raises(BookingError, match="started already"):
        provider.launch(attempt)


def test_states_reads_each_run_apart(provider: Provider, caplog: pytest.LogCaptureFixture) -> None:
    """A folder gone is ``unknown``; a file that doesn't parse leaves only its run out, logged."""
    good = start(provider, run_id="good")
    bad = start(provider, run_id="bad")
    wait_for_state(provider, good, ExecutionState.completed)
    wait_for_state(provider, bad, ExecutionState.completed)
    (folder_of(bad) / "exit_code").write_text("x\ty\n")
    gone = RunRef("server", provider.machine.workspace / "gone")

    with caplog.at_level(logging.WARNING):
        states = provider.states([gone, bad, good])

    assert states == {
        gone: RunState(
            ExecutionState.unknown,
            OBSERVED_AT,
            reason="The remote copy no longer exists (perhaps retrieved from another computer).",
        ),
        good: RunState(
            ExecutionState.completed, OBSERVED_AT, native="ended", exit_code=0, cores=booked(good)
        ),
    }
    assert "x y" in caplog.text


def test_a_cancel_of_a_folder_gone_does_nothing(provider: Provider) -> None:
    """A run folder removed, or retrieved and removed elsewhere: nothing is left to stop."""
    gone = RunRef("server", provider.machine.workspace / "gone")

    provider.cancel(gone)

    assert not folder_of(gone).exists()


def test_a_run_folder_gone_can_t_be_taken_over_or_retrieved(
    provider: Provider, tmp_path: Path
) -> None:
    """Removed, perhaps after a retrieval elsewhere: a state to show, not a failure.

    A folder without its working folder has no results to list: that one is an error.
    """
    ref = RunRef("server", provider.machine.workspace / "gone")
    empty = RunRef("server", provider.machine.workspace / "empty")
    folder_of(empty).mkdir()
    study = tmp_path / "study"
    study.mkdir()

    with pytest.raises(RemoteCopyGoneError):
        provider.results(ref)
    with pytest.raises(ProviderError, match="couldn't be listed"):
        provider.results(empty)
    with pytest.raises(RemoteCopyGoneError):
        provider.take_over(ref)
    with pytest.raises(RemoteCopyGoneError):
        provider.retrieve(ref, (RemoteFile(PurePosixPath("log"), 1),), study)


def test_the_holder_removes_a_run_that_has_ended(provider: Provider) -> None:
    """The remote copy goes; a second removal, as from another app, does nothing."""
    ref = ended_run(provider)

    provider.remove(ref)
    provider.remove(ref)

    assert not folder_of(ref).exists()
    assert provider.stored_runs() == StoredRuns()


def test_the_removal_of_an_ended_run_by_its_sender_leaves_nothing(provider: Provider) -> None:
    """Its computer knows that the run ended: the workspace doesn't fill with a file per run."""
    provider.remove(ended_run(provider))

    assert list(Path(provider.machine.workspace.as_posix()).iterdir()) == []


def test_an_attempt_isn_t_made_once_a_later_one_is_on_the_machine(
    provider: Provider,
) -> None:
    """Its computer slept during its send: another one tried the run again meanwhile."""
    second = provider.next_attempt(make_attempt(provider), Resources())
    provider.send(second)

    with pytest.raises(RunFolderError, match="The attempt 2 of the run is on the machine already"):
        provider.send(make_attempt(provider))

    assert not Path(make_attempt(provider).folder.as_posix()).exists()
