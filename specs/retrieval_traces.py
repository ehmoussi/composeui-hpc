"""Record how the real `RunJobs` retrieves an ended run, as traces of `Retrieval.tla`.

Each trace starts with a run that has just ended, on a machine that is this computer, in a `HOME`
of its own. Two studies, `first` and `second`, are the input folders that it can have. After each
step, the recorder reads the run's folder, the two studies and the records, and writes them with
the spec's variable names. `two_apps_traces.py` has the second app of the computer.

The same steps run on the real `PlainProvider`, then on the real `WindowsProvider` and its watcher,
with the fake calls of Windows of `tests/windows/fake.py`. One trace is Windows' alone: a file that
another program holds open can't be replaced, and keeps the run's folder.

See `records_traces.py`, which has the apps, and `check_specs.py`, which reads the traces.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import threading
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Optional
from unittest import mock

import attrs
from bookings_traces import DEADLINE_S, UNTIL_END, own_home, wait_until
from composeui.core.jobs import JobCanceledError
from records_traces import Computer, transfer_name

from composeui_hpc.app import checks as checks_module
from composeui_hpc.app.records import read_before
from composeui_hpc.runner.model import (
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider, ProviderError, RequestRefusedError
from composeui_hpc.runner.transfers import PartlyRetrievedError
from composeui_hpc.runner.windows import provider as windows_module
from composeui_hpc.runner.windows.provider import WindowsProvider
from tests.windows.fake import FakeSystem

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator, Sequence

    from composeui_hpc.app import RetrievalChoice

STUDIES = ("first", "second")
#: the transfer states of a retrieval that goes on, or that has not begun
_GOING_ON = ("sent", "retrieving")


class RetrievalTrace:
    """An ended run, the apps of the computer that can retrieve it, and its trace."""

    def __init__(
        self,
        home: Path,
        apps: Sequence[str],
        files: Sequence[str],
        system: Optional[FakeSystem] = None,
    ) -> None:
        """Open `apps`, whose run writes `files`; `system`: on this fake Windows."""
        self.system = system
        #: the class of the provider, whose commands a trace holds or refuses
        self.kind = PlainProvider if system is None else WindowsProvider
        self.home, self.names, self.files = home, tuple(apps), tuple(files)
        self.workspace = home / "workspace"
        self.workspace.mkdir()
        for study in STUDIES:
            (home / study).mkdir()
        # a run's folder stays on the machine, until a trace lets it go
        self.machine = Machine(
            name="machine",
            kind=Local(),
            workspace=PurePosixPath(self.workspace),
            tmpdir=PurePosixPath(home),
            environments=(Environment(name="any", path=PurePosixPath("/usr")),),
            remove_after_retrieval=False,
        )
        self.apps = {name: self._open(name) for name in apps}
        #: another session of the first app: the same records, other jobs
        self.session = self._open(apps[0])
        self.run_id = ""
        self.lines: list[dict[str, Any]] = []
        self._holder = {"computer": "laptop", "app": "every"}
        self._retrieved: list[str] = []

    def _open(self, app: str) -> Computer:
        return Computer("laptop", self.home, lambda: self.machine, app)

    @property
    def app(self) -> Computer:
        """Return the app that starts the run."""
        return self.apps[self.names[0]]

    @property
    def folder(self) -> Path:
        """Return the run's folder on the machine."""
        return self.workspace / self.run_id

    def run(self) -> None:
        """Run the command to its end, which no app has read yet."""
        # a line in the log too: a run whose files are all empty never waits for a choice
        writes = "; echo 1" + "".join(f"; echo 1 > {name}" for name in self.files if name != "log")
        request = RunRequest(
            machine="machine",
            environment="any",
            command=Command("sh", ("-c", UNTIL_END + writes)),
            input_folder=LocalPath(str(self.home / STUDIES[0])),
        )
        self.app.done(self.app.jobs.run(request))
        (self.run_id,) = self.app.study
        (self.folder / "end").touch()
        self.app.provider.wait(self.app.records.get(self.run_id).ref, poll=0.05, timeout=DEADLINE_S)
        self.log()

    def results(self, study: str) -> Path:
        """Return the folder of the run's results in the study."""
        return self.home / study / "results" / self.run_id

    def _record(self, app: Computer) -> dict[str, Any]:
        try:
            record = app.records.get(self.run_id)
        except KeyError:
            unknown = {"transfer": "none", "folder": STUDIES[0]}
            return {**unknown, "choice": [], "was": False, "before": []}
        folder = Path(record.run.request.input_folder).name
        transfer = transfer_name(record)
        before = read_before(app.records, record.attempt) if transfer == "retrieving" else None
        return {
            "transfer": transfer,
            "folder": folder,
            "choice": _spec_choice(record.choice),
            "was": before is not None,
            "before": _spec_choice(None if before is None else before.choice),
        }

    def _read_folder(self) -> bool:
        """Read who holds the run, and what was retrieved; return whether the folder is there."""
        if self.run_id and self.folder.exists():
            holder = (self.folder / "holder").read_text().strip()
            taken = self.folder / "taken_over"
            taker = taken.read_text().rpartition("/")[2] if taken.exists() else ""
            named = [name for name, app in self.apps.items() if app.provider.app == taker]
            self._holder = {"computer": holder, "app": named[0] if named else "every"}
            retrieved = self.folder / "retrieved"
            if retrieved.exists():
                retrievals = json.loads(retrieved.read_text())["retrievals"]
                self._retrieved = sorted({file for each in retrievals for file in each["files"]})
            return True
        return False

    def log(self) -> None:
        """Write the machine, the studies and the records as they are now, a line of the trace."""
        there = self._read_folder()
        here = {
            study: [name for name in self.files if (self.results(study) / name).is_file()]
            for study in STUDIES
        }
        state = {
            "there": there,
            "holder": self._holder,
            "retrieved": {"laptop": self._retrieved},
            "here": {"laptop": here},
            "record": {name: self._record(app) for name, app in self.apps.items()},
        }
        self.lines.append({"state": state})

    @contextlib.contextmanager
    def steps(self) -> Generator[None, None, None]:
        """Write a line before and after each command of a retrieval on the machine."""
        with contextlib.ExitStack() as stack:
            for name in ("results", "retrieve", "remove"):
                stack.enter_context(mock.patch.object(self.kind, name, self._logged(name)))
            yield

    def _logged(self, name: str) -> Callable[..., Any]:
        command = getattr(self.kind, name)

        def logged(*args: Any, **options: Any) -> Any:  # noqa: ANN401 (any command)
            self.log()
            try:
                result = command(*args, **options)
            except PartlyRetrievedError:
                raise  # no line: the spec records it before the machine's `retrieved`, as it says
            except BaseException:
                self.log()
                raise
            self.log()
            return result

        return logged

    def end(self, app: Optional[Computer] = None) -> None:
        """Wait until the retrieval of `app` has ended, with the removal that follows it."""
        app = app or self.app
        app.main_view.jobs.wait(
            DEADLINE_S, until=lambda: self._record(app)["transfer"] not in _GOING_ON
        )
        app.main_view.jobs.wait(DEADLINE_S)
        self.log()

    def check(self) -> None:
        """Read the end of the run in the first app, whose session then retrieves it."""
        self.app.checks.check(self.app.records)
        self.end()

    def choose(self, files: Sequence[str], app: Optional[Computer] = None) -> None:
        """Retrieve the files that the user chose."""
        app = app or self.app
        record = app.records.get(self.run_id)
        listed = {str(file.name): file for file in app.provider.results(record.ref).files}
        app.done(app.jobs.retrieve(record.attempt, [listed[file] for file in files]))
        self.end(app)

    def take_over(self, study: str, app: Optional[Computer] = None) -> None:
        """Take the run over into `study`, from the Machines screen, and retrieve it."""
        app = app or self.app
        (stored,) = app.provider.stored_runs().runs
        app.done(app.jobs.take_over(stored, self.home / study))
        self.end(app)

    def relocate(self, study: str) -> None:
        """Give the run the input folder `study`."""
        self.app.jobs.relocate(self.run_id, self.home / study)
        self.log()

    def delete(self, study: str) -> None:
        """Delete the run's results in `study`, as the user does."""
        shutil.rmtree(self.results(study))
        self.log()

    def expect(self, transfer: str, app: Optional[Computer] = None) -> None:
        """Check the run's transfer state, as the spec names it: a spec allows other ends too."""
        found = self._record(app or self.app)["transfer"]
        if found != transfer or (transfer == "cleared") == self.folder.exists():
            msg = f"the run is {found}, not {transfer}, or its folder doesn't agree"
            raise RuntimeError(msg)

    def set_machine(self, **settings: Any) -> None:  # noqa: ANN401 (the machine's fields)
        """Change the machine's settings, as the Machines screen does."""
        self.machine = attrs.evolve(self.machine, **settings)

    def stop(self) -> None:
        """Close the apps, and end what a failed trace left."""
        with contextlib.ExitStack() as stack:  # each is done, also when one before fails
            stack.callback(self._kill)
            for app in (*self.apps.values(), self.session):
                stack.callback(app.close)

    def _kill(self) -> None:
        if self.system is not None:
            for watcher in self.system.watchers.values():
                watcher.killed.set()
                wait_until(watcher.ended)
            return
        for pid in self.workspace.glob("*/pid"):
            subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


