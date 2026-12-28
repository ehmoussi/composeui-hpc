"""Test connection: each step on a machine that the fake ``ssh`` or this computer plays.

The checks run for real through the transport. A fake tool first on ``PATH`` plays a machine
that lacks something, and ``FAKE_SSH_FAIL`` a login that fails as OpenSSH does.
"""

from __future__ import annotations

import io
import os
import shlex
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional, Union

import attrs
import pytest
from typing_extensions import override

from composeui_hpc.runner.check import (
    TOOLS,
    CheckFailed,
    CheckResult,
    CheckStep,
    CheckSucceeded,
    CheckWarning,
    check_machine,
    found_cores,
    found_versions,
    run_check_command,
)
from composeui_hpc.runner.cores import parse_cores
from composeui_hpc.runner.hooks import ExtraCheck, HelpLine, Message
from composeui_hpc.runner.model import SSH, WSL, Command, Environment, Local, Machine, Slurm
from composeui_hpc.runner.transport import LocalTransport, SSHTransport
from composeui_hpc.testing import fake_slurm
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from composeui_hpc.runner.transport import Transport
    from composeui_hpc.testing import FakeSlurm

# A skip of the whole module, before the module reads /sys and calls os.geteuid.
if sys.platform != "linux":
    pytest.skip("the machine is this computer: Linux, its tools and /sys", allow_module_level=True)

SOLVER = Path(__file__).resolve().parents[1] / "examples" / "solver.py"
ONLINE = parse_cores(Path("/sys/devices/system/cpu/online").read_text())


VERSION_PROBE = Command(sys.executable, (str(SOLVER), "--version"))


class Hooks:
    """The example's hooks: the fake solver's version, and the app's own checks."""

    def __init__(
        self,
        probe: Optional[Command] = VERSION_PROBE,
        checks: Sequence[ExtraCheck] = (),
        *,
        caps_memory: bool = True,
    ) -> None:
        """Give ``probe`` as the version probe of each environment, ``checks``, ``caps_memory``."""
        self.probe = probe
        self.checks = tuple(checks)
        self.caps_memory = caps_memory

    def version_probe(self, environment: Environment) -> Optional[Command]:
        """Return the probe given."""
        del environment
        return self.probe

    def extra_checks(self, machine: Machine) -> Sequence[ExtraCheck]:
        """Return the checks given."""
        del machine
        return self.checks


@pytest.fixture(params=["local", "ssh"])
def reach(
    request: pytest.FixtureRequest, tmp_path: Path, on_path: Callable[[str, str], None]
) -> tuple[Machine, Transport]:
    """Return a machine of each kind and its transport, with ``systemd-run`` that works."""
    # the real systemd-run would depend on this computer's session
    on_path("systemd-run", "exit 0\n")
    if request.param == "ssh":
        root = request.getfixturevalue("fake_ssh")
        assert isinstance(root, Path)
        transport: Transport = SSHTransport("server")
        kind: Union[Local, SSH] = SSH(address="server", cores=ONLINE[:2])
    else:
        root, kind, transport = tmp_path / "local", Local(cores=ONLINE[:2]), LocalTransport()
        root.mkdir()
    machine = Machine(
        name="server",
        kind=kind,
        workspace=remote_path(root / "workspace"),
        tmpdir=remote_path(root),
        environments=(Environment(name="dev", path=PurePosixPath(sys.prefix)),),
    )
    return machine, transport


def _results(
    machine: Machine, transport: Transport, hooks: Optional[Hooks] = None, **options: bool
) -> list[CheckResult]:
    return list(check_machine(machine, transport, hooks or Hooks(), timeout=30, **options))


def _steps(results: list[CheckResult]) -> list[tuple[CheckStep, type[CheckResult]]]:
    return [(result.step, type(result)) for result in results]


def _succeeded(result: CheckResult) -> CheckSucceeded:
    assert isinstance(result, CheckSucceeded), result
    return result


def _warning(result: CheckResult) -> CheckWarning:
    assert isinstance(result, CheckWarning), result
    return result


def _failed(result: CheckResult) -> CheckFailed:
    assert isinstance(result, CheckFailed), result
    return result


def _commands(result: CheckWarning | CheckFailed) -> list[str]:
    return [line.text for line in result.help if line.is_command]


_REMOTE_STEPS = [
    (CheckStep.system, CheckSucceeded),
    (CheckStep.cores, CheckSucceeded),
    (CheckStep.workspace, CheckSucceeded),
    (CheckStep.tmpdir, CheckSucceeded),
    (CheckStep.environment, CheckSucceeded),
    (CheckStep.extra, CheckSucceeded),
    (CheckStep.memory_cap, CheckSucceeded),
    (CheckStep.ready, CheckSucceeded),
]


