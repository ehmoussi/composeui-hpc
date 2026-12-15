"""``remote.log`` keeps what a run's transport did, its time and outcome, and no run data."""

from __future__ import annotations

import logging
import re
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import pytest

from composeui_hpc.runner.transport import (
    CommandTimeoutError,
    LocalFile,
    LocalTransport,
    LoggingTransport,
    TransferError,
)
from composeui_hpc.runner.transport.remotelog import HeldTransport
from tests.conftest import posix_only

if TYPE_CHECKING:
    from typing import BinaryIO

pytestmark = posix_only

_HEAD = r"\d{{4}}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00 {action} \(\d+\.\d{{3}} s\): "


def _log(tmp_path: Path) -> LoggingTransport:
    return LoggingTransport(LocalTransport(), tmp_path / "remote.log")


def _text(transport: LoggingTransport) -> str:
    return transport.log_path.read_text(encoding="utf-8")


def test_a_command_is_logged_with_its_outcome_and_no_data(tmp_path: Path) -> None:
    """The command, exit code and error output are kept; standard input and output are not."""
    transport = _log(tmp_path)

    transport.run(
        ["sh", "-c", "cat; echo 'line 1\nline 2' >&2; exit 4", "my script"],
        timeout=30,
        stdin=b"client secret data",
    )

    text = _text(transport)
    assert re.fullmatch(
        _HEAD.format(action="run")
        + re.escape(
            "sh -c 'cat; echo '\"'\"'line 1\nline 2'\"'\"' >&2; exit 4' 'my script' < 18 bytes\n"
        )
        + "  exit 4\n  stderr: line 1\n  line 2\n",
        text,
    ), text
    assert "secret" not in text


def test_an_error_is_logged_then_raised(tmp_path: Path) -> None:
    """A command that stops with an error leaves its entry, the error included."""
    transport = _log(tmp_path)

    with pytest.raises(CommandTimeoutError):
        transport.run(["sleep", "30"], timeout=0.2)

    assert re.fullmatch(
        _HEAD.format(action="run") + r"sleep 30\n  error: No answer after 0\.2 s: sleep\n",
        _text(transport),
    )


def test_a_long_error_output_is_cut(tmp_path: Path) -> None:
    """A log's lines have a bound, even when a command writes much on its error output."""
    transport = _log(tmp_path)

    transport.run(["sh", "-c", "head -c 10000 /dev/zero | tr '\\0' e >&2"], timeout=30)

    assert f"stderr: {'e' * 4000}… (6000 characters more)\n" in _text(transport)


def test_transfers_are_logged_with_their_size(tmp_path: Path) -> None:
    """Each transfer gives its bytes, and the caller still gets its progress."""
    transport = _log(tmp_path)
    (tmp_path / "case.json").write_bytes(b"{}")
    run = tmp_path / "run"
    run.mkdir()
    sent: list[int] = []
    received: list[int] = []

    def consume(stream: BinaryIO) -> None:
        stream.read()

    remote = PurePosixPath(run.as_posix())
    transport.send_tar(
        [LocalFile(tmp_path / "case.json", PurePosixPath("case.json"))], remote, sent.append
    )
    transport.receive_tar([PurePosixPath("case.json")], remote, consume, received.append)
    stream = transport.stream(["tail", "-F", "log"])

    assert stream == ("tail", "-F", "log")
    entries = _text(transport).splitlines()
    assert re.fullmatch(_HEAD.format(action="send") + re.escape(f"to {remote}"), entries[0])
    assert entries[1] == f"  {sent[-1]} bytes"
    assert re.fullmatch(
        _HEAD.format(action="receive") + re.escape(f"1 files from {remote}"), entries[2]
    )
    assert entries[3] == f"  {received[-1]} bytes"
    assert re.fullmatch(_HEAD.format(action="stream") + "tail -F log", entries[4])
    assert len(entries) == 5


def test_a_failed_transfer_is_logged_then_raised(tmp_path: Path) -> None:
    """A refused transfer leaves its entry with tar's error."""
    transport = _log(tmp_path)
    (tmp_path / "case.json").write_bytes(b"{}")

    with pytest.raises(TransferError):
        transport.send_tar(
            [LocalFile(tmp_path / "case.json", PurePosixPath("case.json"))],
            PurePosixPath((tmp_path / "missing").as_posix()),
        )

    assert "  error: The files were not sent (tar exited with 2): tar: " in _text(transport)


def test_a_wrapper_still_runs_tar_when_logged(tmp_path: Path) -> None:
    """The log never drops a wrapper: one that refuses still refuses, with its exit code."""
    transport = _log(tmp_path)
    (tmp_path / "case.json").write_bytes(b"{}")

    def consume(stream: BinaryIO) -> None:
        stream.read()

    with pytest.raises(TransferError) as raised:
        transport.receive_tar(
            [PurePosixPath("case.json")],
            PurePosixPath(tmp_path.as_posix()),
            consume,
            wrapper=("sh", "-c", "exit 7", "sh"),
        )

    assert raised.value.returncode == 7


def test_a_log_that_can_t_be_written_fails_no_command(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Its folder is gone, such as a study moved during its run: the work goes on."""
    transport = LoggingTransport(LocalTransport(), tmp_path / "gone" / "remote.log")

    with caplog.at_level(logging.WARNING):
        completed = transport.run(["echo", "done"], timeout=30)

    assert completed.stdout == b"done\n"
    assert "gone/remote.log couldn't be written" in caplog.text
    assert not (tmp_path / "gone").exists()


def test_a_name_that_isn_t_utf_8_is_logged(tmp_path: Path) -> None:
    """A file on the machine can have any bytes in its name: the log shows them escaped."""
    transport = _log(tmp_path)

    transport.run(["true", "caf\udce9"], timeout=30)

    assert "caf\\udce9" in _text(transport)


def test_the_entries_held_come_first_once_the_log_is_known(tmp_path: Path) -> None:
    """Nothing is written before; then each entry is, in its order, once."""
    path = tmp_path / "remote.log"
    held = HeldTransport(LocalTransport())
    held.run(["echo", "first"], timeout=30)
    held.run(["echo", "second"], timeout=30)
    assert list(tmp_path.iterdir()) == []

    held.to_file(path).run(["echo", "third"], timeout=30)

    assert re.findall(r"echo (\w+)", path.read_text()) == ["first", "second", "third"]
