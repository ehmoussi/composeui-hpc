"""``machines.json`` keeps the remote machines, refuses broken rules, and is replaced whole."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

import attrs
import pytest

from composeui_hpc.runner import serialization
from composeui_hpc.runner.machines import (
    RUN_FIELDS,
    ChoiceMatch,
    MachineChoice,
    MachinesError,
    SharedMachine,
    address_without_user,
    check_change,
    check_machines,
    choose_machine,
    diff_machine,
    export_machine,
    import_machine,
    load_machines,
    match_choice,
    save_machines,
    transport_for,
    update_machines,
    with_versions,
)
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    WSL,
    Environment,
    Local,
    Machine,
    MachineKind,
    Slurm,
)
from composeui_hpc.runner.transport import LocalTransport, SSHTransport

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

LOCAL = Machine(
    name="local",
    kind=Local(),
    workspace=PurePosixPath("/home/user/.cache/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
)
SERVER = SSH(address="user@server.example.org", cores=(0, 1, 2, 3))
CALCUL = Machine(
    name="server",
    kind=SERVER,
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
    environments=(Environment(name="stable", path=PurePosixPath("/opt/solver/18.1.0")),),
)
UBUNTU = Machine(
    name="ubuntu",
    kind=WSL(address="Ubuntu-24.04", cores=(0, 1)),
    workspace=PurePosixPath("/home/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
)


# The lock file stays: deleting it would let two apps lock two different files.
LOCKED_FILES = ["machines.json", "machines.json.lock"]


def test_saved_machines_load_back_after_the_local_machine(tmp_path: Path) -> None:
    """The remote machines come back in their order, after ``local``, which isn't in the file."""
    path = tmp_path / "config" / "machines.json"

    capped = attrs.evolve(CALCUL, memory_cgroup=PurePosixPath("/sys/fs/cgroup/runs"))

    save_machines(path, LOCAL, [LOCAL, capped, UBUNTU])

    stored = json.loads(path.read_text(encoding="utf-8"))
    # an older version, which doesn't know a memory cgroup, leaves the file alone
    assert stored["format_version"] == 4
    assert [machine["name"] for machine in stored["machines"]] == ["server", "ubuntu"]
    assert "memory_cgroup" not in stored["machines"][1]  # a default is left out
    assert load_machines(path, LOCAL) == (LOCAL, capped, UBUNTU)
    save_machines(path, LOCAL, [LOCAL, CALCUL, UBUNTU])
    assert json.loads(path.read_text(encoding="utf-8"))["format_version"] == 1


def test_without_a_file_only_the_local_machine_is_loaded(tmp_path: Path) -> None:
    """A first start, before any machine is saved, has the local machine and creates nothing."""
    folder = tmp_path / "config"

    assert load_machines(folder / "machines.json", LOCAL) == (LOCAL,)
    assert not folder.exists()


def test_a_save_replaces_the_file_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    """A second save replaces the machines of the first, and leaves no ``.tmp`` file."""
    path = tmp_path / "machines.json"
    save_machines(path, LOCAL, [CALCUL, UBUNTU])

    save_machines(path, LOCAL, [UBUNTU])

    assert load_machines(path, LOCAL) == (LOCAL, UBUNTU)
    assert sorted(child.name for child in tmp_path.iterdir()) == LOCKED_FILES


def test_a_refused_save_leaves_the_file_as_it_was(tmp_path: Path) -> None:
    """Machines that break a rule are refused before anything is written."""
    path = tmp_path / "machines.json"
    save_machines(path, LOCAL, [CALCUL])
    before = path.read_bytes()

    with pytest.raises(MachinesError, match="Two machines are named 'server'"):
        save_machines(path, LOCAL, [CALCUL, UBUNTU, CALCUL])

    assert path.read_bytes() == before
    assert sorted(child.name for child in tmp_path.iterdir()) == LOCKED_FILES


@pytest.mark.parametrize(
    ("machines", "message"),
    [
        ([CALCUL, CALCUL], "Two machines are named 'server'"),
        ([attrs.evolve(CALCUL, name="local")], "Two machines are named 'local'"),
        (
            [attrs.evolve(CALCUL, kind=attrs.evolve(SERVER, cores=()))],
            "'server' has cores that can't be saved",
        ),
        (
            [attrs.evolve(CALCUL, kind=attrs.evolve(SERVER, cores=(70000,)))],
            "can't be saved: .*above 65535",
        ),
        (
            [attrs.evolve(CALCUL, environments=CALCUL.environments * 2)],
            "two environments named 'stable'",
        ),
        (
            [attrs.evolve(CALCUL, workspace=PurePosixPath("scratch/my-app"))],
            "'server' has a relative workspace, scratch/my-app: a folder on the machine starts",
        ),
        ([attrs.evolve(CALCUL, tmpdir=PurePosixPath("tmp"))], "relative tmpdir, tmp:"),
        (
            [attrs.evolve(CALCUL, memory_cgroup=PurePosixPath("runs"))],
            "relative memory_cgroup, runs:",
        ),
        # a drive is a folder of this computer: a remote machine has none
        ([attrs.evolve(CALCUL, workspace=PurePosixPath("C:/data"))], "relative workspace"),
    ],
    ids=[
        "machine-twice",
        "remote-named-like-local",
        "no-cores",
        "core-too-high",
        "environment-twice",
        "relative-workspace",
        "relative-tmpdir",
        "relative-memory-cgroup",
        "remote-workspace-with-a-drive",
    ],
)
def test_machines_that_break_a_rule_are_not_saved(
    tmp_path: Path,
    machines: list[Machine],
    message: str,
) -> None:
    """Each rule refuses the save and the update, so no app writes a file that won't load."""
    path = tmp_path / "machines.json"
    with pytest.raises(MachinesError, match=message):
        save_machines(path, LOCAL, machines)
    with pytest.raises(MachinesError, match=message):
        update_machines(path, LOCAL, lambda _: machines)

    assert not path.exists()