def test_a_ready_machine_passes_each_step_in_order(reach: tuple[Machine, Transport]) -> None:
    """The last step sums up the cores and each environment's version, read by the app's probe."""
    machine, transport = reach
    hooks = Hooks(checks=[ExtraCheck("the solver", Command("test", ("-f", str(SOLVER))))])

    results = _results(machine, transport, hooks)

    login = [(CheckStep.ssh_client, CheckSucceeded), (CheckStep.login, CheckSucceeded)]
    assert _steps(results) == (login if isinstance(machine.kind, SSH) else []) + _REMOTE_STEPS
    assert results[-1].message == "ready: 2 cores, dev — fake solver 1.0"
    assert Path(machine.workspace.as_posix()).stat().st_mode & 0o777 == 0o700


@pytest.fixture
def one_core() -> Iterator[tuple[int, ...]]:
    """Let this process and the commands it starts use one core only, as a container would."""
    before = os.sched_getaffinity(0)
    allowed = tuple(sorted(before)[:1])
    os.sched_setaffinity(0, allowed)
    try:
        yield allowed
    finally:
        os.sched_setaffinity(0, before)


def test_without_a_core_list_the_cores_allowed_to_the_account_are_counted(
    reach: tuple[Machine, Transport], one_core: tuple[int, ...]
) -> None:
    """The count is the booking's: the cores that the account may use, not all those online."""
    machine, transport = reach

    results = _results(attrs.evolve(machine, kind=Local(), environments=()), transport, Hooks())

    cores = next(result for result in results if result.step is CheckStep.cores)
    assert cores.message == f"server has {len(one_core)} cores."
    assert results[-1].message == f"ready: {len(one_core)} cores"
    assert found_cores(results) == one_core


@pytest.mark.parametrize(
    ("taskset", "message"),
    [
        pytest.param(
            # as util-linux's zh_CN translation: a full-width colon, no ": " before the list
            '[ "$LC_ALL" = C ] && echo "pid $2\'s current affinity list: 0" '
            '|| echo "pid $2 的当前亲和力列表\uff1a0"\n',
            "server has 1 cores.",
            id="translated",
        ),
        pytest.param("exit 1\n", "The cores of server couldn't be read.", id="unreadable"),
    ],
)
def test_the_cores_allowed_are_read_in_any_language(
    reach: tuple[Machine, Transport],
    on_path: Callable[[str, str], None],
    taskset: str,
    message: str,
) -> None:
    """Taskset's own text is read in English; a taskset that fails stops the checks there."""
    machine, transport = reach
    on_path("taskset", taskset)

    results = _results(attrs.evolve(machine, kind=Local(), environments=()), transport)

    assert next(r for r in results if r.step is CheckStep.cores).message == message


def test_a_core_list_has_no_cores_found(reach: tuple[Machine, Transport]) -> None:
    """The runs book the list itself: nothing to show beside it."""
    assert found_cores(_results(*reach)) is None


# ---------------------------------------------------------------------------------------------
# ssh and the login


_SSH = pytest.mark.parametrize("reach", ["ssh"], indirect=True)


@_SSH
def test_without_ssh_on_this_computer_nothing_runs(
    reach: tuple[Machine, Transport], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first step tells how to install the OpenSSH client, for this computer's system."""
    machine, transport = reach
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))

    linux, windows = _results(machine, transport), _results(machine, transport, windows=True)

    assert _steps(linux) == [(CheckStep.ssh_client, CheckFailed)]
    assert "openssh-client" in _failed(linux[0]).help[0].text
    assert "Optional features" in _failed(windows[0]).help[0].text


_AGENT_SERVICE = (
    "Get-Service ssh-agent | Set-Service -StartupType Automatic -PassThru | Start-Service"
)


@_SSH
@pytest.mark.parametrize(
    ("sample", "commands"),
    [
        ("linux-login_refused", ["ssh-keygen -t ed25519", "ssh-copy-id server"]),
        (
            "windows-login_refused",
            [
                "ssh-keygen -t ed25519",
                (
                    "type $env:USERPROFILE\\.ssh\\id_ed25519.pub | ssh server "
                    '"cat >> .ssh/authorized_keys"'
                ),
            ],
        ),
        # BatchMode prints a refused login: the check asks ssh -v, which tells the locked key
        ("linux-key_locked", ["ssh-add"]),
        ("windows-key_locked", [_AGENT_SERVICE, "ssh-add"]),
        ("linux-key_permissions", ["chmod 600 /home/user/.ssh/open_key"]),
        (
            "windows-key_permissions",
            [
                (
                    "icacls 'C:\\\\Users\\\\user\\\\.ssh\\\\open_key' /inheritance:r "
                    '/grant:r "$($env:USERNAME):F"'
                ),
            ],
        ),
        ("linux-host_unknown", ["ssh server"]),
        ("linux-host_changed", ["ssh-keygen -R '[127.0.0.1]:2222'"]),
        ("windows-host_changed", ["ssh-keygen -R '[127.0.0.1]:2222'"]),
        ("linux-name_not_found", []),
        ("windows-timeout", []),
        ("linux-refused", []),
    ],
)
def test_a_failed_login_tells_what_to_fix(
    reach: tuple[Machine, Transport],
    monkeypatch: pytest.MonkeyPatch,
    sample: str,
    commands: list[str],
) -> None:
    """Each kind of failure has its help, with the commands to copy, and the checks stop.

    The help is for this computer's system, the one whose OpenSSH wrote the sample.
    """
    machine, transport = reach
    system, failure = sample.split("-")
    monkeypatch.setenv("FAKE_SSH_FAIL", failure)
    monkeypatch.setenv("FAKE_SSH_SYSTEM", system)

    results = _results(machine, transport, windows=system == "windows")

    assert _steps(results) == [
        (CheckStep.ssh_client, CheckSucceeded),
        (CheckStep.login, CheckFailed),
    ]
    assert _commands(_failed(results[-1])) == commands
    assert _failed(results[-1]).help
    assert _failed(results[-1]).output  # ssh's own words, for the details


