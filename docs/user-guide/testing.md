# Test your app over SSH

Your app's tests can use an SSH machine without a server. `fake_ssh`, from
`composeui_hpc.testing`, puts a fake `ssh` first on `PATH`: it runs each command on your
computer, in a folder that plays the machine. Every address reaches that folder.

## Send, follow and retrieve

Put `fake_ssh` in a fixture, with a machine whose workspace is inside the folder. This example
uses pytest, which the module itself doesn't need:

```python
from __future__ import annotations

import shutil
import sys
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

import attrs
import composeui_hpc as hpc
import pytest
from composeui_hpc.testing import FakeSSH, fake_ssh

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="your computer plays the machine: it needs Linux"
)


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
        environments=(hpc.Environment(name="system", path=PurePosixPath("/usr")),),
    )
```

The app then sends, follows and retrieves its runs on `server` as on a real machine. This test
runs the fake solver of [`examples/solver.py`](../../examples/solver.py), copied next to the
test, waits for the run's end, and retrieves its results:

```python
SOLVER = Path(__file__).with_name("solver.py")  # a copy of examples/solver.py


def test_a_run_brings_its_results_back(server: hpc.Machine, tmp_path: Path) -> None:
    case = tmp_path / "case"
    case.mkdir()
    shutil.copy(SOLVER, case)
    provider = hpc.PlainProvider(server, hpc.transport_for(server))
    request = hpc.RunRequest(
        machine="server",
        environment="system",
        command=hpc.Command("python3", ("../inputs/solver.py", "--steps", "2")),
        input_folder=hpc.LocalPath(str(case)),
        resources=hpc.Resources(threads=1),
    )
    ref = provider.start(provider.new_attempt(request), inputs=hpc.build_file_list(case))
    try:
        state = provider.wait(ref, timeout=60)
    finally:
        provider.cancel(ref)  # a run that has ended stays as it is

    assert state.execution is hpc.ExecutionState.completed
    files = hpc.list_results(provider.transport, ref.folder, timeout=30)
    provider.retrieve(ref, files, case)
    assert (case / "result.json").exists()
```

[Run and follow](runs.md) and [Send and retrieve](transfers.md) explain each call.

- **The commands run as your account, with the folder as their `HOME`.** The core bookings of
  the runs go there, away from your own. `HOME` doesn't change for your app.
- **They see your computer's programs, files and cores.** Send a fake solver with the inputs,
  as above, or give its path to the environment or the command.
- **A run is detached,** as on a machine: it goes on after the test. Wait for its end, or cancel
  it, before the fixture ends: the `finally` above cancels a run that a failed `wait` left.
- **In a ComposeUI app, stop the app before `ssh` ends.** The service of your `RunChecks` (see
  [In a ComposeUI app](app.md)) checks the runs until the app stops, and the app's jobs send and
  retrieve them. Once `fake_ssh` ends, `ssh` is your computer's again: a check would reach a real
  `server`. Close the app, and end ComposeUI's `running_services(checks.service)`, in a fixture
  that requests `ssh`: pytest ends that fixture first.
- **The caps depend on your computer.** Without a `memory_cgroup`, where `systemd-run --user`
  can't cap the memory, such as in a container or in cgroup v1, a run gets no memory cap, and Test
  connection says so with a warning.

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
- **A connection that `open_connection` opened goes on.** Once it had to ask, a command without the
  connection fails with `login_needed` instead: the failure then shows in `open_connection`.
- **`timeout` fails at once,** with the message of a machine that didn't answer.
- **`fail` can't make a connection drop during a command.** Test that case on a real machine.

## A machine that asks for a password

`require_login` makes the machine ask for answers at each new login, in their order, until `work`,
or until `install_key` installs a key:

