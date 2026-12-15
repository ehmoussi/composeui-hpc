"""Each transport runs commands and moves tar streams the same way: local, and over the fake ssh."""

from __future__ import annotations

import os
import shlex
import stat
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Callable

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    FileDate,
    HeldContent,
    InputChangedError,
    LocalFile,
    TransferError,
)
from composeui_hpc.runner.transport import process as process_module
from tests.conftest import posix_only, remote_path

if TYPE_CHECKING:
    from composeui_hpc.runner.transport import Transport

pytestmark = posix_only


_ARGUMENT = st.text(st.characters(exclude_categories=["Cs"], exclude_characters="\x00"))


@given(arguments=st.lists(_ARGUMENT, max_size=4))
@example(arguments=["a b", "it's", '"quoted"', "$HOME", "`id`", "*", "", "-n", "x\ny", "\\"])
@settings(max_examples=40, suppress_health_check=[HealthCheck.function_scoped_fixture])
def test_each_argument_reaches_the_command_unchanged(
    transport: Transport, arguments: list[str]
) -> None:
    """Spaces, quotes and ``$`` reach the command as sent, though ssh's shell parses them again."""
    completed = transport.run(["printf", "%s\\0", "start", *arguments], timeout=30)

    assert completed.returncode == 0, completed.stderr
    received = completed.stdout.decode().split("\0")[:-1]
    assert received == ["start", *arguments]


def test_run_gives_the_standard_input(transport: Transport) -> None:
    """The bytes given as standard input reach the command whole."""
    data = bytes(range(256)) * 1000

    assert transport.run(["cat"], timeout=30, stdin=data).stdout == data


_RUN_CAT = """
import sys
from composeui_hpc.runner.transport import LocalTransport, SSHTransport
transport = SSHTransport("server") if sys.argv[1] == "ssh" else LocalTransport()
print(repr(transport.run(["cat"], timeout=10).stdout))
"""


