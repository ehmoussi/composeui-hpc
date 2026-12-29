"""What a provider is: the protocol that starts, follows and cancels runs on a machine."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol

import attrs

from composeui_hpc.runner.model import Attempt, RunRef, RunState
from composeui_hpc.runner.runfolder import Retrieval
from composeui_hpc.runner.serialization import UnreadableError
from composeui_hpc.runner.transfers import RemoteFile

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path, PurePosixPath

    from composeui_hpc.runner.bookings import CoreCount
    from composeui_hpc.runner.inputs import KeptStudy
    from composeui_hpc.runner.model import Machine, Resources, RunRequest
    from composeui_hpc.runner.transfers import FileList


LOG_GONE = 77
"""The exit code of ``follow_log``'s command when the run folder no longer exists.

No more log comes: the folder was removed, such as after its retrieval.
"""

SIZES_TIMEOUT_S = 300
"""How long ``stored_sizes`` waits: ``du`` reads each file of the workspace, and can be slow."""


@attrs.frozen
class StoredRun:
    """A run folder found in a machine's workspace, read from its files.

    ``attempt`` and ``computer``, the computer that started the run, come from
    ``request.json``; ``holder`` is the computer that holds the run now. ``state`` is ``None``
    when it couldn't be read. ``problem`` says why the ``retrieved`` file couldn't be read.
    ``other_app``: another app of this computer, the holder, took the run over from this one.
    """

    ref: RunRef
    attempt: Attempt
    computer: str
    holder: Optional[str] = None
    state: Optional[RunState] = None
    retrieved: tuple[Retrieval, ...] = ()
    problem: Optional[UnreadableError] = None
    other_app: bool = False


@attrs.frozen
class ObservedRun:
    """What one read of a run folder says: the run's ``state``, and the computer that holds it.

    ``holder`` is ``None`` when no computer does, or when the folder is gone. ``other_app``:
    another app of this computer, the holder, took the run over from this one.
    """

    state: RunState
    holder: Optional[str] = None
    other_app: bool = False


@attrs.frozen
class UnreadableFolder:
    """A folder of a machine's workspace whose ``request.json`` can't be read, left alone.

    ``problem`` says why: a ``NewerFormatError`` for a run started by a newer version, an
    ``UnreadableError`` for a folder that ComposeUI HPC didn't make or whose creation was cut.
    Its state isn't read.
    """

    ref: RunRef
    problem: UnreadableError
    holder: Optional[str] = None
    retrieved: tuple[Retrieval, ...] = ()


@attrs.frozen
class StoredRuns:
    """The folders of a machine's workspace: the runs read, and the folders that can't be."""

    runs: tuple[StoredRun, ...] = ()
    unreadable: tuple[UnreadableFolder, ...] = ()


@attrs.frozen
class FolderSize:
    """The disk space that a folder of a machine's workspace uses, in bytes."""

    ref: RunRef
    size: int


@attrs.frozen
class StoredSizes:
    """The disk space that a machine's workspace uses, in bytes, and that of each folder.

    ``total`` counts all that the workspace holds, also the folders that aren't runs and what
    a removal left. When a part can't be read, ``complete`` is false: ``total`` counts what
    could be read, and ``folders`` leaves out each folder not read whole. ``kept_inputs`` is the
    part of ``total`` that the inputs kept for the next runs take: ``remove_kept_inputs`` frees it.
    """

    total: int = 0
    folders: tuple[FolderSize, ...] = ()
    complete: bool = True
    kept_inputs: int = 0


@attrs.frozen
class RunResults:
    """The results of a run on its machine: the files of its working folder, read now.

    ``holder`` is the computer that holds the run, and ``retrieved`` each retrieval of its
    results, by any computer. ``problem`` says why the ``retrieved`` file couldn't be read.
    ``other_app``: another app of this computer, the holder, took the run over from this one.
    """

    files: tuple[RemoteFile, ...]
    holder: Optional[str] = None
    retrieved: tuple[Retrieval, ...] = ()
    problem: Optional[UnreadableError] = None
    other_app: bool = False

    def retrieved_by(self, computer: str) -> frozenset[PurePosixPath]:
        """Return the names of the files that ``computer`` retrieved."""
        return frozenset(
            name
            for retrieval in self.retrieved
            if retrieval.computer == computer
            for name in retrieval.files
        )


class RequestRefusedError(ValueError):
    """A request that the machine can't run as it is, such as with an unknown environment."""


class ProviderError(Exception):
    """A provider's command on the machine failed: the run's execution state is unchanged."""


class RunTakenOverError(ProviderError):
    """Another computer, or another app of this one, holds the run: it took the run over.

    Only that computer, or that app, retrieves, cancels or removes the run.
    """

    def __init__(self, ref: RunRef, holder: str, *, other_app: bool = False) -> None:
        """Keep where the run is, and the computer that holds it: ``""`` for none.

        ``other_app``: the computer is this one, and another of its apps holds the run.
        """
        super().__init__(
            f"Another app on this computer holds the run in {ref.folder}: it took the run over. "
            "Take the run over to retrieve or cancel it in this app."
            if other_app
            else f"The computer {holder} holds the run in {ref.folder}: it took the run over. "
            "Take the run over to retrieve or cancel it here."
            if holder
            else f"No computer holds the run in {ref.folder}. "
            "Take the run over to retrieve it here."
        )
        self.ref = ref
        self.holder = holder
        self.other_app = other_app


