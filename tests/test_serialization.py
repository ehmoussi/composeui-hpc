"""The domain model goes to JSON text and back unchanged, and refuses keys it doesn't know."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Union

import attrs
import pytest

from composeui_hpc.runner import serialization
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    AllCores,
    Attempt,
    Command,
    Environment,
    ExecutionState,
    Local,
    LocalPath,
    Machine,
    Resources,
    Run,
    RunRef,
    RunRequest,
    RunState,
)

if TYPE_CHECKING:
    from collections.abc import Callable

SSH_MACHINE = Machine(
    name="server",
    kind=SSH(address="user@server.example.org", cores=(0, 1, 2, 3, 32, 33)),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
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
    kind=Local(),
    workspace=PurePosixPath("/home/user/.cache/my-app"),
    tmpdir=PurePosixPath("/local/tmp"),
)


@pytest.mark.parametrize(
    "machine",
    [
        SSH_MACHINE,
        attrs.evolve(SSH_MACHINE, kind=SSH(address="server", cores=ALL_CORES)),
        LOCAL_MACHINE,
        attrs.evolve(LOCAL_MACHINE, kind=Local(cores=(0, 1))),
    ],
    ids=["ssh-full", "ssh-all-cores", "local-minimal", "local-with-cores"],
)
def test_a_machine_round_trips_through_json_text(machine: Machine) -> None:
    """Every field, set or left at its default, comes back equal, paths as ``PurePosixPath``."""
    text = serialization.to_json(machine)

    assert isinstance(json.loads(text), dict)
    assert serialization.from_json(text, Machine) == machine


@pytest.mark.parametrize(
    ("stored", "cores"), [("4-5", (4, 5)), ("all", ALL_CORES)], ids=["core-list", "all-cores"]
)
def test_a_machine_is_read_from_its_stored_form(
    stored: str, cores: Union[tuple[int, ...], AllCores]
) -> None:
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
            "cores": stored,
            "environments": [
                {"name": "dev", "path": "/opt/solver", "setup": ["module load openmpi/4.1"]},
            ],
        },
    )

    assert serialization.from_json(text, Machine) == Machine(
        name="server",
        kind=SSH(address="server", cores=cores),
        workspace=PurePosixPath("/scratch/user/my-app"),
        tmpdir=PurePosixPath("/local/tmp"),
        environments=(
            Environment(
                name="dev",
                path=PurePosixPath("/opt/solver"),
                setup=("module load openmpi/4.1",),
            ),
        ),
    )


def _add_key_to_machine(data: dict[str, Any]) -> None:
    data["colour"] = "red"


def _add_key_to_environment(data: dict[str, Any]) -> None:
    data["environments"][0]["colour"] = "red"


@pytest.mark.parametrize(
    "add_key",
    [_add_key_to_machine, _add_key_to_environment],
    ids=["machine", "nested-environment"],
)
def test_an_unknown_key_is_refused(add_key: Callable[[dict[str, Any]], object]) -> None:
    """A key the model doesn't know is an error, not silently dropped, even in a nested class."""
    data = json.loads(serialization.to_json(SSH_MACHINE))
    add_key(data)

    with pytest.raises(serialization.UnreadableError, match="colour"):
        serialization.from_json(json.dumps(data), Machine)


PARIS_WINTER = timezone(timedelta(hours=1))


@pytest.mark.parametrize(
    "state",
    [
        RunState(
            execution=ExecutionState.out_of_memory,
            observed_at=datetime(2026, 11, 28, 15, 25, 1, tzinfo=PARIS_WINTER),
            native="OUT_OF_MEMORY",
            reason="memory cap of 4 GB reached",
            exit_code=137,
            cores="0-3,8",
        ),
        RunState(
            execution=ExecutionState.running,
            observed_at=datetime(2026, 11, 28, 14, 25, 1, tzinfo=timezone.utc),
        ),
    ],
    ids=["full-other-zone", "minimal-utc"],
)
def test_a_run_state_round_trips_through_json_text(state: RunState) -> None:
    """A run state comes back equal, its time the same instant even from another zone."""
    assert serialization.from_json(serialization.to_json(state), RunState) == state


def test_a_run_state_is_read_from_its_stored_form() -> None:
    """The enum strings and the ISO 8601 time with its offset are the stored format."""
    text = json.dumps(
        {
            "execution": "machine_stopped",
            "observed_at": "2026-11-28T14:25:01+00:00",
            "native": "gone",
        },
    )

    assert serialization.from_json(text, RunState) == RunState(
        execution=ExecutionState.machine_stopped,
        observed_at=datetime(2026, 11, 28, 14, 25, 1, tzinfo=timezone.utc),
        native="gone",
    )