def _spec_choice(choice: Optional[RetrievalChoice]) -> list[dict[str, Any]]:
    """Return what the user chose with the spec's names, or nothing."""
    if choice is None:
        return []
    # the results folder of a study, as `results` gives it
    into = [] if choice.into is None else [Path(choice.into).parents[1].name]
    return [{"files": [str(name) for name in choice.files], "into": into}]


def refused(click: Callable[[], object]) -> None:
    """Check that the app refuses a click: the spec would allow one that comes later."""
    try:
        click()
    except RequestRefusedError:
        return
    msg = "the app accepted a click during the retrieval of another session"
    raise RuntimeError(msg)


def _retrieved_and_removed(trace: RetrievalTrace) -> None:
    """Retrieve the run at its end, then remove its folder."""
    trace.set_machine(remove_after_retrieval=True)
    trace.check()
    trace.expect("cleared")


def _deleted_then_taken_over(trace: RetrievalTrace) -> None:
    """Delete the results, then take the run over into the other study: they come there."""
    trace.check()
    trace.expect("retrieved")
    trace.set_machine(remove_after_retrieval=True)
    trace.delete("first")
    trace.take_over("second")
    trace.expect("cleared")


def _chosen_across_two_folders(trace: RetrievalTrace) -> None:
    """Retrieve the log, give the run the other study, then the rest: the folder waits for it."""
    trace.set_machine(remove_after_retrieval=True, retrieve_choose_mb=0)
    trace.check()
    trace.choose(["log"])
    trace.expect("retrieved")
    trace.relocate("second")
    trace.choose(["result.json"])
    trace.expect("retrieved")
    trace.choose(["log"])
    trace.expect("cleared")


