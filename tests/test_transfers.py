"""Sending and retrieving: the file list, the free space, safe unpacking, and the queue.

The file list, the names and the queue are client-side: they run on Windows too. Retrieval
runs through each transport, local and over the fake ``ssh``; a fake ``tar`` first on ``PATH``
plays a machine that sends a hostile stream.
"""

from __future__ import annotations

import errno
import io
import ntpath
import os
import posixpath
import stat
import sys
import tarfile
import tempfile
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable

import attrs
import pytest
from hypothesis import example, given
from hypothesis import strategies as st

from composeui_hpc.runner.model import Attempt, Command, InputPaths, LocalPath, RunRequest
from composeui_hpc.runner.transfers import (
    SMALL_TRANSFER_BYTES,
    DestinationMissingError,
    InputsError,
    NotEnoughSpaceError,
    PartlyRetrievedError,
    QueuedTransfer,
    RemoteFile,
    RetrievalError,
    UnsafeArchiveError,
    build_file_list,
    check_free_space,
    list_results,
    machine_path,
    name_problem,
    next_transfers,
    retrieve,
    sync_files,
)
from composeui_hpc.runner.transport import FileDate, HeldContent, LocalTransport
from tests.conftest import posix_only, remote_path

if TYPE_CHECKING:
    from composeui_hpc.runner.transport import Transport

P = PurePosixPath


