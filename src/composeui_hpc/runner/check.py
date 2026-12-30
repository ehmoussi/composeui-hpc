"""Test connection: check a machine step by step, and say what to fix (ROADMAP §8).

The checks run in order and stop at the first failure. Each one gives a ``CheckResult`` as it
ends, so that a view shows the steps one at a time.
"""

from __future__ import annotations

import enum
import functools
import json
import re
import shlex
import shutil
import sys
from typing import TYPE_CHECKING, Any, Optional, Protocol, TextIO, Union

import attrs
from typing_extensions import assert_never

from composeui_hpc.runner.cores import CoreListError, format_cores, parse_cores
from composeui_hpc.runner.hooks import HelpLine, Message
from composeui_hpc.runner.login import forget_login
from composeui_hpc.runner.machines import MachinesError, transport_for
from composeui_hpc.runner.model import ALL_CORES, SSH, WSL, Local, Machine, Slurm
from composeui_hpc.runner.providers.shared import machine_cores
from composeui_hpc.runner.runfolder import MEMORY_PROBE, NO_MEMORY_LIMIT
from composeui_hpc.runner.slurm import cluster_options, remote_command
from composeui_hpc.runner.slurm_remote import OLDEST
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    ConnectionFailedError,
    SSHErrorKind,
    SSHTransport,
    Transport,
    TransportError,
)
from composeui_hpc.runner.transport.errors import decode_output
from composeui_hpc.runner.windows.check import WindowsCommands
from composeui_hpc.runner.windows.system import this_system

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Sequence
    from pathlib import PurePosixPath

    from typing_extensions import TypeAlias

    from composeui_hpc.runner.hooks import CheckHooks, ExtraCheck
    from composeui_hpc.runner.model import Environment
    from composeui_hpc.runner.transport import Completed

TOOLS = (
    "tar",
    "taskset",
    "timeout",
    "setsid",
    "nohup",
    "flock",
    "tail",
    "pgrep",
    "pkill",
    "python3",
)
"""The tools that a plain machine needs: the run folder, the caps, the cancel, the bookings."""

_SLURM_TOOLS = ("tar", "setsid", "flock", "tail", "pkill", "timeout", "python3")
"""The tools that a cluster needs, beside SLURM's: it books the cores and caps the runs."""

_OUTPUT_LIMIT = 4000  # the characters of a command's output kept in a result
_EXIT_NO_FOLDER = 97  # the environment script's code when the environment's folder is missing
_KB_PER_GB = 1024 * 1024


class CheckStep(enum.Enum):
    """A step of Test connection, in the order they run.

    An app's check of an environment (``extra``) runs with that environment's step.
    """

    ssh_client = "ssh_client"
    login = "login"
    system = "system"
    scheduler = "scheduler"
    cores = "cores"
    workspace = "workspace"
    tmpdir = "tmpdir"
    environment = "environment"
    extra = "extra"
    memory_cap = "memory_cap"
    ready = "ready"


@attrs.frozen
class CheckSucceeded:
    """A step that passed, with its message: a text, which a view can translate.

    ``subject`` names the environment or the app's check of the step. ``found`` is what the
    step found: an environment's version, when its app gives a version probe; and for a machine
    without a core list, the cores that the account may use, as a core list such as ``0-5``.
    """

    step: CheckStep
    message: Message
    subject: Optional[str] = None
    found: Optional[str] = None


@attrs.frozen
class CheckWarning:
    """A step that passed with a warning: the checks go on, and ``help`` says what to fix.

    ``output`` is the output of the command that gave the warning, for a reader who wants the
    details.
    """

    step: CheckStep
    message: Message
    help: tuple[HelpLine, ...] = ()
    subject: Optional[str] = None
    output: str = ""


@attrs.frozen
class CheckFailed:
    """A step that failed: the checks stop there, and ``help`` says what to do.

    ``subject`` names the environment or the app's check of the step. ``output`` is the output
    of the command that failed, cut to its last 4000 characters.
    """

    step: CheckStep
    message: Message
    help: tuple[HelpLine, ...] = ()
    subject: Optional[str] = None
    output: str = ""


CheckResult = Union[CheckSucceeded, CheckWarning, CheckFailed]
"""The end of one step of Test connection: a success, a warning or a failure."""


class _Stop(Exception):  # noqa: N818 (a signal between the steps, not an error)
    def __init__(self, result: CheckFailed) -> None:
        super().__init__(result.message)
        self.result = result


# One line per fact, key=value. $1: the workspace; $2: the tmpdir; then the tools. tail is tried
# with the options that the run needs, not by vendor: GNU's and uutils' have them, BusyBox's
# doesn't. tail follows a process that has ended: it ends at once. python3 runs the bookings and
# watch.py. The cores
# allowed are those that the booking reads (sched_getaffinity): a container or a cgroup can
# give the account fewer than are online. taskset's text is translated: some languages have no
# ": " before the list.
_PROBE = r"""ws=$1; tmp=$2; shift 2
echo "os=$(uname -s 2>/dev/null)"
missing=
for t do command -v "$t" >/dev/null 2>&1 || missing="$missing $t"; done
echo "missing=${missing# }"
sleep 0 & gone=$!; wait "$gone"
tail -c +1 -F --pid="$gone" -- /dev/null >/dev/null 2>&1 && echo follow_tail=1
python3 -I -S -c 'import sys; sys.exit(sys.version_info < (3, 6))' >/dev/null 2>&1 && echo python=1
echo "online=$(cat /sys/devices/system/cpu/online 2>/dev/null)"
echo "allowed=$(LC_ALL=C taskset -cp "$$" 2>/dev/null | sed 's/.*: //')"
umask 077
folder() {
  f=
  if error=$(mkdir -p -- "$2" 2>&1) && f=$(mktemp "$2/.chpc-check.XXXXXX" 2>&1); then
    rm -f -- "$f"; echo "$1_writable=1"
  else
    echo "$1_writable=0"; echo "$1_error=$(printf '%s %s' "$error" "$f" | tr '\n' ' ')"
  fi
  echo "$1_free_kb=$(df -Pk -- "$2" 2>/dev/null | awk 'NR == 2 { print $4 }')"
  echo "$1_mode=$(stat -c %a -- "$2" 2>/dev/null)"
}
folder workspace "$ws"
folder tmpdir "$tmp"
"""

