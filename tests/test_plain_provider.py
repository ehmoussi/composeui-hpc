"""The plain-machine provider's checks, which run nothing on the machine."""

from __future__ import annotations

import sys
from pathlib import Path, PurePosixPath

import attrs
import pytest

from composeui_hpc.runner.check import CheckStep, check_machine
from composeui_hpc.runner.machines import MachinesError
from composeui_hpc.runner.model import (
    SSH,
    WSL,
    Command,
    Environment,
    Local,
    LocalPath,
    Machine,
    Resources,
    RunRef,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider, RequestRefusedError, provider_for
from composeui_hpc.runner.transport import ConnectionFailedError, LocalTransport, SSHTransport
from tests.conftest import posix_only

MACHINE = Machine(
    name="server",
    kind=Local(),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
    environments=(Environment(name="dev", path=PurePosixPath("/opt/solver")),),
)
NO_LIMITS = Resources()
# the request's own rules, the same on each system: on Windows, a local machine refuses each
# request after them
PROVIDER = PlainProvider(MACHINE, LocalTransport(), computer="laptop", windows=False)


def _request(
    machine: str = "server", environment: str = "dev", resources: Resources = NO_LIMITS
) -> RunRequest:
    return RunRequest(
        machine=machine,
        environment=environment,
        command=Command("python3", ("solver.py",)),
        input_folder=LocalPath("/home/user/case"),
        resources=resources,
    )


def test_the_provider_of_a_machine_reaches_it_with_its_own_settings() -> None:
    """The caller names no transport: the machine's kind chooses it."""
    ssh = attrs.evolve(MACHINE, kind=SSH(address="user@server", cores=(0,)), compress=False)

    provider = provider_for(ssh, computer="laptop", app="first", timeout=5, cancel_grace=2)

    assert isinstance(provider, PlainProvider)
    assert isinstance(provider.transport, SSHTransport)
    assert (provider.transport.target, provider.transport.compress) == ("user@server", False)
    assert (provider.machine, provider.computer, provider.app) == (ssh, "laptop", "first")
    assert (provider.timeout, provider.cancel_grace) == (5, 2)


def test_a_machine_that_this_version_can_t_reach_has_no_provider() -> None:
    """The refusal comes before any run is made for it."""
    with pytest.raises(MachinesError, match="can't reach yet"):
        provider_for(attrs.evolve(MACHINE, kind=WSL(address="ubuntu", cores=(0,))))


@posix_only
def test_a_machine_that_does_not_answer_is_not_reached(
    fake_ssh: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``reach`` says that the machine answers, or raises why it doesn't."""
    del fake_ssh
    provider = provider_for(attrs.evolve(MACHINE, kind=SSH(address="server", cores=(0,))))
    provider.reach()

    monkeypatch.setenv("FAKE_SSH_FAIL", "refused")
    with pytest.raises(ConnectionFailedError):
        provider.reach(timeout=5)


def test_a_plain_machine_applies_every_resource() -> None:
    """Threads, ranks, memory and time: ``run.sh`` has a cap for each."""
    PROVIDER.check(_request(resources=Resources(4, 2, memory_mb=1024, time_limit_s=60)))


def test_a_request_for_another_machine_is_refused() -> None:
    """Its environment's name would point at another installation."""
    with pytest.raises(RequestRefusedError, match="server-2"):
        PROVIDER.check(_request(machine="server-2"))


def test_an_environment_the_machine_lacks_is_refused() -> None:
    """The message names the environment and the machine, and what to do."""
    with pytest.raises(RequestRefusedError, match="prod isn't defined on the machine server"):
        PROVIDER.check(_request(environment="prod"))


@pytest.mark.parametrize(
    ("threads", "ranks", "refused"), [(4, 0, False), (2, 2, False), (3, 2, True)]
)
def test_a_run_bigger_than_the_core_list_is_refused(
    threads: int,
    ranks: int,
    refused: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """A run takes its threads for each rank: more cores than the list holds would wait forever."""
    provider = PlainProvider(
        attrs.evolve(MACHINE, kind=Local(cores=(0, 1, 2, 3))), LocalTransport(), windows=False
    )
    request = _request(resources=Resources(threads, ranks))

    if refused:
        with pytest.raises(RequestRefusedError, match=r"takes 6 cores.*has 4"):
            provider.check(request)
    else:
        provider.check(request)


def test_allowed_cores_that_aren_t_in_the_core_list_are_refused() -> None:
    """The booking chooses among the machine's cores: others would never be booked."""
    provider = PlainProvider(
        attrs.evolve(MACHINE, kind=Local(cores=(0, 1, 2, 3))), LocalTransport(), windows=False
    )
    provider.check(_request(resources=Resources(threads=2, allowed_cores=(2, 3))))

    with pytest.raises(
        RequestRefusedError, match=r"allowed cores 4-5 aren't cores of the machine .*on 0-3\."
    ):
        provider.check(_request(resources=Resources(threads=2, allowed_cores=(3, 4, 5))))


def test_a_log_offset_counts_from_zero() -> None:
    """A negative offset is a caller's bug, not a position in the log."""
    with pytest.raises(ValueError, match="from 0"):
        PROVIDER.follow_log(RunRef("server", MACHINE.workspace / "run-1"), -1)


@pytest.mark.skipif(sys.platform != "win32", reason="the default for an app on Windows")
def test_on_windows_the_local_machine_refuses_its_runs_by_default() -> None:
    """An app on Windows passes nothing: its local machine refuses, and its check fails."""
    provider = PlainProvider(MACHINE, LocalTransport())

    with pytest.raises(RequestRefusedError, match="Runs on this computer need Linux"):
        provider.check(_request())
    results = list(check_machine(MACHINE, LocalTransport()))
    assert [result.step for result in results] == [CheckStep.system]