def _write(root: Path, files: dict[str, bytes]) -> None:
    for name, content in files.items():
        path = root.joinpath(*name.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def _can_link() -> bool:
    with tempfile.TemporaryDirectory() as folder:
        try:
            Path(folder, "link").symlink_to(folder)
        except OSError:  # Windows without the right to make links
            return False
    return True


needs_links = pytest.mark.skipif(not _can_link(), reason="this account can't make links")


# ---------------------------------------------------------------------------------------------
# The file list


def test_the_file_list_leaves_out_the_exclusions_and_adds_the_external_inputs(
    tmp_path: Path,
) -> None:
    """The input folder goes to inputs/, external inputs to external/, sorted, with sizes."""
    case = tmp_path / "case"
    _write(
        case,
        {
            "case.json": b"{}",
            "mesh/part 1.med": b"x" * 300,
            "mesh/old/part.med": b"old",
            "results/out.txt": b"out",
            "notes.txt~": b"",
            ".git/HEAD": b"ref",
            "solver/__pycache__/solver.cpython-39.pyc": b"",
            "deep/results/kept.txt": b"kept",
        },
    )
    _write(tmp_path, {"shared/material.json": b"{}", "library/a.txt": b"aa", "library/.git/x": b""})

    files = build_file_list(
        case,
        exclusions=("results/*", "mesh/old"),
        external_inputs=(tmp_path / "shared" / "material.json", tmp_path / "library"),
    )

    assert [(file.name, file.size) for file in files.files] == [
        (P("external/library/a.txt"), 2),
        (P("external/material.json"), 2),
        (P("inputs/case.json"), 2),
        (P("inputs/deep/results/kept.txt"), 4),
        (P("inputs/mesh/part 1.med"), 300),
    ]
    assert files.total == 310
    assert [file.name for file in files.biggest(2)] == [
        P("inputs/mesh/part 1.med"),
        P("inputs/deep/results/kept.txt"),
    ]
    assert files.local_files()[0].path == tmp_path / "library" / "a.txt"


@posix_only
def test_a_pipe_in_the_input_folder_is_no_input(tmp_path: Path) -> None:
    """A pipe that a solver left behind is skipped, and doesn't stop the send."""
    _write(tmp_path, {"case.json": b"{}"})
    os.mkfifo(tmp_path / "solver.pipe")

    files = build_file_list(tmp_path)

    assert [file.name for file in files.files] == [P("inputs/case.json")]


@needs_links
def test_links_inside_the_folder_are_sent_as_their_files(tmp_path: Path) -> None:
    """A link to a file or a folder inside is sent under its own name; a loop is skipped."""
    case = tmp_path / "case"
    _write(case, {"data/values.csv": b"1,2"})
    (case / "values.csv").symlink_to(Path("data", "values.csv"))
    (case / "copy").symlink_to("data", target_is_directory=True)
    (case / "data" / "again").symlink_to("..", target_is_directory=True)

    files = build_file_list(case)

    assert [file.name for file in files.files] == [
        P("inputs/copy/values.csv"),
        P("inputs/data/values.csv"),
        P("inputs/values.csv"),
    ]


@needs_links
def test_inputs_that_can_t_be_sent_are_all_named(tmp_path: Path) -> None:
    """A link out of the folder, a broken link, a missing input and one named .. are refused."""
    case = tmp_path / "case"
    _write(case, {"case.json": b"{}"})
    _write(tmp_path, {"secret.txt": b"no"})
    (case / "secret").symlink_to(tmp_path / "secret.txt")
    (case / "broken").symlink_to(case / "nothing")

    with pytest.raises(InputsError) as raised:
        build_file_list(case, external_inputs=(tmp_path / "missing.json", case / "mesh" / ".."))

    problems = raised.value.problems
    assert len(problems) == 4
    assert any("its own name" in problem for problem in problems)
    assert any("secret" in problem and "out of its folder" in problem for problem in problems)
    assert any("broken" in problem and "to nothing" in problem for problem in problems)
    assert any("missing.json" in problem for problem in problems)


def test_the_files_held_keep_their_content_and_the_others_their_date(tmp_path: Path) -> None:
    """A file sent at two places is held at both; holding again reads the file again."""
    _write(tmp_path, {"case/case.json": b"one", "case/mesh.med": b"mesh"})
    case, mesh = tmp_path / "case" / "case.json", tmp_path / "case" / "mesh.med"
    listed = build_file_list(tmp_path / "case", external_inputs=[case])
    case.write_bytes(b"longer")
    mesh.write_bytes(b"finer mesh")

    files = listed.holding([case]).dated()

    case.write_bytes(b"two")
    kept = {file.name.as_posix(): file.kept for file in files.local_files()}
    for name in ("inputs/case.json", "external/case.json"):
        held = kept[name]
        assert isinstance(held, HeldContent)
        assert held.content == b"longer"
    assert kept["inputs/mesh.med"] == FileDate(10, mesh.stat().st_mtime_ns)
    assert files.total == 6 + 6 + 10  # the sizes sent, not the list's
    mesh.write_bytes(b"another mesh")
    assert files.dated() == files  # the first date stays


def test_files_that_can_t_be_held_or_dated_are_all_named(tmp_path: Path) -> None:
    """A folder, a file left out, and a file gone since the list."""
    _write(tmp_path, {"case.json": b"{}", "old.log": b"", "sub/a.txt": b"a"})
    listed = build_file_list(tmp_path, exclusions=["*.log"])
    (tmp_path / "case.json").unlink()

    with pytest.raises(InputsError) as held:
        listed.holding([tmp_path / name for name in ("case.json", "old.log", "sub")])
    with pytest.raises(InputsError) as dated:
        listed.dated()

    names = [problem.partition(": ")[0] for problem in held.value.problems]
    assert names == [str(tmp_path / name) for name in ("case.json", "old.log", "sub")]
    assert [problem.partition(": ")[0] for problem in dated.value.problems] == names[:1]


def test_a_missing_input_folder_is_refused(tmp_path: Path) -> None:
    """The input folder was moved or removed since the request was made."""
    with pytest.raises(InputsError, match="input folder doesn't exist"):
        build_file_list(tmp_path / "gone")


# ---------------------------------------------------------------------------------------------
# An input's path on the machine


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        ("case/case.json", "inputs/case.json"),
        ("case/mesh/part 1.med", "inputs/mesh/part 1.med"),
        ("case/mesh", "inputs/mesh"),
        ("case", "inputs"),
        ("case/mesh/../case.json", "inputs/case.json"),
        ("shared/material.json", "external/material.json"),
        ("library", "external/library"),
        ("library/a.txt", "external/library/a.txt"),
        # a continuation's database: in the excluded results, sent as an external input
        ("case/results/old/resu.rmed", "external/resu.rmed"),
        # left out by the send: the path doesn't exist on the machine
        ("case/mesh/old/part.med", None),
        ("case/mesh/old", None),
        ("case/results/out.txt", None),
        ("case/.git/HEAD", None),
        ("case/empty", None),
        ("library/.git/x", None),
        ("case/missing.med", None),
        ("outside.txt", None),
        # above the inputs: the folders that hold the input folder or an external input
        ("", None),
        ("..", None),
        ("shared", None),
        ("case/results/old", None),
    ],
)
def test_machine_path_gives_where_the_send_puts_an_input(
    tmp_path: Path, local: str, expected: str | None
) -> None:
    """A file or a folder of the inputs has its path in the attempt's folder, as sent.

    A path that the send leaves out has none: excluded, outside the inputs, or missing.
    """
    case = tmp_path / "case"
    _write(
        case,
        {
            "case.json": b"{}",
            "mesh/part 1.med": b"x",
            "mesh/old/part.med": b"old",
            "results/out.txt": b"out",
            "results/old/resu.rmed": b"db",
            ".git/HEAD": b"ref",
        },
    )
    (case / "empty").mkdir()
    _write(tmp_path, {"shared/material.json": b"{}", "library/a.txt": b"", "library/.git/x": b""})
    _write(tmp_path, {"outside.txt": b""})
    folder = P("/scratch/runs/run-1")
    attempt = Attempt(
        run_id="run-1",
        number=1,
        request=RunRequest(
            machine="server",
            environment="dev",
            command=Command("solver"),
            input_folder=LocalPath(str(case)),
            exclusions=("results/*", "mesh/old"),
            external_inputs=(
                LocalPath(str(tmp_path / "shared" / "material.json")),
                LocalPath(str(tmp_path / "library")),
                LocalPath(str(case / "results" / "old" / "resu.rmed")),
            ),
        ),
        folder=folder,
    )

    path = machine_path(attempt, tmp_path.joinpath(*local.split("/")))

    assert path == (None if expected is None else folder / expected)