def _refused_to_the_other_session(trace: RetrievalTrace) -> None:
    """Retrieve the run while another session wants its folder: it waits until the end."""
    trace.set_machine(remove_after_retrieval=True, retrieve_choose_mb=0)
    trace.check()
    (stored,) = trace.session.provider.stored_runs().runs
    entered, release = threading.Event(), threading.Event()
    retrieve: Callable[..., None] = trace.kind.retrieve

    def held(*args: Any, **options: Any) -> None:  # noqa: ANN401 (retrieve's own)
        entered.set()
        if not release.wait(DEADLINE_S):
            msg = "the held retrieval was never released"
            raise TimeoutError(msg)
        retrieve(*args, **options)

    record = trace.app.records.get(trace.run_id)
    files = trace.app.provider.results(record.ref).files
    second = trace.home / "second"
    with mock.patch.object(trace.kind, "retrieve", held):
        job = trace.app.jobs.retrieve(record.attempt, files)
        try:
            if not entered.wait(DEADLINE_S):
                msg = "the retrieval never began"
                raise TimeoutError(msg)
            refused(lambda: trace.session.jobs.relocate(trace.run_id, second))
            refused(lambda: trace.session.jobs.take_over(stored, second))
            trace.log()
        finally:
            release.set()
        trace.app.done(job)
    trace.end()
    trace.expect("cleared")


def _cut_into_another_folder(trace: RetrievalTrace) -> None:
    """Stop the app as the files come into a folder that the user chose: they come there later."""
    trace.set_machine(remove_after_retrieval=True, retrieve_choose_mb=0)
    trace.check()
    record = trace.app.records.get(trace.run_id)
    files = trace.app.provider.results(record.ref).files
    into = trace.results("second").parent  # the run has its own folder there
    into.mkdir()

    entered, release = threading.Event(), threading.Event()

    def cut(*_args: Any, **_options: Any) -> None:  # noqa: ANN401 (retrieve's own)
        entered.set()
        if not release.wait(DEADLINE_S):
            msg = "the held retrieval was never released"
            raise TimeoutError(msg)
        raise JobCanceledError

    with mock.patch.object(trace.kind, "retrieve", cut):
        job = trace.app.jobs.retrieve(record.attempt, files, into)
        try:
            if job is None or not entered.wait(DEADLINE_S):
                msg = "the retrieval never began"
                raise TimeoutError(msg)
        finally:
            release.set()
        trace.app.outcome(job)
        trace.expect("retrieving")
    trace.app.jobs.follow([trace.run_id])  # as Open does
    trace.end()
    trace.expect("cleared")
    if trace.results("first").exists():
        msg = "the files came into the study, not into the folder that the user chose"
        raise RuntimeError(msg)


