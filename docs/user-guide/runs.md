# Run and follow

A run is a command that runs on a machine, detached from the app. This page shows how to start
a run, read its state, follow its log, and cancel it. [Getting started](../getting-started.md)
puts these steps together in one script. To see what happens on the machine, read
[How runs work](how-runs-work.md).

## Reach the machine

Two objects reach a machine. A *transport* runs commands on it and moves files. A *provider*
starts, follows and cancels runs through a transport.

| Machine kind | Transport | Provider |
| --- | --- | --- |
| `hpc.SSH` | `SSHTransport(address)`: the system's `ssh`, as a process | `PlainProvider` |
| `hpc.Local` | `LocalTransport()`: a process on your computer, from its argv, without a shell | `PlainProvider` |

`hpc.transport_for(machine)` makes the transport that the machine's kind needs. A WSL machine
raises `MachinesError`: this version can't reach it yet.

Runs on the local machine need Linux, as on a server. On Windows, `transport_for` raises
`MachinesError` for the local machine: run on a Linux machine over SSH. A provider built on a
`LocalTransport()` of its own refuses each request in `check` with `RequestRefusedError`,
before anything is made.

```python
import composeui_hpc as hpc

transport = hpc.transport_for(server)
provider = hpc.PlainProvider(server, transport)
```

`PlainProvider` runs on a machine without a scheduler, and needs nothing installed there.
[Providers](providers.md) explains how it runs a command, what the machine needs, its methods and
its settings, and the provider for SLURM that is planned.

Each call blocks until the machine answers, and each command it runs has a timeout. In an app,
call the runner from a worker thread, such as a ComposeUI job, never from the main thread.

## Make a request

A `RunRequest` says what to run, where and with what. The app makes it when the user clicks
Run, and it doesn't change after that:

```python
import composeui_hpc as hpc

request = hpc.RunRequest(
    machine="server",
    environment="stable",
    command=hpc.Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
    input_folder=hpc.LocalPath("/home/user/studies/plate"),
    resources=hpc.Resources(threads=4, ranks=0, memory_mb=8000, time_limit_s=3600),
    exclusions=("results/*",),
    label="plate",
)
```

- **The command runs in the run folder's `run/`.** The inputs are in `../inputs/`, the
  external inputs in `../external/`, or `../external.2/` for the second of a name, and the
  inputs from earlier runs in `../earlier/<earlier run folder's name>/`.