# with the properties of a run's cap, as run.sh tries them: a systemd may refuse one. The script
# to run, MEMORY_PROBE, follows
_MEMORY_CAP = [
    "systemd-run",
    "--user",
    "--scope",
    "--quiet",
    "-p",
    "MemoryMax=1G",
    "-p",
    "MemorySwapMax=0",
    "--",
    "sh",
    "-c",
]
# a cgroup in the machine's memory cgroup, its limits, and a process moved in, as run.sh does
_MEMORY_CGROUP = r"""if [ ! -e "$1/cgroup.procs" ]; then
  echo "$1 is not a cgroup: it has no cgroup.procs."
  exit 1
fi
d="$1/chpc-check-$$"
mkdir "$d" || exit 1
r=0
{ echo 1M > "$d/memory.max" && echo 0 > "$d/memory.swap.max" \
  && echo 1 > "$d/memory.oom.group" && sh -c 'echo $$ > "$1/cgroup.procs"' sh "$d"; } || r=1
rmdir "$d"
exit $r
"""


class _Commands(Protocol):
    """How the checks run their commands on the machine."""

    def run(
        self, command: Sequence[str], environment: Optional[Environment], no_folder: int
    ) -> Completed:
        """Run ``command``, after the setup of ``environment`` and with its ``bin`` on ``PATH``.

        An empty command checks the environment alone. The code is ``no_folder`` when the
        environment's folder is missing.
        """
        ...

    def make_folder(self, environment: Environment) -> str:
        """Return the command that makes the environment's folder, for a terminal."""
        ...


@attrs.frozen
class _ShellCommands:
    """The commands of a Linux machine: its ``sh`` runs them, through a transport."""

    transport: Transport
    timeout: float

    def run(
        self, command: Sequence[str], environment: Optional[Environment], no_folder: int
    ) -> Completed:
        if environment is not None:
            command = _in_environment(environment, command, no_folder)
        return self.transport.run(command, timeout=self.timeout)

    def make_folder(self, environment: Environment) -> str:
        return f"mkdir -p {shlex.quote(environment.path.as_posix())}"


@attrs.frozen
class _Checked:
    """The machine that the steps check, and this computer's system, for the help."""

    machine: Machine
    commands: _Commands
    windows: bool


def check_machine(
    machine: Machine,
    transport: Optional[Transport] = None,
    hooks: Optional[CheckHooks] = None,
    *,
    timeout: float = 60,
    windows: bool = sys.platform == "win32",
) -> Iterator[CheckResult]:
    """Check ``machine``, and give each step's result as it ends.

    The steps stop at the first failure; a warning doesn't stop them. The last result is
    ``ready`` when every step passed. ``transport`` reaches the machine: without it,
    ``transport_for`` makes it, and raises ``MachinesError`` here for a machine that this version
    can't reach. ``hooks`` gives the app's version probe and its own checks: a check of an
    environment runs with that environment, before its probe fails. Hooks whose ``caps_memory``
    is ``False`` skip the ``memory_cap`` step.
    ``windows`` says that this computer runs Windows: it chooses the help, and the local machine
    is then checked without a transport, even a given one. ``timeout`` bounds each command.
    """
    if windows and isinstance(machine.kind, Local):
        here = WindowsCommands(machine, this_system(), timeout)
        return _steps(_Checked(machine, here, windows), _windows_facts(machine, here), hooks)
    if transport is None:
        transport = transport_for(machine, windows=windows)
    checked = _Checked(machine, _ShellCommands(transport, timeout), windows)
    return _steps(checked, _linux_facts(checked, transport, timeout), hooks)


