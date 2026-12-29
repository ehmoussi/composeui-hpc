# Run and follow

A run is a command that runs on a machine, detached from the app. This page shows how to start
a run, read its state, follow its log, cancel it, and try it again.
[Getting started](../getting-started.md) puts these steps together in one script. To see what
happens on the machine, read [How runs work](how-runs-work.md).

Each example of this page goes on from the ones before it.
[Reach the machine](#reach-the-machine) makes `server` and `provider`,
[Make a request](#make-a-request) makes `request`, and [Start a run](#start-a-run) makes
`attempt`, `inputs` and `ref`.

## Reach the machine

Two objects reach a machine. A *transport* runs commands on it and moves files. A *provider*
starts, follows and cancels runs, through a transport if the machine needs one.

| Machine kind | Transport | Provider |
| --- | --- | --- |
| `hpc.SSH` | `SSHTransport(address)`: the system's `ssh`, as a process | `PlainProvider` |
| `hpc.Local`, on Linux | `LocalTransport()`: a process on your computer, from its argv, without a shell | `PlainProvider` |
| `hpc.Local`, on Windows | None | The one that `provider_for` makes |

`hpc.transport_for(machine)` makes the transport that the machine's kind needs.
[`hpc.provider_for(machine)`](providers.md) makes the transport and the provider in one call. The
examples of this page use a server reached over SSH. [Machines and environments](machines.md)
explains each field of a machine:

```python
from pathlib import PurePosixPath

import composeui_hpc as hpc

server = hpc.Machine(
    name="server",
    kind=hpc.SSH(address="user@server.example.org", cores=hpc.ALL_CORES),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="stable", path=PurePosixPath("/opt/solver/1.0")),),
)
transport = hpc.transport_for(server)
provider = hpc.PlainProvider(server, transport)
```

`PlainProvider` runs on a machine without a scheduler. It needs no service and no agent there,
only the standard Linux tools that [The plain provider](providers.md#the-plain-provider) lists.
[Providers](providers.md) also explains how it runs a command, its methods and its settings.
For [a SLURM cluster](providers.md#a-slurm-cluster), `hpc.provider_for` makes another provider, with
the same methods.

**On a SLURM cluster, some details of this page differ.** `launch` returns once SLURM has the run.
Nothing is booked, and `check` refuses `allowed_cores`. SLURM holds the run to its cores and memory,
so `RunState.cores` and `RunState.memory_cap` stay `None`. A cancel can take 180 s with the default
values.

- **A WSL machine** makes `transport_for` raise `MachinesError`: this version can't reach it
  yet.
- **On Windows, a run on the local machine has no transport:** `transport_for` raises
  `MachinesError`, and `provider_for` makes the provider. See
  [Your computer under Windows](providers.md#your-computer-under-windows).
- **Each call blocks until the machine answers,** and each command that it runs has a timeout.
  In an app, call the runner from a worker thread, such as a ComposeUI job, never from the main
  thread.

## Make a request

A `RunRequest` says what to run, where and with what. The app makes it when the user clicks
Run, and it doesn't change after that:

```python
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

- **The command runs in the run folder's `run/`.** The run folder is the run's own folder on the
  machine: see [The run folder](how-runs-work.md#the-run-folder). Beside `run/`, the command
  finds:
  - the inputs, in `../inputs/`;
  - the external inputs, in `../external/`, or `../external.2/` for the second of a name;
  - the inputs from earlier runs, in `../earlier/<earlier run folder's name>/`.
- **The run ends with its command.** `run.sh` ends the processes that the command, or a setup line,
  leaves in the background, as the run's cores go to the next one. They have 1 s to end alone, and
  get `KILL` 5 s after the command's end, or 30 s after a time limit or a cancel. A command whose
  background work matters must wait for it, such as with `wait` in a shell script.
- **`TERM` goes to the command's first process.** The processes that it started get theirs once it
  has ended. A shell script that traps `TERM` must pass it on to its solver, then wait until the
  solver has ended: `wait` returns as soon as `TERM` comes. If the script ends first, its solver
  gets a second `TERM`, which can break its save.

  ```sh
  solver case.json & pid=$!
  trap 'kill -TERM $pid' TERM
  wait $pid; code=$?
  while kill -0 $pid 2>/dev/null; do wait $pid; code=$?; done
  # when the solver ends as TERM comes, only one more wait gives its code
  wait $pid 2>/dev/null; last=$?; [ $last -eq 127 ] || code=$last
  exit $code
  ```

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
  them, as an `hpc.InputPaths(...)`: see [List the inputs](transfers.md#list-the-inputs).
  Without it, the whole folder is sent.
- **`earlier_inputs`** are files and folders that earlier runs wrote on the same machine. The
  machine copies them into the run, without the network: see
  [Take a file from an earlier run](transfers.md#take-a-file-from-an-earlier-run).
- **`keep_on_machine=True`** keeps the run folder on the machine once everything is retrieved,
  for a later run that takes its files. The machine's `remove_after_retrieval` would remove it.
- **`label`**, such as the study's name, starts the run's ID: `plate-20261213-142501-3f9a2c7e`.
  You find the study's runs by it in the workspace, and in the app's `results/` folder. It holds
  letters, digits, `_`, `.` and `-`, from a letter or a digit, at most 32 of them. Its part
  before the first `.` can't be a name that Windows keeps for a device, such as `con` in
  `con.study`. `RunRequest` refuses another label with `ValueError`. Without a label, the ID
  starts with the time.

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

`start` does these steps, in this order:

1. It checks the request, as `check` does.
2. It makes the workspace if it is missing, and checks that the machine can copy the inputs from
   earlier runs.
3. It checks the free space, makes the run folder, and sends the inputs. `progress` gets the
   bytes sent so far, with those that the machine already had.
4. It books the run's cores, and starts the run detached.

`start` returns once `run.sh` has written its `pid`: from then on, a cancel reaches the run.
[A run, from start to end](../technical-guide/architecture.md#a-run-from-start-to-end) lists
each command.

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
machine still answers: the run can start again from the start. It keeps the folder of a run that a
computer [took over](stored-runs.md#take-a-run-over) meanwhile, also yours. An error of `launch`
comes after the inputs are sent: the run's transfer state is then `sent`, and its execution state
tells whether it started. The run folder is kept: `run.sh` may still start. An app calls the two
apart.

**A run starts once.** A second launch of the same attempt, from your computer or another, is
refused with `BookingError`. When the machine's disk is full as the run starts, the command doesn't
start. `launch` raises `BookingError` when the cores can't be booked, or `ProviderError` when
`run.sh` can't write its `pid`. It is the same when `run.sh` can't start at all, such as without
`setsid` on the machine. The run is `waiting_for_cores`, and you can launch it again.
The `reason` of its state says why it didn't start, on every computer that reads it.

## Try a run again

To try a run again, such as with more memory, make the next attempt with `next_attempt`, then
start it. The earlier attempt must have ended:

```python
import attrs

provider.wait(ref, timeout=3600)
more_memory = attrs.evolve(attempt.request.resources, memory_mb=16000)
again = provider.next_attempt(attempt, more_memory)
ref = provider.start(again, inputs=inputs)
```

- **Only the resources change.** `next_attempt` takes the whole `Resources`: change one field
  with `attrs.evolve`, as above, so that the others, such as the time limit, stay. The machine,
  the environment, the command and the inputs stay those of the run.
- **The new attempt has a folder of its own,** `<run ID>.2` for the second one. The inputs are
  sent again. The earlier attempts stay as they are.
- **While the earlier attempt goes on, or can still start,** `start` raises `RunFolderError`. Wait
  for its end, as above, or cancel it first.
- **In a ComposeUI app,** Retry and "Run again on…" do this for you. "Run again on…" makes a
  new run from an old run's request, such as on another machine: see
  [Try a run again](app.md#try-a-run-again).

## Wait for cores

Each run books `threads × max(ranks, 1)` cores of the machine's cores: of its core list, or of all
its cores with `hpc.ALL_CORES`. The cores are booked between one user's runs, across all their apps
and computers. Between people, book the cores outside the app, such as on a booking site.

When the cores aren't free, `start` and `launch` raise `WaitingForCoresError`. The run is sent,
and its state is `waiting_for_cores`, also for another computer and after the app restarts.

**Nothing launches a waiting run by itself.** Call `provider.launch(attempt)` again later, such
as when another of your runs on the machine ends. In a ComposeUI app, the app layer does it when
one of its runs on the machine ends, and every `every` seconds of `RunChecks`, 30 s by default: see
[Start and follow](app.md#start-and-follow).

To show the cores of a machine, or how many are free before a run starts, ask the provider. Each
call is one command on the machine:

```python
# the cores that runs may use, such as 64, with hpc.ALL_CORES read on the machine
provider.cores()
# such as CoreCount(total=64, free=12): it books nothing
count = provider.free_cores()
print(f"{count.free} cores free of {count.total}")
```

The free cores can change as soon as the answer comes: another of your apps can book them. Only
`start` and `launch` book.

A smaller run that fits in the cores free may start before a bigger one that waits. The app
layer launches each machine's waiting runs in the order of its line, and "Start next" moves a
run to its front: see [Start and follow](app.md#start-and-follow). A run behind a waiting one
takes only the cores that were free when the run ahead was refused: cores freed later go to
the run ahead. "Start next" also keeps the cores for its run: no other run of the app takes them
while it waits.

- **On a SLURM cluster, nothing is booked:** the run is submitted at once, and waits in SLURM's
  queue in the state `pending`. `free_cores` returns `None` there.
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
# None when its line couldn't be read: keep the last known state
state = states.get(ref)
if state is not None:
    print(state.execution.value, state.exit_code, state.reason)
```

The execution states of a run on a plain machine:

| State | Meaning |
| --- | --- |
| `waiting_for_cores` | The run is sent, and waits for its cores, or to be launched again after a start that failed, such as on a full disk |
| `submitting` | `run.sh` hasn't written its `pid` yet |
| `running` | The run goes on |
| `completed` | The command ended with the exit code `0` |
| `failed` | The command ended with another code. `reason` says which, such as "The command ended with exit code 3." |
| `timeout` | The run reached its time limit |
| `out_of_memory` | The machine killed the run for its memory limit, in a cgroup of the machine's `memory_cgroup` |
| `canceled` | A cancel reached the run, or came before it started |
| `machine_stopped` | The run's process is gone and no exit code was written, such as after a reboot |
| `unknown` | The remote copy no longer exists (perhaps retrieved from another computer) |

On [a SLURM cluster](providers.md#a-slurm-cluster), these states differ:

| State | Meaning on a cluster |
| --- | --- |
| `waiting_for_cores` | The run is sent, and isn't submitted yet, or SLURM refused it, or its SLURM is too old: `reason` says why |
| `submitting` | SLURM doesn't show the run yet |
| `pending` | The run waits in SLURM's queue. `reason` says why |
| `machine_stopped` | The node of the run stopped |
| `unknown` | The run folder is gone, or neither its files nor SLURM say how the run stands. `reason` says which |

[How the state is read](how-runs-work.md#how-the-state-is-read) gives the files behind each
state. `state.execution.ended` is true for the states that no longer change: `completed`,
`failed`, `canceled`, `timeout`, `out_of_memory` and `machine_stopped`.

A `RunState` holds:

- **`execution`**, the state above, and **`exit_code`** once the run has ended.
- **`reason`**, more on the state, such as why the run failed, or why the last launch of a waiting
  run failed. A ComposeUI app keeps it in the run's record: see
  [Start and follow](app.md#start-and-follow).
- **`cores`**, the cores that the run got, in `taskset` syntax, such as `8-15`. They are `None`
  until its launch.
- **`memory_cap`**, how the run's memory is capped: see
  [Caps on time, memory and cores](#caps-on-time-memory-and-cores).
- **`observed_at`**, the time before the command ran. So an observation that crosses a cancel
  counts as the older one.

To block until a run has ended, call `wait`. It reads the state every `poll` seconds:

```python
state = provider.wait(ref, poll=5, timeout=3600)
```

- **It returns the first state that has ended**, or `unknown` at once: when the run folder is gone,
  or, on a SLURM cluster, when nothing says yet how the run stands. Read `reason`, and call `wait`
  again if the folder is still there.
- **It never launches a run** that waits for its cores: such a run stays `waiting_for_cores`,
  and `wait` goes on until its `timeout`, or for ever without one.
- **After `timeout` seconds, it raises `TimeoutError`.** Its message names the last state seen.
  The run goes on.

In an app, a ComposeUI job that checks the runs of a machine at an interval is better than a
`wait` per run: one `states` command reads them all. `observe` also gives the computer that
holds each run, in the same command. It returns an `ObservedRun` per run, with its `state` and
its `holder`. See [Take a run over](stored-runs.md#take-a-run-over).

**When the read fails,** `states`, `observe` and `wait` raise. A transport error is raised as it
is. `ProviderError` says that the states command itself failed. Neither changes a run's
execution state: the run goes on, and a later read finds it. An app changes the run's
connection state, and tries again later (see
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
- **The command exits with 0 once it has sent the log.** It waits for the log of a run that has just
  started. A run that has not started, such as one that waits for its cores, has no log: the
  command exits with 0 at once and sends nothing. Read the run's state to know whether it has
  ended.
- **The command exits with `hpc.LOG_GONE` (77) when the run folder is gone.** No more log comes:
  read `tail.returncode` once the stream ends.
- **In a ComposeUI app**, give the argv to `Job.run_program`, which streams, cancels and times
  out.

## Report the progress of a solver

A solver can say how far it is, and give the values that it follows, such as a residual. In a
solver in Python:

<!-- not run -->
```python
from composeui_hpc.runner.worker import report_metrics, report_progress

for step in range(1, steps + 1):
    residual = solve_one_step()
    report_progress(step, steps, "Solving")
    report_metrics(step, residual=residual)
```

- **Each report is a line of the run's log,** which starts with `::chpc::`. In an app, the view
  `RunProgress` shows the reports live: see
  [Show the progress of a solver](app-views.md#show-the-progress-of-a-solver).
- **The solver's Python doesn't need ComposeUI HPC.** Copy the file `runner/worker.py` of the
  package beside your solver, such as under the name `composeui_hpc_worker.py`, and import it from
  there. It uses the standard library only, and runs on Python 3.6 or newer.
- **Your app finds this file** with
  `importlib.resources.files("composeui_hpc.runner") / "worker.py"`, also once it is packaged with
  PyInstaller. With Nuitka, add the option
  `--include-package-data=composeui_hpc.runner:worker.py`.
- **A solver in another language prints the line itself,** on its standard output, in one write and
  with its line end:

  ```text
  ::chpc:: {"current": 120, "total": 500, "message": "Solving"}
  ::chpc:: {"step": 120, "residual": 0.00031}
  ```

  `total` and `message` can be left out. A line with a `step` holds metrics, a number each.
- **A report can come after text without a line end,** such as a progress bar: the text goes on
  after it.
- **Without a total,** `report_progress(step)` gives the step reached, and no percentage.
- **With MPI, report from rank 0 only:** `mpiexec` can mix the lines of the ranks.
- **`follow_log` gives these lines as they are.** In a script, `ReportReader` of
  `composeui_hpc.runner.reports` takes them out of the text, and returns the reports.
- **The log keeps these lines.** A solver that reports a million times adds a million lines: report
  each hundredth step instead.
- **In a terminal, nothing is written:** a solver that you start by hand shows its own text only.

## When a run fails

A run that ends `failed`, `timeout`, `out_of_memory` or `machine_stopped` keeps its run folder
and its log on the machine:

1. Read `state.reason`, then the end of the log: [Follow the log](#follow-the-log) sends it
   whole, also after the end.
2. Fix the cause:
   - A run `timeout` needs a longer time limit, and a run `out_of_memory` more memory.
   - A run `failed` with the reason "The command was killed (signal KILL)." may need more time
     or memory: see [Caps on time, memory and cores](#caps-on-time-memory-and-cores).
   - A run `failed` with another reason usually needs its case, its environment or its command
     fixed. The exit code `91` says that an input of `earlier_inputs` couldn't be copied,
     such as from a run that is gone. The exit code `92` says that a setup line of the environment
     ended the run.
   - A run `machine_stopped` lost its processes without an exit code, such as after a reboot of
     the machine.
3. Try the run again: [Try a run again](#try-a-run-again) keeps its input folder and its command,
   and changes its resources. For another case, start a new run.

The results that the run wrote before its end can still be retrieved: see
[Retrieve the results](transfers.md#retrieve-the-results).

## Cancel a run

```python
provider.cancel(ref)
```

`cancel` blocks until the run has ended:

1. It writes `cancel_requested`.
2. It sends `TERM` to `run.sh`, which passes it on to the command. A command that ends on the
   `TERM` ends `canceled`, with its own exit code, such as `143`. One that still ends with `0` is
   `completed`. The command gets one `TERM`, also when you cancel the run again while it saves its
   results.
3. After the provider's `cancel_grace`, 30 s by default, it sends `KILL` to what is left of
   `run.sh`'s session. When `run.sh` wrote no exit code, the cancel writes the files `canceled`,
   `exit_code` (`137`) and `state`, and the run ends `canceled`. A command that had ended
   first keeps its own exit code: the `KILL` only ended what it had left in the background.

`run.sh` can be killed on the machine just as it gets this `TERM`, before it passes it on. So can
`watch.py`, once `run.sh` is gone. The cancel then sends `TERM` again, and the grace counts from
there: the command can still save its results.

When `run.sh` and `watch.py` were both killed, the cancel sometimes can't know whether the command
got a `TERM` already, such as from an earlier cancel. It then waits for the grace first: a command
that is saving its results ends meanwhile. One that goes on then gets `TERM`, and the grace again.

Set the grace with `hpc.PlainProvider(server, transport, cancel_grace=10)`. A cancel can take up to
the provider's `timeout`, plus three times the grace, plus 35 s or a fourth grace if it is longer,
plus 10 s: 165 s with the default values. It needs more than one grace only when `run.sh` or
`watch.py` was killed, or when the command leaves processes in the background: they get their own
`TERM`, and a grace from there.

- **A run that has ended, whose session is gone, or whose folder is gone stays as it is.** A
  cancel at the end of a run leaves its exit code: `0` stays `completed`.
- **A cancel before `run.sh` has written its `pid`** only marks the run. The run is then
  `canceled`. If `run.sh` starts later, it ends before the command starts.
- **Only the computer that holds the run cancels it.** When another computer, or another app on your
  computer, took the run over, `cancel` raises `RunTakenOverError`, and the run goes on. Take it
  over first. A run that no computer holds can be canceled from any computer.
- **Killing the local `ssh` doesn't stop the remote run.** Only `cancel` does.

## Caps on time, memory and cores

The command runs under these caps, when the request sets them:

- **Time.** At `time_limit_s`, the command gets `TERM`, then `KILL` 30 s later. The run is then
  `timeout`, with the exit code `124`, whatever the command's own code. A cancel that comes after
  the limit changes nothing. When a cancel came before the limit, it decides the state: the command
  gets no second `TERM`, but still gets `KILL` 30 s after the limit. With a `cancel_grace` shorter
  than 30 s, a cancel after the limit can kill a command that still saves its results: the run is
  then `canceled`.
- **Memory.** A cgroup of the run's own, under the machine's `memory_cgroup`, or else
  `systemd-run --user --scope`, caps the whole run at `memory_mb`. Where neither works, such
  as on a machine in cgroup v1, the run goes on without a cap. Test connection warns before, and
  `RunState.memory_cap` says after the start: `MemoryCap.cgroup`, `MemoryCap.systemd` or
  `MemoryCap.uncapped`. It is `None` for a run that asked for no cap, and while it isn't known.
- **Cores.** `taskset -c` pins the whole process tree to the run's booked cores. OpenMP threads
  and MPI ranks inherit them, and `OMP_NUM_THREADS` is set to `threads`. A process can still
  change its own affinity: Linux doesn't hold it on the booked cores, nor on `allowed_cores`.

A run killed for memory in a cgroup of its own, under the machine's `memory_cgroup`, is
`out_of_memory`. Under `systemd-run`, the exit code `137` (`KILL`) doesn't tell the memory cap from
another `KILL`: a run with this code is `failed`, with the reason "The command was killed (signal
KILL).", not `out_of_memory`.

[Caps](how-runs-work.md#caps) shows the command line that applies them.

## Errors

The calls that start and follow a run raise these errors. None of them changes a run's
execution state:

| Error | Raised by | Meaning |
| --- | --- | --- |
| `InputsError` | `build_file_list` | An input can't be sent as it is: missing, or a link that leads out of the folder |
| `RequestRefusedError` | `check`, `start` | The machine can't run the request as it is |
| `UnsupportedResourcesError` | `check`, `start` | The request sets a resource that the provider can't apply |
| `ValueError` | `start` | An app's file in `files` would leave `run/` or overwrite the log, before anything runs on the machine |
| `NotEnoughSpaceError` | `start` | The workspace has less free space than the inputs need, also without the inputs that the machine keeps, before the run folder is made |
| `EarlierRunGoneError` | `start` | A run that `earlier_inputs` names is gone from the machine. It is a `RemoteCopyGoneError` |
| `RunFolderExistsError` | `start` | A folder with this run ID exists: draw a new run ID and try again |
| `RunFolderError` | `start` | The run folder couldn't be made, or the machine refuses the attempt: it was canceled or removed, an earlier one goes on, or a later one is there. Or your computer slept for more than a day before the folder was made |
| `InputChangedError` | `start` | An input changed or was removed since the file list was dated: it isn't sent |
| `WaitingForCoresError` | `start`, `launch` | The run is sent, and its cores aren't free: launch it later |
| `BookingError` | `start`, `launch`, `free_cores` | The bookings script failed, such as without `python3` or `flock`, or for a run that has started already |
| `RunTakenOverError` | `cancel` | Another computer holds the run, or another app on your computer took it over (`other_app`): it goes on |
| `ProviderError` | `start`, `launch`, `cores`, `states`, `observe`, `wait`, `cancel`, `results`, `remove`, `stored_runs`, `take_over` | A command of the provider failed on the machine |
| `TransportError` | each call that runs a command | The transport couldn't bring a command to its end |

`RunTakenOverError` is a `ProviderError`: `except hpc.ProviderError` catches it too. `check`,
`new_attempt` and `next_attempt` run nothing on the machine, so they raise no `TransportError`.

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
appends each command and transfer to a log file. Give each run its own `remote.log`, in a
folder of yours, and make the folder first:

```python
attempt = provider.new_attempt(request)  # a new run: the earlier one has started
log = Path("runs") / attempt.run_id / "remote.log"
log.parent.mkdir(parents=True, exist_ok=True)
logged = hpc.PlainProvider(server, hpc.LoggingTransport(hpc.transport_for(server), log))
ref = logged.start(attempt, inputs=inputs)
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
- **An entry is written when its command ends,** with the time of its start. The shell scripts
  that ComposeUI HPC runs on the machine are in it whole. A script sent on the standard input,
  such as the booking script, shows as its size in bytes.
- **An app gets the log of each run from `RunJobs`:** see
  [Keep a log of what the app did](app.md#keep-a-log-of-what-the-app-did).
- **No secrets.** The log never holds the standard input or output of a command: they can hold
  a run's data. It holds no environment values, which no transport command carries.
- **Bounds.** The error output of one command is cut past 4000 characters.