- **`Resources`** has `threads` (from 1), `ranks` (from 0, for a program without MPI),
  `memory_mb`, `time_limit_s` and `allowed_cores`. `None` sets no limit. See
  [Caps on time, memory and cores](#caps-on-time-memory-and-cores) and
  [Wait for cores](#wait-for-cores).
- **`input_folder` and `external_inputs` are `LocalPath`s:** the text of a path on the computer
  that started the run. A `Path` changes when another system reads it, so make a `Path` only
  where you open the files.
- **`exclusions`** are patterns of files in the input folder that are not sent: see
  [List the inputs](transfers.md#list-the-inputs).
- **`input_paths`** names the files and folders of the input folder to send, when the app knows
  them: see [List the inputs](transfers.md#list-the-inputs). Without it, the whole folder is
  sent.
- **`earlier_inputs`** are files and folders that earlier runs wrote on the same machine. The
  machine copies them into the run, without the network: see
  [Take a file from an earlier run](transfers.md#take-a-file-from-an-earlier-run).
- **`keep_on_machine=True`** keeps the run folder on the machine once everything is retrieved,
  for a later run that takes its files. The machine's `remove_after_retrieval` would remove it.
- **`label`**, such as the study's name, starts the run's ID: `plate-20261213-142501-3f9a2c7e`.
  You find the study's runs by it in the workspace and in `results/`. It holds letters, digits,
  `_`, `.` and `-`, from a letter or a digit, at most 32 of them. Its part before the first `.`
  can't be a name that Windows keeps for a device, such as `con` in `con.study`. `RunRequest` refuses another label with `ValueError`. Without a
  label, the ID starts with the time.

`provider.check(request)` refuses a request that the machine can't run, before anything happens
on the machine:

- **`RequestRefusedError`**: the request is for another machine, names an environment that the
  machine lacks, or takes more cores than the machine's core list holds. For a machine with
  `hpc.ALL_CORES`, `start` counts the cores on the machine instead.
- **`UnsupportedResourcesError`**: the request sets a resource that the provider can't apply.
  The provider refuses it rather than drop it: otherwise the run would run without the limit
  that the user asked for. `PlainProvider` applies every field of `Resources`.

## Start a run

Each start of a run is an `Attempt`: a run ID, a number from 1, the request, and a folder in
the machine's workspace. `new_attempt` gives the first attempt of a new run. Its run ID comes
from the provider's clock, and nothing is made on the machine yet.

```python
from pathlib import Path

import composeui_hpc as hpc

provider.check(request)

attempt = provider.new_attempt(request)
inputs = hpc.build_file_list(
    Path(request.input_folder),
    request.exclusions,
    [Path(path) for path in request.external_inputs],
    request.input_paths,
)
try:
    ref = provider.start(attempt, inputs=inputs, progress=lambda sent: print(sent, "bytes"))
except hpc.WaitingForCoresError as waiting:
    ref = waiting.ref  # sent: launch it when cores free up (see "Wait for cores")
```

`start` sends the files of `inputs`, not the request's own fields: build the list from the
request, as above, so that its exclusions, external inputs and `input_paths` apply.

`start` checks the request, makes the workspace if it is missing, checks the free space, makes
the run folder, sends the inputs, and starts the run detached. `progress` gets the bytes sent so
far. `start` returns once `run.sh` has written its `pid`: from then on, a cancel reaches the run.
[A run, from start to end](../technical-guide/architecture.md#a-run-from-start-to-end) lists
each step.

**A case file for the run,** such as one that names the inputs' paths on the machine, goes in
`files`: `provider.start(attempt, inputs=inputs, files={"case.json": data})`. The command finds
it in its working folder. See [Write the app's files](transfers.md#write-the-apps-files).

**The first run makes the workspace**, for the account only (mode 700). When it can't be made,
such as when a file is in its place, `start` raises `ProviderError`, which names the workspace.

**Keep the `RunRef` that `start` returns**, for example in the app's records. It holds the
machine's name and the run's folder. With it, any later call finds the run, also after the app
restarts.

**Send, then launch, to tell the errors apart.** `start` calls `provider.send(attempt, inputs,
progress)`, then `provider.launch(attempt)`. An error of `send` removes the run folder, if the
machine still answers: the run can start again from the start. An error of `launch` comes after
the inputs are sent: the run is `sent`, and its state tells whether it started. An app calls the
two apart.

**A run starts once.** A second launch of the same attempt, from your computer or another, is
refused.

To try again, such as with more memory, make an `Attempt` with the next number. The earlier
attempts stay as they are. "Run again on…" makes a new run from an old run's request.

## Wait for cores

Each run books `threads × max(ranks, 1)` cores of the machine's cores (`cores_wanted`): of its
core list, or of all its cores with `hpc.ALL_CORES`. The cores are booked between one user's
runs, across all their apps and computers. Between people, book the cores outside the app, such as on a booking site.

When the cores aren't free, `start` and `launch` raise `WaitingForCoresError`. The run is sent,
and its state is `waiting_for_cores`, also for another computer and after the app restarts. The
app calls `provider.launch(attempt)` again when one of its runs on the machine ends, and every
30 s.

To show the cores of a machine, or how many are free before a run starts, ask the provider. Each
call is one command on the machine:

```python
import composeui_hpc as hpc

provider.cores()  # 64: the cores that runs may use, with hpc.ALL_CORES read on the machine
count = provider.free_cores()  # CoreCount(total=64, free=12): it books nothing
print(f"{count.free} cores free of {count.total}")
```

The free cores can change as soon as the answer comes: another of your apps can book them. Only
`start` and `launch` book.

A smaller run that fits in the cores free may start before a bigger one that waits. The app
layer launches each machine's waiting runs in the order of its line, and "Start next" moves a
run to its front: see [Start and follow](app.md#start-and-follow). A run behind a waiting one
takes only the cores that were free when the run ahead was refused: cores freed later go to
the run ahead.

- **A run bigger than all the machine's cores** is refused, so it never waits. `check` refuses
  it for a core list. With `hpc.ALL_CORES`, `start` refuses it before it sends the inputs, as it
  reads the cores on the machine. The booking refuses it too, with `BookingError`.
- **A run can give the cores that it may use:** `allowed_cores`, such as `tuple(range(40, 56))`,
  in increasing order. The booking chooses the run's cores among them only. When too few of them
  are free, the run waits, even when other cores are free. `Resources` refuses fewer allowed
  cores than the run takes. `check` and `start` refuse an allowed core that the machine hasn't,
  as for a run bigger than the machine. Without them, the run may use all the machine's cores.
  A request with `allowed_cores` is written in `request.json`'s format 4, which an older version
  refuses.
- **The local machine books too,** among all the cores of your computer by default.

[Core bookings](how-runs-work.md#core-bookings) explains where the bookings are kept, and when a
booking ends.

## Read the state

`states` reads the states of many runs of a machine in one command:

```python
states = provider.states([ref])
state = states.get(ref)  # None when its line couldn't be read: keep the last known state
if state is not None:
    print(state.execution.value, state.exit_code, state.reason)
```

The execution states of a run on a plain machine:

| State | Meaning |
| --- | --- |
| `waiting_for_cores` | The run is sent, and waits for its cores |
| `submitting` | `run.sh` hasn't written its `pid` yet |
| `running` | The run goes on |
| `completed` | The command ended with the exit code `0` |
| `failed` | The command ended with another code. `reason` says which, such as "The command ended with exit code 3." |
| `timeout` | The run reached its time limit |
| `out_of_memory` | The machine killed the run for its memory limit, in a cgroup of the machine's `memory_cgroup` |
| `canceled` | A cancel reached the run, or came before it started |
| `machine_stopped` | The run's process is gone and no exit code was written, such as after a reboot |
| `unknown` | The remote copy no longer exists (perhaps retrieved from another computer) |

[How the state is read](how-runs-work.md#how-the-state-is-read) gives the files behind each
state. `state.execution.ended` is true for the states that no longer change: `completed`,
`failed`, `canceled`, `timeout`, `out_of_memory` and `machine_stopped`.

To block until a run has ended, call `wait`. It reads the state every `poll` seconds:

```python
state = provider.wait(ref, poll=5, timeout=3600)
```

- **It returns the first state that has ended**, or `unknown` at once when the run folder is
  gone.
- **It never launches a run** that waits for its cores: such a run keeps it waiting.
- **After `timeout` seconds, it raises `TimeoutError`** with the last state seen. The run goes
  on.
- **A transport error is raised as it is.** The run goes on too: a later `wait` finds it.

In an app, a ComposeUI job that checks the runs of a machine at an interval is better than a
`wait` per run: one `states` command reads them all.

- **`observe` also gives the computer that holds each run,** in the same command. It returns an
  `ObservedRun` per run, with its `state` and its `holder`. See
  [Take a run over](stored-runs.md#take-a-run-over).
- **`observed_at`** is the time before the command ran. So an observation that crosses a cancel
  counts as the older one.
- **`cores`** are the cores that the run got, in `taskset` syntax, such as `8-15`. They are `None`
  until its launch.
- **A failed command raises.** A transport error is raised as it is. `ProviderError` says that
  the states command itself failed. Neither changes a run's execution state: the app changes
  its connection state, and tries again later (see
  [Four states, kept apart](core-concepts.md#four-states-kept-apart)).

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

- **`offset` counts the bytes already received**, not lines or characters. When a stream stops,
  such as on a lost connection, call `follow_log(ref, received)` to go on where it stopped.
- **The stream ends with the run.** It runs `tail -F --pid` while `run.sh` runs. When the run
  has ended, or after a reboot, it sends the rest of the log and ends.
- **In a ComposeUI app**, give the argv to `Job.run_process`, which streams, cancels and times
  out.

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
- **Only the computer that holds the run cancels it.** When another computer took the run over,
  `cancel` raises `RunTakenOverError`, and the run goes on. Take it over first.
- **Killing the local `ssh` doesn't stop the remote run.** Only `cancel` does.

## Caps on time, memory and cores

The command runs under these caps, when the request sets them:

- **Time.** At `time_limit_s`, `timeout` sends `TERM`, then `KILL` 30 s later
  (`KILL_AFTER_S`). A command that ends on the `TERM` gives the exit code `124`, and the state
  `timeout`. A cancel after the time limit changes nothing: the run is still `timeout`.
- **Memory.** A cgroup of the run's own, under the machine's `memory_cgroup`, or else
  `systemd-run --user --scope`, caps the whole run at `memory_mb`. Where neither works, the run
  goes on without a cap. Test connection warns before, and `RunState.memory_cap` says after the
  start: `MemoryCap.cgroup`, `MemoryCap.systemd` or `MemoryCap.uncapped`, `None` while not
  known.
- **Cores.** `taskset -c` pins the whole process tree to the run's booked cores. OpenMP threads
  and MPI ranks inherit them, and `OMP_NUM_THREADS` is set to `threads`. A process can still
  change its own affinity: Linux doesn't hold it on the booked cores, nor on `allowed_cores`.

A run killed for memory in a cgroup of its own, under the machine's `memory_cgroup`, is
`out_of_memory`. Under `systemd-run`, the exit code `137` (`KILL`) doesn't tell the time limit's
`KILL` from the memory cap: a run with this code is `failed`, with the reason "The command was
killed (signal KILL).", not `out_of_memory`.

[Caps](how-runs-work.md#caps) shows the command line that applies them.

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
| `RunTakenOverError` | `cancel` | Another computer holds the run: it goes on |
| `ProviderError` | `start`, `launch`, `states`, `cancel` | A command of the provider failed on the machine |
| `TransportError` | every call | The transport couldn't bring a command to its end |

A send that fails removes the run folder, so that a retry starts again from the start. An error
of `launch` comes after the inputs are sent: the run is then `sent`, and the folder is kept, as
`run.sh` may still start.

A transport raises only when it can't bring a command to its end. A command that fails returns
its exit code. The three errors of a transport are `TransportError`s:

- **`CommandTimeoutError`**: the command still ran at its timeout. It was stopped on your
  computer.
- **`ConnectionFailedError`**: `ssh` couldn't reach the machine, log in, or keep the connection.
  Its `kind` is an `SSHErrorKind`: see
  [SSH failures and their help](test-connection.md#ssh-failures-and-their-help). The runs on the
  machine go on.
- **`TransferError`**: the `tar` that sends or reads the files failed on the machine.

## Log a run's commands

To see what ComposeUI HPC did on a machine, wrap the transport in a `LoggingTransport`. It
appends each command and transfer to a log file. Give each run its own `remote.log`, in the
run's local folder:

```python
from pathlib import Path

import composeui_hpc as hpc

transport = hpc.LoggingTransport(hpc.transport_for(server), Path("runs") / run_id / "remote.log")
provider = hpc.PlainProvider(server, transport)
```

Each entry has its time, its duration and its outcome:

```text
2026-12-06T10:15:02+00:00 run (0.412 s): df -Pk -- /scratch/user/my-app
  exit 0
2026-12-06T10:15:03+00:00 send (2.118 s): to /scratch/user/my-app/20261206-101502-3f9a2c7e
  48213504 bytes
```

- **The log never fails a run.** An entry that can't be written, such as in a folder that is gone,
  is left out, with a warning on the logger `composeui_hpc.runner.transport.remotelog`.
- **An entry is written when its command ends,** with the time of its start. The scripts that
  ComposeUI HPC runs on the machine are in it whole.
- **An app gets the log of each run from `RunJobs`:** see
  [Keep a log of what the app did](app.md#keep-a-log-of-what-the-app-did).
- **No secrets.** The log never holds the standard input or output of a command: they can hold
  a run's data. It holds no environment values, which no transport command carries.
- **Bounds.** The error output of one command is cut past 4000 characters.
