"""The inputs that a machine keeps: what is sent through the fake ``ssh``, what the run gets."""

from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Callable, Optional

import attrs
import pytest
from typing_extensions import override

from composeui_hpc.runner import inputs, inputs_remote
from composeui_hpc.runner.inputs import (
    KEPT_INPUTS,
    SMALLEST_KEPT_BYTES,
    KeptInputs,
    KeptStudy,
    freed_bytes,
)
from composeui_hpc.runner.model import (
    ALL_CORES,
    SSH,
    Attempt,
    Command,
    EarlierInput,
    Environment,
    Local,
    LocalPath,
    Machine,
    RunRequest,
    Slurm,
)
from composeui_hpc.runner.providers import PlainProvider, ProviderError, SlurmProvider
from composeui_hpc.runner.runfolder import NEVER_SENT, RunFolderError
from composeui_hpc.runner.transfers import FileList, NotEnoughSpaceError, build_file_list
from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    InputChangedError,
    SSHTransport,
    TransferError,
)
from tests.conftest import remote_path

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from io import FileIO

    from composeui_hpc.runner.transport import Completed, LocalFile

MB = 1024**2
SCRIPT = Path(inputs_remote.__file__).read_text(encoding="ascii")


class _Watched(SSHTransport):
    """An ``ssh`` that notes the names of the files sent, and can lose the answer of a mode."""

    def __init__(self) -> None:
        super().__init__("server")
        self.sent: list[str] = []
        self.modes: list[str] = []  # of inputs_remote.py, in their order
        self.limits: dict[str, tuple[float, float]] = {}  # the script's own seconds, and ssh's
        self.reserved = 0  # the bytes that the last keep leaves for later
        self.slow: Optional[str] = None  # the mode of inputs_remote.py that never answers

    @override
    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed:
        if SCRIPT in command:
            _python, _option, _script, mode, _store, *args = command
            self.modes.append(mode)
            if mode in {"take", "keep"}:
                self.limits[mode] = float(args[1]), timeout
            if mode == "keep":
                self.reserved = int(args[4])
        if self.slow is not None and self.slow in command:
            raise CommandTimeoutError(command, timeout)
        return super().run(command, timeout=timeout, stdin=stdin)

    @override
    def send_tar(
        self,
        files: Iterable[LocalFile],
        destination: PurePosixPath,
        progress: Callable[[int], None] | None = None,
    ) -> None:
        files = tuple(files)
        self.sent = [file.name.as_posix() for file in files]
        super().send_tar(files, destination, progress)


@attrs.define
class _Server:
    """A machine, the study whose runs go there, and the store of the machine."""

    study: Path
    provider: PlainProvider
    transport: _Watched
    runs: int = 0

    @property
    def store(self) -> Path:
        return Path(self.provider.machine.workspace.as_posix()) / KEPT_INPUTS

    def limit(self, gigabytes: int) -> None:
        self.provider.machine = attrs.evolve(self.provider.machine, keep_inputs_gb=gigabytes)

    def other(self, name: str) -> _Server:
        """Return the same machine, for a new study whose folder is ``name``."""
        study = self.study.with_name(name)
        study.mkdir()
        return attrs.evolve(self, study=study, runs=self.runs + 100)

    def send(
        self,
        files: Optional[FileList] = None,
        progress: Optional[Callable[[int], None]] = None,
        earlier: Sequence[EarlierInput] = (),
    ) -> Path:
        """Send a new run of the study, and return its ``inputs/``."""
        self.runs += 1
        run_id = f"run-{self.runs}"
        request = RunRequest(
            machine="server",
            environment="dev",
            command=Command("true"),
            input_folder=LocalPath(str(self.study)),
            earlier_inputs=tuple(earlier),
        )
        folder = self.provider.machine.workspace / run_id
        attempt = Attempt(run_id=run_id, number=1, request=request, folder=folder)
        self.provider.send(attempt, files or build_file_list(self.study), progress)
        return Path(folder.as_posix()) / "inputs"

    def kept(self) -> list[bytes]:
        """Return the content of each input kept."""
        return sorted(path.read_bytes() for path in self.kept_files())

    def kept_files(self) -> list[Path]:
        """Return the path of each input kept: one of them, for an input of two studies."""
        files = {path.stat().st_ino: path for path in self.store.glob("*/" + "[0-9a-f]" * 64)}
        return list(files.values())

    def studies(self) -> dict[str, KeptStudy]:
        """Return the studies whose inputs the machine keeps, by the name of their folder."""
        return {PurePosixPath(study.folder).name: study for study in self.provider.kept_inputs()}


@pytest.fixture
def server(tmp_path: Path, fake_ssh: Path) -> _Server:
    """Return a server that keeps 1 GB of inputs, and an empty study."""
    study = tmp_path / "study"
    study.mkdir()
    machine = Machine(
        name="server",
        kind=SSH(address="server", cores=ALL_CORES),
        workspace=remote_path(fake_ssh / "workspace"),
        tmpdir=remote_path(fake_ssh),
        environments=(Environment(name="dev", path=PurePosixPath("/opt/solver")),),
        keep_inputs_gb=1,
    )
    transport = _Watched()
    return _Server(study, PlainProvider(machine, transport, computer="laptop"), transport)


def _script(
    *args: object, stdin: Sequence[object], umask: str = "077"
) -> subprocess.CompletedProcess[str]:
    """Run ``inputs_remote.py`` alone, as the machine does."""
    if sys.platform == "win32":
        pytest.skip("the script runs on the machine")
    shell = f'umask {umask}; exec "$@"'
    return subprocess.run(  # noqa: S603
        ["/bin/sh", "-c", shell, "sh", sys.executable, "-c", SCRIPT, *map(str, args)],
        input=json.dumps(stdin),
        capture_output=True,
        text=True,
        check=True,
    )