@pytest.mark.parametrize("kind", ["local", "ssh"])
def test_a_command_never_reads_the_app_s_input(request: pytest.FixtureRequest, kind: str) -> None:
    """Without a standard input, a command gets an empty one, never the app's, such as a TUI's.

    The app runs in a child process whose standard input stays open, as a terminal's does.
    """
    if kind == "ssh":
        request.getfixturevalue("fake_ssh")
    app = subprocess.Popen(  # noqa: S603 (this interpreter, with the test's code)
        [sys.executable, "-c", _RUN_CAT, kind],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        assert app.stdout is not None
        output = app.stdout.read()
    finally:
        app.kill()
        app.communicate()

    assert output == b"b''\n"


def test_a_failed_command_returns_its_exit_code(transport: Transport) -> None:
    """A command that fails is a result, not a transport error."""
    completed = transport.run(["sh", "-c", "echo oops >&2; exit 3"], timeout=30)

    assert (completed.returncode, completed.stderr) == (3, b"oops\n")


def test_a_program_that_doesn_t_exist_fails_as_in_a_shell(
    transport: Transport, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The local machine answers 127 and the program's name, as the machine's shell does."""
    # a folder of PATH that can't be searched makes the search answer "permission denied"
    readable = [
        folder for folder in os.environ["PATH"].split(os.pathsep) if os.access(folder, os.X_OK)
    ]
    monkeypatch.setenv("PATH", os.pathsep.join(readable))

    completed = transport.run(["chpc-no-such-program", "x"], timeout=30)

    assert completed.returncode == 127
    assert b"chpc-no-such-program" in completed.stderr


def test_a_command_past_its_timeout_is_stopped(transport: Transport) -> None:
    """A command that doesn't answer in time raises, instead of blocking the caller."""
    with pytest.raises(CommandTimeoutError):
        transport.run(["sleep", "30"], timeout=0.2)


def _write_tree(root: Path) -> dict[PurePosixPath, bytes]:
    files = {
        PurePosixPath("case.json"): b'{"steps": 3}',
        PurePosixPath("mesh/part 1.med"): bytes(range(256)) * 400,
        PurePosixPath("mesh/it's $HOME.txt"): b"",
        PurePosixPath("bin/solve.sh"): b"#!/bin/sh\necho solved\n",
    }
    for name, content in files.items():
        path = root.joinpath(*name.parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    (root / "bin" / "solve.sh").chmod(0o755)
    return files


def _read_members(stream: BinaryIO, into: dict[PurePosixPath, bytes]) -> None:
    """Read each member's content without unpacking anything."""
    with tarfile.open(fileobj=stream, mode="r|") as tar:
        for member in tar:
            content = tar.extractfile(member)
            assert content is not None
            into[PurePosixPath(member.name)] = content.read()


def test_files_sent_then_received_come_back_unchanged(transport: Transport, tmp_path: Path) -> None:
    """A folder sent in one tar stream lands with its names and modes, and reads back whole."""
    local = tmp_path / "local"
    files = _write_tree(local)
    destination = tmp_path / "run"
    destination.mkdir()
    sent: list[int] = []

    transport.send_tar(
        [LocalFile(local.joinpath(*name.parts), name) for name in files],
        remote_path(destination),
        sent.append,
    )

    assert {name: destination.joinpath(*name.parts).read_bytes() for name in files} == files
    assert (destination / "bin" / "solve.sh").stat().st_mode & stat.S_IXUSR
    assert sent == sorted(sent)
    assert sent[-1] >= sum(map(len, files.values()))

    received: dict[PurePosixPath, bytes] = {}
    counts: list[int] = []
    transport.receive_tar(
        list(files),
        remote_path(destination),
        lambda stream: _read_members(stream, received),
        counts.append,
    )

    assert received == files
    assert counts == sorted(counts)
    assert counts[-1] >= sum(map(len, files.values()))


def test_sending_into_a_missing_folder_fails(transport: Transport, tmp_path: Path) -> None:
    """The refusal of tar reaches the caller, also when it ends before reading the whole stream."""
    big = tmp_path / "big.bin"
    big.write_bytes(b"\x01" * 2_000_000)

    with pytest.raises(TransferError, match="Cannot open"):
        transport.send_tar(
            [LocalFile(big, PurePosixPath("big.bin"))], remote_path(tmp_path / "missing")
        )


def test_only_regular_files_are_sent(transport: Transport, tmp_path: Path) -> None:
    """A folder given as a file is refused, and nothing half-sent is left running."""
    destination = tmp_path / "run"
    destination.mkdir()

    with pytest.raises(ValueError, match="Only regular files"):
        transport.send_tar([LocalFile(tmp_path, PurePosixPath("folder"))], remote_path(destination))


def _dated(path: Path) -> LocalFile:
    """Return ``path`` with the size and the date that it has now."""
    status = path.stat()
    return LocalFile(path, PurePosixPath(path.name), FileDate(status.st_size, status.st_mtime_ns))


def test_a_file_held_is_sent_as_it_was_also_once_it_is_gone(
    transport: Transport, tmp_path: Path
) -> None:
    """Its content, its date and its mode come from before the send."""
    destination = tmp_path / "run"
    destination.mkdir()
    held = LocalFile(
        tmp_path / "gone.sh",
        PurePosixPath("run.sh"),
        HeldContent(b"one", 1_600_000_000 * 10**9, 0o100750),
    )

    transport.send_tar([held], remote_path(destination))

    sent = destination / "run.sh"
    assert sent.read_bytes() == b"one"
    assert sent.stat().st_mtime == 1_600_000_000
    assert sent.stat().st_mode & 0o700 == 0o700


def _rewrite(path: Path) -> None:
    """Write as many bytes, at another date."""
    before = path.stat()
    path.write_bytes(b"\x02" * before.st_size)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))


def _grow(path: Path) -> None:
    """Add bytes, and give the file its first date back."""
    before = path.stat()
    with path.open("ab") as file:
        file.write(b"more")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


def _replace_by_a_folder(path: Path) -> None:
    path.unlink()
    path.mkdir()


@pytest.mark.parametrize("change", [_rewrite, _grow, _replace_by_a_folder, Path.unlink])
def test_a_file_changed_since_its_date_was_read_isn_t_sent(
    transport: Transport, tmp_path: Path, change: Callable[[Path], None]
) -> None:
    """The error names the file, before any byte of it leaves: it can be a big one."""
    destination = tmp_path / "run"
    destination.mkdir()
    mesh = tmp_path / "mesh.med"
    mesh.write_bytes(b"\x01" * 100_000)
    dated = _dated(mesh)
    change(mesh)

    sent: list[int] = []
    with pytest.raises(InputChangedError, match=r"mesh\.med was changed or removed"):
        transport.send_tar([dated], remote_path(destination), sent.append)

    assert max(sent, default=0) < 100_000


@pytest.mark.parametrize("size", [0, 5_000_000])
def test_a_file_changed_while_it_is_read_isn_t_sent(
    transport: Transport, tmp_path: Path, size: int
) -> None:
    """Cut or longer, what was sent may mix its two contents."""
    destination = tmp_path / "run"
    destination.mkdir()
    mesh = tmp_path / "mesh.med"
    mesh.write_bytes(b"\x01" * 4_000_000)
    dated = _dated(mesh)

    def change(_done: int) -> None:
        if mesh.stat().st_size != size:
            os.truncate(mesh, size)

    with pytest.raises(InputChangedError):
        transport.send_tar([dated], remote_path(destination), change)


@pytest.mark.parametrize("ends", [True, False])
def test_a_send_stopped_here_returns_once_the_machine_s_tar_has_ended(
    transport: Transport,
    tmp_path: Path,
    on_path: Callable[[str, str], None],
    monkeypatch: pytest.MonkeyPatch,
    ends: bool,  # noqa: FBT001 (pytest parameter)
) -> None:
    """A ``tar`` that still wrote would fill the folder that the caller then removes.

    One that doesn't end is killed, or the process that reaches it: the caller isn't held.
    """
    big = tmp_path / "big.bin"
    big.write_bytes(b"\x01" * 2_000_000)
    ended = tmp_path / "ended"
    wait = "cat > /dev/null; sleep 0.3" if ends else "cat > /dev/null; exec sleep 20"
    on_path("tar", f"{wait}; : > {shlex.quote(str(ended))}\n")
    if not ends:
        monkeypatch.setattr(process_module, "_STOP_S", 0.2)

    def stop(_done: int) -> None:
        msg = "stopped"
        raise InterruptedError(msg)

    start = time.monotonic()
    with pytest.raises(InterruptedError, match="stopped"):
        transport.send_tar([LocalFile(big, PurePosixPath("big.bin"))], PurePosixPath("/w"), stop)

    assert ended.exists() is ends
    assert time.monotonic() - start < 15  # not the 20 s of the tar that stays


def test_receiving_a_missing_file_fails_after_the_stream(
    transport: Transport, tmp_path: Path
) -> None:
    """The stream ended, but tar's failure says that what was read is incomplete."""
    (tmp_path / "present.txt").write_bytes(b"here")
    received: dict[PurePosixPath, bytes] = {}

    with pytest.raises(TransferError, match=r"missing\.txt"):
        transport.receive_tar(
            [PurePosixPath("present.txt"), PurePosixPath("missing.txt")],
            remote_path(tmp_path),
            lambda stream: _read_members(stream, received),
        )
    assert received == {PurePosixPath("present.txt"): b"here"}


def test_a_consumer_that_stops_early_does_not_block(transport: Transport, tmp_path: Path) -> None:
    """The rest of the stream is read, so that tar never waits on a full pipe."""
    (tmp_path / "a.txt").write_bytes(b"first")
    (tmp_path / "b.bin").write_bytes(b"\x02" * 2_000_000)
    first: list[bytes] = []
    errors: list[BaseException] = []

    def consume(stream: BinaryIO) -> None:
        first.append(stream.read(512))

    def receive() -> None:
        try:
            transport.receive_tar(
                [PurePosixPath("a.txt"), PurePosixPath("b.bin")], remote_path(tmp_path), consume
            )
        except BaseException as error:  # noqa: BLE001 (handed to the test's thread)
            errors.append(error)

    thread = threading.Thread(target=receive, daemon=True)
    thread.start()
    thread.join(timeout=60)

    assert not thread.is_alive(), "receive_tar blocked after its consumer returned"
    assert errors == []
    assert tarfile.TarInfo.frombuf(first[0], "utf-8", "strict").name == "a.txt"


@pytest.mark.parametrize("read", [1, -1], ids=["early", "after-the-end"])
def test_a_consumer_error_reaches_the_caller(
    transport: Transport, tmp_path: Path, read: int
) -> None:
    """A consumer that refuses the stream stops the transfer with its own error.

    Also after the end of the stream, as a check of the members does, when tar succeeded.
    """
    (tmp_path / "a.txt").write_bytes(b"x" * 2_000_000)

    def refuse(stream: BinaryIO) -> None:
        stream.read(read)
        msg = "a member leads outside the folder"
        raise ValueError(msg)

    with pytest.raises(ValueError, match="outside the folder"):
        transport.receive_tar([PurePosixPath("a.txt")], remote_path(tmp_path), refuse)
