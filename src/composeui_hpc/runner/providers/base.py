"""What a provider is: the protocol that starts, follows and cancels runs on a machine."""

from __future__ import annotations

from typing import TYPE_CHECKING, Optional, Protocol

import attrs

from composeui_hpc.runner.model import Attempt, RunRef, RunState
from composeui_hpc.runner.runfolder import Retrieval
from composeui_hpc.runner.serialization import UnreadableError

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from composeui_hpc.runner.model import RunRequest
    from composeui_hpc.runner.transfers import FileList


@attrs.frozen
class StoredRun:
    """A run folder found in a machine's workspace, read from its files.

    ``attempt`` and ``computer``, the computer that started the run, come from
    ``request.json``; ``holder`` is the computer that holds the run now. ``state`` is ``None``
    when it couldn't be read. ``problem`` says why a file of the folder couldn't be read: a
    ``NewerFormatError`` for a run started by a newer version, which is left alone.
    """

    ref: RunRef
    attempt: Optional[Attempt] = None
    computer: Optional[str] = None
    holder: Optional[str] = None
    state: Optional[RunState] = None
    retrieved: tuple[Retrieval, ...] = ()
    problem: Optional[UnreadableError] = None


class RequestRefusedError(ValueError):
    """A request that the machine can't run as it is, such as with an unknown environment."""


class ProviderError(Exception):
    """A provider's command on the machine failed: the run's execution state is unchanged."""


class WaitingForCoresError(Exception):
    """The run is sent, and its cores aren't free: it waits, and its app tries again later."""

    def __init__(self, ref: RunRef, free: int) -> None:
        """Keep where the run is, and how many cores were free."""
        super().__init__(f"The run in {ref.folder} waits for its cores: {free} are free.")
        self.ref = ref
        self.free = free


class Provider(Protocol):
    """Starts, follows and cancels runs on a machine, through its transport.

    Each call blocks, and each command it runs has a timeout: call it from a worker thread,
    never from the main thread of an app. A transport error, such as a lost connection, is
    raised as it is: it never changes a run's execution state.
    """

    def check(self, request: RunRequest) -> None:
        """Raise ``RequestRefusedError`` or ``UnsupportedResourcesError`` if ``request`` can't run.

        It reads the machine's settings only, and runs nothing on the machine.
        """
        ...

    def new_attempt(self, request: RunRequest) -> Attempt:
        """Return the first attempt of a new run of ``request``: a new run ID, and its folder."""
        ...

    def start(
        self,
        attempt: Attempt,
        inputs: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
    ) -> RunRef:
        """Send ``inputs`` and start ``attempt``, detached from this process.

        Return where to find the run. ``progress`` gets the bytes of the inputs sent so far.
        Raise ``WaitingForCoresError`` when the run is sent and its cores aren't free.
        """
        ...

    def launch(self, attempt: Attempt) -> RunRef:
        """Start a run that is sent: ``start`` sends, then launches. Call it for a waiting run.

        Raise ``WaitingForCoresError`` when its cores still aren't free.
        """
        ...

    def states(self, refs: Sequence[RunRef]) -> dict[RunRef, RunState]:
        """Return the execution state of each run, read in one command.

        A run whose state can't be read is left out: its last known state stays.
        """
        ...

    def wait(self, ref: RunRef, *, poll: float = 1, timeout: Optional[float] = None) -> RunState:
        """Return the run's state once it has ended, or ``unknown``, reading it every ``poll`` s.

        Raise ``TimeoutError`` after ``timeout`` seconds; the run goes on.
        """
        ...

    def cancel(self, ref: RunRef) -> None:
        """Stop the run, and return once it has ended. A run that has ended stays as it is."""
        ...

    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        """Return the argv that streams the run's log from byte ``offset`` until the run ends.

        ``offset`` counts bytes already received, not lines or characters: a stream that
        stopped starts again where it stopped.
        """
        ...

    def stored_runs(self) -> tuple[StoredRun, ...]:
        """Return the run folders of the machine's workspace, sorted by name, with their states.

        A folder whose files can't be read is listed too, with its ``problem``. A workspace
        that doesn't exist yet holds no runs.
        """
        ...
