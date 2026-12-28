"""The provider of a SLURM cluster, on the fake SLURM: what the shared contract tests can't see.

The queue, the end that SLURM gives a job, the answers that it loses, and what each means for the
state of a run (ROADMAP §9). ``tests/slurm/`` runs the main cases on a real SLURM.
"""

from __future__ import annotations

import ctypes
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Optional

import attrs
import pytest

from composeui_hpc.runner import slurm_remote
from composeui_hpc.runner.bookings import BookingError
from composeui_hpc.runner.model import (
    Command,
    EarlierInput,
    Environment,
    ExecutionState,
    Local,
    Resources,
    RunRef,
    UnsupportedResourcesError,
)
from composeui_hpc.runner.providers import (
    PlainProvider,
    ProviderError,
    RequestRefusedError,
    RunTakenOverError,
    SlurmProvider,
    provider_for,
)
from composeui_hpc.runner.providers.shared import GONE_REASON
from composeui_hpc.runner.runfolder import RequestFile
from composeui_hpc.runner.serialization import NewerFormatError, from_versioned_json
from tests.contract.conftest import slurm_provider
from tests.contract.runs import (
    DEADLINE_S,
    GATE,
    booked,
    folder_of,
    make_attempt,
    start,
    wait_for_state,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from composeui_hpc.runner.model import Attempt, RunState
    from composeui_hpc.testing import FakeSlurm

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the fake SLURM reads /proc")

if sys.platform == "linux":
    from composeui_hpc.testing._slurm import Cluster

_ANY = Resources()
_HELD = ("--wait-for", f"../{GATE}")
# it writes "saved" for each TERM, takes a moment to save, then ends with 0
_SAVES = "trap 'echo saved; sleep 0.3; exit 0' TERM; echo ready; while :; do sleep 0.02; done"

# it leaves a process that ignores TERM, then ends with the code of its first argument once told
_LEAVES = f"""(trap '' TERM; while [ -e ../request.json ]; do sleep 0.02; done) &
trap 'exit $1' TERM; echo ready; until [ -e ../{GATE} ]; do sleep 0.02; done; exit "$1\""""

# a command of the fake SLURM, behind the one that a test puts first on PATH
_REAL = 'PATH=${{PATH#*:}} exec {} "$@"'


@pytest.fixture
def cluster(fake_ssh: Path, tmp_path: Path) -> Iterator[tuple[SlurmProvider, FakeSlurm]]:
    """Return the provider of a fake cluster, and its fake SLURM."""
    with slurm_provider(fake_ssh, tmp_path / "slurm") as given:
        yield given


@pytest.fixture
def provider(cluster: tuple[SlurmProvider, FakeSlurm]) -> SlurmProvider:
    """Return the provider of the fake cluster."""
    return cluster[0]


@pytest.fixture
def slurm(cluster: tuple[SlurmProvider, FakeSlurm]) -> FakeSlurm:
    """Return the fake SLURM."""
    return cluster[1]


def _wait_until(done: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + DEADLINE_S
    while not done():
        if time.monotonic() > deadline:
            raise AssertionError(what)
        time.sleep(0.02)


def _logged(ref: RunRef, text: str) -> None:
    """Wait until the run has written ``text``."""
    log = folder_of(ref) / "run" / "log"
    _wait_until(lambda: log.exists() and text in log.read_text("utf-8"), f"no {text!r} in {log}")


def _held(provider: SlurmProvider) -> RunRef:
    """Start a run that goes on until the test ends it, and wait for its command."""
    ref = start(provider, *_HELD)
    _logged(ref, "waiting for")
    return ref


def _long_ago(ref: RunRef, name: str) -> None:
    """Move a file's time back: what a compute node writes is no longer late."""
    before = time.time() - 180
    os.utime(folder_of(ref) / name, (before, before))


def _killed(provider: SlurmProvider, slurm: FakeSlurm, state: str = "NODE_FAIL") -> RunRef:
    """Return a run whose job ended with ``state`` before any process could write its end."""
    ref = _held(provider)
    slurm.end(ref.folder.name, state)
    _wait_until(lambda: not _shown(provider, ref), "the job never left the queue")
    return ref


def _shown(provider: SlurmProvider, ref: RunRef) -> bool:
    """Return whether the fake ``squeue`` shows the run's job as going on."""
    asked = ["squeue", "-h", "-n", f"chpc-{ref.folder.name}", "-o", "%T"]
    done = provider.transport.run(asked, timeout=DEADLINE_S)
    return any(word in done.stdout.decode() for word in ("PENDING", "RUNNING", "COMPLETING"))


def _state(provider: SlurmProvider, ref: RunRef) -> RunState:
    return provider.states([ref])[ref]


# ---------------------------------------------------------------------------------------------
# The submission


def test_the_job_gets_the_request_s_resources_and_the_machine_s_settings(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The machine's options come first: SLURM keeps the last one of a name.

    SLURM's limit is 5 min above the run's: ``watch.py`` ends the command first.
    """
    kind = attrs.evolve(
        provider.cluster,
        partition="main",
        account="beams",
        qos="short",
        constraint="intel",
        options=("--gres=gpu:1", "--mem=1M", "--nodes=2"),
    )
    other = SlurmProvider(attrs.evolve(provider.machine, kind=kind), provider.transport)
    resources = Resources(ranks=4, threads=2, memory_mb=2000, time_limit_s=3601)
    attempt = make_attempt(other)
    request = attrs.evolve(attempt.request, resources=resources)

    other.start(attrs.evolve(attempt, request=request))

    options = slurm.options("run-1")
    last = {option.split("=")[0]: option for option in options}
    assert options.index("--mem=1M") < options.index("--mem=2000M")
    assert {last[name] for name in last if name not in {"--job-name", "--output"}} == {
        "--gres=gpu:1",
        "--mem=2000M",
        "--nodes=2",
        "--partition=main",
        "--account=beams",
        "--qos=short",
        "--constraint=intel",
        "--open-mode=append",
        "--no-requeue",
        "--ntasks=4",
        "--cpus-per-task=2",
        "--time=66",
    }


def test_a_refused_submission_keeps_its_reason_and_can_be_launched_again(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """A quota or a wrong account: the run waits, and shows the words of ``sbatch``."""
    attempt = make_attempt(provider)
    ref = RunRef("server", attempt.folder)
    slurm.refuse("Invalid account or account/partition combination specified")

    with pytest.raises(ProviderError, match="Invalid account"):
        provider.start(attempt)

    refused = _state(provider, ref)
    assert refused.execution is ExecutionState.waiting_for_cores
    assert "Invalid account" in (refused.reason or "")
    slurm.work()
    provider.launch(attempt)
    wait_for_state(provider, ref, ExecutionState.completed)


def _versions(
    on_path: Callable[[str, str], None], controller: Optional[str], commands: str
) -> None:
    """Give the controller's version, ``None`` when it is hidden, and what ``sbatch`` prints."""
    answer = "exit 1" if controller is None else f"echo 'SLURM_VERSION           = {controller}'"
    on_path("scontrol", answer)
    version = f'[ "$1" != --version ] || {{ echo "{commands}"; exit; }}\n'
    on_path("sbatch", version + _REAL.format("sbatch"))


@pytest.mark.parametrize(
    ("controller", "commands"),
    [
        ("17.11.0", "slurm 22.05.8"),
        (None, "slurm-wlm 17.02.11"),
    ],
)
def test_a_slurm_that_can_take_a_killed_run_for_a_completed_one_gets_no_run(
    cluster: tuple[SlurmProvider, FakeSlurm],
    on_path: Callable[[str, str], None],
    controller: Optional[str],
    commands: str,
) -> None:
    """The controller's version decides, else that of the commands."""
    provider, slurm = cluster
    _versions(on_path, controller, commands)
    attempt = make_attempt(provider)

    with pytest.raises(ProviderError, match=r"is too old: ComposeUI HPC needs 17\.11\.1 or newer"):
        provider.start(attempt)

    state = _state(provider, RunRef("server", attempt.folder))
    assert state.execution is ExecutionState.waiting_for_cores
    assert "is too old" in (state.reason or "")
    assert slurm.options("run-1") == ()


@pytest.mark.parametrize(
    ("controller", "commands"),
    [
        ("17.11.1-2", "slurm 17.02.11"),
        ("20.02.0", "slurm 20.02.0"),
        (None, "slurm-22.05.8"),
        (None, "the site's own build"),
    ],
)
def test_a_slurm_that_is_new_enough_or_of_an_unknown_version_gets_the_run(
    provider: SlurmProvider,
    on_path: Callable[[str, str], None],
    controller: Optional[str],
    commands: str,
) -> None:
    """A cluster that hides its version can work: it isn't refused."""
    _versions(on_path, controller, commands)

    ref = start(provider)

    wait_for_state(provider, ref, ExecutionState.completed)


def test_a_login_node_without_scontrol_gets_the_run(provider: SlurmProvider) -> None:
    """The version of ``sbatch`` is enough."""
    Path(shutil.which("scontrol") or "").unlink()

    ref = start(provider)

    wait_for_state(provider, ref, ExecutionState.completed)


def test_a_submission_whose_answer_is_lost_runs_once(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The job is found by its name: no second one is submitted."""
    slurm.lose_answers()
    attempt = make_attempt(provider)

    ref = provider.start(attempt)

    with pytest.raises(BookingError, match="started already"):
        provider.launch(attempt)
    wait_for_state(provider, ref, ExecutionState.completed)
    assert len(Cluster(slurm.folder).jobs()) == 1


def test_a_job_whose_submission_looked_like_a_refusal_is_the_run_s(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """``sbatch`` failed for its caller, and ``squeue`` showed the job later: the run computes."""
    slurm.hold()
    attempt = make_attempt(provider, *_HELD)
    ref = provider.start(attempt)
    (folder_of(ref) / "launched").unlink()  # as after a refusal
    slurm.go()
    _logged(ref, "waiting for")

    assert _state(provider, ref).execution is ExecutionState.running
    with pytest.raises(BookingError, match="started already"):
        provider.launch(attempt)
    provider.cancel(ref)
    assert _state(provider, ref).execution is ExecutionState.canceled


def test_a_cancel_after_what_looked_like_a_refusal_leaves_no_job_in_the_queue(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The run shows as refused, and its job waits in SLURM all the same."""
    slurm.hold()
    ref = start(provider)
    (folder_of(ref) / "launched").unlink()
    (folder_of(ref) / "cannot_start").write_text("SLURM refuses the run: late")

    with pytest.raises(ProviderError):
        provider.remove(ref)
    provider.cancel(ref)

    assert not _shown(provider, ref)
    assert _state(provider, ref).execution is ExecutionState.canceled


def test_a_submission_without_a_controller_starts_nothing(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """``squeue`` can't say whether the run is in the queue: it isn't submitted."""
    slurm.stop()

    with pytest.raises(ProviderError, match="Unable to contact slurm controller"):
        provider.start(make_attempt(provider))

    slurm.work()
    assert slurm.options("run-1") == ()


def test_a_job_that_slurm_never_got_becomes_unknown_then_a_cancel_ends_the_doubt(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """``sbatch`` was cut before the job was there: the run says so, not that it failed."""
    attempt = make_attempt(provider)
    ref = RunRef("server", attempt.folder)
    slurm.refuse("Socket timed out on send/recv operation")
    with pytest.raises(ProviderError, match="may be submitted"):
        provider.start(attempt)
    early = _state(provider, ref).execution
    _long_ago(ref, "launched")

    late = _state(provider, ref)
    with pytest.raises(ProviderError, match="goes on"):
        provider.remove(ref)  # a job can still show
    provider.cancel(ref)

    assert (early, late.execution) == (ExecutionState.submitting, ExecutionState.unknown)
    assert "Cancel the run" in (late.reason or "")
    assert _state(provider, ref).execution is ExecutionState.canceled


def test_slurm_s_commands_are_found_as_a_login_shell_finds_them(
    provider: SlurmProvider, fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command that ``ssh`` runs reads no profile: many clusters give SLURM's ``PATH`` there."""
    path = os.environ["PATH"].split(os.pathsep)
    login = os.pathsep.join(path)
    profile = f"echo Welcome\nexport PATH={shlex.quote(login)} SLURM_CONF=/etc/ours.conf\n"
    (fake_ssh / ".bash_profile").write_text(profile)
    real = Path(shutil.which("sbatch") or "")
    real.write_text(real.read_text().replace("\n", '\necho "$SLURM_CONF" > conf\n', 1))
    without = [folder for folder in path if folder != str(real.parent)]
    monkeypatch.setenv("PATH", os.pathsep.join(without))

    ref = start(provider)

    wait_for_state(provider, ref, ExecutionState.completed)
    assert (folder_of(ref) / "conf").read_text() == "/etc/ours.conf\n"


def test_a_login_shell_that_says_nothing_leaves_slurm_s_commands_missing(
    provider: SlurmProvider, fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such as a profile that starts another shell with ``exec``."""
    tools = str(Path(shutil.which("squeue") or "").parent)
    path = os.environ["PATH"].split(os.pathsep)
    monkeypatch.setenv("PATH", os.pathsep.join(folder for folder in path if folder != tools))
    (fake_ssh / ".bash_profile").write_text("exec true\n")

    with pytest.raises(ProviderError, match="isn't found on the login node"):
        start(provider)


def test_the_user_s_own_defaults_of_sbatch_hold_where_the_machine_says_nothing(
    provider: SlurmProvider,
    on_path: Callable[[str, str], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only those that say where a run goes: an array would make several jobs of one run."""
    on_path("sbatch", "env | grep ^SBATCH_ | sort > sbatch_env\n" + _REAL.format("sbatch"))
    given = {"ACCOUNT": "mine", "PARTITION": "other", "ARRAY_INX": "1-3"}
    for name, value in given.items():
        monkeypatch.setenv(f"SBATCH_{name}", value)
    kind = attrs.evolve(provider.cluster, partition="main")
    named = SlurmProvider(attrs.evolve(provider.machine, kind=kind), provider.transport)

    ref = start(named)

    assert (folder_of(ref) / "sbatch_env").read_text() == "SBATCH_ACCOUNT=mine\n"


def test_a_file_system_without_hard_links_still_gives_one_claim(
    provider: SlurmProvider,
    on_path: Callable[[str, str], None],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The job makes its claim by ``noclobber``, and the login node makes its own once only."""

    def no_link(*_: object) -> None:
        raise PermissionError

    on_path("ln", "exit 1")
    monkeypatch.setattr(os, "link", no_link)

    ref = start(provider)

    wait_for_state(provider, ref, ExecutionState.completed)
    assert slurm_remote.make(tmp_path, "claim", "cancel")
    assert not slurm_remote.make(tmp_path, "claim", "settled FAILED")
    assert (tmp_path / "claim").read_text() == "cancel\n"


@pytest.fixture
def late_files(monkeypatch: pytest.MonkeyPatch) -> dict[Path, Path]:
    """Return what each folder shows only once its file server was asked, as on NFS."""
    late: dict[Path, Path] = {}

    class Libc:
        """The C library, whose ``statx`` shows the file that the login node missed."""

        def __init__(self, *_: object, **__: object) -> None:
            pass

        def statx(self, _: int, name: bytes, flags: int, *__: object) -> int:
            assert flags == 0x2000  # AT_STATX_FORCE_SYNC
            hidden = late.pop(Path(os.fsdecode(name)), None)
            if hidden is not None:
                hidden.rename(Path(os.fsdecode(name)) / hidden.name)
            return 0

    monkeypatch.setattr(ctypes, "CDLL", Libc)
    return late


def _hidden(folder: Path, name: str, text: str) -> Path:
    """Return a file that a compute node wrote, and that the login node doesn't see yet."""
    folder.mkdir(exist_ok=True)
    (folder / name).write_text(text)
    return folder / name


def test_a_check_reads_the_files_that_the_login_node_missed(
    tmp_path: Path, late_files: dict[Path, Path]
) -> None:
    """NFS answers from the login node's memory for more than a minute, unless it is refused."""
    run = tmp_path / "run-1"
    run.mkdir()
    late_files[run] = _hidden(tmp_path / "node", "exit_code", "0 -\n")

    assert slurm_remote.files(run)["exit_code"] == "0 -"


def test_the_results_show_a_late_folder_in_a_late_folder(
    tmp_path: Path, late_files: dict[Path, Path]
) -> None:
    """Each folder is asked for before it is read. A link leads out of the results."""
    run = tmp_path / "run-1"
    (run / "run" / "sub").mkdir(parents=True)
    (run / "run" / "link").symlink_to(tmp_path)
    late = _hidden(tmp_path / "node", "result", "r")
    deep = tmp_path / "node" / "deep"
    deep.mkdir()
    late_files.update({run / "run" / "sub": deep, run / "run" / "sub" / "deep": late})
    late_files[tmp_path] = tmp_path / "never asked for"

    slurm_remote.refresh_results(run)

    assert (run / "run" / "sub" / "deep" / "result").read_text() == "r"
    assert list(late_files) == [tmp_path]


@pytest.mark.parametrize("name", ["command_ended", "exit_code"])
def test_a_cancel_reads_the_end_that_the_login_node_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late_files: dict[Path, Path], name: str
) -> None:
    """After its ``KILL``, or as a slow epilog keeps the job in the queue."""
    run = tmp_path / "run-1"
    run.mkdir()
    (run / "claim").write_text("job 1 node 7\n")
    late = _hidden(tmp_path / "node", name, "0 -\n")
    jobs = [slurm_remote.Job("1", "RUNNING" if name == "command_ended" else "COMPLETING")]

    def scancel(args: list[str], _: dict[str, str]) -> tuple[int, str, str]:
        if "--signal=KILL" in args:
            jobs.clear()
        return 0, "", ""

    def squeue(names: list[str], _: dict[str, str]) -> dict[str, list[slurm_remote.Job]]:
        if (not jobs or name == "exit_code") and late.exists():  # just before the job is gone
            late_files[run] = late
        return {names[0]: list(jobs)}

    monkeypatch.setattr(slurm_remote, "run", scancel)
    monkeypatch.setattr(slurm_remote, "queue", squeue)

    assert slurm_remote.end_jobs(run, "chpc-run-1", {}, 0.0, 2.0) == 0
    assert (run / "exit_code").read_text() == "0 -\n"


def test_the_file_server_is_asked_without_statx_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older cluster has none: a file made in the folder, then removed, has the same effect."""
    monkeypatch.setattr(slurm_remote, "ctypes", None)
    os.utime(tmp_path, (0, 0))

    slurm_remote.refresh(tmp_path)

    assert tmp_path.stat().st_mtime > 0
    assert list(tmp_path.iterdir()) == []


def test_results_that_can_t_be_refreshed_aren_t_listed(
    provider: SlurmProvider, on_path: Callable[[str, str], None]
) -> None:
    """A file missing from the list would be lost with the remote folder."""
    ref = start(provider)
    provider.wait(ref, poll=0.02, timeout=DEADLINE_S)
    assert [file.name.name for file in provider.results(ref).files]
    on_path("python3", f'[ "$3" != refresh ] || exit 1\n{_REAL.format("python3")}')

    with pytest.raises(ProviderError, match="couldn't be listed"):
        provider.results(ref)


def test_a_request_with_allowed_cores_is_refused(provider: SlurmProvider) -> None:
    """SLURM chooses the cores of a job."""
    attempt = make_attempt(provider)
    request = attrs.evolve(attempt.request, resources=Resources(allowed_cores=(0,)))

    with pytest.raises(UnsupportedResourcesError, match="allowed_cores"):
        provider.check(request)


def test_a_cluster_and_a_plain_machine_have_their_own_provider(provider: SlurmProvider) -> None:
    """``provider_for`` chooses; the wrong class says so before it runs anything."""
    plain = attrs.evolve(provider.machine, kind=Local())

    assert isinstance(provider_for(provider.machine), SlurmProvider)
    assert provider.free_cores() is None
    assert provider.cores() == os.cpu_count()
    with pytest.raises(ProviderError, match="provider_for"):
        PlainProvider(provider.machine, provider.transport).cores()
    with pytest.raises(RequestRefusedError, match="provider_for"):
        SlurmProvider(plain, provider.transport).cores()


def test_the_cores_of_a_partition_that_doesn_t_exist_can_t_be_counted(
    provider: SlurmProvider,
) -> None:
    """``sinfo`` shows no node: the count is an error, not 0."""
    kind = attrs.evolve(provider.cluster, partition="nope")
    wrong = SlurmProvider(attrs.evolve(provider.machine, kind=kind), provider.transport)

    with pytest.raises(ProviderError, match="couldn't be counted"):
        wrong.cores()


# ---------------------------------------------------------------------------------------------
# The queue


@pytest.mark.parametrize(
    ("word", "reason"),
    [
        ("Priority", "Other runs of the cluster come first. (SLURM: Priority)"),
        ("QOSMaxJobsPerUserLimit", "SLURM: QOSMaxJobsPerUserLimit"),
        ("None", None),
    ],
)
def test_a_run_in_the_queue_is_pending_with_slurm_s_reason(
    provider: SlurmProvider, slurm: FakeSlurm, word: str, reason: str | None
) -> None:
    """A known word gets a sentence, another one shows as it is; then the run starts."""
    slurm.hold(word)
    ref = start(provider)

    state = _state(provider, ref)

    assert (state.execution, state.native) == (ExecutionState.pending, "PENDING")
    assert state.reason == reason
    slurm.go()
    wait_for_state(provider, ref, ExecutionState.completed)


def test_a_canceled_run_leaves_the_queue_and_never_starts(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """Its command didn't run, and SLURM has no job of it left."""
    slurm.hold()
    ref = start(provider)

    provider.cancel(ref)
    slurm.go()

    assert _state(provider, ref).execution is ExecutionState.canceled
    assert not _shown(provider, ref)
    assert not (folder_of(ref) / "run" / "log").exists()


def test_a_job_that_starts_after_the_cancel_doesn_t_run_the_command(
    provider: SlurmProvider,
) -> None:
    """The cancel made the claim before the job could: ``run.sh`` ends at once."""
    ref = RunRef("server", make_attempt(provider).folder)
    provider.send(make_attempt(provider, *_HELD))
    provider.cancel(ref)

    folder = folder_of(ref)
    done = subprocess.run(
        ["env", "SLURM_JOB_ID=1", "sh", "run.sh"],  # noqa: S607
        cwd=folder,
        capture_output=True,
        check=False,
    )

    assert done.returncode == 75
    assert not (folder / "run" / "log").exists()
    assert _state(provider, ref).execution is ExecutionState.canceled
    with pytest.raises(ProviderError, match="was canceled"):
        provider.launch(make_attempt(provider, *_HELD))


def test_a_run_whose_job_ended_in_the_queue_never_ran(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """An administrator removed it: no later job of the run can start its command."""
    slurm.hold()
    ref = start(provider)

    slurm.end("run-1", "CANCELLED")

    state = _state(provider, ref)
    assert (state.execution, state.native) == (ExecutionState.canceled, "CANCELLED")
    assert (folder_of(ref) / "claim").read_text().split() == ["settled", "CANCELLED"]


@pytest.mark.parametrize(
    ("word", "reason"),
    [
        ("COMPLETED", "Its SLURM job ended before the command."),
        ("FAILED", "SLURM says that the run ended: FAILED. See slurm.log."),
    ],
)
def test_a_run_whose_job_ended_before_its_command_has_failed(
    provider: SlurmProvider, slurm: FakeSlurm, word: str, reason: str
) -> None:
    """Never ``completed``: its command didn't run."""
    slurm.hold()
    ref = start(provider)

    slurm.end("run-1", word)

    state = _state(provider, ref)
    assert (state.execution, state.reason) == (ExecutionState.failed, reason)


def test_a_run_whose_accounts_don_t_answer_keeps_its_last_state(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The job is in neither the queue nor the accounts, which may come back."""
    slurm.forget_ended_jobs()
    slurm.account("down")
    waits, computes = make_attempt(provider), make_attempt(provider, *_HELD, run_id="run-2")
    slurm.refuse("Socket timed out on send/recv operation")
    with pytest.raises(ProviderError, match="may be submitted"):
        provider.start(waits)
    slurm.work()
    ref = provider.start(computes)
    _logged(ref, "waiting for")
    slurm.end("run-2", "NODE_FAIL")
    _wait_until(lambda: not _shown(provider, ref), "the job never left the queue")
    _state(provider, ref)
    _long_ago(ref, "left_queue")

    assert provider.states([RunRef("server", waits.folder), ref]) == {}


def test_a_run_on_its_way_to_slurm_has_a_state(provider: SlurmProvider) -> None:
    """Its folder is being written, or a cancel was cut before its claim."""
    attempt = make_attempt(provider)
    provider.send(attempt)
    ref = RunRef("server", attempt.folder)
    (folder_of(ref) / "cancel_requested").touch()
    canceled = _state(provider, ref).execution
    (folder_of(ref) / "cancel_requested").unlink()
    (folder_of(ref) / "state").unlink()

    assert canceled is ExecutionState.canceled
    assert _state(provider, ref).execution is ExecutionState.submitting


def test_a_run_folder_without_its_script_says_that_the_run_can_t_be_submitted(
    provider: SlurmProvider,
) -> None:
    """Somebody emptied the folder on the machine."""
    attempt = make_attempt(provider)
    provider.send(attempt)
    (folder_of(RunRef("server", attempt.folder)) / "run.sh").unlink()

    with pytest.raises(ProviderError, match=r"run\.sh"):
        provider.launch(attempt)


@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root writes everywhere")
def test_a_folder_that_takes_no_new_file_never_shows_a_run_that_has_ended_as_running(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """As on a full disk: the state says why, and changes once the folder takes files again."""
    slurm.hold()
    ref = start(provider)
    slurm.end("run-1", "FAILED")
    folder_of(ref).chmod(0o500)
    try:
        state = _state(provider, ref)
    finally:
        folder_of(ref).chmod(0o700)

    assert state.execution is ExecutionState.unknown
    assert "is the disk full?" in (state.reason or "")
    assert _state(provider, ref).execution is ExecutionState.failed


@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root writes everywhere")
def test_a_cancel_empties_the_queue_also_when_the_folder_takes_no_new_file(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The cancel fails, as nothing could note it, and works once the folder takes files."""
    slurm.hold()
    ref = start(provider)
    folder_of(ref).chmod(0o500)
    try:
        with pytest.raises(ProviderError, match="couldn't be canceled"):
            provider.cancel(ref)
        assert not _shown(provider, ref)
    finally:
        folder_of(ref).chmod(0o700)

    provider.cancel(ref)

    assert _state(provider, ref).execution is ExecutionState.canceled


@pytest.mark.parametrize("answers", [True, False])
def test_a_run_whose_cancel_was_cut_can_be_removed(
    provider: SlurmProvider,
    slurm: FakeSlurm,
    on_path: Callable[[str, str], None],
    answers: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """It shows as canceled, so nothing can cancel it again: its job leaves with the folder.

    Without an answer of SLURM, the job stays in the queue.
    """
    slurm.hold()
    ref = start(provider)
    on_path("squeue", "echo 'Unable to contact slurm controller' >&2; exit 1")
    with pytest.raises(ProviderError, match="Unable to contact"):
        provider.cancel(ref)
    assert _state(provider, ref).execution is ExecutionState.canceled
    if answers:
        on_path("squeue", _REAL.format("squeue"))

    provider.remove(ref)

    assert _state(provider, ref).reason == GONE_REASON
    on_path("squeue", _REAL.format("squeue"))
    assert _shown(provider, ref) is not answers


# ---------------------------------------------------------------------------------------------
# The end


def test_a_cancel_during_the_setup_lines_starts_no_command(
    provider: SlurmProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """Such as during a slow ``module load``: nothing passes the cancel on to it."""
    setup = ("touch ../in_setup; until [ -e ../release ]; do sleep 0.02; done",)
    environment = attrs.evolve(provider.machine.environments[0], setup=setup)
    machine = attrs.evolve(provider.machine, environments=(environment,))
    slow = SlurmProvider(machine, provider.transport, computer="laptop", cancel_grace=20)
    ref = slow.start(_shell(slow, "echo started; sleep 0.5; echo later"))
    folder = folder_of(ref)
    _wait_until((folder / "in_setup").exists, "the setup lines never started")
    told = tmp_path / "told"
    on_path("scancel", f"({_REAL.format('scancel')})\ntouch {told}\n")

    with ThreadPoolExecutor(1) as pool:
        cancel = pool.submit(slow.cancel, ref)
        _wait_until(told.exists, "run.sh never got the signal")
        (folder / "release").touch()
        cancel.result(timeout=DEADLINE_S)

    assert _state(slow, ref).execution is ExecutionState.canceled
    assert "started" not in (folder / "run" / "log").read_text()


def test_a_cancel_gives_the_command_one_term_and_the_time_to_save(
    provider: SlurmProvider,
) -> None:
    """A solver that saves its results and ends with 0 has completed."""
    attempt = _shell(provider, _SAVES)
    ref = provider.start(attempt)
    _logged(ref, "ready")
    patient = SlurmProvider(
        provider.machine, provider.transport, computer="laptop", cancel_grace=20
    )

    patient.cancel(ref)

    state = _state(provider, ref)
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)
    assert (folder_of(ref) / "run" / "log").read_text().count("saved") == 1


def _shell(provider: SlurmProvider, script: str, resources: Resources = _ANY) -> Attempt:
    """Return an attempt whose command is a shell script."""
    attempt = make_attempt(provider)
    request = attrs.evolve(
        attempt.request, command=Command("sh", ("-c", script)), resources=resources
    )
    return attrs.evolve(attempt, request=request)


def test_a_cancel_ends_a_run_that_slurm_queued_again(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """After a failed node, its job waits with the claim that it made: no script runs."""
    slurm.hold()
    ref = start(provider)
    (folder_of(ref) / "claim").write_text("job 1 node 123\n")

    provider.cancel(ref)

    assert not _shown(provider, ref)
    assert _state(provider, ref).execution is ExecutionState.canceled


@pytest.mark.parametrize("answer", ['echo "Socket timed out" >&2; exit 1', "sleep 1.2"])
def test_a_cancel_whose_signal_is_refused_or_late_leaves_the_grace_whole(
    provider: SlurmProvider, on_path: Callable[[str, str], None], tmp_path: Path, answer: str
) -> None:
    """The grace counts from the signal that was sent: a solver always has the time to save."""
    ref = provider.start(_shell(provider, _SAVES))
    _logged(ref, "ready")
    first = tmp_path / "first"
    on_path(
        "scancel",
        f"[ -e {first} ] || {{ touch {first}; {answer}; }}\n" + _REAL.format("scancel"),
    )

    # its grace of 1 s is longer than the save, and shorter than the late answer
    provider.cancel(ref)

    assert first.exists()
    assert _state(provider, ref).execution is ExecutionState.completed


def test_a_cancel_whose_kill_got_no_answer_sends_it_again(
    provider: SlurmProvider, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """Else the command goes on, and the cancel waits in vain."""
    ref = start(provider, "--ignore-term", *_HELD)
    _logged(ref, "waiting for")
    first = tmp_path / "first"
    on_path(
        "scancel",
        f'case "$*" in *KILL*) [ -e {first} ] || {{ touch {first}; exit 1; }};; esac\n'
        + _REAL.format("scancel"),
    )

    provider.cancel(ref)

    assert first.exists()
    assert _state(provider, ref).execution is ExecutionState.canceled


def test_a_cancel_that_crosses_slurm_s_own_term_sends_no_second_one(
    provider: SlurmProvider,
) -> None:
    """Both signals wait for ``watch.py``, which takes the cancel's first, by its number."""
    script = f"trap 'echo saved' TERM; echo ready; until [ -e ../{GATE} ]; do sleep 0.02; done"
    ref = provider.start(_shell(provider, script))
    _logged(ref, "ready")
    watch = int((folder_of(ref) / "watch_pid").read_text())

    os.kill(watch, signal.SIGSTOP)
    for number in (signal.SIGTERM, signal.SIGUSR1):
        os.kill(watch, number)
    os.kill(watch, signal.SIGCONT)
    _wait_until(lambda: not _pending(watch), "watch.py never took its signals")
    (folder_of(ref) / GATE).touch()
    state = provider.wait(ref, poll=0.02, timeout=DEADLINE_S)

    assert state.execution is ExecutionState.completed
    # the command's own TERM, which SLURM sends, isn't sent here
    assert "saved" not in (folder_of(ref) / "run" / "log").read_text()
    assert (folder_of(ref) / "exit_code").read_text().split() == ["0", "slurm"]


def _pending(pid: int) -> int:
    """Return the signals that wait for the process, as a mask."""
    status = Path("/proc", str(pid), "status").read_text()
    return next(int(line.split()[1], 16) for line in status.splitlines() if "ShdPnd" in line)


def test_a_cancel_kills_a_command_that_ignores_term(provider: SlurmProvider) -> None:
    """Once the grace is over, the whole job gets ``KILL``, and the run is canceled."""
    ref = start(provider, "--ignore-term", *_HELD)
    _logged(ref, "waiting for")

    provider.cancel(ref)

    state = _state(provider, ref)
    assert (state.execution, state.exit_code) == (ExecutionState.canceled, 137)
    assert not _shown(provider, ref)


def _ends_what_it_left(provider: SlurmProvider, code: int) -> RunRef:
    """Return a run whose command ended with ``code``, and left a process that goes on."""
    attempt = _shell(provider, _LEAVES)
    command = attrs.evolve(
        attempt.request.command, arguments=(*attempt.request.command.arguments, "sh", str(code))
    )
    request = attrs.evolve(attempt.request, command=command)
    ref = provider.start(attrs.evolve(attempt, request=request))
    _logged(ref, "ready")
    (folder_of(ref) / GATE).touch()
    noted = folder_of(ref) / "command_ended"
    _wait_until(noted.exists, "watch.py never noted the end of the command")
    assert not (folder_of(ref) / "exit_code").exists()
    return ref


@pytest.mark.parametrize(("code", "execution"), [(0, "completed"), (3, "failed")])
def test_a_command_that_ended_before_the_kill_keeps_its_end(
    provider: SlurmProvider, code: int, execution: str
) -> None:
    """The cancel's ``KILL`` comes while ``watch.py`` ends what the command left."""
    ref = _ends_what_it_left(provider, code)

    provider.cancel(ref)

    state = _state(provider, ref)
    assert (state.execution.value, state.exit_code) == (execution, code)
    assert not _shown(provider, ref)


def test_a_command_that_saved_after_a_cancel_has_completed_though_it_left_a_process(
    provider: SlurmProvider,
) -> None:
    """The grace ends while what it left goes on: the results are saved all the same."""
    ref = provider.start(_shell(provider, _LEAVES.replace("$1", "0")))
    _logged(ref, "ready")
    provider.cancel_grace = 5  # what is left has 30 s

    provider.cancel(ref)

    assert _state(provider, ref).execution is ExecutionState.completed
    assert not _shown(provider, ref)


def test_a_command_that_ended_before_its_node_failed_keeps_its_end(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """Without an ``exit_code``, the end that ``watch.py`` noted wins over SLURM's word."""
    ref = _ends_what_it_left(provider, 0)

    slurm.end(ref.folder.name, "NODE_FAIL")
    _wait_until(lambda: not _shown(provider, ref), "the job never left the queue")
    assert _state(provider, ref).execution is ExecutionState.running
    _long_ago(ref, "left_queue")

    # the first check keeps what it finds, and the second one reads it again
    for _ in range(2):
        state = _state(provider, ref)
        assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)


def test_a_noted_end_waits_until_squeue_no_longer_shows_the_job(provider: SlurmProvider) -> None:
    """``squeue`` can have lost the job for a moment, long ago: the run goes on until it ends."""
    ref = _ends_what_it_left(provider, 0)
    (folder_of(ref) / "left_queue").touch()
    _long_ago(ref, "left_queue")

    with pytest.raises(ProviderError):
        provider.remove(ref)
    assert _state(provider, ref).execution is ExecutionState.running
    assert provider.wait(ref, poll=0.02, timeout=DEADLINE_S).execution is ExecutionState.completed


@pytest.mark.parametrize("name", ["exit_code", "command_ended"])
def test_a_cancel_ends_the_doubt_on_a_run_that_slurm_ended_and_forgot(
    provider: SlurmProvider, slurm: FakeSlurm, name: str
) -> None:
    """Its command has ended, and only SLURM knew why: the run would stay ``unknown`` for ever."""
    ref = _killed(provider, slurm, "PREEMPTED")
    folder = folder_of(ref)
    (folder / "exit_code").unlink(missing_ok=True)
    (folder / "command_ended").unlink(missing_ok=True)
    (folder / name).write_text("143 slurm\n")
    slurm.forget_ended_jobs()
    slurm.account("late")
    _state(provider, ref)
    _long_ago(ref, "left_queue")
    assert _state(provider, ref).execution is ExecutionState.unknown

    slurm.account("down")
    with pytest.raises(ProviderError, match="cancel the run again later"):
        provider.cancel(ref)
    slurm.account("late")
    provider.cancel(ref)
    canceled = _state(provider, ref)
    slurm.account("ok")

    assert canceled.execution is ExecutionState.canceled
    # every later check shows the same
    assert _state(provider, ref).execution is ExecutionState.canceled


@pytest.mark.parametrize(
    ("squeue", "sacct", "kept"),
    [("", "RUNNING", "CANCELLED"), ("PREEMPTED", "", "PREEMPTED")],
)
def test_a_cancel_asks_squeue_and_the_accounts_before_it_gives_an_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, squeue: str, sacct: str, kept: str
) -> None:
    """The accounts can lose the end of a job, and show it as running for ever."""
    for name, text in (("slurm", "chpc-1"), ("claim", "job 7 node 1"), ("exit_code", "143 slurm")):
        (tmp_path / name).write_text(f"{text}\n")
    for name in ("launched", "left_queue"):
        (tmp_path / name).touch()
    os.utime(tmp_path / "left_queue", (0, 0))

    def jobs(state: str) -> dict[str, list[slurm_remote.Job]]:
        return {"chpc-1": [slurm_remote.Job("7", state)] if state else []}

    def queue(*_: object) -> dict[str, list[slurm_remote.Job]]:
        return jobs(squeue)

    def accounts(*_: object) -> tuple[str, dict[str, list[slurm_remote.Job]]]:
        return "ok", jobs(sacct)

    monkeypatch.setattr(slurm_remote, "queue", queue)
    monkeypatch.setattr(slurm_remote, "accounts", accounts)

    assert slurm_remote.cancel(tmp_path, 0.0, 0.0) == 0
    assert (tmp_path / "slurm_end").read_text() == f"{kept}\n"


def test_a_cancel_keeps_the_end_that_a_check_finds_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check on another computer reads the accounts just after the cancel did."""
    found = {**slurm_remote.files(tmp_path), "slurm": "chpc-1", "launched": True}
    found.update(claim="job 7 node 1", exit_code="143 slurm")

    def accounts(*_: object) -> tuple[str, dict[str, list[slurm_remote.Job]]]:
        (tmp_path / "slurm_end").write_text("PREEMPTED\n")
        return "ok", {"chpc-1": []}

    monkeypatch.setattr(slurm_remote, "accounts", accounts)
    slurm_remote.end_doubt(tmp_path, found, {})

    assert (tmp_path / "slurm_end").read_text() == "PREEMPTED\n"


def test_a_cancel_leaves_the_end_that_the_accounts_know(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """No check has read it yet: the cancel doesn't take its place."""
    ref = _killed(provider, slurm, "PREEMPTED")
    slurm.forget_ended_jobs()
    slurm.account("late")
    _state(provider, ref)
    _long_ago(ref, "left_queue")
    slurm.account("ok")

    provider.cancel(ref)

    assert _state(provider, ref).execution is ExecutionState.failed


@pytest.mark.parametrize(
    ("asked", "end", "execution"),
    [
        (True, "143 slurm", "canceled"),
        (True, "143 -", "canceled"),
        (True, "137 slurm", "canceled"),
        (True, "137 -", "failed"),
        (True, "0 slurm", "completed"),
        (False, "143 slurm", "failed"),
    ],
)
def test_a_term_of_slurm_is_the_cancel_s_when_one_was_asked(
    provider: SlurmProvider, slurm: FakeSlurm, *, asked: bool, end: str, execution: str
) -> None:
    """A cancel ends a suspended job with a plain ``scancel``, and SLURM forgot who ended it."""
    ref = _killed(provider, slurm)
    (folder_of(ref) / "exit_code").write_text(f"{end}\n")
    if asked:
        (folder_of(ref) / "cancel_requested").touch()
    slurm.forget_ended_jobs()
    slurm.account("disabled")

    assert _state(provider, ref).execution.value == execution


def test_a_watcher_killed_once_the_command_ended_keeps_its_end(provider: SlurmProvider) -> None:
    """``run.sh`` writes the end that ``watch.py`` noted, not the kill of ``watch.py``."""
    ref = _ends_what_it_left(provider, 0)

    os.kill(int((folder_of(ref) / "watch_pid").read_text()), signal.SIGKILL)
    state = provider.wait(ref, poll=0.02, timeout=DEADLINE_S)

    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)


def test_the_run_s_own_time_limit_ends_it_before_slurm_s(provider: SlurmProvider) -> None:
    """The command gets one ``TERM`` and saves: the run is ``timeout`` all the same."""
    ref = provider.start(_shell(provider, _SAVES, Resources(time_limit_s=1)))

    state = wait_for_state(provider, ref, ExecutionState.timeout)

    assert state.exit_code == 124
    assert (folder_of(ref) / "run" / "log").read_text().count("saved") == 1


@pytest.mark.parametrize(
    ("word", "execution"),
    [
        ("CANCELLED", ExecutionState.canceled),
        ("TIMEOUT", ExecutionState.timeout),
        ("PREEMPTED", ExecutionState.failed),
    ],
)
def test_a_run_that_slurm_ends_shows_why(
    provider: SlurmProvider, slurm: FakeSlurm, word: str, execution: ExecutionState
) -> None:
    """The exit code alone, 143, doesn't say it: SLURM's own word does."""
    ref = _held(provider)

    slurm.end("run-1", word)

    state = wait_for_ended(provider, ref)
    assert (state.execution, state.native, state.exit_code) == (execution, word, 143)


def wait_for_ended(provider: SlurmProvider, ref: RunRef) -> RunState:
    """Wait until the run has ended, whatever its state."""
    return provider.wait(ref, poll=0.02, timeout=DEADLINE_S)


def test_a_run_that_saves_when_slurm_ends_it_has_completed(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The command got SLURM's ``TERM`` and ended with 0: ``run.sh`` sends no other."""
    ref = provider.start(_shell(provider, _SAVES))
    _logged(ref, "ready")

    slurm.end("run-1", "PREEMPTED")

    state = wait_for_ended(provider, ref)
    assert (state.execution, state.exit_code) == (ExecutionState.completed, 0)
    assert (folder_of(ref) / "run" / "log").read_text().count("saved") == 1


def test_a_command_that_ends_with_the_code_of_a_kill_has_failed(provider: SlurmProvider) -> None:
    """Something killed it, or it gave 137 itself: SLURM says ``FAILED``, and knows no more."""
    ref = start(provider, "--exit-code", "137")

    state = wait_for_ended(provider, ref)

    assert (state.execution, state.exit_code) == (ExecutionState.failed, 137)


@pytest.mark.parametrize(
    ("verdict", "wanted"),
    [(None, ExecutionState.failed), ("CANCELLED", ExecutionState.canceled)],
)
def test_a_command_that_term_ends_was_ended_by_slurm_if_slurm_says_so(
    provider: SlurmProvider, slurm: FakeSlurm, verdict: Optional[str], wanted: ExecutionState
) -> None:
    """SLURM's ``TERM`` can end the command before ``watch.py`` gets its own."""
    script = f"echo ready; until [ -e ../{GATE} ]; do sleep 0.02; done; kill -TERM $$"
    ref = provider.start(_shell(provider, script))
    _logged(ref, "ready")
    with Cluster(slurm.folder).changing() as data:
        data["jobs"]["1"]["verdict"] = verdict
    (folder_of(ref) / GATE).touch()

    state = provider.wait(ref, poll=0.02, timeout=DEADLINE_S)

    assert (state.execution, state.exit_code) == (wanted, 143)
    assert (folder_of(ref) / "exit_code").read_text().split() == ["143", "-"]


def test_a_run_whose_watcher_was_killed_ends_with_its_command(provider: SlurmProvider) -> None:
    """Such as for the memory of the job: ``run.sh`` writes ``exit_code`` in its place."""
    ref = _held(provider)

    os.kill(int((folder_of(ref) / "watch_pid").read_text()), signal.SIGKILL)
    state = provider.wait(ref, poll=0.02, timeout=DEADLINE_S)

    assert (state.execution, state.exit_code) == (ExecutionState.failed, 137)


def test_the_reason_why_slurm_ended_a_run_comes_with_its_accounts(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The run has its exit code, and SLURM's word can come later: it isn't guessed meanwhile."""
    slurm.forget_ended_jobs()
    slurm.account("late")
    ref = _held(provider)
    slurm.end("run-1", "PREEMPTED")
    _wait_until((folder_of(ref) / "exit_code").exists, "no exit_code")
    _wait_until(lambda: not _shown(provider, ref), "the job never left the queue")

    early = _state(provider, ref)
    slurm.account("down")
    no_answer = provider.states([ref])
    _long_ago(ref, "left_queue")
    slurm.account("late")
    late = _state(provider, ref)
    slurm.account("disabled")
    without = _state(provider, ref)
    slurm.account("ok")
    known = _state(provider, ref)

    assert early.execution is ExecutionState.running
    assert no_answer == {}
    assert (late.execution, late.exit_code) == (ExecutionState.unknown, None)
    assert (without.execution, without.exit_code) == (ExecutionState.failed, 143)
    assert "another one" in (known.reason or "")


@pytest.mark.parametrize(
    ("word", "execution"),
    [
        ("NODE_FAIL", ExecutionState.machine_stopped),
        ("OUT_OF_MEMORY", ExecutionState.out_of_memory),
    ],
)
def test_a_run_killed_without_a_word_ends_once_its_files_can_t_be_late(
    provider: SlurmProvider, slurm: FakeSlurm, word: str, execution: ExecutionState
) -> None:
    """``exit_code`` could still come from the node: until 90 s have passed, the run goes on."""
    ref = _killed(provider, slurm, word)

    early = _state(provider, ref)
    _long_ago(ref, "left_queue")
    late = _state(provider, ref)

    assert early.execution is ExecutionState.running
    assert (late.execution, late.native) == (execution, word)


def test_the_end_that_slurm_gave_is_kept_once_slurm_forgets_the_job(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """``squeue`` forgets a job in minutes, and ``sacct`` can lack it."""
    ref = _killed(provider, slurm)
    _state(provider, ref)
    slurm.forget_ended_jobs()
    slurm.account("disabled")
    _long_ago(ref, "left_queue")

    assert _state(provider, ref).execution is ExecutionState.machine_stopped


def test_an_end_that_no_source_knows_is_unknown_and_a_cancel_ends_the_doubt(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """Never ``failed`` nor ``completed`` without a source."""
    slurm.forget_ended_jobs()
    slurm.account("disabled")
    ref = _killed(provider, slurm)
    _state(provider, ref)
    _long_ago(ref, "left_queue")

    state = _state(provider, ref)
    provider.cancel(ref)

    assert state.execution is ExecutionState.unknown
    assert "keeps no accounts" in (state.reason or "")
    assert _state(provider, ref).execution is ExecutionState.canceled


def test_a_cluster_without_accounts_still_says_how_slurm_ended_a_run(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """``squeue`` shows a job for some minutes after its end, when it is asked for all states."""
    slurm.account("disabled")

    ref = _killed(provider, slurm)
    _state(provider, ref)
    _long_ago(ref, "left_queue")

    assert _state(provider, ref).execution is ExecutionState.machine_stopped


def test_an_end_that_the_accounts_don_t_show_yet_is_unknown_then_known(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """``sacct`` gets the end of a job later than ``squeue`` loses it."""
    slurm.forget_ended_jobs()
    slurm.account("late")
    ref = _killed(provider, slurm)
    _state(provider, ref)
    _long_ago(ref, "left_queue")

    before = _state(provider, ref)
    slurm.account("ok")
    after = _state(provider, ref)

    assert before.execution is ExecutionState.unknown
    assert "don't show the job" in (before.reason or "")
    assert after.execution is ExecutionState.machine_stopped


def test_a_cancel_after_the_end_was_read_changes_nothing(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """The run's end is what every computer shows, whoever clicks Cancel later."""
    ref = _killed(provider, slurm)
    _state(provider, ref)
    _long_ago(ref, "left_queue")

    provider.cancel(ref)

    assert _state(provider, ref).execution is ExecutionState.machine_stopped


def test_a_check_without_slurm_s_answer_leaves_the_runs_as_they_were(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """A controller that restarts says nothing of the runs: not that they ended."""
    ref = _held(provider)
    slurm.stop()

    with pytest.raises(ProviderError, match="Unable to contact slurm controller"):
        provider.states([ref])
    with pytest.raises(ProviderError, match="Unable to contact slurm controller"):
        provider.cancel(ref)

    slurm.work()
    assert _state(provider, ref).execution is ExecutionState.running


@pytest.mark.parametrize("line", ["1|RUNNING", "chpc-run-1"])
def test_a_line_of_squeue_that_can_t_be_read_leaves_the_runs_as_they_were(
    provider: SlurmProvider, on_path: Callable[[str, str], None], line: str
) -> None:
    """Never "it left the queue, cancel it": the run computes. A site's banner is no such line."""
    ref = _held(provider)
    on_path("squeue", f"echo '{line}'")
    with pytest.raises(ProviderError, match="can't be read"):
        provider.states([ref])
    on_path("squeue", "echo 'Welcome to our cluster'\n" + _REAL.format("squeue"))

    assert _state(provider, ref).execution is ExecutionState.running
    assert not (folder_of(ref) / "left_queue").exists()


def test_a_command_of_slurm_that_hangs_is_no_answer(on_path: Callable[[str, str], None]) -> None:
    """The check then fails, and changes no state."""
    on_path("squeue", "exec sleep 600")

    with pytest.raises(slurm_remote.SlurmError, match=r"squeue gave no answer in 0.2 s"):
        slurm_remote.run(["squeue"], dict(os.environ), seconds=0.2)


@pytest.fixture
def plain(provider: SlurmProvider) -> PlainProvider:
    """Return the provider of the same machine without SLURM, as another app can have it."""
    machine = attrs.evolve(provider.machine, kind=Local())
    return PlainProvider(machine, provider.transport, computer="laptop", cancel_grace=1)


def test_the_provider_of_a_cluster_leaves_a_run_of_a_plain_machine_alone(
    provider: SlurmProvider, plain: PlainProvider
) -> None:
    """It can't tell whether the run goes on: a cancel would say so of a run that computes."""
    attempt = make_attempt(plain, *_HELD)
    plain.send(attempt)
    with pytest.raises(ProviderError, match="wasn't started by SLURM"):
        provider.launch(attempt)
    ref = plain.launch(attempt)
    try:
        state = _state(provider, ref)
        with pytest.raises(ProviderError, match="wasn't started by SLURM"):
            provider.cancel(ref)
        with pytest.raises(ProviderError, match="goes on"):
            provider.remove(ref)

        assert (state.execution, state.exit_code) == (ExecutionState.unknown, None)
        assert "change the machine's kind back" in (state.reason or "")
        assert plain.states([ref])[ref].execution is ExecutionState.running
    finally:
        plain.cancel(ref)
    assert _state(provider, ref).execution is ExecutionState.unknown


def test_the_provider_of_a_plain_machine_leaves_a_run_of_a_cluster_alone(
    provider: SlurmProvider, plain: PlainProvider
) -> None:
    """It never starts the command on the login node, nor removes the folder of a run."""
    attempt = make_attempt(provider, *_HELD)
    provider.send(attempt)
    ref = RunRef("server", attempt.folder)

    with pytest.raises(ProviderError, match="was started by SLURM"):
        plain.launch(attempt)
    assert not (folder_of(ref) / "run" / "log").exists()
    assert booked(ref) is None
    provider.launch(attempt)
    _logged(ref, "waiting for")
    state = plain.states([ref])[ref]
    with pytest.raises(ProviderError, match="was started by SLURM"):
        plain.cancel(ref)
    with pytest.raises(ProviderError, match="was started by SLURM"):
        plain.remove(ref)

    assert state.execution is ExecutionState.unknown
    assert "change the machine's kind back" in (state.reason or "")
    assert _state(provider, ref).execution is ExecutionState.running
    (folder_of(ref) / GATE).touch()
    wait_for_state(provider, ref, ExecutionState.completed)
    assert plain.states([ref])[ref].execution is ExecutionState.unknown
    with pytest.raises(NewerFormatError):
        # what version 0.2.0 reads: it leaves the run alone too
        from_versioned_json((folder_of(ref) / "request.json").read_text(), RequestFile, 4)


def test_the_script_of_a_cluster_starts_nothing_without_slurm(provider: SlurmProvider) -> None:
    """Version 0.2.0 can launch it on the login node: the command doesn't start there."""
    attempt = make_attempt(provider)
    provider.send(attempt)
    folder = folder_of(RunRef("server", attempt.folder))

    done = subprocess.run(["sh", "run.sh"], cwd=folder, capture_output=True, check=False)  # noqa: S607

    assert done.returncode == 75
    assert not (folder / "claim").exists()
    assert not (folder / "run" / "log").exists()


# ---------------------------------------------------------------------------------------------
# The log, the takeover and the removal


def test_the_log_is_streamed_until_the_run_ends(provider: SlurmProvider) -> None:
    """The stream starts at a byte, and ends by itself."""
    ref = _held(provider)
    whole = provider.follow_log(ref)
    with subprocess.Popen(whole, stdout=subprocess.PIPE) as stream:  # noqa: S603
        assert stream.stdout is not None
        first = stream.stdout.readline()
        (folder_of(ref) / GATE).touch()
        rest = stream.stdout.read()
    after = subprocess.run(  # noqa: S603
        provider.follow_log(ref, len(first)), stdout=subprocess.PIPE, check=True
    )

    assert first.startswith(b"fake solver")
    assert rest.endswith(b"done, exit code 0\n")
    assert after.stdout == rest
    with pytest.raises(ValueError, match="counts bytes from 0"):
        provider.follow_log(ref, -1)


def test_the_log_of_a_run_in_the_queue_is_empty(provider: SlurmProvider, slurm: FakeSlurm) -> None:
    """The stream ends at once: the next one starts with the run."""
    slurm.hold()
    ref = start(provider)

    done = subprocess.run(provider.follow_log(ref), stdout=subprocess.PIPE, check=True)  # noqa: S603

    assert done.stdout == b""


def test_only_the_holder_cancels_a_run(provider: SlurmProvider) -> None:
    """Another computer took it over: the first one's cancel is refused, and says by whom."""
    ref = _held(provider)
    desk = SlurmProvider(provider.machine, provider.transport, computer="desk", cancel_grace=1)

    desk.take_over(ref)

    with pytest.raises(RunTakenOverError, match="desk"):
        provider.cancel(ref)
    assert _state(desk, ref).execution is ExecutionState.running
    desk.cancel(ref)
    assert _state(desk, ref).execution is ExecutionState.canceled


def test_a_run_in_the_queue_or_running_isn_t_removed(
    provider: SlurmProvider, slurm: FakeSlurm
) -> None:
    """Its job would start in a folder that is gone, or write there."""
    slurm.hold()
    ref = start(provider, *_HELD)

    with pytest.raises(ProviderError):
        provider.remove(ref)
    slurm.go()
    _logged(ref, "waiting for")
    with pytest.raises(ProviderError):
        provider.remove(ref)
    provider.cancel(ref)
    provider.remove(ref)

    assert _state(provider, ref).reason == GONE_REASON


def _takes(provider: SlurmProvider, earlier: RunRef) -> Attempt:
    """Return the attempt of a run that takes a file of ``earlier``."""
    attempt = make_attempt(provider, run_id="run-2")
    given = EarlierInput(earlier.folder, PurePosixPath("result.json"))
    return attrs.evolve(attempt, request=attrs.evolve(attempt.request, earlier_inputs=(given,)))


def test_a_run_takes_the_files_of_an_earlier_one_only_once_it_has_ended(
    provider: SlurmProvider,
) -> None:
    """A file of a run that computes can be half written."""
    ref = _held(provider)
    (folder_of(ref) / "run" / "result.json").write_text("half")

    with pytest.raises(RequestRefusedError, match="hasn't ended"):
        provider.send(_takes(provider, ref))
    (folder_of(ref) / GATE).touch()
    wait_for_state(provider, ref, ExecutionState.completed)
    result = (folder_of(ref) / "run" / "result.json").read_text()
    second = provider.start(_takes(provider, ref))
    provider.wait(second, poll=0.02, timeout=DEADLINE_S)

    copies = list((folder_of(second) / "earlier").rglob("result.json"))
    assert [copy.read_text() for copy in copies] == [result]


@pytest.mark.parametrize("end", ["lost", "canceled"])
def test_a_run_without_an_exit_code_lets_its_next_attempt_go_once_it_is_over(
    provider: SlurmProvider, slurm: FakeSlurm, end: str
) -> None:
    """Its node failed, or a cancel took it out of the queue: no process can go on."""
    first = make_attempt(provider, *_HELD)
    ref = RunRef("server", first.folder)
    second = provider.next_attempt(first, Resources())
    if end == "canceled":
        slurm.hold()
        provider.start(first)
        provider.cancel(ref)
    else:
        provider.start(first)
        _logged(ref, "waiting for")
        slurm.end("run-1", "NODE_FAIL")
        _wait_until(lambda: not _shown(provider, ref), "the job never left the queue")
        _state(provider, ref)
        with pytest.raises(Exception, match="goes on"):
            provider.send(second)
        _long_ago(ref, "left_queue")

    provider.send(second)

    assert not (folder_of(ref) / "exit_code").exists()
    assert (folder_of(RunRef("server", second.folder)) / "state").read_text().strip() == "sent"


def test_a_later_attempt_waits_for_the_end_of_the_earlier_one(
    provider: SlurmProvider,
) -> None:
    """A run without ``exit_code`` may go on, until a cancel or SLURM says that it is over."""
    first = make_attempt(provider, *_HELD)
    ref = provider.start(first)
    _logged(ref, "waiting for")
    second = provider.next_attempt(first, Resources())

    with pytest.raises(Exception, match="goes on"):
        provider.send(second)
    provider.cancel(ref)
    provider.send(second)

    assert _state(provider, RunRef("server", second.folder)).execution is (
        ExecutionState.waiting_for_cores
    )


def test_a_setup_line_that_fails_ends_the_run_with_the_reason(provider: SlurmProvider) -> None:
    """The run is ``failed`` with the reason of a plain machine's."""
    broken = Environment(name="dev", path=provider.machine.tmpdir, setup=("exit 3",))
    machine = attrs.evolve(provider.machine, environments=(broken,))
    other = SlurmProvider(machine, provider.transport, computer="laptop")

    state = wait_for_ended(other, start(other))

    assert state.execution is ExecutionState.failed
    assert "setup" in (state.reason or "")
