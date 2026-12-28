"""The provider of a SLURM cluster: ``run.sh`` is submitted on its login node.

Nothing is installed on the cluster. The run folder is on a file system that the compute nodes
share. ``slurm_remote.py`` runs on the login node: it submits, reads and cancels the runs. The state
that it reads is decided here (ROADMAP §9).
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, ClassVar, Optional

import attrs
from typing_extensions import override

from composeui_hpc.runner.bookings import EXIT_NOT_STARTED, StartedAlreadyError
from composeui_hpc.runner.model import ExecutionState, RunRef, RunState, Slurm
from composeui_hpc.runner.providers.base import (
    LOG_GONE,
    ObservedRun,
    ProviderError,
    RequestRefusedError,
)
from composeui_hpc.runner.providers.plain import (
    CANCEL_HELD,
    OTHER_APP,
    RunFolderProvider,
    is_other_app,
    run_locked,
)
from composeui_hpc.runner.providers.shared import (
    EXIT_KILLED,
    GONE_REASON,
    check_request,
    environment_of,
    failure_reason,
)
from composeui_hpc.runner.runfolder import (
    CANNOT_START_SIZE,
    LIVES,
    FolderState,
    RequestFile,
    slurm_script,
)
from composeui_hpc.runner.slurm import REMOTE, remote_command
from composeui_hpc.runner.slurm_remote import EXIT_STARTED, OTHER_KIND, TERMINATED
from composeui_hpc.runner.transport.errors import decode_output

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime
    from typing import Callable

    from typing_extensions import TypeAlias

    from composeui_hpc.runner.model import Attempt, RunRequest

if TYPE_CHECKING:
    _Ended: TypeAlias = Callable[[ExecutionState, Optional[str]], RunState]
    """Makes the state of a run with its exit code, from its execution state and its reason."""

_LOGGER = logging.getLogger(__name__)

_SBATCH_S = 60  # sbatch waits for a controller that is busy
_QUERIES_S = 60  # squeue, then sacct
# once the job got KILL, SLURM frees its nodes: an epilog can take long
_AFTER_KILL_S = 60
_SHOWN_EVERY_S = 30  # how often a stream of the log asks squeue whether its run goes on

# $1: the run folder; $2: the grace; $3: the wait after it; $4: this computer; $5: its app, or
# nothing; $6: slurm_remote.py.
_CANCEL = OTHER_APP + f"d=$1\n{CANCEL_HELD}" + 'exec python3 -c "$6" cancel "$1" "$2" "$3"\n'

# As the plain provider's: the log whole after the end. Before, tail follows it until run.sh has
# written exit_code, or until squeue no longer shows the job. A compute node writes the log, which
# comes late here: tail goes on for 2 s after the end. Without a claim by a job, the run has not
# started.
# $1: the run folder; $2: the first byte to send, from 1; $3: slurm_remote.py.
_FOLLOW = (
    LIVES
    + f"""d=$1; from=$2; script=$3