def _nothing_more_comes(trace: RetrievalTrace) -> None:
    """Retrieve a file again when the machine refuses: the run stays retrieved, as it was."""
    trace.set_machine(retrieve_choose_mb=0)
    trace.check()
    trace.choose(["log"])
    trace.expect("retrieved")
    with mock.patch.object(trace.kind, "retrieve", side_effect=ProviderError("no answer")):
        trace.choose(["result.json"])
    trace.expect("retrieved")


def _come_but_not_noted(trace: RetrievalTrace) -> None:
    """Retrieve a file again when the machine can't note it: the run keeps that choice."""
    trace.set_machine(retrieve_choose_mb=0)
    trace.check()
    trace.choose(["log"])
    # no connection to lose on Windows: this computer's disk refuses the files
    error = ProviderError("no answer") if trace.system is None else OSError("no space")
    with mock.patch.object(trace.kind, "_record", side_effect=error):
        trace.choose(["result.json"])
    trace.expect("retrieved")


def _open_in_another_program(trace: RetrievalTrace) -> None:
    """Hold a file of the study open, then one of the run's folder, as Windows' users can."""
    trace.set_machine(remove_after_retrieval=True)
    replace, rename = Path.replace, Path.rename
    held = [trace.results("first") / "result.json"]

    def replaces(self: Path, target: Path) -> Path:
        if target in held:
            raise PermissionError(13, "Access is denied")
        return replace(self, target)

    def renames(self: Path, target: Path) -> Path:
        if self in held:
            raise PermissionError(13, "Access is denied")
        return rename(self, target)

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(Path, "replace", replaces))
        stack.enter_context(mock.patch.object(Path, "rename", renames))
        stack.enter_context(mock.patch.object(windows_module, "_REMOVE_S", 0.1))
        trace.check()
        trace.expect("partly_retrieved")
        held[:] = [trace.folder]
        trace.choose(["result.json"])
    trace.expect("retrieved")


@contextlib.contextmanager
def fake_windows() -> Iterator[FakeSystem]:
    """Make the apps run on a fake Windows, as `provider_for` does on a real one."""
    system = FakeSystem()

    def provider_for(machine: Machine, **options: Any) -> WindowsProvider:  # noqa: ANN401 (its own)
        return WindowsProvider(machine, system, **options)

    with mock.patch.object(checks_module, "provider_for", provider_for):
        yield system


def write_retrievals(
    folder: Path,
    lives: Sequence[Callable[[RetrievalTrace], None]],
    *,
    apps: Sequence[str] = ("one",),
    files: Sequence[str] = ("log", "result.json"),
    windows: bool = False,
) -> list[Path]:
    """Write in `folder` the trace of each of `lives`, and return their files."""
    written = []
    for life in lives:
        name = ("windows_" if windows else "") + life.__name__.strip("_")
        system = fake_windows() if windows else contextlib.nullcontext()
        with own_home(folder / name) as home, system as fake:
            trace = RetrievalTrace(home, apps, files, fake)
            try:
                trace.run()
                with trace.steps():
                    life(trace)
            finally:
                trace.stop()
        file = folder / f"{name}.jsonl"
        file.write_text("".join(json.dumps(line) + "\n" for line in trace.lines), "utf-8")
        written.append(file)
    return written


def record(folder: Path) -> list[Path]:
    """Write each trace of one app in `folder`, and return their files."""
    lives = (
        _retrieved_and_removed,
        _deleted_then_taken_over,
        _chosen_across_two_folders,
        _refused_to_the_other_session,
        _cut_into_another_folder,
        _nothing_more_comes,
        _come_but_not_noted,
    )
    return [
        *write_retrievals(folder, lives),
        *write_retrievals(folder, (*lives, _open_in_another_program), windows=True),
    ]