def _steps(
    checked: _Checked,
    first: Generator[CheckResult, None, dict[str, str]],
    hooks: Optional[CheckHooks],
) -> Iterator[CheckResult]:
    """Run ``first``, the steps that read the machine's facts, then the others."""
    machine = checked.machine
    try:
        facts = yield from first
        count: Optional[int] = None
        if isinstance(machine.kind, Slurm):
            yield from _check_slurm(checked, machine.kind)
        else:
            cores = _cores(machine, facts)
            yield _check_cores(machine, cores)
            count = len(cores if machine.kind.cores is ALL_CORES else machine.kind.cores)
        yield _check_folder(machine, facts, CheckStep.workspace, machine.workspace.as_posix())
        if not isinstance(machine.kind, Slurm):
            # that of a cluster is on its nodes: run.sh makes it there
            yield _check_folder(machine, facts, CheckStep.tmpdir, machine.tmpdir.as_posix())
        versions: list[tuple[str, Optional[str]]] = []
        checks = list(hooks.extra_checks(machine)) if hooks is not None else []
        for environment in machine.environments:
            # the app's checks of an environment come with it: they say what is missing
            # better than a version probe that fails
            own = [check for check in checks if check.environment == environment.name]
            checks = [check for check in checks if check.environment != environment.name]
            result = _check_environment(checked, environment, hooks, own)
            versions.append((environment.name, result.found))
            yield result
            for check in own:
                yield _check_extra(checked, check)
        for check in checks:
            yield _check_extra(checked, check)
        caps = not isinstance(machine.kind, Slurm) and (hooks is None or hooks.caps_memory)
        if caps:
            yield _check_memory_cap(checked)
    except _Stop as stop:
        yield stop.result
        return
    found = [f"{name} — {version}" if version else name for name, version in versions]
    yield CheckSucceeded(CheckStep.ready, _ready(count, ", ".join(found)))


def _ready(cores: Optional[int], environments: str) -> Message:
    """Return the last message. A cluster has no count of cores: SLURM books them."""
    if cores is None:
        if environments:
            return Message("ready: {environments}", environments=environments)
        return Message("ready")
    if environments:
        return Message(
            "ready: {cores} cores, {environments}", cores=cores, environments=environments
        )
    return Message("ready: {cores} cores", cores=cores)


def found_versions(results: Iterable[CheckResult]) -> dict[str, str]:
    """Return the version of each environment that ``results`` found, by the environment's name.

    An environment without a version, such as one whose app gives no version probe, isn't
    there.
    """
    return {
        result.subject: result.found
        for result in results
        if isinstance(result, CheckSucceeded)
        and result.step is CheckStep.environment
        and result.subject is not None
        and result.found is not None
    }


def found_cores(results: Iterable[CheckResult]) -> Optional[tuple[int, ...]]:
    """Return the cores that the account may use, as ``results`` found them, or ``None``.

    Only a machine without a core list has them, once its ``cores`` step passed.
    """
    for result in results:
        if (
            isinstance(result, CheckSucceeded)
            and result.step is CheckStep.cores
            and result.found is not None
        ):
            return parse_cores(result.found)
    return None


def run_check_command(
    machines: Iterable[Machine], name: str, hooks: Optional[CheckHooks] = None
) -> int:
    """Check the machine ``name`` of ``machines`` from a terminal, and return the exit code.

    For the command line of an app: it prints each step of ``check_machine`` as it ends, with
    the help and the output of a problem. The code is 0 for a machine that is ready, with
    warnings or not, and 1 when a step failed. It is 2 when the test can't start: no machine has
    this name, or this version can't reach it. The reason then goes to the error output.
    """
    known = {machine.name: machine for machine in machines}
    machine = known.get(name)
    if machine is None:
        names = ", ".join(known) or "none"
        _print(f"No machine is named {name!r}. The machines: {names}.", sys.stderr)
        return 2
    try:
        results = check_machine(machine, hooks=hooks)
    except MachinesError as error:
        _print(str(error), sys.stderr)
        return 2
    failed = False
    for result in results:
        _print(_report(result), sys.stdout)
        failed = isinstance(result, CheckFailed)
    return 1 if failed else 0


def _report(result: CheckResult) -> str:
    """Return the lines that tell ``result`` in a terminal, each one after the first indented."""
    texts: list[str] = [result.message]
    if isinstance(result, CheckSucceeded):
        label = "ok"
    elif isinstance(result, CheckWarning):
        label = "warning"
    elif isinstance(result, CheckFailed):
        label = "FAILED"
    else:
        assert_never(result)
    if not isinstance(result, CheckSucceeded):
        texts += [f"$ {line.text}" if line.is_command else line.text for line in result.help]
        if result.output:
            texts += ["Output:", *(f"  {line}" for line in result.output.splitlines())]
    # an app's help or a version can have several lines: none may look like another step
    first, *others = "\n".join(texts).splitlines()
    return "\n".join([f"{label:<8} {first}", *(f"         {line}" for line in others)])


def _print(text: str, stream: TextIO) -> None:
    """Write ``text`` now, even to a pipe; what the stream can't encode is escaped."""
    encoding = stream.encoding or "utf-8"
    stream.write(text.encode(encoding, "backslashreplace").decode(encoding) + "\n")
    stream.flush()


def _ssh_address(machine: Machine) -> Optional[str]:
    """Return the address that ``ssh`` reaches ``machine`` at, or ``None`` without ``ssh``."""
    kind = machine.kind
    if isinstance(kind, (SSH, Slurm)):
        return kind.address
    # WSL's own check, that WSL and the distribution start, comes with its transport (ROADMAP §8)
    if isinstance(kind, (Local, WSL)):
        return None
    assert_never(kind)


def _check_ssh_client(windows: bool) -> CheckSucceeded:  # noqa: FBT001 (a private helper)
    if shutil.which("ssh") is not None:
        return CheckSucceeded(CheckStep.ssh_client, Message("The ssh command is installed."))
    if windows:
        help_lines = (HelpLine("Install the OpenSSH client from Optional features."),)
    else:
        help_lines = (HelpLine("Install the OpenSSH client, such as the openssh-client package."),)
    raise _Stop(
        CheckFailed(
            CheckStep.ssh_client,
            Message("The ssh command isn't installed on your computer."),
            help_lines,
        )
    )