@_SSH
def test_an_ssh_failure_of_no_known_kind_points_to_a_terminal(
    reach: tuple[Machine, Transport], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure that no kind matches shows ssh's words, and how to see more."""
    machine, transport = reach
    tools = tmp_path / "reset"
    tools.mkdir()
    (tools / "ssh").write_text(
        "#!/bin/sh\necho 'kex_exchange_identification: read: Connection reset by peer' >&2\n"
        "exit 255\n"
    )
    (tools / "ssh").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")

    results = _results(machine, transport)

    assert _steps(results)[-1] == (CheckStep.login, CheckFailed)
    assert _commands(_failed(results[-1])) == ["ssh server"]
    assert "Connection reset by peer" in _failed(results[-1]).output


@_SSH
def test_a_connection_lost_during_a_later_step_ends_there(
    reach: tuple[Machine, Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The login passed: the step whose command lost the connection fails, with its help."""
    machine, transport = reach
    monkeypatch.setenv("FAKE_SSH_FAIL", "drop_after=20")  # the login's true writes nothing

    results = _results(machine, transport)

    assert _steps(results)[-2:] == [
        (CheckStep.login, CheckSucceeded),
        (CheckStep.system, CheckFailed),
    ]
    assert results[-1].message == "The connection to server was lost."


@_SSH
def test_a_login_that_doesn_t_answer_fails(
    reach: tuple[Machine, Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A login past the timeout fails, with the network's help."""
    machine, transport = reach
    monkeypatch.setenv("FAKE_SSH_FAIL", "hang")

    results = list(check_machine(machine, transport, Hooks(), timeout=1))

    assert _steps(results)[-1] == (CheckStep.login, CheckFailed)
    assert results[-1].message == "server didn't answer within 1 s."
    assert "VPN" in _failed(results[-1]).help[0].text


# ---------------------------------------------------------------------------------------------
# The machine: system, tools, cores, folders


@pytest.fixture
def without(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    """Return a function that leaves a program out of ``PATH``: every other one stays.

    Each folder of ``PATH`` that holds the program is replaced by a copy without it, made of
    links to the folder's other programs.
    """

    def leave_out(name: str) -> None:
        folders: list[str] = []
        for index, directory in enumerate(os.environ["PATH"].split(os.pathsep)):
            if not os.access(Path(directory, name), os.X_OK):
                folders.append(directory)
                continue
            copy = tmp_path / f"without-{name}-{index}"
            copy.mkdir()
            for program in Path(directory).iterdir():
                if program.name != name:
                    (copy / program.name).symlink_to(program)
            folders.append(str(copy))
        monkeypatch.setenv("PATH", os.pathsep.join(folders))

    return leave_out


@pytest.mark.parametrize(
    ("reach", "tool"),
    [("local", "flock"), ("ssh", "flock"), ("local", "python3"), ("ssh", "python3")],
    indirect=["reach"],
)
def test_a_missing_tool_is_named(
    reach: tuple[Machine, Transport], without: Callable[[str], None], tool: str
) -> None:
    """The machine's administrator gets the tool's name."""
    machine, transport = reach
    assert tool in TOOLS
    without(tool)

    results = _results(machine, transport)

    assert _steps(results)[-1] == (CheckStep.system, CheckFailed)
    assert results[-1].message == f"server lacks these tools: {tool}."
    assert "administrator" in _failed(results[-1]).help[0].text


def test_the_tools_missing_are_all_named(
    reach: tuple[Machine, Transport], without: Callable[[str], None]
) -> None:
    """One message names them all: the administrator installs them at once."""
    machine, transport = reach
    without("flock")
    without("python3")

    results = _results(machine, transport)

    assert results[-1].message == "server lacks these tools: flock, python3."


@pytest.mark.parametrize(
    ("fake", "step", "message"),
    [
        (("uname", "echo Darwin\n"), CheckStep.system, "server runs Darwin, not Linux."),
        (
            ("tail", "echo 'usage: tail [-F | -f | -r] [file ...]' >&2; exit 1\n"),
            CheckStep.system,
            "server lacks these tools: tail (with -F and --pid).",
        ),
        (
            ("python3", "exit 1\n"),
            CheckStep.system,
            "server lacks these tools: python3 (3.6 or newer).",
        ),
        (("cat", "exit 1\n"), CheckStep.cores, "The cores of server couldn't be read."),
    ],
)
def test_a_machine_that_isn_t_fit_fails_its_step(
    reach: tuple[Machine, Transport],
    on_path: Callable[[str, str], None],
    fake: tuple[str, str],
    step: CheckStep,
    message: str,
) -> None:
    """Another system, a tool without an option of the runs, unreadable cores: the checks stop."""
    machine, transport = reach
    on_path(*fake)

    results = _results(machine, transport)

    assert _steps(results)[-1] == (step, CheckFailed)
    assert results[-1].message == message


def test_a_machine_without_sh_can_t_be_checked(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None]
) -> None:
    """The checks themselves can't run: the output says why."""
    machine, transport = reach
    on_path("sh", 'echo "sh: not found" >&2; exit 127\n')

    results = _results(machine, transport)

    assert _steps(results)[-1] == (CheckStep.system, CheckFailed)
    assert "sh: not found" in _failed(results[-1]).output


def test_a_server_reached_from_windows_is_checked_as_from_linux(fake_ssh: Path) -> None:
    """Only the local machine has checks of its own there: the system checked is the server's.

    Without a transport given, the machine's kind makes it.
    """
    machine = Machine(
        name="server",
        kind=SSH(address="server", cores=ONLINE[:1]),
        workspace=remote_path(fake_ssh / "workspace"),
        tmpdir=remote_path(fake_ssh),
        environments=(),
    )

    results = list(check_machine(machine, hooks=Hooks(caps_memory=False), windows=True))

    assert results[-1].step is CheckStep.ready


def test_cores_that_don_t_exist_are_named(reach: tuple[Machine, Transport]) -> None:
    """A core list with a typo names the cores that the machine lacks, and those it has."""
    machine, transport = reach
    absent = max(ONLINE) + 1

    kind = machine.kind
    assert isinstance(kind, (Local, SSH))

    results = _results(attrs.evolve(machine, kind=attrs.evolve(kind, cores=(0, absent))), transport)

    assert _steps(results)[-1] == (CheckStep.cores, CheckFailed)
    assert results[-1].message.startswith(f"The cores {absent} don't exist on server")


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes into any folder")
def test_a_workspace_that_can_t_be_made_fails(
    reach: tuple[Machine, Transport], tmp_path: Path
) -> None:
    """The reason of mkdir is kept for the details."""
    machine, transport = reach
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o500)
    try:
        results = _results(
            attrs.evolve(machine, workspace=remote_path(locked / "workspace")), transport
        )
    finally:
        locked.chmod(0o700)

    assert _steps(results)[-1] == (CheckStep.workspace, CheckFailed)
    assert "Permission denied" in _failed(results[-1]).output


def test_a_workspace_open_to_others_is_a_warning(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None]
) -> None:
    """The run folders stay private: the checks go on, and the help makes the workspace private.

    A free space that can't be read is said so.
    """
    machine, transport = reach
    workspace = Path(machine.workspace.as_posix())
    workspace.mkdir()
    workspace.chmod(0o755)
    on_path("df", "exit 1\n")

    results = _results(machine, transport)

    warning = next(result for result in results if result.step is CheckStep.workspace)
    assert isinstance(warning, CheckWarning)
    assert "(mode 755), free space unknown" in warning.message
    assert _commands(warning) == [f"chmod 700 {workspace}"]
    assert results[-1].step is CheckStep.ready


def test_a_folder_mode_that_can_t_be_read_is_no_warning(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None]
) -> None:
    """Without ``stat``, the mode is unknown: the workspace is checked as written to only."""
    machine, transport = reach
    on_path("stat", "exit 1\n")

    results = _results(machine, transport)

    assert _steps(results)[-1] == (CheckStep.ready, CheckSucceeded)