[ -d "$d" ] || exit {LOG_GONE}
whole() {{
  [ -e "$d/run/log" ] || {{ [ -d "$d" ] || exit {LOG_GONE}; exit 0; }}
  exec tail -c "+$from" -- "$d/run/log"
}}
goes_on() {{
  [ -d "$d" ] && [ ! -e "$d/exit_code" ] || return 1
  [ "$1" -eq 0 ] || return 0
  python3 -c "$script" shown "$d" >/dev/null 2>&1; [ "$?" -ne 0 ]
}}
case $(cat "$d/claim" 2>/dev/null) in job*) ;; *) whole;; esac
goes_on 0 || whole
until [ -e "$d/run/log" ]; do goes_on 1 || whole; sleep 0.2; done
{{
  i=1
  while goes_on $((i % {_SHOWN_EVERY_S})) && chpc_lives "$$"; do sleep 1; i=$((i + 1)); done
  sleep 2
}} </dev/null >/dev/null 2>&1 &
watch=$!
tail -c "+$from" -F --pid="$watch" -- "$d/run/log" &
follow=$!
trap 'kill "$watch" "$follow" 2>/dev/null; exit 143' TERM INT HUP
wait "$follow"
code=$?
kill "$watch" 2>/dev/null
exit "$code"
"""
)

#: why SLURM keeps a run in its queue, for its most common reasons; the others show as they are
_REASONS = {
    "Priority": "Other runs of the cluster come first.",
    "Resources": "The run waits for free cores or memory.",
    "Dependency": "The run waits for another SLURM job.",
    "BeginTime": "The run waits for its start time.",
    "PartitionDown": "The partition is stopped.",
    "PartitionInactive": "The partition is stopped.",
    "PartitionTimeLimit": (
        "The time limit, with the 5 min that ComposeUI HPC adds, is above the partition's: "
        "the run doesn't start until it is changed."
    ),
    "PartitionNodeLimit": "The partition hasn't the nodes that the run asks for.",
    "ReqNodeNotAvail": "The nodes that the run needs aren't available.",
}


class SlurmProvider(RunFolderProvider):
    """Runs on a SLURM cluster, whose login node ``transport`` reaches.

    ``sbatch`` submits ``run.sh``, and SLURM's queue decides when it starts: such a run is
    ``pending``, and its ``reason`` says why. The files of the run folder are read, sent and
    retrieved as on a plain machine. The settings are those of ``PlainProvider``, without
    ``windows``: a cluster is never this computer.
    """

    over_script: ClassVar[str] = REMOTE

    @property
    def cluster(self) -> Slurm:
        """The machine's SLURM settings. Raise ``RequestRefusedError`` for another kind."""
        kind = self.machine.kind
        if isinstance(kind, Slurm):
            return kind
        msg = f"{self.machine.name} isn't a SLURM machine: make its provider with provider_for."
        raise RequestRefusedError(msg)

    @override
    def check(self, request: RunRequest) -> None:
        """Refuse a request for another machine, an unknown environment, or allowed cores.

        SLURM itself refuses the others when the run is submitted, such as past a quota.
        """
        check_request(self.machine, request)

    @override
    def cores(self) -> int:
        """Return the most cores that a node of the machine's partition has.

        Raise ``ProviderError`` when ``sinfo`` can't say.
        """
        completed = self.transport.run(
            remote_command("cores", self.cluster.partition or ""), timeout=self.timeout
        )
        text = decode_output(completed.stdout).strip()
        if completed.returncode != 0 or not text.isdigit():
            msg = (
                f"The cores of {self.machine.name} couldn't be counted: "
                f"{decode_output(completed.stderr)}"
            )
            raise ProviderError(msg)
        return int(text)

    @override
    def free_cores(self) -> None:
        """Return ``None``: SLURM's queue books the cores."""

    @override
    def script(self, attempt: Attempt) -> str:
        """Return the ``run.sh`` that ``send`` writes and ``sbatch`` submits, with its options.

        Raise ``RequestRefusedError`` or ``UnsupportedResourcesError`` as ``check`` does.
        """
        self.check(attempt.request)
        return slurm_script(
            RequestFile(attempt=attempt, computer=self.computer),
            environment_of(self.machine, attempt.request.environment),
            self.machine.tmpdir,
            self.cluster,
        )

    @override
    def launch(self, attempt: Attempt) -> RunRef:
        """Submit the run with ``sbatch``, under the run folder's lock.

        Raise ``ProviderError`` when SLURM refuses the run, with its words, or is older than
        17.11.1: the run waits, and can be launched again. Raise it too when SLURM gives no answer:
        the run may be in the queue, and ``states`` looks for it. Raise ``BookingError`` for a run
        that was launched already, ``RunBusyError`` when the lock isn't free within ``timeout``, and
        ``RemoteCopyGoneError`` when the folder is gone.
        """
        ref = RunRef(machine=self.machine.name, folder=attempt.folder)
        completed = run_locked(
            self,
            ref,
            remote_command("launch", str(ref.folder), str(_SBATCH_S), str(CANNOT_START_SIZE)),
            timeout=2 * self.timeout + _SBATCH_S + _QUERIES_S,
        )
        said = decode_output(completed.stderr).strip()
        if completed.returncode == EXIT_STARTED:
            raise StartedAlreadyError(said)
        if completed.returncode == EXIT_NOT_STARTED:
            msg = f"The run in {ref.folder} didn't start: {said}"
            raise ProviderError(msg)
        if completed.returncode != 0:
            msg = f"The run in {ref.folder} couldn't be submitted: {said}"
            raise ProviderError(msg)
        return ref

    @override
    def observe(self, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]:
        """Return the state of each run, read from its folder and from SLURM in one command.

        A run that SLURM can't say anything of for now is left out: its last known state stays.
        Raise ``ProviderError`` when ``squeue`` fails or gives no answer.
        """
        observed_at = self._clock()
        completed = self.transport.run(
            remote_command("states", *(str(ref.folder) for ref in refs)),
            timeout=self.timeout + _QUERIES_S,
        )
        lines = completed.stdout.decode(errors="replace").split("\n")[:-1]
        if completed.returncode != 0 or len(lines) != len(refs):
            msg = f"The states of the runs couldn't be read: {decode_output(completed.stderr)}"
            raise ProviderError(msg)
        runs: dict[RunRef, ObservedRun] = {}
        for ref, line in zip(refs, lines):
            found = json.loads(line)
            if found is None:
                gone = RunState(ExecutionState.unknown, observed_at, reason=GONE_REASON)
                runs[ref] = ObservedRun(gone)
                continue
            files = _Found(**found)
            state = _state(files, observed_at)
            if state is None:
                _LOGGER.warning("Skipped the state of the run in %s: %r", ref.folder, line)
                continue
            holder = files.holder or None
            runs[ref] = ObservedRun(
                state, holder, is_other_app(self, holder, files.taken_over or "")
            )
        return runs

    @override
    def cancel(self, ref: RunRef) -> None:
        """Stop the run: ``TERM`` to its command, then ``KILL`` to its SLURM job after the grace.

        A run that waits in SLURM's queue leaves it, and its command never starts. It returns once
        SLURM no longer has the job. A run that has ended, or whose folder is gone, stays as it is.
        A run that is ``unknown`` becomes ``canceled``. Raise ``RunTakenOverError`` when another
        computer, or another app of this one, took the run over, and ``ProviderError`` when SLURM
        gives no answer: cancel it again.
        """
        grace, after = f"{self.cancel_grace:g}", str(_AFTER_KILL_S)
        arguments = (str(ref.folder), grace, after, self.computer, self.app or "", REMOTE)
        self._cancel(
            ref,
            ["sh", "-c", _CANCEL, "sh", *arguments],
            timeout=self.timeout + self.cancel_grace + _AFTER_KILL_S + _QUERIES_S,
        )

    @override
    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]:
        """Return the argv that streams the run's log from byte ``offset`` until the run ends."""
        if offset < 0:
            msg = f"A log offset counts bytes from 0, not {offset}"
            raise ValueError(msg)
        return self.transport.stream(
            ["sh", "-c", _FOLLOW, "sh", str(ref.folder), str(offset + 1), REMOTE]
        )

    @override
    def _make_workspace(self, request: RunRequest) -> None:
        """Make the workspace if it is missing: SLURM knows the cores, not the login node."""
        workspace = self.machine.workspace
        self._run_or_fail(
            'umask 077; mkdir -p -- "$1"', workspace, f"The workspace {workspace} couldn't be made"
        )


