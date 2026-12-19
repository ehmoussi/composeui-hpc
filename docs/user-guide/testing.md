# Test your app over SSH

Your app's tests can use an SSH machine without a server. `fake_ssh`, from
`composeui_hpc.testing`, puts a fake `ssh` first on `PATH`: it runs each command on your
computer, in a folder that plays the machine. Every address reaches that folder.

## Send, follow and retrieve

Put it in a fixture, with a machine whose workspace is inside the folder. This example uses
pytest, which the module itself doesn't need:

```python
from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import composeui_hpc as hpc
import pytest
from composeui_hpc.testing import FakeSSH, fake_ssh


@pytest.fixture
def ssh(tmp_path: Path) -> Iterator[FakeSSH]:
    with fake_ssh(tmp_path / "machine") as ssh:
        yield ssh


@pytest.fixture
def server(ssh: FakeSSH) -> hpc.Machine:
    folder = PurePosixPath(ssh.folder)
    return hpc.Machine(
        name="server",
        kind=hpc.SSH(address="server", cores=hpc.ALL_CORES),
        workspace=folder / "workspace",
        tmpdir=folder,
    )
```

The app then sends, follows and retrieves its runs on `server` as on a real machine:

- **The commands run as your account, with the folder as their `HOME`.** The core bookings of
  the runs go there, away from your own. `HOME` doesn't change for your app.
- **They see your computer's programs, files and cores.** Put a fake solver in the folder, and
  give its path to the environment or the command.
- **A run is detached,** as on a machine: it goes on after the test. Wait for its end, or cancel
  it, before the fixture ends.
- **The caps depend on your computer.** Without a `memory_cgroup`, where `systemd-run --user`
  doesn't work, such as in a container, a run gets no memory cap, and Test connection says so
  with a warning.

## A connection that fails

`fail` makes each later `ssh` fail, until `work`:

```python
def test_a_locked_key_tells_what_to_do(ssh: FakeSSH, server: hpc.Machine) -> None:
    ssh.fail("key_locked")
    results = list(hpc.check_machine(server, hpc.transport_for(server)))

    assert isinstance(results[-1], hpc.CheckFailed)
    assert results[-1].step is hpc.CheckStep.login

    ssh.work()
    results = list(hpc.check_machine(server, hpc.transport_for(server)))

    assert not any(isinstance(result, hpc.CheckFailed) for result in results)
```

- **The failures** are `login_refused`, `key_locked`, `key_permissions`, `host_unknown`,
  `host_changed`, `name_not_found`, `timeout` and `refused`. The fake `ssh` prints what OpenSSH
  prints on Linux, and the command doesn't run.
- **`key_locked` reads as `login_refused`** outside Test connection, as with OpenSSH: only
  `ssh -v` tells them apart (see
  [SSH failures and their help](test-connection.md#ssh-failures-and-their-help)).
- **`timeout` fails at once,** with the message of a machine that didn't answer.
- **A connection that drops during a command** can't be chosen.

## Limits

- **Windows:** `fake_ssh` raises `RuntimeError`, as it needs `sh`. Skip these tests there.
- **One at a time in a process:** it changes `PATH` for the whole process, and puts it back at
  the end. Tests in separate processes, such as with pytest-xdist, don't disturb each other.
- **It doesn't replace a test on a real machine:** it checks no key and reads no
  `~/.ssh/config`.