def test_the_local_machine_s_folders_may_have_a_drive_but_not_its_memory_cgroup() -> None:
    """A drive is a folder of this computer, on Windows; a cgroup is always a Linux one."""
    windows = attrs.evolve(
        LOCAL, workspace=PurePosixPath("C:/data/workspace"), tmpdir=PurePosixPath("C:/Temp")
    )
    check_machines([windows])

    with pytest.raises(MachinesError, match="'local' has a relative memory_cgroup, C:/runs"):
        check_machines([attrs.evolve(windows, memory_cgroup=PurePosixPath("C:/runs"))])


def _rename_to_local(data: dict[str, Any]) -> None:
    data["machines"][0]["name"] = "local"


def _add_a_local_machine(data: dict[str, Any]) -> None:
    local = {**data["machines"][0], "name": "laptop", "kind": "local"}
    del local["address"]
    data["machines"].append(local)


def _remove_the_cores(data: dict[str, Any]) -> None:
    del data["machines"][0]["cores"]


def _make_the_workspace_relative(data: dict[str, Any]) -> None:
    data["machines"][0]["workspace"] = "scratch"


def _replace_by_its_name(data: dict[str, Any]) -> None:
    data["machines"][0] = data["machines"][0]["name"]


@pytest.mark.parametrize(
    ("change", "error", "message"),
    [
        (_rename_to_local, MachinesError, "Two machines are named 'local'"),
        (_add_a_local_machine, MachinesError, "a local machine is saved"),
        (_make_the_workspace_relative, MachinesError, "'server' has a relative workspace"),
        (
            _remove_the_cores,
            serialization.UnreadableError,
            r"required for a machine of kind ssh: .* @ \$\.machines\[0\]\.cores",
        ),
        (
            _replace_by_its_name,
            serialization.UnreadableError,
            r"expected a JSON object, not 'server' @ \$\.machines\[0\]",
        ),
        (None, serialization.UnreadableError, "not valid JSON"),
    ],
    ids=[
        "named-like-local",
        "local-saved",
        "relative-workspace",
        "remote-without-cores",
        "not-an-object",
        "broken-json",
    ],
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
    save_machines(path, LOCAL, [CALCUL])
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
    path.write_text(json.dumps({"format_version": 7, "machines": []}), encoding="utf-8")

    with pytest.raises(serialization.NewerFormatError):
        load_machines(path, LOCAL)


SHARED_SERVER = SSH(address="jdupont@server.example.org", cores=(4, 5, 6, 7))
SHARED = attrs.evolve(
    CALCUL,
    kind=SHARED_SERVER,
    workspace=PurePosixPath("/scratch/jdupont/my-app"),
    compress=False,
    send_confirm_mb=512,
    # the administrator's, the same for each account
    memory_cgroup=PurePosixPath("/sys/fs/cgroup/runs"),
    environments=(
        Environment(
            name="dev",
            path=PurePosixPath("/opt/solver/dev"),
            setup=("module load openmpi/4.1",),
            version="18.2.0",
        ),
    ),
)


def test_a_limit_of_the_inputs_kept_has_a_format_that_older_versions_leave_alone(
    tmp_path: Path,
) -> None:
    """It is saved and exported whatever the machine's kind; the default one isn't written."""
    path = tmp_path / "machines.json"
    cluster = attrs.evolve(CLUSTER, keep_inputs_gb=0)

    save_machines(path, LOCAL, (LOCAL, cluster, CALCUL))

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["format_version"] == 6
    assert [machine.get("keep_inputs_gb") for machine in stored["machines"]] == [0, None]
    assert load_machines(path, LOCAL) == (LOCAL, cluster, CALCUL)
    exported = export_machine(cluster)
    assert json.loads(exported)["format_version"] == 4
    assert import_machine(exported).keep_inputs_gb == 0
    assert "keep_inputs_gb" not in json.loads(export_machine(CALCUL))


def test_an_export_leaves_out_the_user_name_workspace_and_cores() -> None:
    """What a colleague receives has the shared settings and nothing personal."""
    text = export_machine(SHARED)

    assert "jdupont" not in text
    stored = json.loads(text)
    assert "workspace" not in stored
    assert "cores" not in stored
    assert stored["address"] == "server.example.org"
    assert stored["compress"] is False
    # an older version, which doesn't know a memory cgroup, refuses it as a newer one's
    assert stored["format_version"] == 2
    assert stored["memory_cgroup"] == "/sys/fs/cgroup/runs"
    # without one, the export is as an older version writes it
    assert json.loads(export_machine(UBUNTU))["format_version"] == 1
    assert "memory_cgroup" not in json.loads(export_machine(UBUNTU))
    assert stored["environments"][0]["setup"] == ["module load openmpi/4.1"]


@pytest.mark.parametrize(
    ("machine", "user"),
    [
        (SHARED, "jdupont"),
        (
            attrs.evolve(
                SHARED, kind=attrs.evolve(SHARED_SERVER, address="ssh://jdupont@server:2222")
            ),
            "jdupont",
        ),
        (attrs.evolve(SHARED, kind=attrs.evolve(SHARED_SERVER, address="server")), None),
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

    kind = machine.kind
    assert not isinstance(kind, Slurm)
    cores = kind.cores
    completed = shared.to_machine(workspace=machine.workspace, cores=cores, user=user)

    assert completed == machine


@pytest.mark.parametrize(
    ("machine", "user", "address"),
    [
        (UBUNTU, "bob", "Ubuntu-24.04"),
        (
            attrs.evolve(CALCUL, kind=attrs.evolve(SERVER, address="alice@server")),
            "bob",
            "bob@server",
        ),
        (
            attrs.evolve(CALCUL, kind=attrs.evolve(SERVER, address="ssh://alice@server:2222")),
            "bob",
            "ssh://bob@server:2222",
        ),
    ],
    ids=["wsl-has-no-user", "user-replaced", "user-replaced-in-ssh-uri"],
)
def test_the_user_name_goes_into_an_ssh_address_only(
    machine: Machine,
    user: str,
    address: str,
) -> None:
    """A WSL distribution takes no user name, and a user name already there is replaced.

    An address with a user name can come from an export file edited by hand.
    """
    shared = import_machine(serialization.to_versioned_json(_shared_with_address(machine)))

    kind = machine.kind
    assert not isinstance(kind, (Local, Slurm))
    completed = shared.to_machine(workspace=machine.workspace, cores=kind.cores, user=user)

    assert completed.kind == attrs.evolve(kind, address=address)


def _shared_with_address(machine: Machine) -> SharedMachine:
    """Return the shared settings with the address kept as it is, user name included."""
    kind = machine.kind
    assert not isinstance(kind, Local)
    machine_fields = {field.name for field in attrs.fields(Machine)}
    names = {field.name for field in attrs.fields(SharedMachine)} & machine_fields - {"kind"}
    fields = {name: getattr(machine, name) for name in names}
    if isinstance(kind, SSH):
        return SharedMachine(**fields, kind=MachineKind.ssh, address=kind.address)
    return SharedMachine(**fields, kind=MachineKind.wsl, address=kind.address)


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
    kind = attrs.evolve(SERVER, address=address)
    return attrs.evolve(CALCUL, name=name, kind=kind, environments=environments)


def test_a_study_finds_its_machine_by_host_on_a_colleagues_computer() -> None:
    """The host decides first, even when another of the colleague's machines has the name."""
    theirs = _colleague("cluster", "bob@server.example.org", STABLE)
    same_name_other_host = _colleague("server", "server.other-lab.org", STABLE)

    found = match_choice(choose_machine(MINE, STABLE), [LOCAL, same_name_other_host, theirs])

    assert found == ChoiceMatch(theirs, STABLE)


def test_among_machines_of_one_host_the_one_with_the_same_name_is_chosen() -> None:
    """Two machines on one host, such as two workspaces: the name decides."""
    other = _colleague("server-big", "server.example.org", STABLE)
    same = _colleague("server", "server.example.org", STABLE)

    assert match_choice(choose_machine(MINE, STABLE), [other, same]) == ChoiceMatch(same, STABLE)


def test_a_machine_on_another_host_is_found_by_name_and_marked() -> None:
    """A ``Host`` alias can hide the host, so the name matches; but it may be another cluster.

    The match says the host differs, so the app asks before it runs there.
    """
    alias = _colleague("server", "c5", STABLE)

    found = match_choice(choose_machine(MINE, STABLE), [LOCAL, alias])

    assert found == ChoiceMatch(alias, STABLE, host_differs=True)


def test_the_local_machine_is_found_by_name() -> None:
    """The local machine has no address, so its name finds it."""
    assert match_choice(choose_machine(LOCAL), [CALCUL, LOCAL]) == ChoiceMatch(LOCAL, None)


def test_no_matching_machine_gives_none() -> None:
    """Neither host nor name matches: the app says so and selects the local machine."""
    assert match_choice(choose_machine(MINE, STABLE), [LOCAL, UBUNTU]) is None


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

    found = match_choice(choose_machine(MINE, STABLE), [theirs])

    assert found is not None
    assert found.machine == theirs
    assert (None if found.environment is None else found.environment.name) == expected


def test_a_choice_is_read_from_its_stored_form() -> None:
    """A study stores its choice with these keys, and no user name in the host."""
    text = json.dumps(
        {
            "machine": "server",
            "host": "server.example.org",
            "environment": {"name": "stable", "version": "18.1.0"},
        },
    )

    assert serialization.from_json(text, MachineChoice) == choose_machine(MINE, STABLE)


def test_a_diff_names_each_changed_field_and_only_those() -> None:
    """A changed address and environment are named; an unchanged machine has no difference."""
    kind = attrs.evolve(SERVER, address="server-b.example.org")
    edited = attrs.evolve(MINE, kind=kind, environments=(STABLE,))

    assert diff_machine(MINE, edited) == {"address", "environments"}
    assert diff_machine(MINE, attrs.evolve(MINE)) == set()


def test_a_diff_names_the_kind_when_the_machine_changes_kind() -> None:
    """A machine that changes kind, even with the same address and cores, has a new ``kind``."""
    edited = attrs.evolve(MINE, kind=WSL(address=SERVER.address, cores=SERVER.cores))

    assert diff_machine(MINE, edited) == {"kind"}


OTHER = attrs.evolve(UBUNTU, name="debian", kind=WSL(address="Debian", cores=(0, 1)))


def test_an_update_changes_the_file_as_it_is_now(tmp_path: Path) -> None:
    """An edit applies to the file as another app left it, so that app's machine stays."""
    path = tmp_path / "machines.json"
    save_machines(path, LOCAL, [CALCUL])
    save_machines(path, LOCAL, [CALCUL, UBUNTU])  # another app, meanwhile

    saved = update_machines(path, LOCAL, lambda machines: (*machines, OTHER))

    assert saved == (LOCAL, CALCUL, UBUNTU, OTHER)
    assert load_machines(path, LOCAL) == saved


def test_a_first_update_creates_the_file(tmp_path: Path) -> None:
    """Adding the first machine creates the folder and ``machines.json``."""
    path = tmp_path / "config" / "machines.json"

    saved = update_machines(path, LOCAL, lambda machines: (*machines, CALCUL))

    assert saved == (LOCAL, CALCUL)
    assert load_machines(path, LOCAL) == saved


def _fail_to_edit(_machines: tuple[Machine, ...]) -> tuple[Machine, ...]:
    msg = "edit failed"
    raise RuntimeError(msg)


def _add_server_again(machines: tuple[Machine, ...]) -> tuple[Machine, ...]:
    return (*machines, CALCUL)


@pytest.mark.parametrize(
    ("change", "error"),
    [(_fail_to_edit, RuntimeError), (_add_server_again, MachinesError)],
    ids=["change-raises", "change-breaks-a-rule"],
)
def test_an_update_that_fails_leaves_the_file_as_it_was(
    tmp_path: Path,
    change: Callable[[tuple[Machine, ...]], tuple[Machine, ...]],
    error: type[Exception],
) -> None:
    """A change that raises, or that breaks a rule, writes nothing."""
    path = tmp_path / "machines.json"
    save_machines(path, LOCAL, [CALCUL])
    before = path.read_bytes()

    with pytest.raises(error):
        update_machines(path, LOCAL, change)

    assert path.read_bytes() == before
    assert sorted(child.name for child in tmp_path.iterdir()) == LOCKED_FILES


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permissions, which root ignores",
)
def test_a_file_in_a_read_only_folder_is_read_without_a_lock(tmp_path: Path) -> None:
    """An administrator's ``machines.json``, beside which the app can't write, still loads."""
    folder = tmp_path / "admin"
    save_machines(folder / "machines.json", LOCAL, [CALCUL])
    (folder / "machines.json.lock").unlink()
    folder.chmod(0o555)
    try:
        assert load_machines(folder / "machines.json", LOCAL) == (LOCAL, CALCUL)
        assert not (folder / "machines.json.lock").exists()
    finally:
        folder.chmod(0o755)


@contextlib.contextmanager
def _hold_lock(path: Path) -> Generator[None, None, None]:
    """Lock ``path`` as another app would: its ``.lock`` file, as the companion locks it."""
    fd = os.open(path.with_name(f"{path.name}.lock"), os.O_RDWR | os.O_CREAT)
    try:
        if sys.platform == "win32":
            import msvcrt  # noqa: PLC0415 (Windows only)

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            yield
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl  # noqa: PLC0415 (POSIX only)

            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


_ADD_A_MACHINE = """
import sys
from pathlib import Path, PurePosixPath
from composeui_hpc.runner.machines import update_machines
from composeui_hpc.runner.model import WSL, Local, Machine

folder = PurePosixPath("/w")
local = Machine(name="local", kind=Local(), workspace=folder, tmpdir=folder)
added = Machine(
    name="added", kind=WSL(address="Alpine", cores=(0,)), workspace=folder, tmpdir=folder
)
print("ready", flush=True)
update_machines(Path(sys.argv[1]), local, lambda machines: (*machines, added))
"""


def test_an_update_from_another_process_waits_for_the_lock(tmp_path: Path) -> None:
    """A second app waits while the first holds the lock, then changes the first app's result.

    Without the lock, the second app would read the file before the first app's save and
    write over it, losing ``ubuntu``.
    """
    path = tmp_path / "machines.json"
    save_machines(path, LOCAL, [CALCUL])
    with _hold_lock(path):
        child = subprocess.Popen(  # noqa: S603 (the test's own Python and script)
            [sys.executable, "-c", _ADD_A_MACHINE, str(path)],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert child.stdout is not None
            assert child.stdout.readline() == "ready\n"
            # While the lock is held, the other app can't finish however long it is given; a
            # slow machine can't fail this. Without the lock it ends in a few milliseconds.
            with pytest.raises(subprocess.TimeoutExpired):
                child.wait(timeout=1)
            # This app saves while holding the lock: the other app must not have read yet.
            stored = [json.loads(serialization.to_json(machine)) for machine in (CALCUL, UBUNTU)]
            path.write_text(json.dumps({"format_version": 1, "machines": stored}), "utf-8")
        except BaseException:
            child.kill()
            child.wait()
            raise
    try:
        assert child.wait(timeout=60) == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()

    names = [machine.name for machine in load_machines(path, LOCAL)]
    assert names == ["local", "server", "ubuntu", "added"]


def test_a_save_leaves_a_file_from_a_newer_version_alone(tmp_path: Path) -> None:
    """An older app doesn't replace a newer version's file and lose what it added."""
    path = tmp_path / "machines.json"
    newer = json.dumps({"format_version": 7, "machines": [], "added_later": True})
    path.write_text(newer, encoding="utf-8")

    with pytest.raises(serialization.NewerFormatError):
        save_machines(path, LOCAL, [CALCUL])

    assert path.read_text(encoding="utf-8") == newer


def test_a_save_repairs_a_file_that_cant_be_read(tmp_path: Path) -> None:
    """A broken ``machines.json`` is replaced: saving is how the user repairs it."""
    path = tmp_path / "machines.json"
    path.write_text("{ cut by a bad edit", encoding="utf-8")

    save_machines(path, LOCAL, [CALCUL])

    assert load_machines(path, LOCAL) == (LOCAL, CALCUL)


def test_a_file_that_isnt_text_is_unreadable(tmp_path: Path) -> None:
    """Bytes that aren't UTF-8 give ``UnreadableError`` with the path, not a crash."""
    path = tmp_path / "machines.json"
    path.write_bytes(b"\xff\xfe{}")

    with pytest.raises(serialization.UnreadableError, match=r"machines\.json"):
        load_machines(path, LOCAL)


@pytest.mark.parametrize("machine", [CALCUL, SHARED], ids=["format-1", "with-a-memory-cgroup"])
def test_a_shared_machine_without_an_address_is_not_imported(machine: Machine) -> None:
    """An ``ssh`` machine that can't be reached is refused, in each format of an export."""
    stored = json.loads(export_machine(machine))
    del stored["address"]
    with pytest.raises(MachinesError, match="no address"):
        import_machine(json.dumps(stored))


_EXPORTED = export_machine(CALCUL)


@pytest.mark.parametrize(
    ("text", "error", "message"),
    [
        ("not JSON", serialization.UnreadableError, "not valid JSON"),
        ("[]", serialization.UnreadableError, "expected a JSON object"),
        ("{}", serialization.UnreadableError, "format_version"),
        ('{"format_version": 1}', serialization.UnreadableError, r"missing @ \$\.name"),
        (
            _EXPORTED.replace('"kind": "ssh"', '"kind": "pbs"'),
            serialization.UnreadableError,
            "expected one of ssh, wsl, slurm, not 'pbs'",
        ),
        (
            _EXPORTED.replace('"kind": "ssh"', '"kind": "pbs"').replace(
                '"address": "server.example.org"', '"address": null'
            ),
            serialization.UnreadableError,
            "expected one of ssh, wsl, slurm, not 'pbs'",
        ),
        (
            _EXPORTED.replace('"kind": "ssh"', '"kind": "local"').replace('"/local/tmp"', "3"),
            serialization.UnreadableError,
            "tmpdir",
        ),
        (_EXPORTED.replace('"/local/tmp"', "3"), serialization.UnreadableError, "tmpdir"),
        (
            _EXPORTED.replace('"format_version": 1', '"format_version": 5'),
            serialization.NewerFormatError,
            "format 4",
        ),
    ],
    ids=[
        "not JSON",
        "a list",
        "an empty object",
        "no fields",
        "an unknown kind",
        "an unknown kind without an address",
        "a local machine with a broken tmpdir",
        "a broken tmpdir",
        "a newer version",
    ],
)
def test_an_import_that_isn_t_a_machine_stays_unreadable(
    text: str, error: type[Exception], message: str
) -> None:
    """Only a local machine or a missing address are refused as such; the rest can't be read."""
    with pytest.raises(error, match=message) as raised:
        import_machine(text)

    assert type(raised.value) is error


def test_each_kind_of_machine_gets_its_transport() -> None:
    """The local machine runs here; an ``ssh`` one goes through ``ssh``, with its compression.

    WSL has no transport yet: it is refused with the machine's name, not reached by another.
    """
    local = transport_for(LOCAL, windows=False)
    ssh = transport_for(attrs.evolve(CALCUL, compress=False), windows=True)

    assert isinstance(local, LocalTransport)
    assert isinstance(ssh, SSHTransport)
    assert (ssh.target, ssh.compress) == ("user@server.example.org", False)
    with pytest.raises(MachinesError, match="'ubuntu' is a WSL machine"):
        transport_for(UBUNTU)


def test_on_windows_this_computer_has_no_transport() -> None:
    """Its runs have no transport: on Windows, the local machine is refused, by default too.

    The app's views then show why, as for a machine that can't be reached.
    """
    with pytest.raises(MachinesError, match="No transport reaches local: it is this computer"):
        transport_for(LOCAL, windows=True)
    if sys.platform == "win32":
        with pytest.raises(MachinesError, match="No transport"):
            transport_for(LOCAL)
    else:
        assert isinstance(transport_for(LOCAL), LocalTransport)


# ---------------------------------------------------------------------------------------------
# The rules of an edit while the machine has runs


_CHANGES = {
    "name": attrs.evolve(CALCUL, name="cluster"),
    "address": attrs.evolve(CALCUL, kind=attrs.evolve(SERVER, address="server-b.example.org")),
    "workspace": attrs.evolve(CALCUL, workspace=PurePosixPath("/scratch/user/other")),
    "kind": attrs.evolve(CALCUL, kind=WSL(address=SERVER.address, cores=SERVER.cores)),
}


@pytest.mark.parametrize("field", RUN_FIELDS)
def test_a_field_that_finds_the_runs_can_t_change_while_the_machine_has_runs(field: str) -> None:
    """The message names the field and each run, and says what to do."""
    with pytest.raises(MachinesError) as refused:
        check_change(CALCUL, _CHANGES[field], ["run-1", "run-2"])

    message = str(refused.value)
    assert f"The {field} of the machine 'server' can't change" in message
    assert "run-1, run-2" in message
    assert "remove them from the machine" in message


def test_a_machine_with_runs_can_t_be_removed() -> None:
    """The removal is refused, and the message names the runs."""
    with pytest.raises(MachinesError, match=r"'server' can't be removed .*: run-1\."):
        check_change(CALCUL, None, ["run-1"])


def test_a_machine_with_runs_changes_its_other_settings() -> None:
    """Cores, limits and environments apply to the runs that start later."""
    edited = attrs.evolve(
        CALCUL,
        kind=attrs.evolve(SERVER, cores=(0, 1)),
        send_confirm_mb=10,
        environments=(STABLE,),
    )

    check_change(CALCUL, edited, ["run-1"])


@pytest.mark.parametrize("new", [*_CHANGES.values(), None])
def test_a_machine_without_runs_changes_or_goes(new: Machine | None) -> None:
    """Without a run that holds it, every change and the removal pass."""
    check_change(CALCUL, new, [])


def test_the_versions_found_go_to_their_environments_only() -> None:
    """An environment that the test didn't read keeps its version; the others take theirs."""
    dev = Environment(name="dev", path=PurePosixPath("/opt/dev"), version="17.0")
    stable = attrs.evolve(STABLE, version="18.0")
    machine = attrs.evolve(CALCUL, environments=(stable, dev))

    updated = with_versions(machine, {"stable": "18.1", "gone": "1.0"})

    assert updated.environments == (attrs.evolve(stable, version="18.1"), dev)


# ---------------------------------------------------------------------------------------------
# The local machine's settings

FOUND = Environment(name="18.1", path=PurePosixPath("/home/user/solvers/18.1"))
"""An environment that the app finds at each start, such as in its folder of solvers."""
APP_LOCAL = attrs.evolve(
    LOCAL, environments=(FOUND, Environment(name="17.4", path=PurePosixPath("/opt/17.4")))
)
OWN = Environment(name="dev", path=PurePosixPath("/home/user/dev/install"))


def _edit_local(change: Callable[[Machine], Machine]) -> Callable[..., list[Machine]]:
    def edit(machines: tuple[Machine, ...]) -> list[Machine]:
        return [change(m) if isinstance(m.kind, Local) else m for m in machines]

    return edit


def test_the_local_machine_keeps_what_the_user_changed_and_only_that(tmp_path: Path) -> None:
    """Its workspace, cores and environments come back after the app's local machine.

    The file holds only what differs from the app's: an environment the app gives and the user
    didn't change stays the app's. A version alone, as Test connection reads it, isn't a change:
    it is kept beside, for an environment that the app gives without one.
    """
    path = tmp_path / "machines.json"
    # an edit keeps its version with it, not beside
    moved = attrs.evolve(FOUND, path=PurePosixPath("/data/18.1"), version="18.1.0")

    def change(local: Machine) -> Machine:
        environments = (moved, attrs.evolve(APP_LOCAL.environments[1], version="17.4.1"), OWN)
        return attrs.evolve(
            local,
            kind=Local(cores=(0, 1, 2, 3)),
            workspace=PurePosixPath("/data/workspace"),
            environments=environments,
        )

    saved = update_machines(path, APP_LOCAL, _edit_local(change))

    text = path.read_text(encoding="utf-8")
    assert json.loads(text) == {
        "format_version": 3,
        "local": {
            "workspace": "/data/workspace",
            "cores": "0-3",
            "environments": [
                {"name": "18.1", "path": "/data/18.1", "setup": [], "version": "18.1.0"},
                {"name": "dev", "path": "/home/user/dev/install", "setup": [], "version": None},
            ],
            "versions": [{"name": "17.4", "path": "/opt/17.4", "setup": [], "version": "17.4.1"}],
        },
    }
    expected = attrs.evolve(
        APP_LOCAL,
        kind=Local(cores=(0, 1, 2, 3)),
        workspace=PurePosixPath("/data/workspace"),
        environments=(moved, attrs.evolve(APP_LOCAL.environments[1], version="17.4.1"), OWN),
    )
    assert saved == (expected,)
    assert load_machines(path, APP_LOCAL) == (expected,)
    # an older version, which reads format 2 at most, leaves the file alone
    with pytest.raises(serialization.NewerFormatError, match="in format 3"):
        serialization.from_versioned_json(text, Machine, newest=2)


def test_removing_an_edited_environment_of_the_app_brings_the_app_s_back(
    tmp_path: Path,
) -> None:
    """The user's edit goes; so does an edit that the app's environment came to match."""
    path = tmp_path / "machines.json"
    moved = attrs.evolve(FOUND, path=PurePosixPath("/data/18.1"))
    other = APP_LOCAL.environments[1]

    def edit(*environments: Environment) -> Callable[..., list[Machine]]:
        return _edit_local(lambda m: attrs.evolve(m, environments=environments))

    update_machines(path, APP_LOCAL, edit(moved, other, OWN))
    update_machines(path, APP_LOCAL, edit(other, OWN))
    assert load_machines(path, APP_LOCAL)[0].environments == (*APP_LOCAL.environments, OWN)
    update_machines(path, APP_LOCAL, edit(moved, other, OWN))
    app_moved = attrs.evolve(APP_LOCAL, environments=(moved, other))
    update_machines(path, app_moved, _edit_local(lambda m: m))

    assert load_machines(path, APP_LOCAL)[0].environments == (*APP_LOCAL.environments, OWN)


def test_the_app_s_local_machine_shows_through_what_the_user_didn_t_change(
    tmp_path: Path,
) -> None:
    """The app may give other environments, cores or workspace at a later start.

    What the user changed still wins; the rest is the app's of the day. An environment that
    the user edited stays, as the user's, when the app no longer gives it.
    """
    path = tmp_path / "machines.json"
    moved = attrs.evolve(FOUND, path=PurePosixPath("/data/18.1"))
    update_machines(
        path,
        APP_LOCAL,
        _edit_local(lambda m: attrs.evolve(m, environments=(moved, m.environments[1]))),
    )
    later = attrs.evolve(
        APP_LOCAL,
        kind=Local(cores=(0, 1)),
        workspace=PurePosixPath("/new/workspace"),
        environments=(Environment(name="17.4", path=PurePosixPath("/usr/17.4")),),
    )

    assert load_machines(path, later) == (
        attrs.evolve(later, environments=(*later.environments, moved)),
    )


def test_a_local_machine_like_the_app_s_writes_no_settings(tmp_path: Path) -> None:
    """Changing a setting back to the app's removes it: an older version reads the file."""
    path = tmp_path / "machines.json"
    update_machines(
        path, APP_LOCAL, _edit_local(lambda m: attrs.evolve(m, workspace=PurePosixPath("/x")))
    )

    update_machines(path, APP_LOCAL, _edit_local(lambda _: APP_LOCAL))

    assert json.loads(path.read_text(encoding="utf-8")) == {"format_version": 1}
    assert load_machines(path, APP_LOCAL) == (APP_LOCAL,)


def _read_version(local: Machine) -> Machine:
    return with_versions(local, {"18.1": "18.1.0"})


def _versioned(local: Machine) -> Machine:
    """Give the version in the app, as an app that reads it itself."""
    return attrs.evolve(local, environments=(attrs.evolve(FOUND, version="18.0"),))


def _moved(local: Machine) -> Machine:
    """Move the app's environment, as when the user points it at another install."""
    return attrs.evolve(local, environments=(attrs.evolve(FOUND, path=PurePosixPath("/x")),))


def _set_up(local: Machine) -> Machine:
    return attrs.evolve(local, environments=(attrs.evolve(FOUND, setup=("module load x",)),))


def _gone(local: Machine) -> Machine:
    return attrs.evolve(local, environments=())


@pytest.mark.parametrize(
    ("later", "version"),
    [(_versioned, "18.0"), (_moved, None), (_set_up, None), (_gone, None)],
)
def test_a_version_read_of_the_app_s_environment_holds_while_the_app_gives_it_alike(
    tmp_path: Path, later: Callable[[Machine], Machine], version: str | None
) -> None:
    """Test connection's version comes back while the app gives the environment as it read it.

    The app's own version wins. An environment moved or set up otherwise, or gone, loses the
    version read, and the next save forgets it.
    """
    path = tmp_path / "machines.json"
    app = attrs.evolve(LOCAL, environments=(FOUND,))
    update_machines(path, app, _edit_local(_read_version))
    assert load_machines(path, app)[0].environments == (attrs.evolve(FOUND, version="18.1.0"),)

    app_later = later(app)
    (local,) = load_machines(path, app_later)
    assert [e.version for e in local.environments] == ([version] if app_later.environments else [])
    update_machines(path, app_later, _edit_local(lambda m: m))
    assert json.loads(path.read_text(encoding="utf-8")) == {"format_version": 1}


def test_a_save_without_the_local_machine_keeps_its_settings(tmp_path: Path) -> None:
    """``save_machines`` replaces the remote machines; the local one's settings stay."""
    path = tmp_path / "machines.json"
    with_mine = attrs.evolve(APP_LOCAL, environments=(*APP_LOCAL.environments, OWN))
    save_machines(path, APP_LOCAL, [with_mine, CALCUL])

    save_machines(path, APP_LOCAL, [UBUNTU])

    assert load_machines(path, APP_LOCAL) == (with_mine, UBUNTU)


def _without_an_app_environment(local: Machine) -> Machine:
    return attrs.evolve(local, environments=local.environments[1:])


def _renamed(local: Machine) -> Machine:
    return attrs.evolve(local, name="laptop")


def _other_settings(local: Machine) -> Machine:
    return attrs.evolve(local, tmpdir=PurePosixPath("/t"), compress=False)


def _own_environment_twice(local: Machine) -> Machine:
    return attrs.evolve(local, environments=(*local.environments, OWN, OWN))


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            _without_an_app_environment,
            r"The app gives the environments 18\.1 of the local machine 'local'",
        ),
        (_renamed, "not its name"),
        (_other_settings, "not its compress, tmpdir"),
        (_own_environment_twice, "two environments named 'dev'"),
    ],
    ids=["app-environment-removed", "renamed", "other-settings", "environment-twice"],
)
def test_a_change_of_the_local_machine_beyond_its_settings_is_refused(
    tmp_path: Path, change: Callable[[Machine], Machine], message: str
) -> None:
    """Only the workspace, cores and environments change; the app's environments stay."""
    path = tmp_path / "machines.json"

    with pytest.raises(MachinesError, match=message):
        update_machines(path, APP_LOCAL, _edit_local(change))
    with pytest.raises(MachinesError, match=message):
        save_machines(path, APP_LOCAL, [change(APP_LOCAL)])

    assert not path.exists()