def _sent_attempt(case: Path, externals: tuple[Path, ...] = ()) -> Attempt:
    request = RunRequest(
        machine="server",
        environment="dev",
        command=Command("solver"),
        input_folder=LocalPath(str(case)),
        external_inputs=tuple(LocalPath(str(path)) for path in externals),
    )
    return Attempt(run_id="run-1", number=1, request=request, folder=P("/scratch/run-1"))


def test_external_inputs_of_one_name_go_to_their_own_places(tmp_path: Path) -> None:
    """Such as the databases of two earlier runs, both named base; one path twice is one input."""
    first = tmp_path / "results" / "run-1" / "base"
    second = tmp_path / "results" / "run-2" / "base"
    third = tmp_path / "other" / "base"
    _write(first, {"glob.1": b"1"})
    _write(second, {"glob.1": b"22"})
    _write(third, {"glob.1": b"333"})
    case = tmp_path / "case"
    _write(case, {"export": b"e"})
    externals = (first, second, first, third)

    files = build_file_list(case, external_inputs=externals)
    attempt = _sent_attempt(case, externals)

    assert [(file.name, file.size) for file in files.files] == [
        (P("external/base/glob.1"), 1),
        (P("external.2/base/glob.1"), 2),
        (P("external.3/base/glob.1"), 3),
        (P("inputs/export"), 1),
    ]
    assert machine_path(attempt, first) == P("/scratch/run-1/external/base")
    assert machine_path(attempt, second / "glob.1") == P("/scratch/run-1/external.2/base/glob.1")
    assert machine_path(attempt, third) == P("/scratch/run-1/external.3/base")


@posix_only  # Windows reads link/.. as the folder that holds the link, as the text says
@needs_links
def test_an_external_input_through_a_link_and_dot_dot_is_its_own_input(tmp_path: Path) -> None:
    """run-1/link/../base, with link to run-2/base, is run-2's base: it isn't taken for run-1's."""
    first = tmp_path / "run-1" / "base"
    _write(first, {"glob.1": b"1"})
    _write(tmp_path, {"run-2/base/glob.1": b"22"})
    (tmp_path / "run-1" / "link").symlink_to(tmp_path / "run-2" / "base")
    case = tmp_path / "case"
    case.mkdir()

    through = tmp_path / "run-1" / "link" / ".." / "base"

    files = build_file_list(case, external_inputs=(first, through))

    assert [(file.name, file.size) for file in files.files] == [
        (P("external/base/glob.1"), 1),
        (P("external.2/base/glob.1"), 2),
    ]


def test_an_input_sent_twice_is_found_in_one_tree(tmp_path: Path) -> None:
    """A folder of the input folder also sent as an external input: its files go with it."""
    case = tmp_path / "case"
    _write(case, {"mesh/part.med": b"x"})
    attempt = _sent_attempt(case, (case / "mesh",))

    folder = machine_path(attempt, case / "mesh")
    file = machine_path(attempt, case / "mesh" / "part.med")

    assert folder is not None
    assert file == folder / "part.med"


@pytest.mark.skipif(os.name != "nt", reason="Windows compares paths without their case")
def test_an_input_written_in_another_case_is_found_on_windows(tmp_path: Path) -> None:
    """Its path on the machine has the case of the file on disk, as the send names it."""
    case = tmp_path / "Case"
    _write(case, {"Mesh/Part.med": b"x"})
    attempt = _sent_attempt(case)

    assert machine_path(attempt, tmp_path / "case" / "mesh") == attempt.folder / "inputs/Mesh"
    assert machine_path(attempt, tmp_path / "CASE" / "MESH" / "PART.MED") == (
        attempt.folder / "inputs/Mesh/Part.med"
    )


_TREE = (
    "study/case.json",
    "study/mesh/part.med",
    "study/mesh/old/part.med",
    "study/results/run-0/resu.rmed",
    "study/.git/HEAD",
    "library/a.txt",
    "library/sub/b.txt",
    "material.json",
)


def _under(path: PurePosixPath, folder: PurePosixPath) -> bool:
    return path == folder or folder in path.parents


def _relative(path: PurePosixPath, folder: PurePosixPath) -> PurePosixPath:
    return P() if path == folder else path.relative_to(folder)