def test_a_run_state_is_written_with_its_time_in_utc() -> None:
    """The stored time is UTC, so times written from computers in other zones compare as text."""
    state = RunState(
        execution=ExecutionState.completed,
        observed_at=datetime(2026, 11, 28, 15, 25, 1, tzinfo=PARIS_WINTER),
    )

    stored = json.loads(serialization.to_json(state))

    assert stored["observed_at"] == "2026-11-28T14:25:01+00:00"


def test_a_naive_time_is_refused_on_write() -> None:
    """A time without a timezone is not stored: as UTC it could be hours off."""
    state = RunState(
        execution=ExecutionState.completed,
        observed_at=datetime(2026, 11, 28, 15, 25, 1),  # noqa: DTZ001 (the refused input)
    )

    with pytest.raises(ValueError, match="without a timezone"):
        serialization.to_json(state)


def test_a_naive_time_is_refused_on_read() -> None:
    """A stored time without an offset is unreadable, and the error names its key."""
    text = json.dumps({"execution": "completed", "observed_at": "2026-11-28T14:25:01"})

    with pytest.raises(serialization.UnreadableError, match="observed_at"):
        serialization.from_json(text, RunState)


def test_a_versioned_file_round_trips_with_its_format_version_first() -> None:
    """A stored file starts with ``format_version``, and reads back as the object it holds."""
    text = serialization.to_versioned_json(SSH_MACHINE)

    assert next(iter(json.loads(text).items())) == ("format_version", 1)
    assert serialization.from_versioned_json(text, Machine) == SSH_MACHINE


def test_a_file_from_a_newer_version_is_refused_before_its_other_keys() -> None:
    """A newer format is reported as such, even when the newer version also added keys."""
    data = json.loads(serialization.to_versioned_json(SSH_MACHINE))
    data.update(format_version=2, colour="red")

    with pytest.raises(serialization.NewerFormatError, match="newer version") as caught:
        serialization.from_versioned_json(json.dumps(data), Machine)

    assert caught.value.version == 2


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"name": "local"}', "format_version"),
        ('{"format_version": 0, "name": "local"}', "format_version"),
        ('{"format_version": true, "name": "local"}', "format_version"),
        ('{"format_version": "1", "name": "local"}', "format_version"),
        ('[{"format_version": 1}]', "JSON object"),
    ],
    ids=["missing", "zero", "true", "text", "not-an-object"],
)
def test_a_file_without_a_valid_format_version_is_unreadable(text: str, message: str) -> None:
    """A file whose format version can't be read is unreadable, not from a newer version."""
    with pytest.raises(serialization.UnreadableError, match=message) as caught:
        serialization.from_versioned_json(text, Machine)

    assert not isinstance(caught.value, serialization.NewerFormatError)


@pytest.mark.parametrize(
    "resources",
    [
        Resources(
            threads=4,
            ranks=2,
            memory_mb=8000,
            time_limit_s=3600,
            allowed_cores=(0, 1, 2, 3, 8, 9, 10, 11),
        ),
        Resources(),
    ],
    ids=["full", "defaults"],
)
def test_resources_round_trip_through_json_text(resources: Resources) -> None:
    """Resources come back equal, limits set or left as ``None``."""
    assert serialization.from_json(serialization.to_json(resources), Resources) == resources


def test_resources_are_read_from_their_stored_form() -> None:
    """The keys and units are the stored format: megabytes of memory, seconds of time."""
    text = json.dumps({"threads": 4, "memory_mb": 8000, "time_limit_s": 3600})

    assert serialization.from_json(text, Resources) == Resources(
        threads=4,
        memory_mb=8000,
        time_limit_s=3600,
    )


def test_allowed_cores_are_stored_as_a_core_list_and_left_out_when_unset() -> None:
    """Written as machines.json writes cores; resources without them are written as before.

    A version older than the allowed cores reads such resources: it refuses keys it doesn't know.
    """
    text = json.dumps({"threads": 2, "allowed_cores": "40-41,48"})

    assert serialization.from_json(text, Resources) == Resources(
        threads=2, allowed_cores=(40, 41, 48)
    )
    assert "allowed_cores" not in json.loads(serialization.to_json(Resources()))


