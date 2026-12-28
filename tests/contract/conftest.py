"""The providers of the contract tests."""

from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Union

import pytest

from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Environment,
    Local,
    Machine,
    Slurm,
)
from composeui_hpc.runner.providers import (
    PlainProvider,
    SlurmProvider,
)
from composeui_hpc.runner.transport import (
    LocalTransport,
    SSHTransport,
)
from composeui_hpc.testing import fake_slurm
from tests.conftest import remote_path
from tests.contract.runs import OBSERVED_AT

if TYPE_CHECKING:
    from collections.abc import Generator, Iterator

    from composeui_hpc.runner.transport import Transport
    from composeui_hpc.testing import FakeSlurm

_HOLDING_KILL = (
    "kill() { "
    'if [ "$1" = -0 ] && [ -e ../hold_reaped ] && ! command kill -0 "$2" 2>/dev/null; then '
    ": > ../holding_reaped; "
    "while [ -e ../hold_reaped ]; do sleep 0.02; done; "
    "fi; "
    'command kill "$@"; }'
)


def transport_of(machine: Machine) -> Transport:
    """Return the transport that reaches a machine of these tests."""
    kind = machine.kind
    return SSHTransport(kind.address) if isinstance(kind, SSH) else LocalTransport()


@pytest.fixture(params=["local", "ssh"])
def provider(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[PlainProvider]:
    """Return a plain provider, on this computer and through ``ssh``."""
    with plain_provider(request, tmp_path, monkeypatch) as plain:
        yield plain


@contextlib.contextmanager
def plain_provider(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Generator[PlainProvider]:
    """Give a provider of the fixture's kind; kill the session of each run that it started.

    Its runs are booked among all the cores of this computer, in the test's own bookings.
    """
    monkeypatch.setenv("HOME", str(tmp_path))  # the machine's bookings
    kind: Union[Local, SSH]
    if request.param == "ssh":
        root = request.getfixturevalue("fake_ssh")
        assert isinstance(root, Path)
        kind = SSH(address="server", cores=ALL_CORES)
    else:
        root, kind = tmp_path / "machine", Local()
        root.mkdir()
    workspace = root / "workspace"
    workspace.mkdir()
    machine = Machine(
        name="server",
        kind=kind,
        workspace=remote_path(workspace),
        tmpdir=remote_path(root),
        environments=(
            Environment(name="dev", path=PurePosixPath("/opt/solver")),
            # a setup line that blocks, as a slow module load: run.sh's trap waits for its end
            Environment(
                name="slow setup",
                path=PurePosixPath("/opt/solver"),
                setup=("touch ../in_setup; sleep 600",),
            ),
            # each kill of run.sh, its trap's included, written to the run folder's "kills"
            Environment(
                name="kill logged",
                path=PurePosixPath("/opt/solver"),
                setup=('kill() { echo "kill $*" >> ../kills; command kill "$@"; }',),
            ),
            # run.sh's check that its child is gone, held while the run folder's "hold_reaped"
            # exists: the command has ended, and run.sh has not reached chpc_finish
            Environment(
                name="reap held",
                path=PurePosixPath("/opt/solver"),
                setup=(_HOLDING_KILL,),
            ),
        ),
    )
    yield PlainProvider(
        machine,
        transport_of(machine),
        computer="laptop",
        cancel_grace=1,
        clock=lambda: OBSERVED_AT,
    )
    # the session outlives run.sh: the solver is in it too
    for pid in workspace.glob("*/pid"):
        subprocess.run(["pkill", "-KILL", "-s", pid.read_text().strip()], check=False)  # noqa: S603, S607


@contextlib.contextmanager
def slurm_provider(
    root: Path, folder: Path, *, grace: float = 1
) -> Generator[tuple[SlurmProvider, FakeSlurm]]:
    """Give the provider of a fake cluster whose login node is ``root``, the fake ``ssh``'s folder.

    The jobs that go on after the test are killed.
    """
    workspace = root / "workspace"
    workspace.mkdir()
    machine = Machine(
        name="server",
        kind=Slurm(address="login"),
        workspace=remote_path(workspace),
        tmpdir=remote_path(root / "node" / "tmp"),
        environments=(Environment(name="dev", path=PurePosixPath("/opt/solver")),),
    )
    with fake_slurm(folder) as slurm:
        provider = SlurmProvider(
            machine,
            SSHTransport("login"),
            computer="laptop",
            cancel_grace=grace,
            clock=lambda: OBSERVED_AT,
        )
        yield provider, slurm