# ---------------------------------------------------------------------------------------------
# Environments and the app's checks


def _with_environment(
    machine: Machine, setup: tuple[str, ...], path: Optional[PurePosixPath] = None
) -> Machine:
    environment = machine.environments[0]
    environment = attrs.evolve(environment, setup=setup, path=path or environment.path)
    return attrs.evolve(machine, environments=(environment,))


def test_the_probe_runs_after_the_setup_and_reads_only_its_own_output(
    reach: tuple[Machine, Transport],
) -> None:
    """The setup lines change the probe's environment; their output never reads as the version."""
    machine, transport = reach
    # a sourced script may change the positional arguments
    machine = _with_environment(
        machine, ("echo loading the solver", "export SOLVER_VERSION=2.1", "set -- x")
    )
    probe = Command("sh", ("-c", 'echo "$SOLVER_VERSION"'))

    results = _results(machine, transport, Hooks(probe))

    environment = next(result for result in results if result.step is CheckStep.environment)
    assert (_succeeded(environment).found, environment.subject) == ("2.1", "dev")
    assert results[-1].message == "ready: 2 cores, dev — 2.1"
    assert found_versions(results) == {"dev": "2.1"}


def test_without_a_probe_the_environment_s_folder_is_checked(
    reach: tuple[Machine, Transport],
) -> None:
    """An app without a version probe gets the environments' names alone."""
    machine, transport = reach

    results = _results(machine, transport, Hooks(probe=None))

    assert results[-1].message == "ready: 2 cores, dev"
    assert list(check_machine(machine, transport, timeout=30))[-1].message == results[-1].message
    assert found_versions(results) == {}