@attrs.frozen
class _Folders:
    """A store with one input of the study ``beam``, and the run folder of the send ``mine``."""

    store: Path
    run: Path
    digest: str

    @property
    def study(self) -> Path:
        return self.store / hashlib.sha256(b"beam").hexdigest()

    @property
    def kept(self) -> Path:
        return self.study / self.digest


@pytest.fixture
def folders(tmp_path: Path) -> _Folders:
    """Return a store that holds ``mesh``, and a run folder without inputs."""
    store, run = tmp_path / "store", tmp_path / "run"
    run.mkdir()
    (run / "send_id").write_text("mine")
    found = _Folders(store, run, hashlib.sha256(b"mesh").hexdigest())
    found.study.mkdir(parents=True)
    (found.study / "study.json").write_text("beam")
    found.kept.write_bytes(b"mesh")
    return found


def test_an_input_that_the_machine_has_is_not_sent_again(server: _Server) -> None:
    """The next run gets a whole copy of it, under its new name, with its mode and its date."""
    mesh, case = server.study / "mesh.med", server.study / "case.json"
    mesh.write_bytes(b"\x01" * (2 * MB))
    case.write_text("{}")
    server.send()
    assert server.transport.sent == ["inputs/case.json", "inputs/mesh.med"]
    renamed = server.study / "géométrie" / "maillage fin.med"
    renamed.parent.mkdir()
    mesh.rename(renamed)
    renamed.chmod(0o750)
    os.utime(renamed, (1_600_000_000, 1_600_000_000))
    done: list[int] = []
    server.transport.modes = []

    sent = server.send(progress=done.append)

    assert server.transport.sent == ["inputs/case.json"]
    assert server.transport.modes == ["sizes", "take"]  # nothing new to keep
    copy = sent / "géométrie" / "maillage fin.med"
    assert copy.read_bytes() == b"\x01" * (2 * MB)
    assert copy.stat().st_mode & 0o700 == 0o700
    assert copy.stat().st_mtime == 1_600_000_000
    assert (sent / "case.json").read_text() == "{}"
    # the bytes that the machine had count as sent
    assert done == sorted(done)
    assert done[-1] >= 2 * MB
    # the inputs of the account's runs, for it only
    assert server.store.stat().st_mode & 0o777 == 0o700


def test_this_computer_keeps_no_input(server: _Server) -> None:
    """A send to it is a copy already."""
    server.provider.machine = attrs.evolve(server.provider.machine, kind=Local())
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)

    server.send()

    assert not server.store.exists()


def test_a_cluster_keeps_inputs_too(server: _Server) -> None:
    """The login node of a SLURM cluster holds them in the workspace."""
    machine = attrs.evolve(server.provider.machine, kind=Slurm(address="login"))
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    cluster = SlurmProvider(machine, server.transport, computer="laptop")

    for run_id in ("first", "second"):
        request = RunRequest(
            machine="server",
            environment="dev",
            command=Command("true"),
            input_folder=LocalPath(str(server.study)),
        )
        attempt = Attempt(
            run_id=run_id, number=1, request=request, folder=machine.workspace / run_id
        )
        cluster.send(attempt, build_file_list(server.study))

    assert server.transport.sent == []


def test_a_file_changed_at_the_same_size_is_sent(server: _Server) -> None:
    """The content decides, not the name nor the size: the run gets the new one."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()
    mesh.write_bytes(b"\x02" * MB)

    sent = server.send()

    assert server.transport.sent == ["inputs/mesh.med"]
    assert (sent / "mesh.med").read_bytes() == b"\x02" * MB
    assert server.kept() == [b"\x01" * MB, b"\x02" * MB]


def test_a_small_input_is_always_sent(server: _Server) -> None:
    """A small file isn't worth a question: the machine keeps none."""
    (server.study / "case.json").write_bytes(b"\x01" * (SMALLEST_KEPT_BYTES - 1))

    server.send()
    server.send()

    assert server.transport.sent == ["inputs/case.json"]
    assert not server.store.exists()


def test_a_command_that_writes_in_its_input_leaves_the_next_run_s_alone(server: _Server) -> None:
    """A run has a copy of its own: a hard link would change what the machine keeps."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    second = server.send()
    with (second / "mesh.med").open("r+b") as mesh:
        mesh.write(b"changed")

    third = server.send()

    assert server.transport.sent == []
    assert (third / "mesh.med").read_bytes() == b"\x01" * MB


def test_a_damaged_copy_is_never_given_to_a_run(server: _Server) -> None:
    """A copy that no longer has its content goes, and the file is sent."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    (damaged,) = server.kept_files()
    with damaged.open("r+b") as copy:
        copy.write(b"\x00")
    server.transport.slow = "keep"

    sent = server.send()

    assert server.transport.sent == ["inputs/mesh.med"]
    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB
    assert server.kept() == []


