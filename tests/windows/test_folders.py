"""The run folders of this computer under Windows: their send, their results, their removal."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional

import attrs
import pytest

from composeui_hpc.runner.locks import try_claim
from composeui_hpc.runner.model import EarlierInput, ExecutionState, Resources, RunRef
from composeui_hpc.runner.providers import (
    EarlierRunGoneError,
    ProviderError,
    RemoteCopyGoneError,
    RequestRefusedError,
    RunBusyError,
    RunTakenOverError,
)
from composeui_hpc.runner.providers.base import KeptRunError
from composeui_hpc.runner.runfolder import NEVER_SENT, RunFolderError, RunFolderExistsError
from composeui_hpc.runner.serialization import UnreadableError
from composeui_hpc.runner.transfers import (
    FileList,
    PartlyRetrievedError,
    RemoteFile,
    RetrievalError,
    build_file_list,
)
from composeui_hpc.runner.transport.errors import InputChangedError
from composeui_hpc.runner.windows import folder as folder_module
from composeui_hpc.runner.windows import provider as provider_module
from composeui_hpc.runner.windows.folder import PID, claimed, lock_of
from tests.contract.runs import OBSERVED_AT, folder_of
from tests.windows.machine import (
    attempt_of,
    let_end,
    log_of,
    started,
    wait_for_the_last_file,
    wait_until,
    windows_provider,
)

if TYPE_CHECKING:
    from composeui_hpc.runner.locks import FileClaim
    from composeui_hpc.runner.windows.provider import WindowsProvider
    from composeui_hpc.runner.windows.system import System

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="Windows lets few accounts link")


def _ref(provider: WindowsProvider, name: str = "run-1") -> RunRef:
    return RunRef(machine="server", folder=provider.machine.workspace / name)


def _ended(provider: WindowsProvider, run_id: str = "run-1", **files: str) -> RunRef:
    """Return a run that ended, with ``files`` as its results."""
    ref = provider.start(attempt_of(provider, "0", run_id=run_id))
    wait_for_the_last_file(ref)
    for name, text in files.items():
        path = folder_of(ref) / "run" / "results" / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    return ref


@pytest.fixture
def study(tmp_path: Path) -> Path:
    """Return the folder of a study, which the results come into."""
    folder = tmp_path / "study"
    folder.mkdir()
    return folder


def _result(name: str, size: int = 4) -> RemoteFile:
    return RemoteFile(PurePosixPath("results") / name, size)


def _refuse(error: OSError) -> Callable[..., None]:
    def refuse(*_: object, **__: object) -> None:
        raise error

    return refuse


# the send


def test_a_send_copies_the_inputs_with_their_dates_and_the_app_s_files(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """The run never touches the study: it works on copies."""
    study = tmp_path / "study"
    (study / "mesh").mkdir(parents=True)
    (study / "mesh" / "plate.med").write_bytes(b"mesh")
    os.utime(study / "mesh" / "plate.med", (1000, 1000))
    inputs = build_file_list(study)
    sent: list[int] = []

    provider.send(attempt_of(provider, "0"), inputs, sent.append, {"case/a.json": b"{}"})

    folder = folder_of(_ref(provider))
    (copy,) = folder.rglob("plate.med")
    assert (copy.read_bytes(), copy.stat().st_mtime) == (b"mesh", 1000)
    assert (folder / "run" / "case" / "a.json").read_bytes() == b"{}"
    assert sent == [4]


def test_an_input_kept_in_memory_is_sent_as_it_was(
    provider: WindowsProvider, tmp_path: Path
) -> None:
    """A small file is held from the click on Run: a later edit changes nothing."""
    study = tmp_path / "study"
    study.mkdir()
    (study / "case.txt").write_text("before")
    listed = build_file_list(study)
    held = _hold(listed)
    (study / "case.txt").write_text("after it")

    provider.send(attempt_of(provider, "0"), held)

    (copy,) = folder_of(_ref(provider)).rglob("case.txt")
    assert copy.read_text() == "before"


def _hold(listed: FileList) -> FileList:
    """Return the files with their content, as an app does before a send that waits."""
    from composeui_hpc.runner.transport.base import HeldContent  # noqa: PLC0415

    return FileList(
        tuple(
            attrs.evolve(file, kept=HeldContent(file.path.read_bytes(), 10**9, 0o644))
            for file in listed.files
        )
    )


@pytest.mark.parametrize("change", ["edited", "removed"])
def test_an_input_changed_since_the_click_fails_the_send_and_leaves_no_folder(
    provider: WindowsProvider, tmp_path: Path, change: str
) -> None:
    """The run would compute a case that the user never saw."""
    study = tmp_path / "study"
    study.mkdir()
    case = study / "case.txt"
    case.write_text("before")
    dated = build_file_list(study).dated()
    if change == "edited":
        case.write_text("after the click")
    else:
        case.unlink()

    with pytest.raises(InputChangedError):
        provider.send(attempt_of(provider, "0"), dated)

    assert not folder_of(_ref(provider)).exists()


@pytest.mark.parametrize("name", ["con/a.txt", "a:b.txt", "end."])
def test_an_app_s_file_that_windows_can_t_write_is_refused(
    provider: WindowsProvider, name: str
) -> None:
    """On Linux, the same file goes: the message names it before anything is made."""
    with pytest.raises(ValueError, match="An app's file can't be written"):
        provider.send(attempt_of(provider, "0"), files={name: b""})


def test_a_run_folder_is_made_once(provider: WindowsProvider) -> None:
    """The caller draws a new run ID."""
    provider.send(attempt_of(provider, "0"))

    with pytest.raises(RunFolderExistsError):
        provider.send(attempt_of(provider, "0"))


def test_an_attempt_waits_for_the_end_of_the_one_before(provider: WindowsProvider) -> None:
    """Both would write the same results; canceled before its launch, or ended, it lets it go."""
    first = attempt_of(provider, "save")
    second = provider.next_attempt(first, Resources())
    provider.send(first)
    with pytest.raises(RunFolderError, match="The attempt 1 of the run goes on"):
        provider.send(second)
    assert not folder_of(RunRef("server", second.folder)).exists()
    ref = provider.launch(first)
    wait_until((folder_of(ref) / "run" / "ready").exists)
    with pytest.raises(RunFolderError, match="goes on"):
        provider.send(second)
    provider.cancel(ref)

    provider.send(second)

    # a folder that no attempt has, and one half made, are nobody's
    (folder_of(_ref(provider)).parent / "run-1.notes").mkdir()
    third = provider.next_attempt(second, Resources())
    provider.cancel(RunRef("server", second.folder))
    provider.send(third)


def test_an_attempt_removed_before_its_start_is_never_sent_again(
    provider: WindowsProvider,
) -> None:
    """A send that another window retries: the user removed the run meanwhile."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    workspace = folder_of(_ref(provider)).parent
    old = workspace / f"{NEVER_SENT}old"
    old.touch()
    os.utime(old, (1, 1))
    recent = workspace / f"{NEVER_SENT}recent"
    recent.touch()

    provider.remove(_ref(provider))

    with pytest.raises(RunFolderError, match="isn't sent again"):
        provider.send(attempt)
    marks = {f"{NEVER_SENT}run-1", recent.name}
    assert {entry.name for entry in workspace.iterdir()} == marks