def _check_login(
    machine: Machine, transport: Transport, *, timeout: float, windows: bool
) -> CheckSucceeded:
    try:
        transport.run(["true"], timeout=timeout)
    except ConnectionFailedError as error:
        kind, stderr = error.kind, error.stderr
        if kind is SSHErrorKind.login_refused and isinstance(transport, SSHTransport):
            # with BatchMode, a locked key prints what a refused key prints: ssh -v tells them
            kind, stderr = _login_again_verbose(transport, timeout=timeout) or (kind, stderr)
        raise _Stop(_connection_failed(CheckStep.login, machine, kind, stderr, windows)) from None
    except CommandTimeoutError as error:
        raise _Stop(_timed_out(CheckStep.login, machine, error)) from None
    return CheckSucceeded(CheckStep.login, Message("Logged in to {machine}.", machine=machine.name))


def _login_again_verbose(
    transport: SSHTransport, *, timeout: float
) -> Optional[tuple[SSHErrorKind, str]]:
    verbose = SSHTransport(transport.target, compress=transport.compress, verbose=True)
    try:
        verbose.run(["true"], timeout=timeout)
    except ConnectionFailedError as error:
        return error.kind, error.stderr
    except CommandTimeoutError:  # pragma: no cover (a machine that answered a moment before)
        return None
    return None  # pragma: no cover (a login that works a moment after it was refused)


def _windows_facts(
    machine: Machine, commands: WindowsCommands
) -> Generator[CheckResult, None, dict[str, str]]:
    """Read the facts of this computer under Windows: its runs need no other program."""
    yield CheckSucceeded(
        CheckStep.system,
        Message("{machine} is your computer, which runs Windows.", machine=machine.name),
    )
    return commands.facts()


def _linux_facts(
    checked: _Checked, transport: Transport, timeout: float
) -> Generator[CheckResult, None, dict[str, str]]:
    """Log in to a Linux machine, then read its facts and check its tools."""
    machine = checked.machine
    address = _ssh_address(machine)
    if address is not None:
        yield _check_ssh_client(checked.windows)
        forget_login(address, timeout=timeout)
        yield _check_login(machine, transport, timeout=timeout, windows=checked.windows)
    facts = _probe(checked)
    yield _check_system(machine, facts)
    return facts


def _probe(checked: _Checked) -> dict[str, str]:
    machine = checked.machine
    folders = (machine.workspace.as_posix(), machine.tmpdir.as_posix())
    tools = _SLURM_TOOLS if isinstance(machine.kind, Slurm) else TOOLS
    completed = _run(CheckStep.system, checked, ["sh", "-c", _PROBE, "sh", *folders, *tools])
    if completed.returncode != 0:
        raise _Stop(
            CheckFailed(
                CheckStep.system,
                Message(
                    "The checks of {machine} couldn't run: is it a Linux machine with sh?",
                    machine=machine.name,
                ),
                output=_output(completed),
            )
        )
    facts: dict[str, str] = {}
    for line in decode_output(completed.stdout).splitlines():
        key, _, value = line.partition("=")
        facts[key] = value.strip()
    return facts


def _check_system(machine: Machine, facts: dict[str, str]) -> CheckSucceeded:
    system = facts.get("os", "")
    if system != "Linux":
        raise _Stop(
            CheckFailed(
                CheckStep.system,
                Message(
                    "{machine} runs {system}, not Linux.",
                    machine=machine.name,
                    system=system or Message("an unknown system"),
                ),
                (HelpLine("Choose a Linux machine."),),
            )
        )
    missing = [Message(tool) for tool in facts.get("missing", "").split()]
    if facts.get("follow_tail") != "1" and "tail" not in missing:
        missing.append(Message("tail (with -F and --pid)"))
    if facts.get("python") != "1" and "python3" not in missing:
        missing.append(Message("python3 (3.6 or newer)"))
    if missing:
        raise _Stop(
            CheckFailed(
                CheckStep.system,
                Message(
                    "{machine} lacks these tools: {tools}.",
                    machine=machine.name,
                    tools=functools.reduce(_listed, missing),
                ),
                (HelpLine("Ask the machine's administrator to install them."),),
            )
        )
    return CheckSucceeded(
        CheckStep.system,
        Message("{machine} runs Linux, with the tools it needs.", machine=machine.name),
    )


def _listed(first: Message, second: Message) -> Message:
    """Join two texts of a list, each still a text to translate."""
    return Message("{first}, {second}", first=first, second=second)


# sbatch's words when no node fits: the option asks too much, or the nodes are down for now
_NO_NODE = "Requested node configuration is not available"