def test_an_input_removed_since_its_size_was_read_is_sent(server: _Server) -> None:
    """Another send can remove it at any moment: no lock protects the store."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    files = build_file_list(server.study)
    folder = Path(server.provider.machine.workspace.as_posix()) / "run"
    folder.mkdir(parents=True)
    kept = KeptInputs(server.transport, server.provider.machine.workspace, "beam", 1024**3, 30)
    (folder / "send_id").write_text(kept.send_id)

    rest = kept.take(remote_path(folder), files, frozenset({MB}))

    assert rest == files
    assert not (folder / "inputs" / "mesh.med").exists()


def test_a_take_whose_run_folder_is_gone_writes_nothing_in_the_next_one(folders: _Folders) -> None:
    """The next try of a cut send makes a folder of the same name, while the first take goes on."""
    if sys.platform == "win32":
        pytest.skip("the script runs on the machine")
    kept, run = folders.kept, folders.run
    kept.unlink()
    os.mkfifo(kept)  # its opening waits for the test
    asked = json.dumps([[folders.digest, "inputs/mesh.med", 0o600, 0]]).encode()
    args = ["take", str(folders.store), str(run), "30", "beam", "mine"]
    command = [sys.executable, "-c", SCRIPT, *args]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as taking:  # noqa: S603
        assert taking.stdin is not None
        taking.stdin.write(asked)
        taking.stdin.close()
        with _open_once_read(kept, taking) as fifo:
            run.rename(run.with_name("removed"))
            (run / "inputs").mkdir(parents=True)
            (run / "inputs" / "mesh.med").write_bytes(b"next")
            with contextlib.suppress(BrokenPipeError):  # the script has stopped already
                fifo.write(b"mesh")
        assert taking.stdout is not None
        answer = taking.stdout.read()

    assert answer == b'{"taken": []}\n'
    assert (run / "inputs" / "mesh.med").read_bytes() == b"next"


def _open_once_read(fifo: Path, reader: subprocess.Popen[bytes]) -> FileIO:
    """Open ``fifo`` to write, once ``reader`` has opened it."""
    deadline = time.monotonic() + 30
    writing = None
    while writing is None:
        assert reader.poll() is None
        assert time.monotonic() < deadline
        with contextlib.suppress(OSError):  # nobody reads it yet
            writing = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
        time.sleep(0.01)
    return os.fdopen(writing, "wb", buffering=0)


@pytest.mark.parametrize("kept", [True, False])
def test_a_take_that_starts_late_leaves_the_next_try_alone(
    folders: _Folders, *, kept: bool
) -> None:
    """A slow machine starts the script once the next try has its folder, with its input."""
    if not kept:
        folders.kept.unlink()
    (folders.run / "send_id").write_text("next")
    mesh = folders.run / "mesh.med"
    mesh.write_bytes(b"next")

    asked = [[folders.digest, "mesh.med", 0o600, 0]]
    done = _script("take", folders.store, folders.run, 30, "beam", "mine", stdin=asked)

    assert done.stdout == '{"taken": []}\n'
    assert mesh.read_bytes() == b"next"


def test_the_script_stops_once_its_time_is_over(folders: _Folders) -> None:
    """So nothing writes in the run folder once this computer has given up."""
    (folders.run / "new.med").write_bytes(b"new")
    asked = [[folders.digest, "mesh.med", 0o600, 0]]

    taken = _script("take", folders.store, folders.run, -1, "beam", "mine", stdin=asked)
    _script("keep", folders.store, folders.run, -1, "beam", 1024**3, 0, stdin=["new.med"])

    assert taken.stdout == '{"taken": []}\n'
    assert not (folders.run / "mesh.med").exists()
    assert {path.name for path in folders.study.iterdir()} == {
        folders.digest,
        "study.json",
    }  # no half


def test_the_script_stops_before_this_computer_gives_up(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A big input gets more time than a small one, on both sides."""
    monkeypatch.setattr(inputs, "_SLOWEST", MB / 100)
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)

    server.send()
    server.send()

    assert set(server.transport.limits) == {"take", "keep"}
    for own, ssh in server.transport.limits.values():
        assert own >= 100
        assert ssh > own


def test_a_copy_keeps_the_mode_of_the_file_within_the_account_s_umask(folders: _Folders) -> None:
    """As ``tar`` does: an input is never more open than the account's files."""
    asked = [[folders.digest, "mesh.med", 0o777, 0]]

    _script("take", folders.store, folders.run, 30, "beam", "mine", stdin=asked, umask="027")

    assert (folders.run / "mesh.med").stat().st_mode & 0o777 == 0o750


