"""The domain model goes to JSON text and back unchanged, and refuses keys it doesn't know."""

from __future__ import annotations

import json
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

import pytest

from composeui_hpc.runner import serialization
from composeui_hpc.runner.model import Environment, Machine, MachineKind

if TYPE_CHECKING:
    from collections.abc import Callable

SSH_MACHINE = Machine(
    name="server",
    kind=MachineKind.ssh,
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
    address="user@server.example.org",
    cores=(0, 1, 2, 3, 32, 33),
    compress=False,
    send_confirm_mb=512,
    retrieve_choose_mb=1024,
    remove_after_retrieval=False,
    workspace_warn_gb=20,
    environments=(
        Environment(name="stable", path=PurePosixPath("/opt/solver/18.1.0")),
        Environment(
            name="dev",
            path=PurePosixPath("/home/user/venvs/solver-dev"),
            setup=("module load openmpi/4.1", "source /etc/profile.d/solver.sh"),
        ),
    ),
)

LOCAL_MACHINE = Machine(
    name="local",
    kind=MachineKind.local,
    workspace=PurePosixPath("/home/user/.cache/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
)


@pytest.mark.parametrize("machine", [SSH_MACHINE, LOCAL_MACHINE], ids=["ssh-full", "local-minimal"])
def test_a_machine_round_trips_through_json_text(machine: Machine) -> None:
    """Every field, set or left at its default, comes back equal, paths as ``PurePosixPath``."""
    text = serialization.to_json(machine)

    assert isinstance(json.loads(text), dict)
    assert serialization.from_json(text, Machine) == machine


def test_a_machine_is_read_from_its_stored_form() -> None:
    """A file written by hand, or by an older version, reads as the machine it describes.

    The keys and the enum strings are a stored format: renaming one breaks the files already
    on disk, which a round trip alone would not notice.
    """
    text = json.dumps(
        {
            "name": "server",
            "kind": "ssh",
            "workspace": "/scratch/user/my-app",
            "tmpdir": "/local/tmp",
            "address": "server",
            "cores": [4, 5],
            "environments": [
                {"name": "dev", "path": "/opt/solver", "setup": ["module load openmpi/4.1"]},
            ],
        },
    )

    assert serialization.from_json(text, Machine) == Machine(
        name="server",
        kind=MachineKind.ssh,
        workspace=PurePosixPath("/scratch/user/my-app"),
        tmpdir=PurePosixPath("/local/tmp"),
        address="server",
        cores=(4, 5),
        environments=(
            Environment(
                name="dev",
                path=PurePosixPath("/opt/solver"),
                setup=("module load openmpi/4.1",),
            ),
        ),
    )


@pytest.mark.parametrize(
    "add_key",
    [
        lambda data: data.update(colour="red"),
        lambda data: data["environments"][0].update(colour="red"),
    ],
    ids=["machine", "nested-environment"],
)
def test_an_unknown_key_is_refused(add_key: Callable[[dict[str, Any]], object]) -> None:
    """A key the model doesn't know is an error, not silently dropped, even in a nested class."""
    data = json.loads(serialization.to_json(SSH_MACHINE))
    add_key(data)

    with pytest.raises(serialization.UnreadableError, match="colour"):
        serialization.from_json(json.dumps(data), Machine)