@pytest.mark.parametrize(
    ("allowed", "message"),
    [
        ([40, 41], "expected a core list such as 0-7,32-39"),
        (None, "expected a core list such as 0-7,32-39"),
        ("41-40", "is reversed"),
    ],
    ids=["a-list", "null", "a-reversed-range"],
)
def test_allowed_cores_that_aren_t_a_core_list_are_unreadable(
    allowed: object, message: str
) -> None:
    """They are read as a core list, as a machine's cores are."""
    text = json.dumps({"allowed_cores": allowed})

    with pytest.raises(serialization.UnreadableError, match=message):
        serialization.from_json(text, Resources)


def test_resources_with_zero_threads_are_unreadable() -> None:
    """A stored value the model refuses, such as zero threads, is unreadable, and says why."""
    with pytest.raises(serialization.UnreadableError, match=r"'threads' must be >= 1.*\$"):
        serialization.from_json('{"threads": 0}', Resources)


FULL_REQUEST = RunRequest(
    machine="server",
    environment="dev",
    command=Command(program="python3", arguments=("solver.py", "case one.json", "--fail=$X")),
    input_folder=LocalPath("C:\\Users\\user\\cases\\beam"),
    resources=Resources(threads=4, ranks=2, memory_mb=8000, time_limit_s=3600),
    external_inputs=(LocalPath("D:\\meshes\\beam.med"),),
    exclusions=("results/", "*.tmp"),
)
MINIMAL_REQUEST = RunRequest(
    machine="local",
    environment="stable",
    command=Command(program="solver"),
    input_folder=LocalPath("/home/user/cases/beam"),
)
RUN_FOLDER = PurePosixPath("/scratch/user/my-app/20261128-142501-3f9a2c7e")


@pytest.mark.parametrize(
    "obj",
    [
        FULL_REQUEST,
        MINIMAL_REQUEST,
        Run(id="20261128-142501-3f9a2c7e", request=FULL_REQUEST, computer="laptop-7"),
        Attempt(
            run_id="20261128-142501-3f9a2c7e", number=2, request=FULL_REQUEST, folder=RUN_FOLDER
        ),
        RunRef(machine="local", folder=RUN_FOLDER),
        RunRef(
            machine="cluster",
            folder=RUN_FOLDER,
            job_id="4242",
            submitted_at=datetime(2026, 11, 28, 15, 25, 1, tzinfo=PARIS_WINTER),
        ),
    ],
    ids=["request-full", "request-minimal", "run", "attempt", "ref-plain", "ref-scheduler"],
)
def test_a_run_object_round_trips_through_a_versioned_file(obj: object) -> None:
    """Runs, their requests, attempts and references come back equal from a stored file."""
    text = serialization.to_versioned_json(obj)

    assert serialization.from_versioned_json(text, type(obj)) == obj


def test_an_attempt_is_read_from_its_stored_form() -> None:
    """The keys of an attempt and of its nested request are the format of ``request.json``."""
    text = json.dumps(
        {
            "format_version": 1,
            "run_id": "20261128-142501-3f9a2c7e",
            "number": 1,
            "request": {
                "machine": "server",
                "environment": "dev",
                "command": {"program": "python3", "arguments": ["solver.py", "case.json"]},
                "input_folder": "/home/user/cases/beam",
                "resources": {"threads": 4, "memory_mb": 8000},
                "exclusions": ["results/"],
            },
            "folder": "/scratch/user/my-app/20261128-142501-3f9a2c7e",
        },
    )

    assert serialization.from_versioned_json(text, Attempt) == Attempt(
        run_id="20261128-142501-3f9a2c7e",
        number=1,
        request=RunRequest(
            machine="server",
            environment="dev",
            command=Command(program="python3", arguments=("solver.py", "case.json")),
            input_folder=LocalPath("/home/user/cases/beam"),
            resources=Resources(threads=4, memory_mb=8000),
            exclusions=("results/",),
        ),
        folder=RUN_FOLDER,
    )


def _empty_the_program(data: dict[str, Any]) -> None:
    data["request"]["command"]["program"] = ""


def _number_the_attempt_zero(data: dict[str, Any]) -> None:
    data["number"] = 0


@pytest.mark.parametrize(
    ("change", "field"),
    [
        (_empty_the_program, "program"),
        (_number_the_attempt_zero, "number"),
    ],
    ids=["empty-program", "attempt-zero"],
)
def test_an_attempt_with_a_refused_value_is_unreadable(
    change: Callable[[dict[str, Any]], object],
    field: str,
) -> None:
    """An empty program or an attempt numbered 0 makes the stored attempt unreadable."""
    attempt = Attempt(
        run_id="20261128-142501-3f9a2c7e", number=1, request=MINIMAL_REQUEST, folder=RUN_FOLDER
    )
    data = json.loads(serialization.to_versioned_json(attempt))
    change(data)

    with pytest.raises(serialization.UnreadableError, match=f"'{field}'"):
        serialization.from_versioned_json(json.dumps(data), Attempt)