def test_the_oldest_inputs_go_above_the_limit(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last ones used stay; an input bigger than the limit is sent, and never kept."""
    monkeypatch.setattr("composeui_hpc.runner.providers.plain._BYTES_PER_GB", 3 * MB)
    mesh = server.study / "mesh.med"
    for number, age in ((1, 300), (2, 200), (3, 100)):
        mesh.write_bytes(bytes([number]) * MB)
        server.send()
        newest = max(server.kept_files(), key=lambda path: path.stat().st_mtime)
        os.utime(newest, (time.time() - age, time.time() - age))
    mesh.write_bytes(b"\x01" * MB)
    server.send()  # used again
    mesh.write_bytes(b"\x04" * MB)

    server.send()

    assert server.kept() == [b"\x01" * MB, b"\x03" * MB, b"\x04" * MB]
    mesh.write_bytes(b"\x05" * (4 * MB))
    server.send()
    assert server.kept() == [b"\x01" * MB, b"\x03" * MB, b"\x04" * MB]


def test_the_inputs_of_one_run_stay_within_the_limit_together(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The biggest are kept first: they cost the most to send. Those kept already count."""
    monkeypatch.setattr("composeui_hpc.runner.providers.plain._BYTES_PER_GB", 3 * MB)
    for number, size in ((1, 1), (2, 1), (3, 2)):
        (server.study / f"mesh-{number}.med").write_bytes(bytes([number]) * size * MB)

    server.send()

    assert [len(content) for content in server.kept()] in ([MB, 2 * MB], [2 * MB, MB])
    before = server.kept()
    server.send()
    assert server.kept() == before


def test_inputs_unused_for_long_and_half_written_ones_go(server: _Server) -> None:
    """They go at the next send of a big input, also when it keeps nothing."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()
    (old,) = server.kept_files()
    left, recent = old.with_name(".half-node-1"), old.with_name(".half-node-2")
    study = server.store / ".half-node-3"  # a study's folder, half made
    study.mkdir()
    (study / "study.json").touch()
    left.touch()
    recent.touch()  # of a keep that goes on
    long_ago = time.time() - (inputs_remote.UNUSED_DAYS + 1) * 86400
    for path in (old, left, study):
        os.utime(path, (long_ago, long_ago))
    server.transport.slow = "keep"

    server.send()

    assert server.transport.sent == ["inputs/mesh.med"]
    assert list(server.store.iterdir()) == [recent.parent]
    assert {path.name for path in recent.parent.iterdir()} == {recent.name, "study.json"}


@pytest.mark.parametrize("limit", [0, 1])
def test_a_send_finishes_a_removal_that_was_cut(server: _Server, limit: int) -> None:
    """``remove_kept_inputs`` renames the folder first: no input stays under the other name."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    left = server.store.with_name(".inputs.removed.123")
    server.store.rename(left)
    mine = server.store.with_name(".inputs.bak")
    mine.mkdir()
    server.limit(limit)

    server.send()

    assert not left.exists()
    assert mine.exists()  # the user's own folder
    assert server.store.exists() is bool(limit)


def test_a_limit_of_0_keeps_nothing(server: _Server) -> None:
    """The user turns it off: the next send removes what the machine kept."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    server.limit(0)

    server.send()

    assert server.transport.sent == ["inputs/mesh.med"]
    assert not server.store.exists()


def test_the_store_leaves_as_much_free_space_as_it_takes(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a disk almost full, the results come first: a new input isn't kept, and none goes."""
    monkeypatch.setattr("composeui_hpc.runner.providers.plain._BYTES_PER_GB", 3 * MB)
    mesh = server.study / "mesh.med"
    for number in (1, 2):
        mesh.write_bytes(bytes([number]) * MB)
        server.send()
    free = (
        "import shutil, types\n"
        f"shutil.disk_usage = lambda _: types.SimpleNamespace(free={3 * MB})\n"
    )
    monkeypatch.setattr(inputs, "_SCRIPT", free + SCRIPT)
    mesh.write_bytes(b"\x03" * (2 * MB))

    sent = server.send()

    assert (sent / "mesh.med").read_bytes() == b"\x03" * (2 * MB)
    assert server.kept() == [b"\x01" * MB, b"\x02" * MB]


@pytest.mark.parametrize(("reserved", "keeps"), [(0, True), (8 * MB, False)])
def test_an_input_kept_leaves_the_space_of_the_copies_from_earlier_runs(
    folders: _Folders, monkeypatch: pytest.MonkeyPatch, *, reserved: int, keeps: bool
) -> None:
    """``run.sh`` makes these copies at its start, after the input is kept."""
    free = (
        "import shutil, types\n"
        f"shutil.disk_usage = lambda _: types.SimpleNamespace(free={9 * MB})\n"
    )
    monkeypatch.setattr(sys.modules[__name__], "SCRIPT", free + SCRIPT)
    (folders.run / "new.med").write_bytes(b"\x01" * MB)

    _script("keep", folders.store, folders.run, 30, "beam", 1024**3, reserved, stdin=["new.med"])

    assert len(list(folders.study.iterdir())) == (3 if keeps else 2)


def test_a_send_reserves_the_space_of_the_copies_from_earlier_runs(server: _Server) -> None:
    """The machine must have it once the inputs are kept: the run copies them when it starts."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()
    first = server.store.parent / "run-1"
    (first / "run" / "result.h5").write_bytes(b"\x02" * (2 * MB))
    (first / "exit_code").write_text("0\n")
    mesh.write_bytes(b"\x03" * MB)
    folder = remote_path(first)

    server.send(earlier=[EarlierInput(folder, PurePosixPath("result.h5"))])

    assert server.transport.reserved >= 2 * MB


def test_a_refused_attempt_leaves_the_inputs_kept(server: _Server) -> None:
    """It doesn't lack space: another run was canceled, or goes on."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    (server.store.parent / f"{NEVER_SENT}run-2").touch()

    with pytest.raises(RunFolderError, match="canceled or removed"):
        server.send()

    assert server.kept() == [b"\x01" * MB]


def test_the_inputs_kept_go_once_the_quota_is_full(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The free space of the disk doesn't tell the account's quota: the results need the rest."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()
    full = (
        "import errno, os\n"
        "def full(*_):\n"
        "    raise OSError(errno.EDQUOT, 'full')\n"
        "os.replace = full\n"
    )
    monkeypatch.setattr(inputs, "_SCRIPT", full + SCRIPT)
    mesh.write_bytes(b"\x02" * MB)

    sent = server.send()

    assert (sent / "mesh.med").read_bytes() == b"\x02" * MB
    assert not server.store.exists()


def test_the_inputs_kept_go_when_the_run_folder_can_t_be_made(
    server: _Server, on_path: Callable[[str, str], None]
) -> None:
    """The quota is full: the send has the space of the inputs kept."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    _quota_full_with(server.store, on_path, "true")

    sent = server.send()

    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB


def test_the_next_try_of_a_stream_that_fails_has_the_space_of_the_inputs_kept(
    server: _Server, on_path: Callable[[str, str], None]
) -> None:
    """The quota is full: the send fails, and works once it is tried again."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()
    mesh.write_bytes(b"\x02" * MB)
    _quota_full_with(server.store, on_path, '[ "$1" = -C ]')  # the stream's, not the folder's

    with pytest.raises(TransferError, match="quota"):
        server.send()

    assert not server.store.exists()
    assert (server.send() / "mesh.med").read_bytes() == b"\x02" * MB


def test_this_computer_that_can_t_make_the_run_folder_tries_once(
    server: _Server, on_path: Callable[[str, str], None], tmp_path: Path
) -> None:
    """It keeps no inputs whose space a second try would have."""
    server.provider.machine = attrs.evolve(server.provider.machine, kind=Local())
    tries = tmp_path / "tries"
    on_path("tar", f"echo try >> '{tries}'; echo 'Disk quota exceeded' >&2; exit 2\n")

    with pytest.raises(RunFolderError, match="quota"):
        server.send()

    assert tries.read_text() == "try\n"


def _quota_full_with(store: Path, on_path: Callable[[str, str], None], which: str) -> None:
    """Make the ``tar`` that ``which`` accepts fail as long as the machine keeps inputs."""
    full = "{ echo 'Disk quota exceeded' >&2; exit 2; }"
    on_path(
        "tar", f'! {{ [ -e "{store}" ] && {which}; }} || {full}\nexec {shutil.which("tar")} "$@"\n'
    )


@pytest.mark.parametrize("enough", [True, False])
def test_the_inputs_kept_go_before_a_run_is_refused_for_its_space(
    server: _Server, on_path: Callable[[str, str], None], *, enough: bool
) -> None:
    """A run comes first: it is refused only when it lacks the space without them too."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    free = f'$([ -e "{server.store}" ] && echo 1 || echo {9999 if enough else 2})'
    on_path("df", f'echo header; echo "disk 0 0 {free} 0% /"\n')

    if enough:
        server.send()
        assert server.transport.sent == ["inputs/mesh.med"]
    else:
        with pytest.raises(NotEnoughSpaceError):
            server.send()
        assert not server.store.exists()


@pytest.mark.parametrize(
    "python3",
    ["exit 127", "echo '{\"sizes\": [1048576]}'; echo a last word", "echo []"],
    ids=["none", "unreadable", "another-answer"],
)
def test_a_machine_that_can_t_keep_inputs_gets_them_all(
    server: _Server, on_path: Callable[[str, str], None], python3: str
) -> None:
    """The run is sent as it was before: nothing of the inputs kept fails a send."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    on_path("python3", python3 + "\n")

    sent = server.send()

    assert server.transport.sent == ["inputs/mesh.med"]
    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB


@pytest.mark.parametrize("fails", ["exit 1", "echo no answer; exit 0"])
def test_an_input_that_the_machine_can_t_give_is_sent(
    server: _Server, on_path: Callable[[str, str], None], fails: str
) -> None:
    """The machine said that it has it, then its copy fails."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    on_path("python3", f'[ "$3" != take ] || {{ {fails}; }}\nexec {sys.executable} "$@"\n')

    sent = server.send()

    assert server.transport.sent == ["inputs/mesh.med"]
    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB


def test_an_answer_after_the_lines_of_the_account_s_shell_is_read(
    server: _Server, on_path: Callable[[str, str], None]
) -> None:
    """A ``~/.bashrc`` can print a line before each command."""
    on_path("python3", f'echo Welcome; exec {sys.executable} "$@"\n')
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()

    server.send()

    assert server.transport.sent == []


@pytest.mark.parametrize(("slow", "limit"), [("sizes", 1), ("keep", 1), ("empty", 0)])
def test_a_store_too_slow_to_answer_doesn_t_fail_the_send(
    server: _Server, slow: str, limit: int
) -> None:
    """The run folder is this send's alone in these steps: the inputs are sent."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.limit(limit)
    server.transport.slow = slow

    sent = server.send()

    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB


def test_a_take_without_an_answer_fails_the_send(server: _Server) -> None:
    """The machine may still write in the run folder: the next try gets a new one."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    server.transport.slow = "take"

    with pytest.raises(CommandTimeoutError):
        server.send()

    assert not (server.store.parent / "run-2").exists()


def test_a_file_held_is_known_by_the_content_held(server: _Server) -> None:
    """``holding`` keeps a file as it was at Run: a later edit isn't what the machine looks for."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    mesh.chmod(0o700)
    os.utime(mesh, (1_600_000_000, 1_600_000_000))
    server.send()
    held = build_file_list(server.study).holding([mesh])
    mesh.write_bytes(b"\x02" * MB)
    mesh.chmod(0o600)

    sent = server.send(held)

    assert server.transport.sent == []
    copy = sent / "mesh.med"
    assert copy.read_bytes() == b"\x01" * MB
    assert (copy.stat().st_mode & 0o777, copy.stat().st_mtime) == (0o700, 1_600_000_000)


@pytest.mark.parametrize("gone", [True, False])
def test_an_input_changed_since_run_is_refused_also_when_the_machine_may_have_it(
    server: _Server, *, gone: bool
) -> None:
    """The user edits or removes the file while the send waits in line."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()
    dated = build_file_list(server.study).dated()
    if gone:
        mesh.unlink()
    else:
        os.utime(mesh, (1, 1))

    with pytest.raises(InputChangedError):
        server.send(dated)


def test_an_input_that_changes_while_it_is_read_is_refused(server: _Server) -> None:
    """Its SHA-256 would be that of no file that the user had."""
    mesh = server.study / "mesh.med"
    mesh.write_bytes(b"\x01" * MB)
    server.send()

    def edit(_done: int) -> None:
        os.utime(mesh, (1, 1))

    with pytest.raises(InputChangedError):
        server.send(progress=edit)


def _cancel(_done: int) -> None:
    msg = "canceled"
    raise RunFolderError(msg)


def test_a_send_can_be_canceled_while_its_files_are_read(server: _Server) -> None:
    """``progress`` raises to cancel: a big file on a slow disk doesn't hold the cancel back."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    server.transport.modes = []

    with pytest.raises(RunFolderError, match="canceled"):
        server.send(progress=_cancel)

    assert server.transport.modes == ["sizes"]  # nothing is copied
    assert not (server.store.parent / "run-2").exists()


def test_a_send_can_be_canceled_while_the_machine_keeps_its_inputs(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between two batches: the copy of many big inputs doesn't hold the cancel back."""
    monkeypatch.setattr(inputs, "_BATCH_BYTES", MB)
    for number in range(3):
        (server.study / f"mesh-{number}.med").write_bytes(bytes([number]) * MB)

    def cancel(done: int) -> None:
        if "keep" in server.transport.modes:
            _cancel(done)

    with pytest.raises(RunFolderError, match="canceled"):
        server.send(progress=cancel)

    assert server.transport.modes == ["sizes", "keep"]
    assert not (server.store.parent / "run-1").exists()


def test_big_inputs_are_taken_in_batches(server: _Server, monkeypatch: pytest.MonkeyPatch) -> None:
    """Between two batches, the user sees the progress, and can cancel."""
    monkeypatch.setattr(inputs, "_BATCH_BYTES", 2 * MB)
    for number in range(3):
        (server.study / f"mesh-{number}.med").write_bytes(bytes([number]) * MB)
    server.send()
    done: list[int] = []

    server.send(progress=done.append)

    assert server.transport.sent == []
    assert [size for size in done if size in {2 * MB, 3 * MB}][:2] == [2 * MB, 3 * MB]


def test_the_studies_are_listed_with_their_inputs(server: _Server) -> None:
    """Each by its input folder and computer, the last used first; a shared input counts once."""
    plate = server.other("plaque é")
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    (plate.study / "same.med").write_bytes(b"\x01" * MB)
    (plate.study / "own.med").write_bytes(b"\x02" * (2 * MB))
    began = datetime.now(timezone.utc)
    server.send()
    plate.send()
    assert plate.transport.sent == ["inputs/own.med"]

    first, second = server.provider.kept_inputs()

    assert (first.folder, first.computer, first.size) == (str(plate.study), "laptop", 3 * MB)
    assert (second.folder, second.computer, second.size) == (str(server.study), "laptop", MB)
    assert began - timedelta(seconds=1) <= second.last_used <= first.last_used
    assert first.last_used <= datetime.now(timezone.utc) + timedelta(seconds=1)
    assert freed_bytes([first], [second]) == 2 * MB
    assert freed_bytes([second], [first]) == 0
    assert freed_bytes([first, second], []) == 3 * MB


def test_the_last_use_of_a_study_is_its_own(server: _Server) -> None:
    """Another study that shares its input doesn't make it look in use."""
    plate = server.other("plate")
    for one in (server, plate):
        (one.study / "mesh.med").write_bytes(b"\x01" * MB)
        one.send()
    long_ago = time.time() - 86400
    for named in server.store.glob("*/study.json"):
        os.utime(named, (long_ago, long_ago))

    plate.send()

    studies = server.studies()
    assert studies["study"].last_used.timestamp() < long_ago + 60
    assert studies["plate"].last_used.timestamp() > long_ago + 3600


def test_a_study_removed_leaves_the_inputs_of_the_others(server: _Server) -> None:
    """Also the one that it shared: the next run of the other study doesn't send it again."""
    plate = server.other("plate")
    (server.study / "own.med").write_bytes(b"\x02" * MB)
    for one in (server, plate):
        (one.study / "mesh.med").write_bytes(b"\x01" * MB)
        one.send()

    server.provider.remove_kept_inputs([server.studies()["study"]])

    assert list(server.studies()) == ["plate"]
    assert server.kept() == [b"\x01" * MB]
    plate.send()
    assert plate.transport.sent == []


def test_a_damaged_input_goes_from_every_study_that_shares_it(server: _Server) -> None:
    """Else the machine would copy it again for the next run of the other one, for nothing."""
    plate = server.other("plate")
    for one in (server, plate):
        (one.study / "mesh.med").write_bytes(b"\x01" * MB)
        one.send()
    (shared,) = server.kept_files()
    with shared.open("r+b") as copy:
        copy.write(b"\x02")

    plate.send()

    assert server.kept() == [b"\x01" * MB]
    assert list(server.studies()) == ["plate"]


def test_a_damaged_input_leaves_the_copy_that_another_study_has_of_its_own(
    server: _Server,
) -> None:
    """Two first sends at the same moment make two files, and only one is damaged."""
    plate = server.other("plate")
    for one, content in ((server, b"\x01"), (plate, b"\x02")):
        (one.study / "mesh.med").write_bytes(content * MB)
        one.send()
    first, second = (server.store / server.studies()[name].key for name in ("study", "plate"))
    name = hashlib.sha256(b"\x01" * MB).hexdigest()
    (first / name).write_bytes(b"\x03" * MB)
    (second / name).write_bytes(b"\x01" * MB)

    server.send()

    assert (second / name).read_bytes() == b"\x01" * MB


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads every file")
def test_a_study_s_own_copy_is_given_before_that_of_another_one(server: _Server) -> None:
    """The disk can't read the other one: it must not make the machine ask for the file."""
    plate = server.other("plate")
    for one, content in ((server, b"\x01"), (plate, b"\x02")):
        (one.study / "mesh.med").write_bytes(content * MB)
        one.send()
    # that of the other study comes first by name
    other, own = sorted(server.studies().values(), key=lambda study: study.key)
    name = hashlib.sha256(b"\x03" * MB).hexdigest()
    for study in (other, own):
        (server.store / study.key / name).write_bytes(b"\x03" * MB)
    (server.store / other.key / name).chmod(0)
    sender = server if Path(own.folder) == server.study else plate
    (sender.study / "mesh.med").write_bytes(b"\x03" * MB)

    sender.send()

    assert sender.transport.sent == []


def test_an_input_unused_for_long_goes_from_every_study_that_shares_it(server: _Server) -> None:
    """A study left without inputs goes too: its folder says where the user works."""
    plate = server.other("plate")
    for one in (server, plate):
        (one.study / "mesh.med").write_bytes(b"\x01" * MB)
        one.send()
    long_ago = time.time() - (inputs_remote.UNUSED_DAYS + 1) * 86400
    (shared,) = server.kept_files()
    for old in (shared, *server.store.glob("*/study.json")):
        os.utime(old, (long_ago, long_ago))
    beam = server.other("beam")
    (beam.study / "beam.med").write_bytes(b"\x03" * MB)

    beam.send()

    assert server.kept() == [b"\x03" * MB]
    assert [folder.name for folder in server.store.iterdir()] == [beam.studies()["beam"].key]


@pytest.mark.parametrize(("free", "keeps"), [(1, False), (4, True)])
def test_a_study_without_room_for_its_inputs_takes_no_space(
    server: _Server,
    monkeypatch: pytest.MonkeyPatch,
    free: int,
    keeps: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Else the screen would show a space kept that no study of the list explains."""
    disk = (
        "import shutil, types\n"
        f"shutil.disk_usage = lambda _: types.SimpleNamespace(free={free * MB})\n"
    )
    monkeypatch.setattr(inputs, "_SCRIPT", disk + SCRIPT)
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)

    server.send()

    assert server.store.exists() == keeps


def test_two_first_sends_of_a_study_at_the_same_moment_share_its_folder(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second finds the folder that the other made meanwhile, and keeps its input there."""
    meanwhile = (
        "import os, shutil\n"
        "rename = os.rename\n"
        "def late(source, target):\n"
        "    shutil.copytree(os.fsdecode(source), os.fsdecode(target))\n"
        "    rename(source, target)\n"
        "os.rename = late\n"
    )
    monkeypatch.setattr(inputs, "_SCRIPT", meanwhile + SCRIPT)
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)

    server.send()

    assert [len(study.files) for study in server.studies().values()] == [1]
    assert [path.name for path in server.store.iterdir()] == [server.studies()["study"].key]


def test_a_run_gets_its_input_also_when_its_study_can_t_be_made(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The machine copies the one of the other study: nothing is sent."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    plate = server.other("plate")
    (plate.study / "mesh.med").write_bytes(b"\x01" * MB)
    refused = "import os\ndef rename(*_):\n    raise OSError('read-only')\nos.rename = rename\n"
    monkeypatch.setattr(inputs, "_SCRIPT", refused + SCRIPT)

    sent = plate.send()

    assert plate.transport.sent == []
    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB
    assert list(server.studies()) == ["study"]


def test_a_study_removed_while_it_is_listed_leaves_the_others(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another computer removes it: the list still shows the rest."""
    plate = server.other("plate")
    for one, content in ((server, b"\x01"), (plate, b"\x02")):
        (one.study / "mesh.med").write_bytes(content * MB)
        one.send()
    gone = server.store / server.studies()["study"].key
    removes = (
        "import shutil\n"
        "real = open\n"
        "def open(path, mode):\n"
        f"    shutil.rmtree({str(gone)!r}, ignore_errors=True)\n"
        "    return real(path, mode)\n"
    )
    monkeypatch.setattr(inputs, "_SCRIPT", removes + SCRIPT)

    assert list(server.studies()) == ["plate"]


@pytest.mark.parametrize(("days", "stays"), [(0, True), (2, False)])
def test_a_study_left_without_inputs_goes_once_unused_for_a_day(
    server: _Server,
    days: int,
    stays: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """Before, a copy can be going on for it. The store goes with the last one."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    (kept,) = server.kept_files()
    kept.unlink()
    used = time.time() - days * 86400
    os.utime(kept.with_name("study.json"), (used, used))

    assert server.provider.kept_inputs() == ()

    assert server.store.exists() == stays


def test_a_send_leaves_the_study_that_another_one_begins(folders: _Folders) -> None:
    """The input that is copied for its first run gets its link there."""
    if sys.platform == "win32":
        pytest.skip("the script runs on the machine")
    folders.kept.unlink()
    os.mkfifo(folders.kept)
    study = folders.store / hashlib.sha256(b"plate").hexdigest()
    args = ["take", str(folders.store), str(folders.run), "30", "plate", "mine"]
    command = [sys.executable, "-c", SCRIPT, *args]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as copying:  # noqa: S603
        assert copying.stdin is not None
        copying.stdin.write(json.dumps([[folders.digest, "mesh.med", 0o600, 0]]).encode())
        copying.stdin.close()
        with _open_once_read(folders.kept, copying) as content:
            subprocess.run(  # noqa: S603
                [sys.executable, "-c", SCRIPT, "sizes", str(folders.store), str(1024**3)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            content.write(b"mesh")
        assert copying.stdout is not None
        copying.stdout.read()

    assert (study / folders.digest).exists()


def test_a_file_kept_while_the_store_goes_leaves_no_study_without_its_name(
    folders: _Folders,
) -> None:
    """The user could then neither see nor remove it."""
    if sys.platform == "win32":
        pytest.skip("the script runs on the machine")
    late = (
        "import os\n"
        "remove = os.rmdir\n"
        "def rmdir(path, **options):\n"
        "    try:\n"
        f"        open({str(folders.study / 'late')!r}, 'w').close()\n"
        "    except OSError:\n"
        "        pass\n"
        "    remove(path, **options)\n"
        "os.rmdir = rmdir\n"
    )

    subprocess.run(  # noqa: S603
        [sys.executable, "-c", late + SCRIPT, "empty", str(folders.store)], check=True
    )

    assert list(folders.store.parent.iterdir()) == [folders.run]


def test_the_list_finishes_a_removal_that_was_cut(server: _Server) -> None:
    """No study shows what it left, and the user may send no more runs."""
    left = server.store.with_name(f"{KEPT_INPUTS}.removed.12.abc")
    left.mkdir(parents=True)
    (left / "file").write_bytes(b"\x01")

    assert server.provider.kept_inputs() == ()

    assert not left.exists()


def test_the_last_study_removed_leaves_no_folder(server: _Server) -> None:
    """The machine then keeps nothing: ``stored_sizes`` counts no inputs."""
    (server.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()

    server.provider.remove_kept_inputs(server.provider.kept_inputs())

    assert not server.store.exists()
    assert server.provider.kept_inputs() == ()


@pytest.mark.parametrize("mode", ["take", "keep"])
def test_a_study_removed_during_a_copy_stays_removed(folders: _Folders, mode: str) -> None:
    """The input that is copied goes with it, and neither it nor the next makes its folder again."""
    if sys.platform == "win32":
        pytest.skip("the script runs on the machine")
    study = folders.store / hashlib.sha256(b"plate").hexdigest()
    asked: list[object]
    if mode == "take":  # another study has both inputs: they get a link in ``plate`` once whole
        fifo, begun = folders.kept, (folders.run, "mesh.med")
        other = hashlib.sha256(b"other").hexdigest()
        (folders.study / other).write_bytes(b"other")
        asked = [[folders.digest, "mesh.med", 0o600, 0], [other, "other.med", 0o600, 0]]
        rest = ["mine"]
    else:
        fifo, begun = folders.run / "new.med", (study, ".half-*")
        (folders.run / "other.med").write_bytes(b"other")
        asked = ["new.med", "other.med"]
        rest = [str(1024**3), "0"]
    fifo.unlink(missing_ok=True)
    os.mkfifo(fifo)
    args = [mode, str(folders.store), str(folders.run), "30", "plate", *rest]
    command = [sys.executable, "-c", SCRIPT, *args]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as copying:  # noqa: S603
        assert copying.stdin is not None
        copying.stdin.write(json.dumps(asked).encode())
        copying.stdin.close()
        with _open_once_read(fifo, copying) as content:
            deadline = time.monotonic() + 30
            while not list(begun[0].glob(begun[1])):
                assert time.monotonic() < deadline
                time.sleep(0.01)
            study.rename(study.with_name("removed"))
            content.write(b"mesh")
        assert copying.stdout is not None
        answer = copying.stdout.read()

    assert copying.returncode == 0
    assert answer == (b'{"taken": [0, 1]}\n' if mode == "take" else b"")
    assert not study.exists()


def test_a_study_whose_file_can_t_be_read_is_left_out(server: _Server) -> None:
    """The disk damaged it: the others still show. Its next run repairs it."""
    plate = server.other("plate")
    for one in (server, plate):
        (one.study / "mesh.med").write_bytes(b"\x01" * MB)
        one.send()
    damaged = server.store / server.studies()["study"].key / "study.json"
    for text in ("{", "[]", "{}"):
        damaged.write_text(text)
        assert list(server.studies()) == ["plate"]

    server.send()
    assert set(server.studies()) == {"study", "plate"}  # written again
    damaged.write_text("")

    server.provider.remove_kept_inputs()

    assert not server.store.exists()


@pytest.mark.parametrize(
    ("answer", "reason"),
    [("echo no python >&2; exit 127", "no python"), ("echo []", "expected a JSON object")],
)
def test_studies_that_the_machine_can_t_list_say_why(
    server: _Server, on_path: Callable[[str, str], None], answer: str, reason: str
) -> None:
    """The user sees the machine's name with the reason."""
    on_path("python3", answer + "\n")

    with pytest.raises(
        ProviderError, match=f"The inputs kept on server couldn't be read: {reason}"
    ):
        server.provider.kept_inputs()


def test_an_input_that_can_t_have_two_links_stays_with_its_first_study(
    server: _Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file system without hard links: the runs still get it."""
    plate = server.other("plate")
    for one in (server, plate):
        (one.study / "mesh.med").write_bytes(b"\x01" * MB)
    server.send()
    no_links = "import os\ndef no(*_):\n    raise OSError('no links')\nos.link = no\n"
    monkeypatch.setattr(inputs, "_SCRIPT", no_links + SCRIPT)

    sent = plate.send()

    assert plate.transport.sent == []
    assert (sent / "mesh.med").read_bytes() == b"\x01" * MB
    assert list(server.studies()) == ["study"]


def test_the_script_runs_on_python_3_6() -> None:
    """RHEL 8's python3 is 3.6: no syntax newer than it, no annotations from __future__.

    It is ASCII: ``python3 -c`` reads it in the machine's encoding.
    """
    tree = ast.parse(SCRIPT, feature_version=(3, 6))

    assert not any(
        isinstance(node, ast.ImportFrom) and node.module == "__future__" for node in tree.body
    )