@pytest.mark.parametrize(
    ("path", "probe", "message"),
    [
        (
            PurePosixPath("/nonexistent/solver"),
            None,
            "The folder of the environment dev, /nonexistent/solver, doesn't exist on server.",
        ),
        (
            None,
            Command("sh", ("-c", "echo 'solver: not found' >&2; exit 127")),
            "The version of the environment dev couldn't be read.",
        ),
        (None, Command("true"), "The version probe of the environment dev wrote nothing."),
    ],
)
def test_an_environment_that_fails_shows_its_setup_s_output(
    reach: tuple[Machine, Transport],
    path: Optional[PurePosixPath],
    probe: Optional[Command],
    message: str,
) -> None:
    """The help points at the output: the setup's lines and the probe's error.

    An app's check of the environment that passes leaves the environment's failure shown.
    """
    machine, transport = reach
    machine = _with_environment(machine, ("echo loading",), path)
    checks = [ExtraCheck("solver in dev", Command("true"), environment="dev")]

    results = _results(machine, transport, Hooks(probe, checks))

    assert _steps(results)[-1] == (CheckStep.environment, CheckFailed)
    assert results[-1].message == message
    assert "loading" in _failed(results[-1]).output


def test_a_missing_environment_folder_s_help_makes_it(reach: tuple[Machine, Transport]) -> None:
    """The help's command, run on the machine as given, makes the folder: the test then passes."""
    machine, transport = reach
    folder = machine.workspace.parent / "fake solver"  # a space: the command quotes it
    machine = _with_environment(machine, (), folder)

    failed = _failed(_results(machine, transport, Hooks(probe=None))[-1])
    for command in _commands(failed):
        assert transport.run(["sh", "-c", command], timeout=30).returncode == 0

    assert failed.step is CheckStep.environment
    assert _commands(failed) == [f"mkdir -p '{folder}'"]
    assert _results(machine, transport, Hooks(probe=None))[-1].step is CheckStep.ready


def test_an_app_check_of_an_environment_shows_its_help_before_the_probe_fails(
    reach: tuple[Machine, Transport],
) -> None:
    """A solver missing from the environment fails the app's check, with the app's help."""
    machine, transport = reach
    help_lines = (HelpLine("Install the solver in the environment's bin."),)
    missing = Command("sh", ("-c", "command -v fake-solver"))
    checks = [ExtraCheck("solver in dev", missing, environment="dev", help=help_lines)]

    results = _results(machine, transport, Hooks(Command("fake-solver", ("--version",)), checks))

    assert _steps(results)[-1] == (CheckStep.extra, CheckFailed)
    assert (results[-1].subject, _failed(results[-1]).help) == ("solver in dev", help_lines)


def test_an_app_check_that_fails_shows_its_help(reach: tuple[Machine, Transport]) -> None:
    """The app's check runs in its environment; its failure stops before the memory cap."""
    machine, transport = reach
    help_lines = (HelpLine("Install the solver in the environment's bin."),)
    checks = [
        ExtraCheck("solver in dev", Command("sh", ("-c", 'test -n "$IN_DEV"')), environment="dev"),
        ExtraCheck("missing", Command("false"), help=help_lines),
    ]
    machine = _with_environment(machine, ("export IN_DEV=1",))

    results = _results(machine, transport, Hooks(checks=checks))

    assert _steps(results)[-2:] == [
        (CheckStep.extra, CheckSucceeded),
        (CheckStep.extra, CheckFailed),
    ]
    assert (results[-1].subject, _failed(results[-1]).help) == ("missing", help_lines)


def test_a_text_without_values_keeps_its_braces() -> None:
    """A plain text of an app is no template: ``${HOME}`` in it is shown as it is."""
    assert Message("Set ${HOME} first.") == "Set ${HOME} first."


def test_an_app_check_in_an_environment_the_machine_lacks_fails(
    reach: tuple[Machine, Transport],
) -> None:
    """The machine's environments changed since the app wrote its check: it says which."""
    machine, transport = reach
    checks = [ExtraCheck("solver", Command("true"), environment="stable")]

    results = _results(machine, transport, Hooks(checks=checks))

    assert _steps(results)[-1] == (CheckStep.extra, CheckFailed)
    assert results[-1].message == (
        "The check solver needs the environment stable, which server lacks."
    )


# ---------------------------------------------------------------------------------------------
# The memory cap, and a command that doesn't answer