def _check_slurm(checked: _Checked, cluster: Slurm) -> Iterator[CheckResult]:
    """Check that SLURM would take a run, and what its nodes and its accounts give."""
    machine, step = checked.machine, CheckStep.scheduler
    command = remote_command("check", cluster.partition or "", *cluster_options(cluster))
    completed = _run(step, checked, command)
    if completed.returncode != 0:
        raise _Stop(
            CheckFailed(
                step,
                Message("SLURM doesn't answer on {machine}.", machine=machine.name),
                (HelpLine("Try this command on the machine:"), HelpLine("sinfo", is_command=True)),
                output=_output(completed),
            )
        )
    found = json.loads(decode_output(completed.stdout))
    if found["missing"]:
        raise _Stop(
            CheckFailed(
                step,
                Message(
                    "{machine} lacks these commands of SLURM: {tools}.",
                    machine=machine.name,
                    tools=", ".join(found["missing"]),
                ),
                (
                    HelpLine(
                        "Give the address of the cluster's login node, where sbatch works in a "
                        "terminal."
                    ),
                ),
            )
        )
    if found["too_old"]:
        raise _Stop(
            CheckFailed(
                step,
                Message(
                    "SLURM {version} on {machine} is too old: ComposeUI HPC needs {needed} or "
                    "newer.",
                    version=found["version"],
                    machine=machine.name,
                    needed="{}.{}.{}".format(*OLDEST),
                ),
                (
                    HelpLine(
                        "An older SLURM can say that a run completed when something killed it. Use "
                        "another machine, or ask the cluster's administrators for a newer SLURM."
                    ),
                ),
            )
        )
    yield _slurm_answer(machine, found)
    if found["cores"] is not None:
        yield CheckSucceeded(
            CheckStep.cores,
            Message(
                "The nodes of {machine} have up to {count} cores.",
                machine=machine.name,
                count=found["cores"],
            ),
        )
    if found["accounting"] != "ok":
        yield CheckWarning(
            step,
            Message("SLURM shows no accounts of its jobs on {machine}.", machine=machine.name),
            (
                HelpLine(
                    "A run that SLURM ends, such as for its memory, can then show without the "
                    "reason. The file slurm.log of its run folder can say it."
                ),
            ),
        )


def _slurm_answer(machine: Machine, found: dict[str, Any]) -> CheckResult:
    """Return what ``sbatch --test-only`` says of a run with the machine's options."""
    refused = found["refused"]
    if refused is None:
        return CheckSucceeded(
            CheckStep.scheduler,
            Message("SLURM takes runs on {machine}.", machine=machine.name),
            found=found["version"] or None,
        )
    partitions = HelpLine(
        Message("The cluster's partitions: {names}.", names=", ".join(found["partitions"]))
    )
    if _NO_NODE in refused:
        return CheckWarning(
            CheckStep.scheduler,
            Message("No node of {machine} can take a run now.", machine=machine.name),
            (
                HelpLine(
                    "The nodes can be down for now, or the machine's constraint and options ask "
                    "for what no node has."
                ),
                partitions,
            ),
            output=refused,
        )
    raise _Stop(
        CheckFailed(
            CheckStep.scheduler,
            Message("SLURM refuses the runs of {machine}.", machine=machine.name),
            (
                HelpLine(
                    "Correct the machine's partition, account, QOS, constraint or options, as the "
                    "output below says."
                ),
                partitions,
            ),
            output=refused,
        )
    )


def _cores(machine: Machine, facts: dict[str, str]) -> tuple[int, ...]:
    """Return the cores to check: those allowed to the account without a core list, else online.

    A core list is checked against the cores that exist; without one, the runs book among the
    cores that the account's processes may use.
    """
    key = "allowed" if machine_cores(machine) is ALL_CORES else "online"
    try:
        return parse_cores(facts.get(key, ""))
    except CoreListError:
        raise _Stop(
            CheckFailed(
                CheckStep.cores,
                Message("The cores of {machine} couldn't be read.", machine=machine.name),
                output=facts.get(key, ""),
            )
        ) from None


def _check_cores(machine: Machine, read: tuple[int, ...]) -> CheckSucceeded:
    """Check the machine's cores against ``read``: those allowed, or those online."""
    cores = machine_cores(machine)
    if cores is ALL_CORES:
        return CheckSucceeded(
            CheckStep.cores,
            Message("{machine} has {count} cores.", machine=machine.name, count=len(read)),
            found=format_cores(read),
        )
    absent = sorted(set(cores) - set(read))
    if absent:
        raise _Stop(
            CheckFailed(
                CheckStep.cores,
                Message(
                    "The cores {absent} don't exist on {machine}: its cores are {cores}.",
                    absent=format_cores(absent),
                    machine=machine.name,
                    cores=format_cores(read),
                ),
                (HelpLine("Change the machine's core list."),),
            )
        )
    return CheckSucceeded(
        CheckStep.cores,
        Message(
            "The cores {cores} exist on {machine}.",
            cores=format_cores(cores),
            machine=machine.name,
        ),
    )


@attrs.frozen
class _FolderTexts:
    """The texts about one folder of the machine: whole sentences, for the translators."""

    refused: str
    choose: str
    writable: str


_WORKSPACE_TEXTS = _FolderTexts(
    refused="The workspace {path} can't be made or written to on {machine}.",
    choose="Choose a workspace that this account can write to.",
    writable="The workspace {path} can be written to, {space}.",
)
_TMPDIR_TEXTS = _FolderTexts(
    refused="The tmpdir {path} can't be made or written to on {machine}.",
    choose="Choose a tmpdir that this account can write to.",
    writable="The tmpdir {path} can be written to, {space}.",
)


