"""``machines.json`` keeps the remote machines, refuses broken rules, and is replaced whole."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

import attrs
import pytest

from composeui_hpc.runner import serialization
from composeui_hpc.runner.machines import (
    MachineChoice,
    MachinesError,
    address_without_user,
    choose,
    diff_machine,
    export_machine,
    import_machine,
    load_machines,
    match_choice,
    save_machines,
)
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


SHARED = attrs.evolve(
    CALCUL,
    address="jdupont@server.example.org",
    workspace=PurePosixPath("/scratch/jdupont/my-app"),
    cores=(4, 5, 6, 7),
    compress=False,
    send_confirm_mb=512,
    environments=(
        Environment(
            name="dev",
            path=PurePosixPath("/opt/solver/dev"),
            setup=("module load openmpi/4.1",),
            version="18.2.0",
        ),
    ),
)


def test_an_export_leaves_out_the_user_name_workspace_and_cores() -> None:
    """What a colleague receives has the shared settings and nothing personal."""
    text = export_machine(SHARED)

    assert "jdupont" not in text
    stored = json.loads(text)
    assert "workspace" not in stored
    assert "cores" not in stored
    assert stored["address"] == "server.example.org"
    assert stored["compress"] is False
    assert stored["environments"][0]["setup"] == ["module load openmpi/4.1"]


@pytest.mark.parametrize(
    ("machine", "user"),
    [
        (SHARED, "jdupont"),
        (attrs.evolve(SHARED, address="ssh://jdupont@server:2222"), "jdupont"),
        (attrs.evolve(SHARED, address="server"), None),
        (UBUNTU, None),
    ],
    ids=["user-at-host", "ssh-uri", "host-alias", "wsl"],
)
def test_an_imported_machine_completed_by_the_user_is_the_exported_one(
    machine: Machine,
    user: str | None,
) -> None:
    """Importing, then filling in the user name, workspace and cores, gives the machine back."""
    shared = import_machine(export_machine(machine))

    assert machine.cores is not None
    completed = shared.to_machine(workspace=machine.workspace, cores=machine.cores, user=user)

    assert completed == machine


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("user@server.example.org", "server.example.org"),
        ("server", "server"),
        ("ssh://user@server:2222", "ssh://server:2222"),
        ("ssh://server", "ssh://server"),
    ],
    ids=["user-at-host", "alias", "ssh-uri", "ssh-uri-without-user"],
)
def test_an_address_loses_only_its_user_name(address: str, expected: str) -> None:
    """The host, a ``Host`` alias, a port and the ``ssh://`` form are kept."""
    assert address_without_user(address) == expected


def test_the_local_machine_is_neither_exported_nor_imported() -> None:
    """Every app has its own local machine: sharing one is refused both ways."""
    with pytest.raises(MachinesError, match="can't be exported"):
        export_machine(LOCAL)

    text = export_machine(CALCUL).replace('"kind": "ssh"', '"kind": "local"')
    with pytest.raises(MachinesError, match="can't be imported"):
        import_machine(text)


STABLE = Environment(name="stable", path=PurePosixPath("/opt/solver/18.1.0"), version="18.1.0")
DEV = Environment(name="dev", path=PurePosixPath("/opt/solver/dev"), version="18.2.0")
MINE = attrs.evolve(CALCUL, environments=(STABLE, DEV))


def _colleague(name: str, address: str, *environments: Environment) -> Machine:
    return attrs.evolve(CALCUL, name=name, address=address, environments=environments)


def test_a_study_finds_its_machine_by_host_on_a_colleagues_computer() -> None:
    """The host decides first, even when another of the colleague's machines has the name."""
    theirs = _colleague("cluster", "bob@server.example.org", STABLE)
    same_name_other_host = _colleague("server", "server.other-lab.org", STABLE)

    found = match_choice(choose(MINE, STABLE), [LOCAL, same_name_other_host, theirs])

    assert found == (theirs, STABLE)


def test_among_machines_of_one_host_the_one_with_the_same_name_is_chosen() -> None:
    """Two machines on one host, such as two workspaces: the name decides."""
    other = _colleague("server-big", "server.example.org", STABLE)
    same = _colleague("server", "server.example.org", STABLE)

    assert match_choice(choose(MINE, STABLE), [other, same]) == (same, STABLE)


def test_a_machine_whose_host_differs_is_found_by_name() -> None:
    """A ``Host`` alias of ``~/.ssh/config`` hides the host: the name still matches."""
    alias = _colleague("server", "c5", STABLE)

    assert match_choice(choose(MINE, STABLE), [LOCAL, alias]) == (alias, STABLE)


def test_the_local_machine_is_found_by_name() -> None:
    """The local machine has no address, so its name finds it."""
    assert match_choice(choose(LOCAL), [CALCUL, LOCAL]) == (LOCAL, None)


def test_no_matching_machine_gives_none() -> None:
    """Neither host nor name matches: the app says so and selects the local machine."""
    assert match_choice(choose(MINE, STABLE), [LOCAL, UBUNTU]) is None


@pytest.mark.parametrize(
    ("environments", "expected"),
    [
        ((DEV, attrs.evolve(STABLE, name="release")), "release"),
        ((DEV,), None),
        ((attrs.evolve(DEV, version="18.1.0"), STABLE), "stable"),
    ],
    ids=["same-version-other-name", "no-match", "name-before-version"],
)
def test_the_environment_is_found_by_name_then_by_version(
    environments: tuple[Environment, ...],
    expected: str | None,
) -> None:
    """The machine is found even when its environment isn't; then there is no environment."""
    theirs = _colleague("server", "server.example.org", *environments)

    found = match_choice(choose(MINE, STABLE), [theirs])

    assert found is not None
    assert found[0] == theirs
    assert (None if found[1] is None else found[1].name) == expected


def test_a_choice_is_read_from_its_stored_form() -> None:
    """A study stores its choice with these keys, and no user name in the host."""
    text = json.dumps(
        {
            "machine": "server",
            "host": "server.example.org",
            "environment": "stable",
            "version": "18.1.0",
        },
    )

    assert serialization.from_json(text, MachineChoice) == choose(MINE, STABLE)


def test_a_diff_names_each_changed_field_and_only_those() -> None:
    """A changed address and environment are named; an unchanged machine has no difference."""
    edited = attrs.evolve(MINE, address="server-b.example.org", environments=(STABLE,))

    assert diff_machine(MINE, edited) == {"address", "environments"}
    assert diff_machine(MINE, attrs.evolve(MINE)) == set()
