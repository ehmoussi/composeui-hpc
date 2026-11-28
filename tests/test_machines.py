"""``machines.json`` keeps the remote machines, refuses broken rules, and is replaced whole."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import attrs
import pytest

from composeui_hpc.runner import serialization
from composeui_hpc.runner.machines import MachinesError, load_machines, save_machines
from composeui_hpc.runner.model import Environment, Machine, MachineKind

if TYPE_CHECKING:
    from collections.abc import Callable

LOCAL = Machine(
    name="local",
    kind=MachineKind.local,
    workspace=PurePosixPath("/home/user/.cache/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
)
CALCUL = Machine(
    name="server",
    kind=MachineKind.ssh,
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
    address="user@server.example.org",
    cores=(0, 1, 2, 3),
    environments=(Environment(name="stable", path=PurePosixPath("/opt/solver/18.1.0")),),
)
UBUNTU = Machine(
    name="ubuntu",
    kind=MachineKind.wsl,
    workspace=PurePosixPath("/home/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
    address="Ubuntu-24.04",
    cores=(0, 1),
)


def test_saved_machines_load_back_after_the_local_machine(tmp_path: Path) -> None:
    """The remote machines come back in their order, after ``local``, which isn't in the file."""
    path = tmp_path / "config" / "machines.json"

    save_machines(path, [LOCAL, CALCUL, UBUNTU])

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["format_version"] == 1
    assert [machine["name"] for machine in stored["machines"]] == ["server", "ubuntu"]
    assert load_machines(path, LOCAL) == (LOCAL, CALCUL, UBUNTU)


def test_without_a_file_only_the_local_machine_is_loaded(tmp_path: Path) -> None:
    """A first start, before any machine is saved, has the local machine."""
    assert load_machines(tmp_path / "machines.json", LOCAL) == (LOCAL,)


def test_a_save_replaces_the_file_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    """A second save replaces the machines of the first, and only ``machines.json`` remains."""
    path = tmp_path / "machines.json"
    save_machines(path, [CALCUL, UBUNTU])

    save_machines(path, [UBUNTU])

    assert load_machines(path, LOCAL) == (LOCAL, UBUNTU)
    assert [child.name for child in tmp_path.iterdir()] == ["machines.json"]


def test_a_refused_save_leaves_the_file_as_it_was(tmp_path: Path) -> None:
    """Machines that break a rule are refused before anything is written."""
    path = tmp_path / "machines.json"
    save_machines(path, [CALCUL])
    before = path.read_bytes()

    with pytest.raises(MachinesError, match="Two machines are named 'server'"):
        save_machines(path, [CALCUL, UBUNTU, CALCUL])

    assert path.read_bytes() == before
    assert [child.name for child in tmp_path.iterdir()] == ["machines.json"]


@pytest.mark.parametrize(
    ("machines", "message"),
    [
        ([CALCUL, CALCUL], "Two machines are named 'server'"),
        ([LOCAL, LOCAL], "Two machines are named 'local'"),
        ([attrs.evolve(CALCUL, cores=None)], "'server' has no cores"),
        (
            [attrs.evolve(CALCUL, environments=CALCUL.environments * 2)],
            "two environments named 'stable'",
        ),
    ],
    ids=["machine-twice", "local-twice", "remote-without-cores", "environment-twice"],
)
def test_machines_that_break_a_rule_are_not_saved(
    tmp_path: Path,
    machines: list[Machine],
    message: str,
) -> None:
    """Each rule of ``machines.json`` refuses the save with a message that names the machine."""
    with pytest.raises(MachinesError, match=message):
        save_machines(tmp_path / "machines.json", machines)


def _rename_to_local(data: dict[str, Any]) -> None:
    data["machines"][0]["name"] = "local"


def _add_a_local_machine(data: dict[str, Any]) -> None:
    data["machines"].append({**data["machines"][0], "name": "laptop", "kind": "local"})


def _remove_the_cores(data: dict[str, Any]) -> None:
    del data["machines"][0]["cores"]


@pytest.mark.parametrize(
    ("change", "error", "message"),
    [
        (_rename_to_local, MachinesError, "Two machines are named 'local'"),
        (_add_a_local_machine, MachinesError, "a local machine is saved"),
        (_remove_the_cores, MachinesError, "'server' has no cores"),
        (None, serialization.UnreadableError, "not valid JSON"),
    ],
    ids=["named-like-local", "local-saved", "remote-without-cores", "broken-json"],
)
def test_a_file_edited_by_hand_that_breaks_a_rule_names_the_file(
    tmp_path: Path,
    change: Callable[[dict[str, Any]], None] | None,
    error: type[Exception],
    message: str,
) -> None:
    """A wrong ``machines.json`` is refused with its path and what to fix.

    ``None`` stands for a file that isn't JSON at all, such as one cut by a bad edit.
    """
    path = tmp_path / "machines.json"
    save_machines(path, [CALCUL])
    data = json.loads(path.read_text(encoding="utf-8"))
    if change is None:
        path.write_text(path.read_text(encoding="utf-8")[:40], encoding="utf-8")
    else:
        change(data)
        path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(error, match=message) as caught:
        load_machines(path, LOCAL)

    assert str(path) in str(caught.value)


def test_a_file_from_a_newer_version_is_reported_as_such(tmp_path: Path) -> None:
    """A ``machines.json`` written by a newer version raises ``NewerFormatError``."""
    path = tmp_path / "machines.json"
    path.write_text(json.dumps({"format_version": 2, "machines": []}), encoding="utf-8")

    with pytest.raises(serialization.NewerFormatError):
        load_machines(path, LOCAL)
