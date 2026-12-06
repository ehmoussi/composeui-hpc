"""The plain-machine provider's checks, which run nothing on the machine."""

from __future__ import annotations

from pathlib import PurePosixPath

import attrs
import pytest

from composeui_hpc.runner.model import (
    Command,
    Environment,
    LocalPath,
    Machine,
    MachineKind,
    Resources,
    RunRef,
    RunRequest,
)
from composeui_hpc.runner.providers import PlainProvider, RequestRefusedError
from composeui_hpc.runner.transport import LocalTransport

MACHINE = Machine(
    name="server",
    kind=MachineKind.ssh,
    address="server",
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
    environments=(Environment(name="dev", path=PurePosixPath("/opt/solver")),),
)
NO_LIMITS = Resources()
PROVIDER = PlainProvider(MACHINE, LocalTransport(), computer="laptop")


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
    provider = PlainProvider(attrs.evolve(MACHINE, cores=(0, 1, 2, 3)), LocalTransport())
    request = _request(resources=Resources(threads, ranks))

    if refused:
        with pytest.raises(RequestRefusedError, match=r"takes 6 cores.*has 4"):
            provider.check(request)
    else:
        provider.check(request)


def test_a_log_offset_counts_from_zero() -> None:
    """A negative offset is a caller's bug, not a position in the log."""
    with pytest.raises(ValueError, match="from 0"):
        PROVIDER.follow_log(RunRef("server", MACHINE.workspace / "run-1"), -1)