def test_without_systemd_run_memory_isn_t_capped(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None]
) -> None:
    """A warning, not a failure: the machine runs, without a memory cap."""
    machine, transport = reach
    on_path("systemd-run", 'echo "Failed to connect to bus: No medium found" >&2; exit 1\n')

    results = _results(machine, transport)

    assert _steps(results)[-2:] == [
        (CheckStep.memory_cap, CheckWarning),
        (CheckStep.ready, CheckSucceeded),
    ]
    assert "Failed to connect to bus" in _warning(results[-2]).output


def test_systemd_run_is_checked_with_the_properties_of_a_run(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None]
) -> None:
    """A systemd that refuses a run's property, such as an old one, caps no run: it warns."""
    machine, transport = reach
    on_path(
        "systemd-run",
        'case " $* " in *" MemorySwapMax=0 "*) echo "Unknown assignment: MemorySwapMax=0" >&2\n'
        "exit 1;; esac\n",
    )

    results = _results(machine, transport)

    assert "Unknown assignment" in _warning(results[-2]).output


def test_a_scope_with_a_memory_limit_caps_memory(
    reach: tuple[Machine, Transport], scope: Callable[[str, dict[str, str]], None]
) -> None:
    """The limit is read in the scope, through the machine's shell: its quoting must hold."""
    machine, transport = reach
    scope("0::/user/run.scope\n", {"user/run.scope/memory.max": "1073741824\n"})

    results = _results(machine, transport)

    assert _succeeded(results[-2]).message == "Memory can be capped."


def test_a_systemd_run_that_sets_no_limit_warns_with_its_own_help(
    reach: tuple[Machine, Transport], scope: Callable[[str, dict[str, str]], None]
) -> None:
    """In cgroup v1, ``systemd-run`` works and limits nothing: a user session changes nothing."""
    machine, transport = reach
    scope("5:memory:/user\n1:name=systemd:/user/run.scope\n", {})

    results = _results(machine, transport)

    assert _steps(results)[-2:] == [
        (CheckStep.memory_cap, CheckWarning),
        (CheckStep.ready, CheckSucceeded),
    ]
    warning = _warning(results[-2])
    assert "systemd-run --user works, but sets no memory limit" in str(warning.message)
    assert "needs cgroup v2" in warning.help[0].text
    assert warning.help[1].text == "systemd.unified_cgroup_hierarchy=1"
    assert _commands(warning) == []  # a kernel parameter isn't a command to run
    assert "sets no memory limit here" in warning.output