@given(
    exclusions=st.lists(
        st.sampled_from(("results/*", "mesh/old", "*.med", "mesh", "case.json")),
        unique=True,
        max_size=3,
    ),
    externals=st.lists(
        st.sampled_from(
            ("library", "material.json", "study/results/run-0/resu.rmed", "study/mesh")
        ),
        unique=True,
        max_size=3,
    ),
)
@example(exclusions=["results/*"], externals=["study/results/run-0/resu.rmed"])
@example(exclusions=[], externals=["material.json", "library"])
def test_machine_path_maps_each_folder_to_the_copy_of_its_files(
    exclusions: list[str], externals: list[str]
) -> None:
    """The files sent from under a path are the files on the machine under its machine path.

    A file goes through its root: the input folder, or the external input that holds it. A
    path has a machine path when a root holds it and sends a file from under it, and none
    otherwise, such as above the roots.
    """
    with tempfile.TemporaryDirectory() as temporary:
        top = Path(temporary)
        _write(top, dict.fromkeys(_TREE, b""))
        request = RunRequest(
            machine="server",
            environment="dev",
            command=Command("solver"),
            input_folder=LocalPath(str(top / "study")),
            exclusions=tuple(exclusions),
            external_inputs=tuple(LocalPath(str(top / name)) for name in externals),
        )
        attempt = Attempt(run_id="run-1", number=1, request=request, folder=P("/scratch/run-1"))
        listed = build_file_list(
            top / "study", request.exclusions, tuple(top / name for name in externals)
        )
        sent = [(P(file.path.relative_to(top).as_posix()), file.name) for file in listed.files]

        def root_of(name: PurePosixPath) -> PurePosixPath:
            # the documented mapping: inputs/ copies the input folder, external/<name> an input
            if name.parts[0] == "inputs":
                return P("study")
            return P(next(external for external in externals if P(external).name == name.parts[1]))

        candidates = {P(name) for name in _TREE} | {
            parent for name in _TREE for parent in P(name).parents
        }
        for local in sorted(candidates):
            path = machine_path(attempt, top.joinpath(*local.parts))

            # what each root that holds the path sends from under it, relative to it
            below: dict[PurePosixPath, set[PurePosixPath]] = {}
            for source, name in sent:
                if _under(source, local) and _under(local, root_of(name)):
                    below.setdefault(root_of(name), set()).add(_relative(source, local))
            if path is None:
                assert below == {}, local
                continue
            name = path.relative_to(attempt.folder)
            copied = {_relative(copy, name) for _, copy in sent if _under(copy, name)}
            assert copied in below.values(), local


# ---------------------------------------------------------------------------------------------
# Names on this computer