def test_a_send_that_the_disk_refuses_leaves_nothing(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At each step, the message says that the folder couldn't be made."""
    attempt = attempt_of(provider, "0")
    with monkeypatch.context() as patch:
        patch.setattr(provider_module, "put", _refuse(OSError(28, "No space left on device")))
        with pytest.raises(RunFolderError, match="No space left"):
            provider.send(attempt)
    assert not folder_of(_ref(provider)).exists()

    workspace = folder_of(_ref(provider)).parent
    shutil.rmtree(workspace)
    workspace.write_text("a file in its place")
    with pytest.raises(ProviderError, match="couldn't be made"):
        provider.send(attempt)
    workspace.unlink()
    # a name that is a path too long for the system
    long = attrs.evolve(attempt, folder=attempt.folder.with_name("x" * 300))
    with pytest.raises(RunFolderError, match="couldn't be made"):
        provider.send(long)


def test_a_send_that_a_long_sleep_cut_starts_again(
    system: System, provider: WindowsProvider
) -> None:
    """The marks of the attempts removed meanwhile may have gone."""
    times = iter((OBSERVED_AT, OBSERVED_AT + timedelta(days=2)))
    slow = type(provider)(provider.machine, system, computer="laptop", clock=lambda: next(times))

    with pytest.raises(RunFolderError, match="more than a day ago"):
        slow.send(attempt_of(provider, "0"))


# the inputs from earlier runs


def _from(ref: RunRef, path: str) -> EarlierInput:
    return EarlierInput(folder=ref.folder, path=PurePosixPath(path))


def test_a_run_starts_from_the_results_of_an_earlier_one(provider: WindowsProvider) -> None:
    """They are copied on the computer, a file or a whole folder, before the command starts."""
    earlier = _ended(provider, "earlier", base="base")
    (folder_of(earlier) / "run" / "results" / "deep" / "empty").mkdir(parents=True)
    (folder_of(earlier) / "run" / "other").write_text("12")
    asked = (_from(earlier, "results"), _from(earlier, "other"))
    assert provider.check_earlier(attempt_of(provider, "0", earlier=asked).request) == 6

    ref = provider.start(attempt_of(provider, "0", earlier=asked))

    assert provider.wait(ref, poll=0.02).execution is ExecutionState.completed
    copy = folder_of(ref) / "earlier" / "earlier" / "results"
    assert (copy / "base").read_text() == "base"
    assert (copy / "deep" / "empty").is_dir()
    assert (copy.parent / "other").read_text() == "12"


def test_an_earlier_run_that_can_t_be_copied_is_refused_before_the_send(
    provider: WindowsProvider,
) -> None:
    """Each reason has its sentence, for the user to know what to do."""

    def refused(ref: RunRef, path: str = "results") -> str:
        with pytest.raises(RequestRefusedError) as refusal:
            provider.send(attempt_of(provider, "0", earlier=(_from(ref, path),)))
        return str(refusal.value)

    with pytest.raises(EarlierRunGoneError):
        refused(_ref(provider, "gone"))
    provider.send(attempt_of(provider, "save", run_id="waits"))
    assert "hasn't run" in refused(_ref(provider, "waits"))
    goes_on = provider.launch(attempt_of(provider, "save", run_id="waits"))
    assert "goes on" in refused(goes_on)
    wait_until((folder_of(goes_on) / "run" / "ready").exists)
    let_end(goes_on)
    provider.wait(goes_on, poll=0.02)
    assert "has no results" in refused(goes_on)
    (folder_of(goes_on) / "request.json").write_text("{}")
    assert "is no run of this version" in refused(goes_on)


@posix_only
def test_a_link_in_an_earlier_input_is_refused(provider: WindowsProvider, tmp_path: Path) -> None:
    """The copy would bring files from elsewhere."""
    ref = _ended(provider, "earlier", base="base")
    results = folder_of(ref) / "run" / "results"
    (results / "link").symlink_to(tmp_path)
    for path, why in (("results/link", "goes through a link"), ("results", "holds a link")):
        request = attempt_of(provider, "0", earlier=(_from(ref, path),)).request
        with pytest.raises(RequestRefusedError, match=why):
            provider.check_earlier(request)


@pytest.mark.parametrize("kept", [True, False])
def test_an_earlier_run_removed_before_the_start_ends_the_run(
    provider: WindowsProvider,
    kept: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """The run was sent, then waited for its cores meanwhile: its log says what is missing."""
    earlier = _ended(provider, "earlier", base="base")
    attempt = attempt_of(provider, "0", earlier=(_from(earlier, "results/base"),))
    provider.send(attempt)
    if not kept:
        provider.remove(earlier)

    ref = provider.launch(attempt)

    state = provider.wait(ref, poll=0.02)
    if kept:
        assert state.execution is ExecutionState.completed
    else:
        assert "no longer on the machine" in log_of(ref)
        assert state.execution is ExecutionState.failed


# the results


def test_results_come_into_the_study_and_are_recorded(
    provider: WindowsProvider, study: Path
) -> None:
    """As from a server: the same calls, the same record."""
    ref = _ended(provider, base="base", rmed="four")
    received: list[int] = []

    results = provider.results(ref)
    names = {file.name.as_posix(): file.size for file in results.files}
    assert names == {"log": names["log"], "results/base": 4, "results/rmed": 4}
    provider.retrieve(ref, results.files, study, progress=received.append)

    assert (study / "results" / "base").read_text() == "base"
    assert received[-1] == sum(names.values())
    (retrieval,) = provider.results(ref).retrieved
    assert (retrieval.computer, len(retrieval.files)) == ("laptop", 3)


def test_a_copy_of_a_run_that_goes_on_is_not_recorded(
    provider: WindowsProvider, study: Path
) -> None:
    """Its files still change: they come again at its end."""
    ref = started(provider, "save")

    provider.copy(ref, [RemoteFile(PurePosixPath("ready"), 0)], study)

    assert (study / "ready").exists()
    assert provider.results(ref).retrieved == ()


def test_a_result_that_went_fails_the_retrieval_with_its_name(
    provider: WindowsProvider, study: Path
) -> None:
    """Nothing half copied is left in the study."""
    ref = _ended(provider, base="base")

    with pytest.raises(RetrievalError, match="results/gone couldn't be copied"):
        provider.retrieve(ref, [_result("base"), _result("gone")], study)

    assert list(study.rglob("*")) == []


@posix_only
def test_a_result_through_a_link_out_of_the_run_is_refused(
    provider: WindowsProvider, study: Path
) -> None:
    """A solver can't make the app read another file of the user."""
    ref = _ended(provider, base="base")
    (study.parent / "secret").write_text("key!")
    (folder_of(ref) / "run" / "results" / "link").symlink_to(study.parent / "secret")
    assert "results/link" not in {str(file.name) for file in provider.results(ref).files}

    with pytest.raises(RetrievalError, match="leads out of the run's folder"):
        provider.retrieve(ref, [_result("link")], study)


def test_a_retrieval_partly_in_place_records_what_came(
    provider: WindowsProvider, study: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program holds one of the study's files open: the others aren't copied again."""
    ref = _ended(provider, base="base", rmed="four")

    def partly(*_: object) -> None:
        (study / "results").mkdir(parents=True, exist_ok=True)
        (study / "results" / "base").write_text("base")
        raise PartlyRetrievedError((_result("base").name,), (_result("rmed").name,), "In use.")

    monkeypatch.setattr(provider_module, "place_results", partly)
    with pytest.raises(PartlyRetrievedError):
        provider.retrieve(ref, [_result("base"), _result("rmed")], study)
    assert [retrieval.files for retrieval in provider.results(ref).retrieved] == [
        (_result("base").name,)
    ]

    monkeypatch.setattr(provider_module, "sync_files", _refuse(OSError(5, "Input/output error")))
    with pytest.raises(PartlyRetrievedError):
        provider.retrieve(ref, [_result("base"), _result("rmed")], study)
    assert len(provider.results(ref).retrieved) == 1


def test_a_damaged_retrieved_does_not_fail_the_retrieval(
    provider: WindowsProvider, study: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The files are in the study: only the record is lost, and the listing says why."""
    ref = _ended(provider, base="base")
    (folder_of(ref) / "retrieved").write_text("{")

    provider.retrieve(ref, [_result("base")], study)

    assert (study / "results" / "base").exists()
    assert "wasn't recorded" in caplog.text
    assert provider.results(ref).problem is not None


def test_results_that_can_t_be_listed_say_so(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never an empty list, which would let the app remove the run."""
    ref = _ended(provider)
    monkeypatch.setattr(provider_module, "files_of", _refuse(OSError(5, "Input/output error")))

    with pytest.raises(ProviderError, match="couldn't be listed"):
        provider.results(ref)


# who holds the run


def test_a_run_taken_over_by_another_app_is_kept_from_the_first(
    system: System, provider: WindowsProvider, study: Path
) -> None:
    """Two apps of this computer: one alone cancels, retrieves and removes a run."""
    mine = windows_provider(study.parent / "machine", system, app="mine")
    ref = _ended(mine, base="base")
    other = windows_provider(study.parent / "machine", system, app="other")

    assert other.take_over(ref).run_id == "run-1"

    assert mine.observe([ref])[ref].other_app
    with pytest.raises(RunTakenOverError) as taken:
        mine.retrieve(ref, [_result("base")], study)
    assert taken.value.other_app
    with pytest.raises(RunTakenOverError):
        mine.remove(ref)
    with pytest.raises(RunTakenOverError):
        mine.cancel(ref)
    with pytest.raises(KeptRunError):
        other.remove_failed_send(ref)
    (stored,) = provider.stored_runs().runs
    assert stored.holder == "laptop"
    other.remove(ref)


def test_a_run_of_another_computer_is_refused(provider: WindowsProvider, study: Path) -> None:
    """Its workspace came with the disk of an older computer: a takeover makes it this one's."""
    ref = _ended(provider, base="base")
    (folder_of(ref) / "holder").write_text("old-laptop\n")

    with pytest.raises(RunTakenOverError) as taken:
        provider.copy(ref, [_result("base")], study)
    assert taken.value.holder == "old-laptop"

    provider.take_over(ref)
    provider.copy(ref, [_result("base")], study)


def test_a_run_that_can_t_be_read_isn_t_taken_over(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is left as it is, for the version that made it."""
    ref = _ended(provider)
    with monkeypatch.context() as patch:
        patch.setattr(provider_module, "put", _refuse(OSError(28, "No space left on device")))
        with pytest.raises(ProviderError, match="couldn't be taken over"):
            provider.take_over(ref)
    (folder_of(ref) / "request.json").write_text("{")

    with pytest.raises(UnreadableError):
        provider.take_over(ref)

    assert not (folder_of(ref) / "taken_over").exists()


def test_a_folder_that_another_app_works_on_is_busy(provider: WindowsProvider) -> None:
    """A long retrieval of the other app: this one tries again later."""
    ref = _ended(provider)
    provider.timeout = 0.1

    with claimed(lock_of(folder_of(ref)), 1), pytest.raises(RunBusyError):
        provider.take_over(ref)


def test_a_folder_removed_while_its_lock_was_awaited_is_gone(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The app that held the lock removed it."""
    ref = _ended(provider)

    def removed(folder: Path) -> Path:
        shutil.rmtree(folder)
        return lock_of(folder)

    monkeypatch.setattr(provider_module, "lock_of", removed)

    with pytest.raises(RemoteCopyGoneError):
        provider.take_over(ref)


# the removal


def test_a_run_that_goes_on_is_not_removed(provider: WindowsProvider) -> None:
    """Nor is the folder of a send that failed, once its run was launched."""
    ref = started(provider, "save")

    with pytest.raises(ProviderError, match="cancel it first"):
        provider.remove(ref)
    with pytest.raises(KeptRunError):
        provider.remove_failed_send(ref)

    assert (folder_of(ref) / PID).exists()


def test_a_folder_that_nothing_proves_ours_is_kept(provider: WindowsProvider) -> None:
    """The user's own folder in the workspace."""
    folder = folder_of(_ref(provider, "mine"))
    folder.mkdir()

    with pytest.raises(UnreadableError, match="nothing proves"):
        provider.remove(_ref(provider, "mine"))

    assert folder.exists()


def test_read_only_results_are_removed(provider: WindowsProvider) -> None:
    """Windows refuses to remove a file or a folder that its solver made read-only."""
    ref = _ended(provider, base="base")
    (folder_of(ref) / "run" / "results" / "base").chmod(stat.S_IREAD)
    (folder_of(ref) / "run" / "results").chmod(stat.S_IREAD | stat.S_IEXEC)

    provider.remove(ref)

    assert list(folder_of(ref).parent.iterdir()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="a link needs a permission there")
def test_a_removal_leaves_what_a_link_leads_to(provider: WindowsProvider, tmp_path: Path) -> None:
    """A solver can link its results to a file of the user, even one that nobody writes."""
    mine = tmp_path / "mine"
    mine.write_text("mine")
    mine.chmod(stat.S_IREAD)
    ref = _ended(provider, base="base")
    results = folder_of(ref) / "run" / "results"
    (results / "link").symlink_to(mine)
    os.mkfifo(results / "pipe")
    assert [file.name for file in folder_module.files_of(results)] == ["base"]

    provider.remove(ref)

    assert not folder_of(ref).exists()
    assert not mine.stat().st_mode & stat.S_IWRITE


def test_a_file_open_elsewhere_keeps_the_folder_whole_and_is_named(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as a result open in a viewer: the user knows what to close, then removes the run."""
    monkeypatch.setattr(provider_module, "_REMOVE_S", 0.1)
    ref = _ended(provider, base="base", rmed="four")
    held = folder_of(ref) / "run" / "results" / "base"
    rename = Path.rename

    def refuse(self: Path, target: Path) -> Path:
        # as Windows does for an open file, and for a folder that holds one
        if self == held or self == folder_of(ref):
            raise PermissionError(13, "Access is denied")
        return rename(self, target)

    with held.open("rb"):
        if sys.platform != "win32":
            monkeypatch.setattr(Path, "rename", refuse)
        with pytest.raises(ProviderError, match=r"another program holds .*base open"):
            provider.remove(ref)
    assert (folder_of(ref) / "run" / "results" / "rmed").exists()
    monkeypatch.undo()

    # nothing is held open now: the reason of Windows, then
    monkeypatch.setattr(provider_module, "_remove_tree", _refuse(OSError(5, "I/O error")))
    with pytest.raises(ProviderError, match="I/O error"):
        provider.remove(ref)


def test_a_removal_cut_in_the_middle_says_so_and_ends_later(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run has left the list: a second removal takes the rest."""
    ref = _ended(provider)
    calls: list[Path] = []

    def cut(folder: Path) -> None:
        calls.append(folder)
        if len(calls) == 2:
            raise OSError(5, "I/O error")

    monkeypatch.setattr(provider_module, "_remove_tree", cut)
    with pytest.raises(ProviderError, match="couldn't be removed whole"):
        provider.remove(ref)

    assert provider.stored_runs().runs == ()
    rest = folder_of(ref).with_name(".removing-run-1")
    assert rest.exists()
    monkeypatch.setattr(provider_module, "_remove_tree", _refuse(OSError(5, "I/O error")))
    with pytest.raises(ProviderError, match="couldn't be removed whole"):
        provider.remove(ref)
    monkeypatch.undo()
    provider.timeout = 0.05
    with claimed(lock_of(folder_of(ref)), 1), pytest.raises(RunBusyError):
        provider.remove(ref)  # another app removes it now
    provider.remove(ref)
    assert not rest.exists()


def test_an_attempt_removed_is_marked_before_its_folder_goes(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app killed in between leaves the mark: no other app sends the attempt again."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    rename, marks = Path.rename, list[list[Path]]()

    def renamed(self: Path, target: Path) -> Path:
        marks.append(list(self.parent.glob(f"{NEVER_SENT}*")))
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", renamed)
    provider.remove(_ref(provider))

    assert len(marks[0]) == 1


def test_a_copy_that_windows_refuses_is_no_change_of_the_input(
    provider: WindowsProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows says "not found" for a path too long: the input is still there."""
    study = tmp_path / "study"
    study.mkdir()
    (study / "input").write_text("input")

    monkeypatch.setattr(provider_module, "copy_file", _refuse(FileNotFoundError(2, "No such file")))
    with pytest.raises(ProviderError, match="couldn't be copied to"):
        provider.send(attempt_of(provider, "0"), build_file_list(study))


def test_a_full_disk_still_keeps_the_mark_of_an_attempt_removed(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file of the folder takes its name: this needs no space."""
    attempt = attempt_of(provider, "0")
    provider.send(attempt)
    touch, calls = Path.touch, list[Path]()

    def full(self: Path) -> None:
        calls.append(self)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        touch(self)

    monkeypatch.setattr(Path, "touch", full)
    provider.remove(_ref(provider))
    monkeypatch.undo()

    with pytest.raises(RunFolderError, match="isn't sent again"):
        provider.send(attempt)


# the workspace


def test_the_workspace_lists_its_runs_and_the_folders_that_can_t_be_read(
    provider: WindowsProvider,
) -> None:
    """The Machines screen shows both, with their sizes."""
    ref = _ended(provider, base="base")
    (folder_of(_ref(provider, "mine"))).mkdir()
    (folder_of(_ref(provider, "mine")) / "big").write_bytes(b"x" * 5000)
    (folder_of(_ref(provider, "mine")).parent / "note.txt").write_text("1234")

    stored = provider.stored_runs()
    (run,), (folder,) = stored.runs, stored.unreadable
    assert (run.ref, run.computer, run.holder) == (ref, "laptop", "laptop")
    assert run.state is not None
    assert run.state.execution is ExecutionState.completed
    assert folder.ref == _ref(provider, "mine")

    sizes = provider.stored_sizes()
    by_name = {size.ref.folder.name: size.size for size in sizes.folders}
    assert by_name["mine"] == 5000
    assert sizes.total == sum(by_name.values()) + 4
    assert sizes.complete
    assert not provider.stored_sizes(timeout=-1).complete


def test_a_workspace_not_made_yet_holds_no_run(provider: WindowsProvider) -> None:
    """Before the first run of an app."""
    folder_of(_ref(provider)).parent.rmdir()

    assert provider.stored_runs().runs == ()
    assert provider.stored_sizes().total == 0
    assert provider.kept_inputs() == ()
    provider.remove_kept_inputs()  # this computer keeps none
    provider.reach()


def test_a_workspace_that_can_t_be_listed_says_so(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never an empty list: the user would think that the runs are gone."""
    monkeypatch.setattr(Path, "iterdir", _refuse(PermissionError(13, "Access is denied")))

    with pytest.raises(ProviderError, match="couldn't be listed"):
        provider.stored_runs()


def test_the_size_of_a_folder_that_goes_meanwhile_is_left_out(
    provider: WindowsProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal by another app, or a file that can't be read."""
    ref = _ended(provider)
    with monkeypatch.context() as patch:
        patch.setattr(provider_module, "files_of", _refuse(OSError(5, "I/O error")))
        assert not provider.stored_sizes().complete

    def gone(folder: Path) -> list[Path]:
        shutil.rmtree(folder)
        return [folder / "gone"]

    monkeypatch.setattr(provider_module, "files_of", gone)
    sizes = provider.stored_sizes()
    assert sizes.complete
    assert not folder_of(ref).exists()


# the files


def test_a_file_held_open_is_tried_again_for_a_moment() -> None:
    """An antivirus reads each new file: a write that it holds back isn't lost."""
    calls: list[int] = []

    def once() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied")
        return "read"

    assert folder_module.patiently(once) == "read"
    with pytest.raises(PermissionError):
        folder_module.patiently(_refuse(PermissionError(13, "Access is denied")), 0)


def test_a_write_refused_leaves_the_file_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """And nothing beside it, which a later listing would take for a result."""
    path = tmp_path / "state"
    folder_module.put(path, "sent\n")
    monkeypatch.setattr(os, "fsync", _refuse(OSError(28, "No space left on device")))

    with pytest.raises(OSError, match="No space"):
        folder_module.put(path, "running\n")

    assert [(file.name, file.read_text()) for file in tmp_path.iterdir()] == [("state", "sent\n")]


def test_a_lock_file_that_its_holder_removes_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows refuses a file about to go, for a moment."""
    calls: list[Path] = []

    def refused(path: Path) -> Optional[FileClaim]:
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError(13, "Access is denied")
        return try_claim(path)

    monkeypatch.setattr(folder_module, "try_claim", refused)
    with claimed(tmp_path / "lock", 5):
        pass
    monkeypatch.setattr(folder_module, "try_claim", _refuse(PermissionError(13, "Denied")))
    with pytest.raises(PermissionError), claimed(tmp_path / "lock", 0):
        pass