def test_a_memory_cgroup_that_works_caps_memory_without_systemd_run(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """The step checks the machine's cgroup alone: a plain folder takes its files as one."""
    machine, transport = reach
    on_path("systemd-run", "exit 1\n")
    cgroups = tmp_path / "cgroups"
    cgroups.mkdir()
    (cgroups / "cgroup.procs").touch()

    results = _results(attrs.evolve(machine, memory_cgroup=remote_path(cgroups)), transport)

    assert _steps(results)[-2:] == [
        (CheckStep.memory_cap, CheckSucceeded),
        (CheckStep.ready, CheckSucceeded),
    ]
    assert results[-2].message == f"Memory can be capped in {remote_path(cgroups)}."
    # its files keep a plain folder, which a cgroup never holds
    (check,) = (child for child in cgroups.iterdir() if child.is_dir())
    assert (check / "memory.max").read_text() == "1M\n"
    assert (check / "cgroup.procs").read_text().strip().isdigit()


@pytest.mark.parametrize(
    ("folder", "systemd_run"),
    [("missing", None), ("not-a-cgroup", None), ("missing", "exit 1\n")],
    ids=["missing", "not-a-cgroup", "without-systemd-run"],
)
def test_a_memory_cgroup_that_doesn_t_work_warns_with_its_help(
    reach: tuple[Machine, Transport],
    on_path: Callable[[str, str], None],
    tmp_path: Path,
    folder: str,
    systemd_run: Optional[str],
) -> None:
    """A warning that says whether ``systemd-run --user`` caps the runs in its place.

    A folder without ``cgroup.procs``, such as a workspace given by mistake, isn't a cgroup.
    """
    machine, transport = reach
    then = "Runs are capped by systemd-run --user instead."
    if systemd_run is not None:
        on_path("systemd-run", systemd_run)
        then = "systemd-run --user can't cap it either: memory is not capped on this machine."
    (tmp_path / "not-a-cgroup").mkdir()
    cgroup = remote_path(tmp_path / folder)

    results = _results(attrs.evolve(machine, memory_cgroup=cgroup), transport)

    warning = _warning(results[-2])
    assert warning.message == (
        f"Memory can't be capped in {cgroup}: the account can't make a cgroup there and move a "
        f"process into it. {then}"
    )
    assert "memory controller in its cgroup.subtree_control" in warning.help[0].text
    assert "SSH sessions must start in a cgroup under it" in warning.help[1].text
    assert warning.output == f"{cgroup} is not a cgroup: it has no cgroup.procs."
    assert list((tmp_path / "not-a-cgroup").iterdir()) == []


def test_an_app_that_never_caps_memory_skips_the_memory_cap(
    reach: tuple[Machine, Transport], on_path: Callable[[str, str], None]
) -> None:
    """No warning about a cap that the app's runs never ask for, where systemd-run fails."""
    machine, transport = reach
    on_path("systemd-run", "exit 1\n")

    results = _results(machine, transport, Hooks(caps_memory=False))

    assert CheckStep.memory_cap not in [result.step for result in results]
    assert _steps(results)[-1] == (CheckStep.ready, CheckSucceeded)


def test_a_step_that_doesn_t_answer_ends_the_checks(reach: tuple[Machine, Transport]) -> None:
    """A command past its timeout fails its step, named by its environment."""
    machine, transport = reach

    results = list(check_machine(machine, transport, Hooks(Command("sleep", ("30",))), timeout=1))

    assert _steps(results)[-1] == (CheckStep.environment, CheckFailed)
    assert (results[-1].message, results[-1].subject) == (
        "server didn't answer within 1 s.",
        "dev",
    )


# ---------------------------------------------------------------------------------------------
# The command of a terminal


def test_the_command_shows_each_step_and_its_help(
    reach: tuple[Machine, Transport], capsys: pytest.CaptureFixture[str]
) -> None:
    """A machine with a warning is ready: the code is 0. A step that fails gives 1."""
    machine, _ = reach
    workspace = Path(machine.workspace.as_posix())
    workspace.mkdir()
    workspace.chmod(0o755)
    other = attrs.evolve(machine, name="other")
    check = ExtraCheck(
        "solver",
        Command("sh", ("-c", "echo no licence; echo ask; exit 1")),
        help=(HelpLine("Install the solver.\nIts licence too."),),
    )

    assert run_check_command([other, machine], "server", Hooks()) == 0
    ready = capsys.readouterr()
    assert run_check_command([other, machine], "server", Hooks(checks=[check])) == 1
    failed = capsys.readouterr()

    assert "\nok       server runs Linux, with the tools it needs.\n" in f"\n{ready.out}"
    assert "\nwarning  Other accounts can open the workspace" in ready.out
    assert (
        f"\n         Make the workspace private:\n         $ chmod 700 {workspace}\nok       "
    ) in ready.out
    assert ready.out.endswith("\nok       ready: 2 cores, dev — fake solver 1.0\n")
    assert failed.out.endswith(
        "\nFAILED   The check solver failed on server.\n"
        "         Install the solver.\n"
        "         Its licence too.\n"
        "         Output:\n"
        "           no licence\n"
        "           ask\n"
    )
    assert (ready.err, failed.err) == ("", "")


def test_the_command_writes_each_step_as_it_ends_in_any_encoding(
    reach: tuple[Machine, Transport], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through a pipe too, the steps show while the next one runs. An old console can't fail it."""
    machine, _ = reach
    written = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(written, encoding="ascii"))
    seen: list[bytes] = []

    class Watching(Hooks):
        @override
        def version_probe(self, environment: Environment) -> Optional[Command]:
            seen.append(written.getvalue())
            return super().version_probe(environment)

    assert run_check_command([machine], "server", Watching()) == 0

    (before_the_environment,) = seen
    assert b"The tmpdir" in before_the_environment.splitlines()[-1]
    assert written.getvalue().endswith(b"ready: 2 cores, dev \\u2014 fake solver 1.0\n")


@pytest.mark.parametrize(
    ("name", "said"),
    [
        ("sever", "No machine is named 'sever'. The machines: here, wsl.\n"),
        ("wsl", "The machine 'wsl' is a WSL machine, which this version can't reach yet.\n"),
    ],
)
def test_a_command_that_can_t_start_the_test_says_why(
    capsys: pytest.CaptureFixture[str], name: str, said: str
) -> None:
    """The code isn't that of a step that failed, and the standard output stays empty."""
    folder = PurePosixPath("/tmp/app")  # noqa: S108 (never used: nothing runs)
    here = Machine(name="here", kind=Local(), workspace=folder, tmpdir=folder, environments=())
    wsl = attrs.evolve(here, name="wsl", kind=WSL(address="Ubuntu", cores=(0,)))

    assert run_check_command([here, wsl], name) == 2

    assert capsys.readouterr() == ("", said)


# ---------------------------------------------------------------------------------------------
# A SLURM cluster


@pytest.fixture
def cluster(fake_ssh: Path, tmp_path: Path) -> Iterator[tuple[Machine, FakeSlurm]]:
    """Return a cluster whose login node is the fake ``ssh``'s folder, and its fake SLURM."""
    machine = Machine(
        name="cluster",
        kind=Slurm(address="login", partition="main"),
        workspace=remote_path(fake_ssh / "workspace"),
        tmpdir=PurePosixPath("/on/the/nodes/only"),
        environments=(Environment(name="dev", path=PurePosixPath(sys.prefix)),),
    )
    with fake_slurm(tmp_path / "slurm") as slurm:
        yield machine, slurm


def test_a_cluster_is_tried_without_a_run(cluster: tuple[Machine, FakeSlurm]) -> None:
    """``sbatch --test-only`` tries the options; the caps and the cores are SLURM's.

    The temporary folder is on the nodes: the login node can't make it.
    """
    machine, slurm = cluster

    results = _results(machine, SSHTransport("login"))

    assert _steps(results) == [
        (step, CheckSucceeded)
        for step in (
            CheckStep.ssh_client,
            CheckStep.login,
            CheckStep.system,
            CheckStep.scheduler,
            CheckStep.cores,
            CheckStep.workspace,
            CheckStep.environment,
            CheckStep.ready,
        )
    ]
    assert results[4].message == f"The nodes of cluster have up to {os.cpu_count()} cores."
    assert results[-1].message == "ready: dev — fake solver 1.0"
    assert found_cores(results) is None
    assert slurm.options("run-1") == ()
    without = attrs.evolve(machine, environments=())
    assert _results(without, SSHTransport("login"))[-1].message == "ready"


def test_a_partition_that_the_cluster_lacks_fails_with_the_names_it_has(
    cluster: tuple[Machine, FakeSlurm],
) -> None:
    """The words of ``sbatch`` show, and the user reads which partitions to choose from."""
    machine, _ = cluster
    wrong = attrs.evolve(machine, kind=Slurm(address="login", partition="nope"))

    *_, result = _results(wrong, SSHTransport("login"))

    assert isinstance(result, CheckFailed)
    assert result.step is CheckStep.scheduler
    assert "invalid partition specified: nope" in result.output
    assert any(line.text == "The cluster's partitions: main." for line in result.help)


def test_a_slurm_that_is_too_old_fails_the_test(
    cluster: tuple[Machine, FakeSlurm], on_path: Callable[[str, str], None]
) -> None:
    """It can say that a killed run completed: the user reads the version, and what is needed."""
    on_path("scontrol", "echo 'SLURM_VERSION           = 17.11.0'")

    *_, result = _results(cluster[0], SSHTransport("login"))

    assert isinstance(result, CheckFailed)
    assert result.step is CheckStep.scheduler
    assert result.message == (
        "SLURM 17.11.0 on cluster is too old: ComposeUI HPC needs 17.11.1 or newer."
    )


def test_nodes_that_can_t_take_a_run_now_are_a_warning(
    cluster: tuple[Machine, FakeSlurm],
) -> None:
    """The nodes can be down for a maintenance: the machine's settings may be right."""
    machine, slurm = cluster
    slurm.refuse("Requested node configuration is not available")

    results = _results(machine, SSHTransport("login"))

    assert (CheckStep.scheduler, CheckWarning) in _steps(results)
    assert _steps(results)[-1] == (CheckStep.ready, CheckSucceeded)


def test_a_cluster_without_accounts_is_a_warning(cluster: tuple[Machine, FakeSlurm]) -> None:
    """Without them, a run that SLURM ends can stay without its reason."""
    machine, slurm = cluster
    slurm.account("disabled")

    results = _results(machine, SSHTransport("login"))

    warning = next(result for result in results if isinstance(result, CheckWarning))
    assert warning.message == "SLURM shows no accounts of its jobs on cluster."


def test_a_controller_that_doesn_t_answer_fails_the_test(
    cluster: tuple[Machine, FakeSlurm],
) -> None:
    """The output says why, and the help gives a command to try."""
    machine, slurm = cluster
    slurm.stop()

    *_, result = _results(machine, SSHTransport("login"))

    assert isinstance(result, CheckFailed)
    assert "Unable to contact slurm controller" in result.output


def test_a_machine_without_slurm_s_commands_says_which_are_missing(
    fake_ssh: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Such as the address of another machine than the login node.

    A login shell can give the commands when ``PATH`` doesn't: here its ``PATH`` is the same.
    """
    monkeypatch.setenv("BASH_ENV", "")
    (fake_ssh / ".bash_profile").write_text(f"PATH={shlex.quote(os.environ['PATH'])}\n")
    machine = Machine(
        name="cluster",
        kind=Slurm(address="login"),
        workspace=remote_path(tmp_path / "workspace"),
        tmpdir=remote_path(tmp_path),
    )

    *_, result = _results(machine, SSHTransport("login"))

    assert isinstance(result, CheckFailed)
    assert result.message == (
        "cluster lacks these commands of SLURM: sbatch, squeue, scancel, sinfo, sacct."
    )


def test_nodes_whose_cores_can_t_be_counted_leave_their_step_out(
    cluster: tuple[Machine, FakeSlurm], on_path: Callable[[str, str], None]
) -> None:
    """The test goes on: SLURM alone needs to know the cores."""
    on_path("sinfo", 'case "$*" in *%R*) echo main;; esac')

    results = _results(cluster[0], SSHTransport("login"))

    assert CheckStep.cores not in [result.step for result in results]
    assert results[-1].step is CheckStep.ready