@attrs.frozen
class _Found:
    """What ``slurm_remote.py`` says of a run folder: the text of its files, then SLURM's words.

    ``job`` is the state of the job that ``squeue`` shows, and ``slurm_end`` that of the one that
    has ended. ``late``: a file that a compute node wrote would be here by now. ``full``: why the
    folder didn't take the check's claim.
    """

    slurm: Optional[str]
    state: Optional[str]
    exit_code: Optional[str]
    claim: Optional[str]
    holder: Optional[str]
    taken_over: Optional[str]
    slurm_end: Optional[str]
    why: Optional[str]
    asked: bool
    launched: bool
    job: Optional[str]
    reason: Optional[str]
    accounting: str
    late: bool
    full: Optional[str]


# a return per case, as in the spec
def _state(found: _Found, at: datetime) -> Optional[RunState]:  # noqa: PLR0911
    """Return the state that the files of a run and SLURM say, or ``None`` when they can't yet."""
    if found.slurm is None and found.state is not None:
        return RunState(ExecutionState.unknown, at, found.state, OTHER_KIND)
    if found.exit_code is not None:
        return _ended(found, at)
    claimed = (found.claim or "").split()
    if claimed[:1] == ["cancel"]:
        return RunState(ExecutionState.canceled, at, found.state)
    if claimed[:1] == ["settled"]:
        execution, reason = _slurm_end(claimed[-1])
        if execution is ExecutionState.completed:
            # its command never started
            execution, reason = ExecutionState.failed, "Its SLURM job ended before the command."
        return RunState(execution, at, claimed[-1], reason)
    if found.full is not None:
        reason = (
            "The SLURM job of the run ended before the command, and the run folder takes no new "
            f"file: is the disk full? {found.full}"
        )
        return RunState(ExecutionState.unknown, at, found.slurm_end, reason)
    if not found.launched:
        return _before_launch(found, at)
    if found.job is not None:
        return _in_queue(found, at)
    if found.claim is None:
        return _not_found(found, at)
    return _gone_from_queue(found, at)