def test_two_local_machines_are_refused(tmp_path: Path) -> None:
    """There is one local machine: the app's."""
    with pytest.raises(MachinesError, match="Two local machines"):
        save_machines(tmp_path / "machines.json", APP_LOCAL, [APP_LOCAL, APP_LOCAL])


@pytest.mark.parametrize(
    ("local", "error", "message"),
    [
        ({"cores": "seven"}, serialization.UnreadableError, r"@ \$\.local\.cores"),
        ({"cores": 3}, serialization.UnreadableError, r"core list .* not 3 @ \$\.local\.cores"),
        ({"shell": "zsh"}, serialization.UnreadableError, "shell"),
        (
            {"environments": [{"name": "dev", "path": "/a"}, {"name": "dev", "path": "/b"}]},
            MachinesError,
            "two environments named 'dev'",
        ),
    ],
    ids=["bad-cores", "cores-not-text", "unknown-setting", "environment-twice"],
)
def test_local_settings_edited_by_hand_that_break_a_rule_name_the_file(
    tmp_path: Path, local: dict[str, Any], error: type[Exception], message: str
) -> None:
    """A wrong ``local`` key is refused, with the file's path and the setting."""
    path = tmp_path / "machines.json"
    path.write_text(json.dumps({"format_version": 1, "local": local}), encoding="utf-8")

    with pytest.raises(error, match=message) as caught:
        load_machines(path, APP_LOCAL)

    assert str(path) in str(caught.value)