def _check_folder(
    machine: Machine, facts: dict[str, str], step: CheckStep, path: str
) -> Union[CheckSucceeded, CheckWarning]:
    name = step.value
    texts = _WORKSPACE_TEXTS if step is CheckStep.workspace else _TMPDIR_TEXTS
    if facts.get(f"{name}_writable") != "1":
        raise _Stop(
            CheckFailed(
                step,
                Message(texts.refused, path=path, machine=machine.name),
                (HelpLine(Message(texts.choose)),),
                output=facts.get(f"{name}_error", ""),
            )
        )
    free = facts.get(f"{name}_free_kb", "")
    if free.isdigit():
        space = Message("{size} GB free", size=f"{int(free) / _KB_PER_GB:.1f}")
    else:
        space = Message("free space unknown")
    mode = facts.get(f"{name}_mode", "")
    if step is CheckStep.workspace and _open_to_others(mode):
        return CheckWarning(
            step,
            Message(
                "Other accounts can open the workspace {path} (mode {mode}), {space}. The run "
                "folders stay private, but their names can be read.",
                path=path,
                mode=mode,
                space=space,
            ),
            (
                HelpLine("Make the workspace private:"),
                HelpLine(f"chmod 700 {shlex.quote(path)}", is_command=True),
            ),
        )
    return CheckSucceeded(step, Message(texts.writable, path=path, space=space))


def _open_to_others(mode: str) -> bool:
    try:
        return int(mode, 8) & 0o077 != 0
    except ValueError:
        return False


def _in_environment(environment: Environment, command: Sequence[str], no_folder: int) -> list[str]:
    """Return the argv that runs ``command`` after the environment's setup, its bin on PATH.

    The setup's output goes to the error output, so that the standard output is the command's.
    The values are written into the script: a setup line may change the positional arguments.
    """
    path = shlex.quote(environment.path.as_posix())
    lines = [
        "{ :",  # a group can't be empty: an environment may have no setup line
        *environment.setup,
        "} >&2",
        f"[ -d {path} ] || exit {no_folder}",
        f'export PATH={shlex.quote((environment.path / "bin").as_posix())}:"$PATH"',
    ]
    if command:
        lines.append(f"exec {shlex.join(command)}")
    return ["sh", "-c", "\n".join(lines)]


def _check_environment(
    checked: _Checked,
    environment: Environment,
    hooks: Optional[CheckHooks],
    own: Sequence[ExtraCheck],
) -> CheckSucceeded:
    """Check the environment's folder and setup, then read its version with the app's probe.

    When the probe fails, the app's checks of the environment, ``own``, run first: the first
    one that fails stops the test with its own help.
    """
    probe = hooks.version_probe(environment) if hooks is not None else None
    command = [probe.program, *probe.arguments] if probe is not None else []
    step, machine = CheckStep.environment, checked.machine
    completed = _run(step, checked, command, environment=environment, subject=environment.name)
    help_lines: tuple[HelpLine, ...] = (
        HelpLine("Check the environment's folder and setup lines, in the output below."),
    )
    if completed.returncode == _EXIT_NO_FOLDER:
        message = Message(
            "The folder of the environment {name}, {path}, doesn't exist on {machine}.",
            name=environment.name,
            path=environment.path,
            machine=machine.name,
        )
        # the folder is the solver's, not ours: made only once the user saw that it is missing
        help_lines = (
            HelpLine(
                Message(
                    "Correct the environment's folder, or make it on {machine}:",
                    machine=machine.name,
                )
            ),
            HelpLine(checked.commands.make_folder(environment), is_command=True),
        )
    elif completed.returncode != 0:
        for check in own:
            _check_extra(checked, check)
        message = Message(
            "The version of the environment {name} couldn't be read.", name=environment.name
        )
    else:
        version = decode_output(completed.stdout).strip() or None
        if probe is not None and version is None:
            message = Message(
                "The version probe of the environment {name} wrote nothing.", name=environment.name
            )
        else:
            if version is None:
                ready = Message("The environment {name} is ready.", name=environment.name)
            else:
                ready = Message(
                    "The environment {name} is ready, version {version}.",
                    name=environment.name,
                    version=version,
                )
            return CheckSucceeded(step, ready, subject=environment.name, found=version)
    raise _Stop(
        CheckFailed(
            step,
            message,
            help_lines,
            subject=environment.name,
            output=_output(completed),
        )
    )


def _check_extra(checked: _Checked, check: ExtraCheck) -> CheckSucceeded:
    machine = checked.machine
    # the app may give its name as a plain text: it is one to translate too
    name = check.name if isinstance(check.name, Message) else Message(check.name)
    command = [check.command.program, *check.command.arguments]
    environment: Optional[Environment] = None
    if check.environment is not None:
        environment = next(
            (env for env in machine.environments if env.name == check.environment), None
        )
        if environment is None:
            raise _Stop(
                CheckFailed(
                    CheckStep.extra,
                    Message(
                        "The check {name} needs the environment {environment}, which {machine} "
                        "lacks.",
                        name=name,
                        environment=check.environment,
                        machine=machine.name,
                    ),
                    check.help,
                    subject=name,
                )
            )
    completed = _run(CheckStep.extra, checked, command, environment=environment, subject=name)
    if completed.returncode != 0:
        raise _Stop(
            CheckFailed(
                CheckStep.extra,
                Message("The check {name} failed on {machine}.", name=name, machine=machine.name),
                check.help,
                subject=name,
                output=_output(completed),
            )
        )
    return CheckSucceeded(
        CheckStep.extra, Message("The check {name} passed.", name=name), subject=name
    )