def _before_launch(found: _Found, at: datetime) -> RunState:
    if found.asked:
        return RunState(ExecutionState.canceled, at, found.state)
    if found.state == FolderState.sent.value:
        # SLURM refused it, or no app has submitted it yet
        waits = ExecutionState.waiting_for_cores
        return RunState(waits, at, found.state, found.why or None)
    return RunState(ExecutionState.submitting, at, found.state)


def _in_queue(found: _Found, at: datetime) -> RunState:
    """Return the state of a run whose job ``squeue`` shows."""
    if found.claim is None and found.job == "PENDING":
        why = found.reason or ""
        known = _REASONS.get(why)
        if known is not None:
            why = f"{known} (SLURM: {why})"
        elif why in {"", "None"}:
            why = ""
        else:
            why = f"SLURM: {why}"
        return RunState(ExecutionState.pending, at, found.job, why or None)
    return RunState(ExecutionState.running, at, found.job)


def _not_found(found: _Found, at: datetime) -> Optional[RunState]:
    """Return the state of a run that was submitted, and that neither SLURM nor a job knows."""
    if found.accounting == "silent":
        return None
    if not found.late:
        return RunState(ExecutionState.submitting, at, found.state)
    return RunState(
        ExecutionState.unknown,
        at,
        found.state,
        "SLURM gave no answer when the run was submitted, and doesn't show it. Cancel the run, "
        "then retry it.",
    )


def _gone_from_queue(found: _Found, at: datetime) -> Optional[RunState]:
    """Return the state of a run whose job has ended, without an ``exit_code``."""
    if not found.late:
        # a compute node wrote it, and it isn't here yet
        return RunState(ExecutionState.running, at, found.slurm_end)
    if found.slurm_end is not None:
        # before the cancel: one that comes after this end was read doesn't change it
        execution, reason = _slurm_end(found.slurm_end)
        code = 0 if execution is ExecutionState.completed else None
        return RunState(execution, at, found.slurm_end, reason, code)
    if found.asked:
        return RunState(ExecutionState.canceled, at, found.state)
    if found.accounting == "silent":
        return None
    why = (
        "the cluster keeps no accounts of its jobs"
        if found.accounting == "disabled"
        else "its accounts don't show the job"
    )
    reason = f"The run left SLURM's queue without its exit code, and {why}. Cancel it to end it."
    return RunState(ExecutionState.unknown, at, found.state, reason)