def test_local_settings_written_by_hand_are_read(tmp_path: Path) -> None:
    """All cores, a workspace and an environment, as a user writes them."""
    path = tmp_path / "machines.json"
    local = {"cores": "all", "workspace": "/w", "environments": [{"name": "dev", "path": "/d"}]}
    path.write_text(json.dumps({"format_version": 1, "local": local}), encoding="utf-8")
    app_local = attrs.evolve(APP_LOCAL, kind=Local(cores=(0, 1)))

    assert load_machines(path, app_local) == (
        attrs.evolve(
            app_local,
            kind=Local(),
            workspace=PurePosixPath("/w"),
            environments=(
                *APP_LOCAL.environments,
                Environment(name="dev", path=PurePosixPath("/d")),
            ),
        ),
    )


def test_windows_folders_of_the_local_machine_keep_their_drive(tmp_path: Path) -> None:
    """On Windows, the app writes this computer's folders as ``PurePosixPath("C:/...")``.

    They come back as written, and ``Path`` reads them back as this computer's folders.
    """
    path = tmp_path / "machines.json"
    windows = attrs.evolve(
        APP_LOCAL,
        workspace=PurePosixPath("C:/Users/me/AppData/Local/my-app/workspace"),
        tmpdir=PurePosixPath("C:/Users/me/AppData/Local/Temp"),
        environments=(Environment(name="18.1", path=PurePosixPath("C:/solvers/18.1")),),
    )
    own = Environment(name="dev", path=PurePosixPath("D:/dev/install"))

    def edit(local: Machine) -> Machine:
        workspace = PurePosixPath("D:/data/workspace")
        return attrs.evolve(local, workspace=workspace, environments=(*local.environments, own))

    update_machines(path, windows, _edit_local(edit))
    (local,) = load_machines(path, windows)

    assert local.workspace == PurePosixPath("D:/data/workspace")
    assert local.environments[-1] == own
    if sys.platform == "win32":
        assert Path(str(local.workspace)) == Path("D:\\data\\workspace")
        assert Path(str(local.workspace)).is_absolute()