def _check_memory_cap(checked: _Checked) -> Union[CheckSucceeded, CheckWarning]:
    if isinstance(checked.commands, WindowsCommands):
        return CheckWarning(
            CheckStep.memory_cap,
            Message("Memory is not capped on {machine} yet.", machine=checked.machine.name),
            (
                HelpLine(
                    "A run can take more than its memory limit, and slow your computer down. To "
                    "cap it, run on a Linux machine."
                ),
            ),
        )
    if checked.machine.memory_cgroup is not None:
        return _check_memory_cgroup(checked, checked.machine.memory_cgroup)
    completed = _run(CheckStep.memory_cap, checked, [*_MEMORY_CAP, MEMORY_PROBE])
    if completed.returncode == 0:
        return CheckSucceeded(CheckStep.memory_cap, Message("Memory can be capped."))
    if completed.returncode == NO_MEMORY_LIMIT:
        return CheckWarning(
            CheckStep.memory_cap,
            Message(
                "Memory is not capped on this machine: systemd-run --user works, but sets no "
                "memory limit."
            ),
            (
                HelpLine(
                    "The limit needs cgroup v2, with the memory controller given to the account. "
                    "Ask the machine's administrator. On a machine in cgroup v1, this kernel "
                    "parameter turns cgroup v2 on:"
                ),
                HelpLine("systemd.unified_cgroup_hierarchy=1"),
            ),
            output=_output(completed),
        )
    return CheckWarning(
        CheckStep.memory_cap,
        Message("Memory is not capped on this machine: systemd-run --user doesn't work."),
        (
            HelpLine(
                "systemd-run --user needs a user session that outlives the login. Ask the "
                "machine's administrator to enable it:"
            ),
            HelpLine("loginctl enable-linger", is_command=True),
        ),
        output=_output(completed),
    )


def _check_memory_cgroup(
    checked: _Checked, cgroup: PurePosixPath
) -> Union[CheckSucceeded, CheckWarning]:
    """Check that the account can cap a run in ``cgroup``, the machine's memory cgroup."""
    command = ["sh", "-c", _MEMORY_CGROUP, "sh", cgroup.as_posix()]
    completed = _run(CheckStep.memory_cap, checked, command)
    if completed.returncode == 0:
        return CheckSucceeded(
            CheckStep.memory_cap,
            Message("Memory can be capped in {cgroup}.", cgroup=cgroup.as_posix()),
        )
    # runs try systemd-run --user then: say whether it caps them
    systemd = _run(CheckStep.memory_cap, checked, [*_MEMORY_CAP, MEMORY_PROBE])
    if systemd.returncode == 0:
        message = Message(
            "Memory can't be capped in {cgroup}: the account can't make a cgroup there and "
            "move a process into it. Runs are capped by systemd-run --user instead.",
            cgroup=cgroup.as_posix(),
        )
    else:
        message = Message(
            "Memory can't be capped in {cgroup}: the account can't make a cgroup there and "
            "move a process into it. systemd-run --user can't cap it either: memory is not "
            "capped on this machine.",
            cgroup=cgroup.as_posix(),
        )
    return CheckWarning(
        CheckStep.memory_cap,
        message,
        (
            HelpLine(
                "Ask the machine's administrator to give the account this cgroup, with the "
                "memory controller in its cgroup.subtree_control."
            ),
            # no process may sit in a cgroup whose controllers its children use
            HelpLine(
                "The account's SSH sessions must start in a cgroup under it too: a process "
                "moves only between two cgroups of the account's."
            ),
        ),
        output=_output(completed),
    )


def _run(
    step: CheckStep,
    checked: _Checked,
    command: Sequence[str],
    *,
    environment: Optional[Environment] = None,
    subject: Optional[str] = None,
) -> Completed:
    """Run ``command``; a lost connection or a timeout ends the checks with its help."""
    machine = checked.machine
    try:
        return checked.commands.run(command, environment, _EXIT_NO_FOLDER)
    except ConnectionFailedError as error:
        result = _connection_failed(step, machine, error.kind, error.stderr, checked.windows)
    except CommandTimeoutError as error:
        result = _timed_out(step, machine, error)
        if isinstance(checked.commands, WindowsCommands):
            result = attrs.evolve(result, help=_WAITING_HELP)
    except TransportError as error:  # on this computer under Windows, such as a full disk
        result = CheckFailed(step, Message(str(error)))
    raise _Stop(attrs.evolve(result, subject=subject))


def _output(completed: Completed) -> str:
    text = decode_output(completed.stderr + completed.stdout).strip()
    return text[-_OUTPUT_LIMIT:]


def _timed_out(step: CheckStep, machine: Machine, error: CommandTimeoutError) -> CheckFailed:
    return CheckFailed(
        step,
        Message(
            "{machine} didn't answer within {seconds} s.",
            machine=machine.name,
            seconds=f"{error.timeout:g}",
        ),
        _NETWORK_HELP,
    )


_WAITING_HELP = (
    HelpLine("A setup line or the program may wait for an answer: try them in a terminal."),
)
_NETWORK_HELP = (HelpLine("Check the machine's address, the network or VPN, and ~/.ssh/config."),)


@attrs.frozen
class _Failure:
    """What a failed connection tells: the machine, ``ssh``'s output, this computer's system."""

    machine: Machine
    stderr: str
    windows: bool

    @property
    def target(self) -> str:
        kind = self.machine.kind
        return self.machine.name if isinstance(kind, Local) else kind.address


if TYPE_CHECKING:
    _Answer: TypeAlias = Callable[[_Failure], tuple[Message, tuple[HelpLine, ...]]]
    """A failure's message and help."""