```python
def test_the_user_logs_in(ssh: FakeSSH, server: hpc.Machine) -> None:
    ssh.require_login(password="secret", code="123456")
    answers = iter(["secret", "123456"])

    assert hpc.open_connection(server, lambda question: next(answers))
    assert hpc.transport_for(server).run(["true"], timeout=30).returncode == 0

    hpc.close_connection(server)  # as a connection that drops
    with pytest.raises(hpc.ConnectionFailedError) as raised:
        hpc.transport_for(server).run(["true"], timeout=30)
    assert raised.value.kind is hpc.SSHErrorKind.login_needed
```

- **The questions are the names of the answers,** such as "Password:". The fake asks nothing about
  the host key.
- **`hpc.install_key` works too,** with your computer's `ssh-keygen`. The fake keeps the user's key
  in a temporary folder, never in your `~/.ssh`. The machine asks nothing once it has this key.
- **`with_key` names the answers that the machine still asks for once it has the key.** With
  `require_login(password="secret", code="123456", with_key=["code"])`, `install_key` installs the
  key, then raises `ConnectionFailedError` with the kind `login_needed`. The next login asks for the
  code alone.
- **`fake_ssh` changes `XDG_STATE_HOME`** for the whole process: the machines that need a person are
  noted there, away from your own.

## A SLURM cluster

`fake_slurm` puts fake `sbatch`, `squeue`, `sacct`, `scancel`, `sinfo` and `scontrol` first on
`PATH`. With `fake_ssh`, a machine of the kind `hpc.Slurm` then runs its jobs on your computer. You
decide when the queue starts a job, and how SLURM ends it:

```python
from composeui_hpc.testing import FakeSlurm, fake_slurm


@pytest.fixture
def slurm(ssh: FakeSSH, tmp_path: Path) -> Iterator[FakeSlurm]:
    with fake_slurm(tmp_path / "slurm") as slurm:
        yield slurm


def test_a_run_waits_in_the_queue_then_completes(
    slurm: FakeSlurm, server: hpc.Machine, tmp_path: Path
) -> None:
    cluster = attrs.evolve(server, kind=hpc.Slurm(address="login"))
    provider = hpc.provider_for(cluster)
    request = hpc.RunRequest(
        machine="server",
        environment="system",
        command=hpc.Command("python3", ("-c", "print('done')")),
        input_folder=hpc.LocalPath(str(tmp_path)),
    )
    slurm.hold("Priority")
    ref = provider.start(provider.new_attempt(request))

    assert provider.states([ref])[ref].execution is hpc.ExecutionState.pending

    slurm.go()
    assert provider.wait(ref, timeout=60).execution is hpc.ExecutionState.completed
```

- **`hold(reason)` keeps the jobs in the queue,** and `go()` starts them.
- **`end(run_folder, state)` ends a job as SLURM does,** with a state such as `TIMEOUT`,
  `OUT_OF_MEMORY` or `NODE_FAIL`. `run_folder` is the name of the run's folder, `ref.folder.name`.
- **`refuse(message)`, `lose_answers()` and `stop()` make the commands fail,** until `work()`.
- **`account(...)` and `forget_ended_jobs()`** choose what `sacct` and `squeue` say of a job that
  has ended.
- **Nothing limits a job:** the fake SLURM has one partition, `main`, and doesn't hold a job to its
  cores, memory or time.

## Limits

- **Your computer plays the machine.** The commands run there, so the tests need Linux with the
  tools that [Test connection](test-connection.md#the-steps) checks, such as `taskset`, `flock`
  and `pgrep`. On macOS, a step fails: the `pytestmark` line of the example skips the tests
  there.
- **Windows:** `fake_ssh` raises `RuntimeError`, as it needs `sh`. The same `pytestmark` line
  skips the tests there.
- **One at a time in a process:** it changes `PATH` for the whole process, and puts it back at
  the end. Tests in separate processes, such as with pytest-xdist, don't disturb each other.
- **It doesn't replace a test on a real machine:** it checks no key and reads no
  `~/.ssh/config`.
- **A round of the checks can outlive the app's service, and the log says so.** The end of
  `running_services` waits up to a few seconds for a round that is already in an `ssh` command.
  After that, ComposeUI logs a warning that the service's jobs still run, and the round can
  still reach `ssh` after the fixture ends.