CLUSTER = Machine(
    name="cluster",
    kind=Slurm(
        address="me@login.example.org",
        partition="long",
        account="beams",
        constraint="intel",
        options=("--gres=gpu:1",),
    ),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/tmp"),  # noqa: S108 (a folder on the machine, not here)
)


def test_a_cluster_is_saved_with_its_settings_in_a_format_that_older_versions_leave_alone(
    tmp_path: Path,
) -> None:
    """A setting left to the cluster isn't written; SLURM chooses the cores, so there is none."""
    path = tmp_path / "machines.json"

    save_machines(path, LOCAL, (LOCAL, CLUSTER))

    stored = json.loads(path.read_text(encoding="utf-8"))
    (machine,) = stored["machines"]
    assert stored["format_version"] == 5
    assert {key: machine.get(key) for key in ("kind", "address", "partition", "account")} == {
        "kind": "slurm",
        "address": "me@login.example.org",
        "partition": "long",
        "account": "beams",
    }
    assert (machine["constraint"], machine["options"]) == ("intel", ["--gres=gpu:1"])
    assert not {"qos", "cores"} & machine.keys()
    assert load_machines(path, LOCAL) == (LOCAL, CLUSTER)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"cores": "0-3"}, r"SLURM chooses those of each run @ \$\.machines\[0\]\.cores"),
        ({"partition": 5}, "expected text, not 5"),
        ({"options": ["--array=3"]}, "sets this option of sbatch itself"),
        ({"kind": "ssh", "cores": "0-3"}, "partition"),
    ],
    ids=["cores", "number-for-partition", "option-not-to-set", "partition-of-an-ssh-machine"],
)
def test_a_cluster_with_a_setting_that_isn_t_its_own_is_refused(
    tmp_path: Path, change: dict[str, object], message: str
) -> None:
    """The message names the field to correct in ``machines.json``."""
    path = tmp_path / "machines.json"
    save_machines(path, LOCAL, (LOCAL, CLUSTER))
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["machines"][0].update(change)
    path.write_text(json.dumps(stored), encoding="utf-8")

    with pytest.raises(serialization.UnreadableError, match=message):
        load_machines(path, LOCAL)