def _login_refused(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    quoted = shlex.quote(failure.target)
    if failure.windows:
        install = (
            f"type $env:USERPROFILE\\.ssh\\id_ed25519.pub | ssh {quoted} "
            '"cat >> .ssh/authorized_keys"'
        )
    else:
        install = f"ssh-copy-id {quoted}"
    return (
        Message(
            "{machine} refused the login: it accepts none of your keys.",
            machine=failure.machine.name,
        ),
        (
            HelpLine("Make a key, if you have none:"),
            HelpLine("ssh-keygen -t ed25519", is_command=True),
            HelpLine("Install it on the machine, with its password:"),
            HelpLine(install, is_command=True),
            HelpLine("Then test the connection again."),
        ),
    )


def _login_needed(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    return (
        Message(
            "{machine} needs you to log in: no connection to it is open.",
            machine=failure.machine.name,
        ),
        (
            HelpLine(
                "Log in to it again from the app, with your password or code. Its runs go on "
                "meanwhile."
            ),
        ),
    )


def _key_locked(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    agent: tuple[HelpLine, ...] = ()
    if failure.windows:
        agent = (
            HelpLine('Start the "OpenSSH Authentication Agent" service, as administrator:'),
            HelpLine(
                "Get-Service ssh-agent | Set-Service -StartupType Automatic -PassThru "
                "| Start-Service",
                is_command=True,
            ),
        )
    return (
        Message("The key is locked by a passphrase, and no agent holds it unlocked."),
        (
            *agent,
            HelpLine("Unlock it once for the session, then test the connection again:"),
            HelpLine("ssh-add", is_command=True),
        ),
    )


def _key_permissions(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    match = _KEY_PATH.search(failure.stderr)
    key = shlex.quote(match.group(1)) if match else "<key>"
    if failure.windows:
        fix = (
            HelpLine("Remove the other users from the key file's permissions:"),
            HelpLine(f'icacls {key} /inheritance:r /grant:r "$($env:USERNAME):F"', is_command=True),
        )
    else:
        fix = (
            HelpLine("Make the key file readable by this account only:"),
            HelpLine(f"chmod 600 {key}", is_command=True),
        )
    return Message("ssh ignores the key: other users can read its file."), fix


def _host_unknown(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    return (
        Message(
            "The host key of {machine} is unknown: ssh never accepts one alone.",
            machine=failure.machine.name,
        ),
        (
            HelpLine(
                "Connect once in a terminal, check the key with the administrator, and accept it:"
            ),
            HelpLine(f"ssh {shlex.quote(failure.target)}", is_command=True),
        ),
    )


def _host_changed(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    match = _CHANGED_HOST.search(failure.stderr)
    host = match.group(1) if match else failure.target
    return (
        Message(
            "The host key of {machine} has changed. This can be an attack.",
            machine=failure.machine.name,
        ),
        (
            HelpLine("Ask the machine's administrator before removing the old key:"),
            HelpLine(f"ssh-keygen -R {shlex.quote(host)}", is_command=True),
        ),
    )


def _unreachable(template: str) -> _Answer:
    """Return the answer to a machine out of reach: ``template`` takes the machine's name."""

    def answer(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
        message = Message(template, machine=failure.machine.name, target=failure.target)
        return message, _NETWORK_HELP

    return answer


def _unknown(failure: _Failure) -> tuple[Message, tuple[HelpLine, ...]]:
    return (
        Message("ssh couldn't reach {machine}.", machine=failure.machine.name),
        (
            HelpLine("Connect in a terminal to see more:"),
            HelpLine(f"ssh {shlex.quote(failure.target)}", is_command=True),
        ),
    )


# one branch per kind, so that mypy refuses a new kind without its answer
def _answer(kind: SSHErrorKind) -> _Answer:  # noqa: C901, PLR0911
    """Return the answer to a failure of ``kind``."""
    if kind is SSHErrorKind.login_refused:
        return _login_refused
    if kind is SSHErrorKind.login_needed:
        return _login_needed
    if kind is SSHErrorKind.key_locked:
        return _key_locked
    if kind is SSHErrorKind.key_permissions:
        return _key_permissions
    if kind is SSHErrorKind.host_unknown:
        return _host_unknown
    if kind is SSHErrorKind.host_changed:
        return _host_changed
    if kind is SSHErrorKind.name_not_found:
        return _unreachable("The name of {machine} wasn't found: {target}.")
    if kind is SSHErrorKind.timeout:
        return _unreachable("{machine} didn't answer.")
    if kind is SSHErrorKind.refused:
        return _unreachable("{machine} refused the connection: no SSH server answers on its port.")
    if kind is SSHErrorKind.connection_lost:
        return _unreachable("The connection to {machine} was lost.")
    if kind is SSHErrorKind.unknown:
        return _unknown
    assert_never(kind)


def _connection_failed(
    step: CheckStep,
    machine: Machine,
    kind: SSHErrorKind,
    stderr: str,
    windows: bool,  # noqa: FBT001 (a private helper)
) -> CheckFailed:
    text = stderr.replace("\r\n", "\n")
    message, help_lines = _answer(kind)(_Failure(machine, text, windows))
    return CheckFailed(step, message, help_lines, output=text.strip()[-_OUTPUT_LIMIT:])


_KEY_PATH = re.compile(r"^Permissions (?:\S+ )?for '(.+)' are too open\.$", re.MULTILINE)
_CHANGED_HOST = re.compile(r"^Host key for (\S+) has changed", re.MULTILINE)