def test_a_machine_with_cores_as_a_list_is_unreadable() -> None:
    """``machines.json`` keeps cores as a core list: a JSON list is refused, with what to write."""
    data = json.loads(serialization.to_json(SSH_MACHINE))
    assert data["cores"] == "0-3,32-33"
    data["cores"] = [0, 1]

    with pytest.raises(serialization.UnreadableError, match=r"core list such as 0-7,32-39.*cores"):
        serialization.from_json(json.dumps(data), Machine)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"compress": "false"}, r"expected true or false, not 'false' @ \$\.compress"),
        ({"send_confirm_mb": 2.7}, r"expected a whole number, not 2\.7 @ \$\.send_confirm_mb"),
        ({"send_confirm_mb": True}, r"expected a whole number, not True"),
        ({"name": 5}, r"expected text, not 5 @ \$\.name"),
        (
            {"environments": [{"name": "dev", "path": "/opt", "setup": "module load x"}]},
            r"expected a list, not 'module load x' @ \$\.environments\[0\]\.setup",
        ),
        ({"environments": ["dev"]}, r"expected a JSON object @ \$\.environments\[0\]"),
    ],
    ids=[
        "text-for-bool",
        "float-for-int",
        "bool-for-int",
        "number-for-text",
        "text-for-list",
        "text-for-object",
    ],
)
def test_a_value_of_the_wrong_type_is_refused_not_converted(
    change: dict[str, Any],
    message: str,
) -> None:
    """A hand-edited value of the wrong type is an error, with where it is.

    Converted, ``"false"`` would read as true, and a setup text would become one line per
    character.
    """
    data = {**json.loads(serialization.to_json(SSH_MACHINE)), **change}

    with pytest.raises(serialization.UnreadableError, match=message):
        serialization.from_json(json.dumps(data), Machine)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"address": None}, r"required for a machine of kind ssh @ \$\.address"),
        ({"cores": None}, r"expected a core list such as 0-7,32-39, or all, not None @ \$\.cores"),
        ({"kind": "local"}, r"a local machine has no address @ \$\.address"),
        ({"kind": "slurm"}, r"expected one of local, ssh, wsl, not 'slurm' @ \$\.kind"),
        ({"address": 5}, r"expected text, not 5 @ \$\.address"),
    ],
    ids=[
        "ssh-without-address",
        "ssh-with-null-cores",
        "local-with-address",
        "unknown-kind",
        "number-for-address",
    ],
)
def test_a_kind_without_its_fields_or_with_others_is_refused(
    change: dict[str, Any],
    message: str,
) -> None:
    """The kind's fields sit beside the machine's in the file: each kind takes only its own.

    The message names the field, at the path where the user wrote it.
    """
    data = {**json.loads(serialization.to_json(SSH_MACHINE)), **change}

    with pytest.raises(serialization.UnreadableError, match=message):
        serialization.from_json(json.dumps(data), Machine)


def test_a_machine_without_its_kind_is_refused() -> None:
    """A file written by hand can leave ``kind`` out: the message names it."""
    data = json.loads(serialization.to_json(SSH_MACHINE))
    del data["kind"]

    with pytest.raises(serialization.UnreadableError, match=r"required field missing @ \$\.kind"):
        serialization.from_json(json.dumps(data), Machine)


def test_cores_left_out_are_all_the_cores_of_a_local_machine_only() -> None:
    """A remote machine needs its cores in the file, a core list or all; a local one doesn't."""
    data = json.loads(serialization.to_json(SSH_MACHINE))
    del data["cores"]

    with pytest.raises(serialization.UnreadableError, match=r"0-15, or all @ \$\.cores"):
        serialization.from_json(json.dumps(data), Machine)
    data = {**data, "kind": "local"}
    del data["address"]
    assert serialization.from_json(json.dumps(data), Machine).kind == Local(cores=ALL_CORES)


@pytest.mark.parametrize("text", ["[1]", '"server"', "null"], ids=["list", "text", "null"])
def test_a_file_that_isnt_a_json_object_is_unreadable(text: str) -> None:
    """A machine must be a JSON object: anything else is unreadable, not a crash."""
    with pytest.raises(serialization.UnreadableError, match="expected a JSON object"):
        serialization.from_json(text, Machine)