def test_an_exported_cluster_keeps_what_colleagues_share() -> None:
    """The partition and the options are the cluster's; the account and the user name aren't."""
    text = export_machine(CLUSTER)

    shared = import_machine(text)
    back = shared.to_machine(
        workspace=CLUSTER.workspace, cores=ALL_CORES, user="me", account="beams"
    )

    assert "beams" not in text
    assert "me@" not in text
    assert json.loads(text)["format_version"] == 3
    assert back == CLUSTER


@pytest.mark.parametrize(
    ("kind", "field"),
    [(MachineKind.ssh, {"partition": "long"}), (MachineKind.slurm, {"partition": "a b"})],
    ids=["ssh-with-a-partition", "partition-with-a-space"],
)
def test_an_import_with_settings_that_its_kind_can_t_have_is_refused(
    kind: Literal[MachineKind.ssh, MachineKind.slurm], field: dict[str, str]
) -> None:
    """A file edited by hand."""
    good = json.loads(export_machine(attrs.evolve(CLUSTER, kind=SERVER)))
    text = json.dumps({**good, "kind": kind.value, "format_version": 3, **field})

    with pytest.raises(serialization.UnreadableError, match="partition"):
        import_machine(text)


def test_a_cluster_is_reached_on_its_login_node() -> None:
    """With the machine's address and compression, as an ``ssh`` machine."""
    transport = transport_for(attrs.evolve(CLUSTER, compress=False))

    assert isinstance(transport, SSHTransport)
    assert (transport.target, transport.compress) == ("me@login.example.org", False)