class KeptRunError(ProviderError):
    """The folder of a send that didn't end well is kept: its run was launched or taken over.

    The app layer tells it apart from the other errors of ``remove_failed_send``.
    """


class RunBusyError(ProviderError):
    """Another app retrieves the run or takes it over now: try again once it has ended."""

    def __init__(self, ref: RunRef) -> None:
        """Keep where the run is."""
        super().__init__(
            f"Another app retrieves the run in {ref.folder}, or takes it over, now. "
            "Try again once it has ended."
        )
        self.ref = ref


class RemoteCopyGoneError(ProviderError):
    """The run folder no longer exists: it was removed, perhaps after a retrieval elsewhere."""

    def __init__(self, ref: RunRef) -> None:
        """Keep where the run was."""
        super().__init__(
            f"The remote copy no longer exists (perhaps retrieved from another computer): "
            f"{ref.folder}"
        )
        self.ref = ref


class EarlierRunGoneError(RemoteCopyGoneError):
    """An earlier run that a request takes files from is no longer on the machine."""

    def __init__(self, ref: RunRef) -> None:
        """Keep where the earlier run was."""
        ProviderError.__init__(
            self,
            f"The earlier run {ref.folder.name} is no longer on the machine: send its files "
            "as inputs instead.",
        )
        self.ref = ref


class WaitingForCoresError(Exception):
    """The run is sent, and its cores aren't free: it waits, and its app tries again later."""

    def __init__(self, ref: RunRef, free: tuple[int, ...]) -> None:
        """Keep where the run is, and the machine's cores that were free, allowed to it or not."""
        super().__init__(
            f"The run in {ref.folder} waits for its cores: {len(free)} of the machine's are free."
        )
        self.ref = ref
        self.free = free