@pytest.mark.parametrize(
    ("name", "windows", "refused"),
    [
        ("results/out.txt", True, False),
        ("a:b.txt", False, False),
        ("a:b.txt", True, True),
        ("logs/NUL", True, True),
        ("com1.txt", True, True),
        ("console.txt", True, False),
        ("notes.", True, True),
        ("notes ", True, True),
        ("back\\slash", True, True),
        ("tab\there", True, True),
        ("../escape", False, True),
        ("/etc/passwd", False, True),
    ],
)
def test_a_name_that_this_computer_can_t_hold_is_refused(
    name: str,
    windows: bool,  # noqa: FBT001 (pytest parameter)
    refused: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Windows refuses some characters, device names and trailing dots; no name leaves home."""
    assert (name_problem(P(name), windows=windows) is not None) is refused


# ---------------------------------------------------------------------------------------------
# The queue


def _transfer(key: str, machine: str, size: int) -> QueuedTransfer:
    return QueuedTransfer(key, machine, size)


BIG = SMALL_TRANSFER_BYTES


def test_one_big_transfer_at_a_time_per_machine_and_small_ones_never_wait() -> None:
    """Machines transfer in parallel; a small transfer neither waits nor holds a machine."""
    waiting = [
        _transfer("a1", "a", BIG),
        _transfer("a2", "a", BIG),
        _transfer("b1", "b", BIG * 3),
        _transfer("a3", "a", BIG - 1),
    ]
    running = [_transfer("c0", "c", BIG), _transfer("b0", "b", 10)]

    assert [transfer.key for transfer in next_transfers(waiting, running)] == ["a1", "b1", "a3"]
    assert next_transfers(waiting[1:2], waiting[:1]) == ()


_TRANSFERS = st.lists(
    st.builds(
        QueuedTransfer,
        key=st.text("abc", min_size=1, max_size=3),
        machine=st.sampled_from(["a", "b"]),
        size=st.sampled_from([0, BIG - 1, BIG, BIG * 2]),
    ),
    max_size=6,
)


@given(waiting=_TRANSFERS, running=_TRANSFERS)
@example(waiting=[QueuedTransfer("x", "a", BIG)], running=[QueuedTransfer("y", "a", BIG - 1)])
def test_the_queue_never_runs_two_big_transfers_on_one_machine(
    waiting: list[QueuedTransfer], running: list[QueuedTransfer]
) -> None:
    """Each small transfer starts; a big one starts only as the first of its idle machine."""
    starting = next_transfers(waiting, running)

    assert [t for t in waiting if t.size < BIG] == [t for t in starting if t.size < BIG]
    for machine in ("a", "b"):
        big_waiting = [t for t in waiting if t.machine == machine and t.size >= BIG]
        idle = not any(t.machine == machine and t.size >= BIG for t in running)
        expected = big_waiting[:1] if idle else []
        assert [t for t in starting if t.machine == machine and t.size >= BIG] == expected


# ---------------------------------------------------------------------------------------------
# Free space and the results on the machine


@posix_only
def test_free_space_is_read_from_the_machine(transport: Transport, tmp_path: Path) -> None:
    """Enough space passes; too little refuses with both sizes; a folder gone can't be read."""
    folder = remote_path(tmp_path)
    check_free_space(transport, folder, 1, timeout=30)

    with pytest.raises(NotEnoughSpaceError, match=r"GB needed, [\d.]+ GB free"):
        check_free_space(transport, folder, 10**18, timeout=30)
    with pytest.raises(OSError, match="couldn't be read"):
        check_free_space(transport, folder / "gone", 1, timeout=30)


def _run_folder(tmp_path: Path, files: dict[str, bytes]) -> Path:
    folder = tmp_path / "workspace" / "run-1"
    _write(folder / "run", files)
    return folder


@posix_only
def test_the_results_are_listed_with_their_sizes(transport: Transport, tmp_path: Path) -> None:
    """Every file the run wrote, at any depth, whatever its name holds."""
    folder = _run_folder(
        tmp_path, {"log": b"12345", "results/a b.txt": b"x", "results/line\nbreak": b""}
    )

    assert list_results(transport, remote_path(folder), timeout=30) == (
        RemoteFile(P("log"), 5),
        RemoteFile(P("results/a b.txt"), 1),
        RemoteFile(P("results/line\nbreak"), 0),
    )
    with pytest.raises(OSError, match="couldn't be listed"):
        list_results(transport, remote_path(tmp_path / "gone"), timeout=30)


# ---------------------------------------------------------------------------------------------
# Retrieving


@posix_only
def test_the_results_land_in_place_and_nothing_is_left_beside(
    transport: Transport, tmp_path: Path
) -> None:
    """The files land with their tree and modes, over an older copy; hard links come whole.

    A partial folder left by an app killed during a retrieval is replaced, never moved in.
    """
    folder = _run_folder(tmp_path, {"log": b"done\n", "results/out.bin": bytes(range(256)) * 9})
    (folder / "run" / "results" / "out.bin").chmod(0o755)
    os.link(folder / "run" / "results" / "out.bin", folder / "run" / "results" / "same.bin")
    destination = tmp_path / "study"
    _write(destination, {"log": b"older\n", "kept.txt": b"mine"})
    # an app killed during a retrieval left its partial folder
    _write(destination, {".run-1.partial/stale.txt": b"half"})
    counts: list[int] = []

    files = list_results(transport, remote_path(folder), timeout=30)
    retrieve(transport, remote_path(folder), files, destination, "run-1", progress=counts.append)

    assert (destination / "log").read_bytes() == b"done\n"
    assert (destination / "results" / "same.bin").read_bytes() == bytes(range(256)) * 9
    assert (destination / "results" / "out.bin").stat().st_mode & 0o100
    assert (destination / "kept.txt").read_bytes() == b"mine"
    assert sorted(path.name for path in destination.iterdir()) == ["kept.txt", "log", "results"]
    assert counts
    assert counts[-1] >= 256 * 9


@posix_only
def test_the_retrieval_of_no_file_leaves_the_destination_as_it_is(
    transport: Transport, tmp_path: Path
) -> None:
    """``tar`` refuses to make an empty archive: nothing to retrieve is no failure."""
    folder = remote_path(_run_folder(tmp_path, {"log": b"done\n"}))
    destination = tmp_path / "study"
    _write(destination, {"kept.txt": b"mine"})

    retrieve(transport, folder, [], destination, "run-1")

    assert [path.name for path in destination.iterdir()] == ["kept.txt"]


@posix_only
def test_a_destination_gone_or_too_small_retrieves_nothing(
    transport: Transport, tmp_path: Path
) -> None:
    """The user chooses where to retrieve, or frees space: nothing is received."""
    folder = remote_path(_run_folder(tmp_path, {"log": b"done\n"}))
    log = RemoteFile(P("log"), 5)
    destination = tmp_path / "study"
    destination.mkdir()

    with pytest.raises(DestinationMissingError):
        retrieve(transport, folder, [log], tmp_path / "moved", "run-1")
    with pytest.raises(NotEnoughSpaceError, match="GB needed"):
        retrieve(transport, folder, [RemoteFile(P("log"), 10**18)], destination, "run-1")
    assert list(destination.iterdir()) == []


@posix_only
@pytest.mark.parametrize(
    ("taken", "message"),
    [({"log/notes.txt": b"mine"}, "folder"), ({"results": b"mine"}, "file")],
    ids=["a folder where a file goes", "a file where a folder goes"],
)
def test_a_result_whose_place_is_taken_retrieves_nothing(
    transport: Transport, tmp_path: Path, taken: dict[str, bytes], message: str
) -> None:
    """The results that come before it in the list don't land either: nothing changes."""
    results = {"a.txt": b"new", "log": b"done\n", "results/out.bin": b"x"}
    folder = remote_path(_run_folder(tmp_path, results))
    destination = tmp_path / "study"
    _write(destination, {"a.txt": b"older", **taken})
    before = sorted(path.relative_to(destination) for path in destination.rglob("*"))
    files = list_results(transport, folder, timeout=30)

    with pytest.raises(RetrievalError, match=f"The {message} .* takes the place"):
        retrieve(transport, folder, files, destination, "run-1")

    assert sorted(path.relative_to(destination) for path in destination.rglob("*")) == before
    assert (destination / "a.txt").read_bytes() == b"older"


@posix_only
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root writes anywhere")
def test_a_move_that_fails_says_which_results_landed(transport: Transport, tmp_path: Path) -> None:
    """The results moved before it stay in place; the others are named, and none is half there."""
    folder = remote_path(_run_folder(tmp_path, {"a.txt": b"new", "results/out.bin": b"x"}))
    destination = tmp_path / "study"
    (destination / "results").mkdir(parents=True)
    files = list_results(transport, folder, timeout=30)
    (destination / "results").chmod(0o500)  # a folder that this account can't write to
    try:
        with pytest.raises(PartlyRetrievedError) as raised:
            retrieve(transport, folder, files, destination, "run-1")
    finally:
        (destination / "results").chmod(0o700)

    assert (raised.value.retrieved, raised.value.missing) == (
        (P("a.txt"),),
        (P("results/out.bin"),),
    )
    assert (destination / "a.txt").read_bytes() == b"new"
    assert sorted(path.name for path in destination.iterdir()) == ["a.txt", "results"]
    assert list((destination / "results").iterdir()) == []


@posix_only
@pytest.mark.parametrize(
    ("name", "windows", "message"),
    [("a:b.txt", True, "Windows refuses"), (".run-1.partial/x", False, "unpacked into")],
)
def test_a_name_that_can_t_land_is_refused_before_retrieving(
    transport: Transport,
    tmp_path: Path,
    name: str,
    windows: bool,  # noqa: FBT001 (pytest parameter)
    message: str,
) -> None:
    """On Windows, a:b.txt is refused, and the app lists it; nothing is received.

    A result named as the partial folder would be removed with it.
    """
    folder = remote_path(_run_folder(tmp_path, {name: b"x"}))
    destination = tmp_path / "study"
    destination.mkdir()

    with pytest.raises(UnsafeArchiveError, match=message):
        retrieve(transport, folder, [RemoteFile(P(name), 1)], destination, "run-1", windows=windows)
    assert list(destination.iterdir()) == []


def _member(
    name: str, kind: bytes = tarfile.REGTYPE, data: bytes = b"x", link: str = ""
) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.size = len(data) if kind == tarfile.REGTYPE else 0
    info.linkname = link
    info.mode = 0o644
    return info, data


# each stream holds every requested file but for "missing": only the check named stops it
_LOG = _member("log")
_HOSTILE: dict[str, tuple[list[tuple[tarfile.TarInfo, bytes]], str]] = {
    "absolute": ([_LOG, _member("/tmp/chpc-escape")], "wasn't requested"),  # noqa: S108
    "parent": ([_LOG, _member("../escape")], "wasn't requested"),
    "unrequested": ([_LOG, _member("extra")], "wasn't requested"),
    "twice": ([_LOG, _LOG], "or twice"),
    "symlink out": ([_member("log", tarfile.SYMTYPE, link="/etc/passwd")], "not a regular file"),
    "hard link out": ([_member("log", tarfile.LNKTYPE, link="../../outside")], "a link to"),
    "device": ([_member("log", tarfile.CHRTYPE)], "not a regular file"),
    "folder": ([_member("log", tarfile.DIRTYPE)], "not a regular file"),
    "missing": ([], "lacks: log"),
}


@posix_only
@pytest.mark.parametrize("case", list(_HOSTILE))
def test_a_hostile_stream_writes_nothing(
    transport: Transport,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    case: str,
) -> None:
    """Each member is checked before it is written: nothing reaches the destination, or beside."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.GNU_FORMAT) as archive:
        for info, data in [_member("results/good.txt"), *_HOSTILE[case][0]]:
            archive.addfile(info, io.BytesIO(data) if info.size else None)
    stream = tmp_path / "hostile.tar"
    stream.write_bytes(buffer.getvalue())
    on_path("tar", f"cat {stream}\n")  # the machine's tar sends the hostile stream
    folder = remote_path(_run_folder(tmp_path, {}))
    destination = tmp_path / "study" / "inner"
    destination.mkdir(parents=True)
    requested = [RemoteFile(P("results/good.txt"), 1), RemoteFile(P("log"), 1)]

    with pytest.raises(UnsafeArchiveError, match=_HOSTILE[case][1]) as raised:
        retrieve(transport, folder, requested, destination, "run-1")

    assert "Nothing was retrieved" in str(raised.value)

    assert list(destination.iterdir()) == []
    assert sorted(path.name for path in destination.parent.iterdir()) == ["inner"]
    assert not Path("/tmp/chpc-escape").exists()  # noqa: S108 (the name the stream tries)


@pytest.mark.skipif(hasattr(tarfile, "data_filter"), reason="this Python unpacks safely")
def test_without_tarfile_s_data_filter_nothing_is_retrieved(tmp_path: Path) -> None:
    """There is no unsafe fallback: the retrieval is refused, before anything is received."""
    with pytest.raises(
        RetrievalError, match=r"Python 3\.9\.\d+ can't unpack results safely\. Use Python 3\.9\.17"
    ):
        retrieve(LocalTransport(), P("/"), [], tmp_path, "run-1")


# ---------------------------------------------------------------------------------------------
# The paths that the app names in the input folder


@needs_links
def test_only_the_named_paths_are_sent_at_their_places_in_the_folder(tmp_path: Path) -> None:
    """A named folder keeps its tree; the exclusions match from the input folder, as before.

    The rest of the folder isn't read: a broken link there refuses nothing.
    """
    case = tmp_path / "case"
    _write(
        case,
        {
            "export": b"e",
            "mesh/part.med": b"xx",
            "mesh/old/part.med": b"old",
            "mesh/notes.txt~": b"",
            "big/data.bin": b"x" * 1000,
        },
    )
    (case / "broken").symlink_to(case / "nothing")
    _write(tmp_path, {"shared/base/glob.1": b"g"})

    files = build_file_list(
        case,
        exclusions=("mesh/old",),
        external_inputs=(tmp_path / "shared" / "base",),
        paths=InputPaths((P("export"), P("mesh"), P("mesh/part.med"))),
    )

    assert [file.name for file in files.files] == [
        P("external/base/glob.1"),
        P("inputs/export"),
        P("inputs/mesh/part.med"),
    ]


def test_no_named_path_sends_only_the_external_inputs(tmp_path: Path) -> None:
    """An empty choice isn't the whole folder: nothing of it is sent."""
    case = tmp_path / "case"
    _write(case, {"case.json": b"{}"})
    _write(tmp_path, {"shared/material.json": b"{}"})

    files = build_file_list(
        case, external_inputs=(tmp_path / "shared" / "material.json",), paths=InputPaths(())
    )

    assert [file.name for file in files.files] == [P("external/material.json")]


def test_named_paths_that_can_t_be_sent_are_all_named(tmp_path: Path) -> None:
    """Missing, or left out by an exclusion: itself, a folder that holds it, or all its files."""
    case = tmp_path / "case"
    _write(case, {"results/run-1/base/glob.1": b"g", "case.json": b"{}"})

    with pytest.raises(InputsError) as raised:
        build_file_list(
            case,
            exclusions=("results/*",),
            paths=InputPaths(
                (
                    P("missing.json"),
                    P("results/run-1/base"),  # the exclusion would send it empty
                    P("results"),  # its files are all excluded
                )
            ),
        )

    excluded = case / "results" / "run-1" / "base"
    assert raised.value.problems == (
        f"{case / 'missing.json'}: the input doesn't exist",
        f"{excluded}: an exclusion leaves it out, or a folder that holds it",
        f"{case / 'results'}: a folder of the inputs that holds no file to send",
    )


@needs_links
def test_named_paths_through_links_that_lead_nowhere_or_out_are_refused(tmp_path: Path) -> None:
    """A broken link, and a file whose folder is a link out of the input folder."""
    case = tmp_path / "case"
    _write(tmp_path, {"elsewhere/mesh.med": b"m"})
    (case / "linked").parent.mkdir()
    (case / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (case / "broken").symlink_to(case / "nothing")

    with pytest.raises(InputsError) as raised:
        build_file_list(case, paths=InputPaths((P("broken"), P("linked/mesh.med"))))

    problems = raised.value.problems
    assert len(problems) == 2
    assert "broken" in problems[0]
    assert "to nothing" in problems[0]
    assert "out of its folder" in problems[1]


@needs_links
def test_a_link_in_a_named_folder_to_a_folder_that_holds_it_is_skipped(tmp_path: Path) -> None:
    """As in the whole folder's walk: the rest of the input folder isn't sent through it."""
    case = tmp_path / "case"
    _write(case, {"mesh/part.med": b"x", "results/run-1/out": b"o"})
    (case / "mesh" / "up").symlink_to("..", target_is_directory=True)
    (case / "mesh" / "self").symlink_to(case, target_is_directory=True)
    (case / "broken").symlink_to(case / "nothing")

    files = build_file_list(case, exclusions=("results/*",), paths=InputPaths((P("mesh"),)))

    assert [file.name for file in files.files] == [P("inputs/mesh/part.med")]


def test_a_named_folder_left_out_of_the_folder_is_sent_as_an_external_input(
    tmp_path: Path,
) -> None:
    """Such as a continuation's database in an earlier run's results."""
    case = tmp_path / "case"
    _write(case, {"export": b"e", "results/run-1/base/glob.1": b"g"})

    files = build_file_list(
        case,
        exclusions=("results/*",),
        external_inputs=(case / "results" / "run-1" / "base",),
        paths=InputPaths((P("export"),)),
    )

    assert [file.name for file in files.files] == [P("external/base/glob.1"), P("inputs/export")]


def test_machine_path_gives_the_place_of_a_named_path(tmp_path: Path) -> None:
    """The same rule as the send: a named file or folder, and nothing else of the folder."""
    case = tmp_path / "case"
    _write(case, {"mesh/part.med": b"x", "other.txt": b"o"})
    attempt = _sent_attempt(case)
    attempt = attrs.evolve(
        attempt, request=attrs.evolve(attempt.request, input_paths=InputPaths((P("mesh"),)))
    )

    assert machine_path(attempt, case / "mesh") == P("/scratch/run-1/inputs/mesh")
    assert machine_path(attempt, case / "mesh" / "part.med") == P(
        "/scratch/run-1/inputs/mesh/part.med"
    )
    assert machine_path(attempt, case / "other.txt") is None


@given(st.lists(st.sampled_from(["a", "b.med", ".", "..", "/", "\\", ":", "C", " "]), max_size=6))
@example(["D", ":", "/", "a"])
@example(["..", "\\", "a"])
@example(["\\", "\\", "srv", "\\", "a"])
@example(["C", ":", "a"])
def test_a_named_path_never_leads_out_of_the_input_folder(pieces: list[str]) -> None:
    """Joined on Linux or on Windows, an accepted path stays below the input folder."""
    text = "".join(pieces)
    try:
        named = InputPaths((P(text),))
    except ValueError:
        return
    (path,) = named.paths
    posix = posixpath.normpath(posixpath.join("/study", *path.parts))
    windows = ntpath.normpath(ntpath.join("C:\\study", *path.parts))
    assert posix.startswith("/study/")
    assert windows.startswith("C:\\study\\")


@pytest.mark.parametrize(
    "windows", [pytest.param(False, marks=posix_only), True], ids=["posix", "windows"]
)
def test_the_files_and_their_new_folders_are_put_on_the_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, windows: bool
) -> None:
    """A folder holds its files' names: without it, a power cut can lose a file just written.

    Windows can't put a folder on the disk. The folders above the one given stay out.
    """
    root = tmp_path / "study"
    results = root / "results" / "run-1"
    results.mkdir(parents=True)
    (results / "log").write_text("step 1")
    synced: set[int] = set()
    fsync = os.fsync

    def noted(fd: int) -> None:
        fsync(fd)
        synced.add(os.fstat(fd).st_ino)

    monkeypatch.setattr(os, "fsync", noted)

    sync_files([(results / "log", root)], windows=windows)

    folders: list[Path] = [] if windows else [results, results.parent, root]
    assert synced == {path.stat().st_ino for path in (results / "log", *folders)}


@posix_only
@pytest.mark.parametrize(
    ("code", "raises"),
    [(errno.EINVAL, False), (errno.ENOTSUP, False), (errno.EOPNOTSUPP, False), (errno.EIO, True)],
)
def test_a_file_system_without_a_sync_of_folders_isn_t_a_disk_that_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, *, raises: bool
) -> None:
    """Some shared file systems have none: the run folders would never leave the machine."""
    (tmp_path / "log").write_text("step 1")
    fsync = os.fsync

    def refused(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError(code, os.strerror(code))
        fsync(fd)

    monkeypatch.setattr(os, "fsync", refused)
    expected = pytest.raises(OSError, match=os.strerror(code)) if raises else nullcontext()

    with expected:
        sync_files([(tmp_path / "log", tmp_path)])


if sys.platform == "darwin":
    import fcntl

    @pytest.mark.parametrize(
        ("code", "raises"), [(0, False), (errno.ENOTTY, False), (errno.EIO, True)]
    )
    def test_on_macos_a_file_leaves_the_disk_s_own_cache(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, *, raises: bool
    ) -> None:
        """``fsync`` leaves it there. A disk without the request is no disk that refuses."""
        (tmp_path / "log").write_text("step 1")
        asked: set[tuple[int, int]] = set()
        control = fcntl.fcntl

        def noted(fd: int, command: int) -> int:
            asked.add((command, os.fstat(fd).st_ino))
            if code:
                raise OSError(code, os.strerror(code))
            return control(fd, command)

        monkeypatch.setattr(fcntl, "fcntl", noted)
        expected = pytest.raises(OSError, match=os.strerror(code)) if raises else nullcontext()

        with expected:
            sync_files([(tmp_path / "log", tmp_path)])

        paths = [tmp_path / "log"] if raises else [tmp_path / "log", tmp_path]
        assert asked == {(fcntl.F_FULLFSYNC, path.stat().st_ino) for path in paths}
