# Runs

A run is a command that runs on a machine, detached from the app. This page shows how to reach
a machine with a transport, start a run with a provider, read its state, follow its log and
cancel it. The [Quickstart](../../README.md#quickstart) puts these steps together.

## Transports

A transport runs commands on a machine and moves files to and from it. It doesn't schedule. The
transports are in `composeui_hpc.runner.transport`:

| Transport | Machine kind | How it runs a command |
| --- | --- | --- |
| `SshTransport(target)` | `ssh` | The system's `ssh`, as a process |
| `LocalTransport()` | `local` | A process on this computer, from its argv, without a shell |
| `LoggingTransport(inner, path)` | any | The `inner` transport, and an entry in a log file per command (see [Diagnosis](#diagnosis-remotelog)) |

```python
from composeui_hpc.runner.transport import SshTransport

transport = SshTransport("user@server.example.org", compress=True)
completed = transport.run(["uname", "-r"], timeout=30)
print(completed.returncode, completed.stdout.decode())
```

- **`run(command, timeout=, stdin=)`** runs a command, given as a list, and waits for it. It
  returns a `Completed`: the exit code, the output, the error output and the duration. A
  command that fails returns its exit code. Without `stdin`, the command gets an empty standard
  input, never the app's.
- **`stream(command)`** returns the argv that runs the command, for the caller to run and read
  as it goes, such as with ComposeUI's `Job.run_process`.
- **`send_tar` and `receive_tar`** move files in one tar stream. `receive_tar` never unpacks the
  stream: [`retrieve`](transfers.md#retrieve-the-results) checks each member first.

A transport raises only when it can't bring a command to its end:

- **`CommandTimeoutError`**: the command still ran at its timeout. It was stopped on this
  computer.
- **`ConnectionFailedError`**: `ssh` couldn't reach the machine, log in, or keep the
  connection. Its `kind` is an `SshErrorKind`. The runs on the machine go on.
- **`TransferError`**: the `tar` that sends or reads the files failed on the machine.

All three are `TransportError`s.

**What `SshTransport` gives `ssh`.** Each command runs with `BatchMode=yes`,
`ConnectTimeout=15`, and `ServerAliveInterval=15` with `ServerAliveCountMax=4`. `-C` is added
when `compress` is on. The command is one line, each argument quoted with `shlex.quote`, after
`--` and the target. So a target that starts with `-` is never read as an option.

**Shared connections.** On Linux and macOS, the commands of a machine share one connection
(`ControlMaster=auto`, `ControlPersist=60`). The sockets are in `$XDG_RUNTIME_DIR/chpc`, or in
`/tmp/chpc-<uid>` when that path is too long for a socket. The folder must belong to the account
and have mode 700: otherwise `SshTransport` raises `TransportError` and runs nothing, as another
account could use the open connections. Windows' OpenSSH has no `ControlMaster`: there each
command opens its own connection, slower but working.

## Make a request

A `RunRequest` says what to run, where and with what. It is frozen when the user clicks Run:

```python
from composeui_hpc.runner.model import Command, LocalPath, Resources, RunRequest

request = RunRequest(
    machine="server",
    environment="stable",
    command=Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
    input_folder=LocalPath("/home/user/studies/plate"),
    resources=Resources(threads=4, ranks=0, memory_mb=8000, time_limit_s=3600),
    exclusions=("results/*",),
)
```

- **The command runs in the run folder's `run/`.** The inputs are in `../inputs/`, and the
  external inputs in `../external/`.
- **`Resources`**: `threads` from 1, `ranks` from 0 (0 for a program without MPI), `memory_mb`
  and `time_limit_s`. `None` sets no limit.
- **`input_folder` and `external_inputs` are `LocalPath`s:** the text of a path on the computer
  that started the run. A `Path` read on another system changes, so make it a `Path` only where
  the files are opened.
- **`exclusions`** are patterns of files in the input folder that are not sent: see
  [List the inputs](transfers.md#list-the-inputs).

`provider.check(request)` refuses a request that the machine can't run, before anything runs
on the machine:

- `RequestRefusedError`: the request is for another machine, names an environment that the
  machine lacks, or takes more cores than the machine's core list holds.
- `UnsupportedResourcesError`: the request sets a resource that the provider can't apply. A
  resource is refused, never dropped: the run would otherwise run without the limit that was
  asked for. `PlainProvider` applies every field of `Resources`.

## Start a run

`PlainProvider` starts runs on a plain machine: `local` or `ssh`. Nothing is installed on the
machine.

```python
from datetime import datetime, timezone
from pathlib import Path

from composeui_hpc.runner.model import Attempt, new_run_id
from composeui_hpc.runner.providers import PlainProvider, WaitingForCoresError
from composeui_hpc.runner.transfers import build_file_list

provider = PlainProvider(server, transport)
provider.check(request)

run_id = new_run_id(datetime.now(timezone.utc))
attempt = Attempt(run_id=run_id, number=1, request=request, folder=server.workspace / run_id)
inputs = build_file_list(Path(request.input_folder), request.exclusions)
try:
    ref = provider.start(attempt, inputs=inputs, progress=lambda sent: print(sent, "bytes"))
except WaitingForCoresError as waiting:
    ref = waiting.ref  # sent: call provider.launch(attempt) when cores free up
```

`start` does these steps:

1. It checks the request, and the workspace's free space for the inputs.
2. It makes the run folder, with `run/`, `request.json` and `run.sh`. The workspace must exist:
   Test connection makes it.
3. It sends the inputs in one tar stream. `progress` gets the bytes sent so far.
4. It marks the folder `sent`.
5. It calls `launch`: it books the run's cores, starts `run.sh` detached, and waits until
   `run.sh` has written its `pid`. From then on, a cancel reaches the run.

`start` returns a `RunRef`: the machine's name and the run's folder. Keep it, for example in
the app's records: with it, any later call finds the run, also after the app restarts.

The settings of `PlainProvider`:

- **`computer`** names this computer in `request.json` and in the bookings. By default,
  `platform.node()`.
- **`timeout`** bounds each command, and the wait for `run.sh` to start (30 s by default).
- **`cancel_grace`** is the time between `TERM` and `KILL` in a cancel (30 s by default).

## What `run.sh` does

`run.sh` is the wrapper of the run, written for each attempt. `run_script` in
`composeui_hpc.runner.runfolder` writes it. In order, it:

1. Sets `umask 077`, and traps `TERM`, `INT` and `HUP`.
2. Writes `boot_id`, then `pid`.
3. Enters `run/`, and sends its output to `run/log`. If `run/` is missing, it writes the exit
   code `90` (`EXIT_NO_RUN_FOLDER`).
4. Writes `running` to `state`.
5. Runs the environment's setup lines, as given.
6. Sets `OMP_NUM_THREADS` to the threads, `TMPDIR` to the machine's `tmpdir`, and the
   environment's `bin` first on `PATH`. It turns off the MPI libraries' own binding.
7. Ends with the exit code `143` if a cancel came before this point: the command never starts.
8. Starts the command under its caps, and waits for it.
9. Writes `canceled` if the cancel reached the run before the command ended, then
   `exit_code`, then `ended` to `state`.

`run.sh` starts in a session of its own, with `setsid nohup`. So it outlives the connection
and the app. A run starts once: the launch creates the `launched` file with `noclobber`, and a
second launch, from this computer or another, is refused.

## Caps on time, memory and cores

The command runs under these caps, when the request sets them:

```text
timeout --kill-after=30 <time limit> \
  systemd-run --user --scope --quiet --unit=chpc-<run-id>-<attempt> \
    -p MemoryMax=<memory>M -p MemorySwapMax=0 -- \
  taskset -c "$(cat "$chpc_dir/cores")" \
  <command>
```

- **Time.** `timeout` sends `TERM` at the limit, then `KILL` 30 s later (`KILL_AFTER_S`). A
  command that ends on the `TERM` gives the exit code `124`, and the state `timeout`.
- **Memory.** `systemd-run --user --scope` caps the whole run with `MemoryMax`.
  `MemorySwapMax=0` is needed: with swap, a run past `MemoryMax` would go on in the swap, never
  killed. Where `systemd-run --user` doesn't work, memory isn't capped: Test connection warns.
- **Cores.** `taskset -c` pins the whole process tree to the run's booked cores. OpenMP threads
  and MPI ranks inherit them. `run.sh` turns off the MPI libraries' own binding
  (`OMPI_MCA_hwloc_base_binding_policy=none`, `HYDRA_BIND=none`), so that the ranks stay on the
  run's cores. A machine without a core list runs without `taskset`.

The exit code `137` (`KILL`) doesn't tell the time limit's `KILL` from the memory cap. A run
with this code is `failed`, with the reason "The command was killed (signal KILL).", not
`out_of_memory`.

## Core bookings

The cores are booked between one user's runs, across all their apps and computers. Between
people, cores are booked outside the app, such as on a booking site.

- **The bookings are on the machine**, per account, in
  `~/.local/state/composeui-hpc/bookings.json`. Every app that uses the companion shares the
  file.
- **One command books, under `flock`.** It reads the bookings, frees the stale ones, takes the
  lowest free cores, and writes the run's `cores` file and its booking. Two apps can't book the
  same cores. The booking script runs on the machine's `python3`, which can be as old as 3.6.
- **A run takes `threads × max(ranks, 1)` cores** of the machine's list (`cores_wanted`).
- **A booking ends with its run.** It is stale when its folder is gone, when `exit_code` is
  written, when its `pid` is from another boot or is no longer its `run.sh` with no process left
  in its session, or when it has no `pid` 5 minutes after the booking.
- **A run booked again keeps its cores**, as its `run.sh` may already read them.

When the cores aren't free, `start` and `launch` raise `WaitingForCoresError`. The run is sent,
and its folder says it waits: `sent`, without a `launched` file. Its state is
`waiting_for_cores`, also for another computer and after the app restarts. The app keeps a queue
of its waiting runs per machine, and calls `provider.launch(attempt)` again when one of its runs
ends, and every 30 s.

`composeui_hpc.runner.bookings` gives the queue's rules, as pure functions:

```python
from composeui_hpc.runner.bookings import WaitingRun, move_to_front, next_runs

queue = (WaitingRun("run-a", cores=12), WaitingRun("run-b", cores=4))
next_runs(queue, free=8)  # (WaitingRun("run-b", 4),): a small run passes a big one
move_to_front(queue, "run-b")  # "Start next": run-b first
```

A run bigger than the machine's whole core list is refused by `check`, so it never waits. The
local machine usually has no core list: it books nothing, and the app limits its runs itself.

## Read the states

`states` reads the states of many runs of a machine in one command:

```python
states = provider.states([ref])
state = states.get(ref)  # None when its line couldn't be read: keep the last known state
if state is not None:
    print(state.execution.value, state.exit_code, state.reason)
```

The execution state comes from the run folder's files:

| The folder holds | Execution state |
| --- | --- |
| `exit_code` `0` | `completed` |
| `exit_code` `124` | `timeout`, "The run reached its time limit." |
| `exit_code`, with `canceled` | `canceled` |
| `exit_code` `90` | `failed`, "The run's working folder run/ was missing at the start." |
| `exit_code` `137` | `failed`, "The command was killed (signal KILL)." |
| another `exit_code` | `failed`, "The command ended with exit code N." |
| `pid`, and `run.sh`'s session goes on | `running` |
| no `pid`, with `cancel_requested` | `canceled` |
| no `pid`, `sent` without `launched`, on a machine with a core list | `waiting_for_cores` |
| no `pid`, otherwise | `submitting` |
| `pid`, the session gone, with `cancel_requested` | `canceled` |
| `pid`, the session gone, no `exit_code` | `machine_stopped` |
| no folder | `unknown`, "The run folder no longer exists: it was removed, or retrieved elsewhere." |

- **A `pid` alone is not the run.** The process `pid` must be the folder's `run.sh`, on the same
  boot. Without it, the run's session must still hold a process.
- **`observed_at`** is the time before the command: an observation that crosses a cancel is the
  older one.
- **A failed command raises.** A transport error is raised as it is. `ProviderError` says that
  the states command itself failed. Neither changes a run's execution state: the app changes its
  connection state, and tries again later.

## Follow the log

`follow_log` returns the argv that streams the run's log, from a byte offset, until the run
ends. Run it as a process and read its output:

```python
import subprocess

received = 0
with subprocess.Popen(provider.follow_log(ref, offset=received), stdout=subprocess.PIPE) as tail:
    assert tail.stdout is not None
    for chunk in iter(lambda: tail.stdout.read1(65536), b""):
        received += len(chunk)
        print(chunk.decode(errors="replace"), end="")
```

- **`offset` counts bytes already received**, not lines or characters. A stream that stopped,
  such as on a lost connection, starts again where it stopped: call `follow_log(ref, received)`.
- **The stream ends with the run.** It runs `tail -F --pid` while `run.sh` runs. When the run
  has ended, or after a reboot, it sends the rest of the log and ends.
- In a ComposeUI app, give the argv to `Job.run_process`, which streams, cancels and times out.

## Cancel a run

```python
provider.cancel(ref)
```

`cancel` returns once the run has ended:

1. It writes `cancel_requested`.
2. It sends `TERM` to `run.sh`, which forwards it to the command.
3. After `cancel_grace`, it sends `KILL` to what is left of `run.sh`'s session, and writes
   `canceled`, `exit_code` (`137`) and `state`.

- **A run that has ended, whose session is gone, or whose folder is gone stays as it is.** A
  cancel at the end of a run leaves its exit code: `0` stays `completed`.
- **A cancel before `run.sh` has written its `pid`** only marks the run. The run is then
  `canceled`. If `run.sh` starts later, it ends before the command starts.
- **Killing the local `ssh` doesn't stop the remote run.** Only `cancel` does.

## Errors

The calls of a provider raise these errors. None of them changes a run's execution state:

| Error | Raised by | Meaning |
| --- | --- | --- |
| `RequestRefusedError` | `check`, `start` | The machine can't run the request as it is |
| `UnsupportedResourcesError` | `check`, `start` | The request sets a resource that the provider can't apply |
| `NotEnoughSpaceError` | `start` | The workspace has less free space than the inputs, before anything is made |
| `RunFolderExistsError` | `start` | A folder with this run ID exists: draw a new run ID and try again |
| `RunFolderError` | `start` | The run folder couldn't be made |
| `WaitingForCoresError` | `start`, `launch` | The run is sent, and its cores aren't free: launch it later |
| `BookingError` | `start`, `launch` | The bookings script failed, such as without `python3` or `flock`, or for a run that has started already |
| `ProviderError` | `start`, `launch`, `states`, `cancel` | A command of the provider failed on the machine |
| `TransportError` | every call | The transport couldn't bring a command to its end |

A send that fails removes the run folder, so that a retry starts again from the start. An error
of `launch` comes after the inputs are sent: the run is then `sent`, and the folder is kept, as
`run.sh` may still start.

## Diagnosis: `remote.log`

`LoggingTransport` wraps a transport and appends each command and transfer to a log file. Give
each run its own `remote.log`, in the run's local folder:

```python
from pathlib import Path

from composeui_hpc.runner.transport import LoggingTransport, SshTransport

transport = LoggingTransport(SshTransport("server"), Path("runs") / run_id / "remote.log")
provider = PlainProvider(server, transport)
```

Each entry has its time, its duration and its outcome:

```text
2026-12-06T10:15:02+00:00 run (0.412 s): df -Pk -- /scratch/user/my-app
  exit 0
2026-12-06T10:15:03+00:00 send (2.118 s): to /scratch/user/my-app/20261206-101502-3f9a2c7e
  48213504 bytes
```

- **No secrets.** The log never holds the standard input or output of a command: they can hold
  a run's data. It holds no environment values, which no transport command carries.
- **Bounds.** The error output of one command is cut past 4000 characters.