def _ended(found: _Found, at: datetime) -> Optional[RunState]:
    """Return the state of a run that has its ``exit_code``: the code, then what ended it."""
    code_text, _, cause = (found.exit_code or "").partition(" ")
    if not code_text.isdigit():
        return None
    code = int(code_text)

    # SLURM's word is read or not, as the check comes: it shows only where it decides
    by_slurm = cause == "slurm" or (cause == "-" and code in {EXIT_KILLED, TERMINATED})
    native = found.slurm_end if by_slurm and found.slurm_end is not None else found.state

    def ended(execution: ExecutionState, reason: Optional[str]) -> RunState:
        return RunState(execution, at, native, reason, code)

    if cause == "limit":
        return ended(ExecutionState.timeout, "The run reached its time limit.")
    if cause == "cancel":
        done = ExecutionState.completed if code == 0 else ExecutionState.canceled
        return ended(done, None)
    if not by_slurm:
        return _by_code(ended, code)
    return _ended_by_slurm(found, at, ended, code)


def _ended_by_slurm(  # noqa: PLR0911 (as _state)
    found: _Found, at: datetime, ended: _Ended, code: int
) -> Optional[RunState]:
    """Return the state of a run that SLURM ended, or that something killed: SLURM knows why."""
    end = found.slurm_end
    if end is not None:
        execution, reason = _slurm_end(end)
        if code == 0 and execution is not ExecutionState.timeout:
            return ended(ExecutionState.completed, None)
        if end in {"COMPLETED", "FAILED"}:  # SLURM knows no more than the code
            return _by_code(ended, code)
        return ended(execution, reason)
    if found.accounting == "disabled" and found.job is None:
        told = code == TERMINATED or (code != 0 and (found.exit_code or "").endswith(" slurm"))
        if found.asked and told:
            # a cancel ends a suspended job with a plain scancel, whose TERM looks like SLURM's own
            return ended(ExecutionState.canceled, None)
        return _by_code(ended, code)
    if found.accounting == "silent":
        return None
    if found.late:
        reason = "SLURM ended the run, and its accounts don't show why. Cancel it to end it."
        return RunState(ExecutionState.unknown, at, found.state, reason)
    return RunState(ExecutionState.running, at, found.job)


def _by_code(ended: _Ended, code: int) -> RunState:
    """Return the state of a run that ended by itself with ``code``."""
    if code == 0:
        return ended(ExecutionState.completed, None)
    return ended(ExecutionState.failed, failure_reason(code))


def _slurm_end(word: str) -> tuple[ExecutionState, Optional[str]]:  # noqa: PLR0911 (as many words)
    """Return the state that SLURM's word for an ended job means, and why the run ended."""
    if word == "COMPLETED":
        return ExecutionState.completed, None
    if word == "CANCELLED":
        return ExecutionState.canceled, "The run was canceled in SLURM."
    if word in {"TIMEOUT", "DEADLINE"}:
        return ExecutionState.timeout, "SLURM ended the run at its own time limit."
    if word == "OUT_OF_MEMORY":
        return ExecutionState.out_of_memory, "The run went past its memory limit."
    if word in {"NODE_FAIL", "BOOT_FAIL"}:
        return ExecutionState.machine_stopped, "The node of the run stopped."
    if word in {"PREEMPTED", "REVOKED"}:
        return ExecutionState.failed, "SLURM stopped the run to give its nodes to another one."
    return ExecutionState.failed, f"SLURM says that the run ended: {word}. See slurm.log."