class Provider(Protocol):
    """Starts, follows and cancels runs on a machine.

    Each call blocks, and each command it runs has a timeout: call it from a worker thread,
    never from the main thread of an app. A transport error, such as a lost connection, is
    raised as it is: it never changes a run's execution state.
    """

    @property
    def machine(self) -> Machine:
        """The machine that the runs are on."""
        ...

    @property
    def computer(self) -> str:
        """The name of this computer in the run folders."""
        ...

    def reach(self, *, timeout: Optional[float] = None) -> None:
        """Raise a transport error if the machine doesn't answer.

        It waits for ``timeout`` seconds at most, the provider's own by default.
        """
        ...

    def cores(self) -> int:
        """Return the number of the machine's cores that runs may use.

        Raise ``ProviderError`` when they can't be read.
        """
        ...

    def free_cores(self) -> Optional[CoreCount]:
        """Return the machine's cores that runs may use, and those that no run of the user holds.

        ``None`` on a SLURM cluster, which books the cores itself: its queue decides when a run
        starts. It books nothing. Raise ``BookingError`` when the bookings can't be read.
        """
        ...

    def check(self, request: RunRequest) -> None:
        """Raise ``RequestRefusedError`` or ``UnsupportedResourcesError`` if ``request`` can't run.

        It reads the machine's settings only, and runs nothing on the machine.
        """
        ...

    def new_attempt(self, request: RunRequest) -> Attempt:
        """Return the first attempt of a new run of ``request``: a new run ID, and its folder."""
        ...

    def next_attempt(self, previous: Attempt, resources: Resources) -> Attempt:
        """Return the attempt after ``previous``, with ``resources``, in a folder of its own.

        Nothing is made on the machine.
        """
        ...

    def check_earlier(self, request: RunRequest) -> int:
        """Check that the machine can copy the request's inputs from earlier runs; return bytes.

        Raise ``EarlierRunGoneError`` for an earlier run folder that is gone, and
        ``RequestRefusedError`` with the reason for the others.
        """
        ...

    def start(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        files: Optional[Mapping[str, bytes]] = None,
    ) -> RunRef:
        """Send ``inputs`` and the app's ``files``, and start ``attempt``, detached.

        It calls ``send``, then ``launch``. Return where to find the run. ``progress`` gets the
        bytes of the inputs sent so far, with those that the machine had. Raise
        ``WaitingForCoresError`` when the run is sent and its cores aren't free.
        """
        ...

    def send(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        files: Optional[Mapping[str, bytes]] = None,
    ) -> None:
        """Make the run's folder on the machine and send ``inputs``, without launching the run.

        ``files`` are the app's files, by their path in the run's working folder, written there
        with the folder. A send that fails removes the run folder it made, if the machine still
        answers and no other computer or app took the run over. Once it returns, the run is sent,
        and waits for ``launch``.
        """
        ...

    def script(self, attempt: Attempt) -> str:
        """Return the script that ``send`` writes to start ``attempt``, such as ``run.sh``.

        Nothing runs on the machine. Raise as ``check`` does.
        """
        ...

    def launch(self, attempt: Attempt) -> RunRef:
        """Start a run that is sent, detached from this process. Call it again for a waiting run.

        Raise ``WaitingForCoresError`` when its cores still aren't free.
        """
        ...

    def states(self, refs: Sequence[RunRef]) -> dict[RunRef, RunState]:
        """Return the execution state of each run, read in one command.

        A run whose state can't be read is left out: its last known state stays.
        """
        ...

    def observe(self, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        """Return the state of each run as ``states`` does, with the computer that holds it."""
        ...

    def wait(self, ref: RunRef, *, poll: float = 1, timeout: Optional[float] = None) -> RunState:
        """Return the run's state once it has ended, or ``unknown``, reading it every ``poll`` s.

        Raise ``TimeoutError`` after ``timeout`` seconds; the run goes on.
        """
        ...

    def cancel(self, ref: RunRef) -> None:
        """Stop the run, and return once it has ended. A run that has ended stays as it is.

        Raise ``RunTakenOverError`` when another computer or app holds the run: it goes on.
        """
        ...

    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        """Return the argv that streams the run's log from byte ``offset`` until the run ends.

        ``offset`` counts bytes already received, not lines or characters: a stream that
        stopped starts again where it stopped. The command ends with 0 once it has sent the log,
        and at once for a run that has not started: only the run's state tells the end. It ends
        with ``LOG_GONE`` once the run folder no longer exists.
        """
        ...

    def take_over(self, ref: RunRef) -> Attempt:
        """Make this computer hold the run, and return its attempt, read from the machine.

        Only the computer that holds a run retrieves it. Raise ``RunBusyError`` while another
        app retrieves it, ``RemoteCopyGoneError`` when its folder is gone, and
        ``UnreadableError`` (``NewerFormatError`` for a newer version) when its
        ``request.json`` can't be read: the run is then left as it is.
        """
        ...

    def retrieve(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Retrieve ``files`` of the run into ``destination``, if this computer holds the run.

        Raise ``RunTakenOverError`` when another computer or app holds it, ``RunBusyError`` while
        another app retrieves it, and ``RemoteCopyGoneError`` when its folder is gone: nothing
        is then written into ``destination``. The run folder records the files as retrieved once
        they are on this computer's disk: raise ``OSError`` when it refuses.
        """
        ...

    def results(self, ref: RunRef) -> RunResults:
        """Return the files that the run wrote in its working folder, with their sizes.

        It reads, in the same command, the computer that holds the run and what was retrieved.
        Raise ``RemoteCopyGoneError`` when the run folder is gone.
        """
        ...

    def copy(
        self,
        ref: RunRef,
        files: Sequence[RemoteFile],
        destination: Path,
        *,
        progress: Optional[Callable[[int], None]] = None,
    ) -> None:
        """Copy ``files`` of a run that goes on into ``destination``, if this computer holds it.

        The copy shows the files as they are now: a file that the run writes meanwhile can
        come incomplete. ``retrieved`` doesn't record it. It raises as ``retrieve`` does.
        """
        ...

    def remove(self, ref: RunRef) -> None:
        """Remove the run folder from the machine, if this computer holds the run.

        Raise ``RunTakenOverError`` when another computer or app holds it, ``ProviderError`` when
        the run goes on, and ``UnreadableError`` for a folder that nothing proves the companion
        made: the folder is then kept. A folder gone already stays so.
        """
        ...

    def remove_failed_send(self, ref: RunRef) -> None:
        """Remove the folder that a send that didn't end well left, if its run is still its own.

        Raise ``KeptRunError``, the ``ProviderError`` of
        ``composeui_hpc.runner.providers.base``, for a run that was launched or taken over, and
        the errors of ``remove``: the folder is then kept.
        """
        ...

    def stored_runs(self) -> StoredRuns:
        """Return the run folders of the machine's workspace, with their states.

        A folder whose ``request.json`` can't be read is in ``unreadable``, with its
        ``problem``. Each list is sorted by name. A workspace that doesn't exist yet holds no
        runs.
        """
        ...

    def stored_sizes(self, *, timeout: float = SIZES_TIMEOUT_S) -> StoredSizes:
        """Return the disk space that the machine's workspace uses, and that of each folder.

        It reads every file's size, which can take long on a large workspace: call it apart
        from ``stored_runs``. It waits for ``timeout`` seconds at most. A workspace that doesn't
        exist yet uses none.
        """
        ...

    def kept_inputs(self) -> tuple[KeptStudy, ...]:
        """Return the studies whose inputs the machine keeps, the last used first.

        A study is the input folder of its runs, on their computer. Raise ``ProviderError`` when
        the machine can't list them. This computer keeps none.
        """
        ...

    def remove_kept_inputs(self, studies: Optional[Iterable[KeptStudy]] = None) -> None:
        """Remove the inputs that the machine keeps for the next runs, which send them again.

        ``studies`` are those of ``kept_inputs`` to remove: an input that another study shares
        stays for that one. Without ``studies``, all the inputs go. It can be called at any
        moment: each run has its own copy, and a send that no longer finds an input sends it. Raise
        ``ProviderError`` when they can't be removed. This computer keeps none.
        """
        ...
