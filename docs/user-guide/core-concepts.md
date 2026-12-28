# Core concepts

This page explains the words that the rest of the guide uses: the two layers, machines,
providers and transports, the classes of a run, the run folder, and the states of a run. To
start a run first, read [Getting started](../getting-started.md).

## Two layers

ComposeUI HPC has two layers:

| Layer | Package | Depends on | Holds |
| --- | --- | --- | --- |
| Runner | `composeui_hpc.runner` | `attrs`, `cattrs`, `typing-extensions` | The domain model, machines, transports, providers, the run folder, transfers, core bookings, Test connection |
| App | `composeui_hpc.app` (`ui` extra, or a renderer's) | ComposeUI | The run records, the ComposeUI jobs that drive the runner, the views |

- **The runner layer never imports [ComposeUI](https://github.com/ehmoussi/composeui).** An
  app's own runner, a script, a command line or a test uses it without a UI.
- **Each call of the runner layer blocks.** Each command that it runs on a machine has a
  timeout. In an app, call it from a worker thread, such as a ComposeUI job, never from the
  main thread.

## Machines, providers and transports

- **A machine** is a computer that runs your computations. Its kind is `Local`, your computer,
  `SSH`, a server that `ssh` reaches, `Slurm`, a cluster whose login node `ssh` reaches, or `WSL`,
  which is planned: no transport reaches it yet.
- **The workspace** is a folder on the machine. Each run gets a folder of its own there, its
  run folder.
- **A provider** starts the runs on one sort of machine, and follows them. There are three:
  `PlainProvider`, for a *plain machine*, a Linux machine without a scheduler, `SlurmProvider`, for
  a SLURM cluster, and the one of your computer under Windows. `provider_for` chooses.
- **A transport** carries the provider's commands and files to the machine: `SSHTransport`
  through `ssh`, or `LocalTransport` on your computer. Your computer under Windows needs none.
- **The computer that holds a run** is the one that started it, or the last one that took it
  over. Only that computer cancels, retrieves or removes the run. Any computer can follow it.

[Providers](providers.md) and [Machines and environments](machines.md) give the details.

## Machines, requests, runs and attempts

The classes of the domain model, such as `hpc.Machine` and `hpc.RunRequest`, are frozen `attrs`
classes: change one with `attrs.evolve`.

| Class | Holds |
| --- | --- |
| `Machine` | A name, a kind, a workspace, a temporary folder (`tmpdir`) and its settings. The kind holds its own fields: the cores that runs may use for `Local`, an address and the cores for `SSH`, an address and SLURM's settings for `Slurm` |
| `Environment` | A solver installation on a machine: its name, its folder, its setup lines, its version |
| `Resources` | Threads, MPI ranks, memory in MB, time limit in seconds, and the cores that the run may use (`allowed_cores`) |
| `Command` | A program and its arguments, as a list, never one shell string |
| `RunRequest` | What to run, where and with what: frozen when the run starts (in an app, at Run) |
| `Run` | A stable run ID, its request, the computer that started it |
| `Attempt` | One start of a run: its number from 1, its effective request, its folder on the machine |
| `RunRef` | Where to find a started run: its machine and its folder |
| `RunState` | One observation of a run's execution: the state, the native state, a reason, the exit code, the time, the cores that the run got, how its memory is capped |

A request names its machine and its environment by name. A retry, such as with more memory,
adds an `Attempt` with the next number, and leaves the earlier attempts as they are. In an app,
the "Run again on…" button of a run's details makes a new run from an old run's request.

`new_run_id` gives a run ID such as `plate-20261128-142501-3f9a2c7e`: the request's label, if
it has one, then the UTC time and random hex. The IDs of one label sort in the order of their
times. Two runs started in the same second almost always get different IDs, and `send` refuses
a run folder that exists already.

## The run folder is the authority

On a Linux machine or a cluster, each attempt has a run folder in the machine's workspace. The run's
wrapper, `run.sh`, writes the files that tell the run's state there, such as `exit_code` and
`state`. The run folder is the authority on the run, not a record in the app. So another computer
can take a run over, and a newer app can follow an older app's runs.
[The run folder](how-runs-work.md#the-run-folder) lists its files.

## Four states, kept apart

A computation can succeed while its results fail to come back. It can run on while the app has
lost its connection. So a run has four states, each with its own values.
[Read the state](runs.md#read-the-state) says what each execution state means:

| State | Enum | Values |
| --- | --- | --- |
| Execution | `ExecutionState` | `waiting_for_cores`, `submitting`, `unknown`, `pending`, `running`, `completed`, `failed`, `canceled`, `timeout`, `out_of_memory`, `machine_stopped` |
| Transfer | `TransferState` | `waiting_to_send`, `sending`, `sent`, `send_canceled`, `waiting_for_choice`, `waiting_to_retrieve`, `retrieving`, `retrieved`, `partly_retrieved`, `failed`, `destination_missing`, `taken_over`, `removed`, `abandoned` |
| Connection | `ConnectionState` | `connected`, `reconnecting`, `lost` |
| Request | no enum: the file `cancel_requested` of the run folder | none, or `cancel_requested` once a cancel was asked |

- **A lost connection never fails a run.** A transport error, such as `ConnectionFailedError`,
  changes the connection state only. The run goes on on the machine.
- **A failed retrieval never fails a computation.** The execution state stays `completed`; the
  transfer state is `failed`.
- **`waiting_for_cores` is ComposeUI HPC's own queue** on a plain machine.
  `pending` is a scheduler's queue.
- **`machine_stopped`:** the run's process is gone and no exit code was written, such as after
  a reboot.
- **`send_canceled`:** the user canceled the run before it was launched. It is no failure, and
  nothing of it started.
- **`taken_over`:** another computer, or another app on your computer, took the run over: it follows
  the run and retrieves it. This app doesn't: it is no failure. Its execution state stays the last
  one read.
- **`abandoned`:** the user stopped following the run, such as one whose machine no longer
  answers. Its execution state stays the last one read, and its folder stays on the machine.
- **The native state stays readable.** `RunState.native` holds what the provider read, such as
  the folder's `state` file, beside the normalized `execution`.

The runner layer gives the execution state (`PlainProvider.states`). In a ComposeUI app,
`RunRecords` keeps the transfer and connection states. Without it, your program keeps them from
the errors that the calls raise.

## The three hooks of an app

The library never names a solver, a solver's file format, or an app's folder layout. An app
plugs in through three hooks:

- **The command** to run, in the request: `hpc.Command("python3", ("../inputs/solver.py",))`
  for the fake solver.
- **A version probe** for an environment: a command whose output is the solver's version.
- **Extra checks** for Test connection, such as "the solver's program exists".

The version probe and the extra checks are the `hpc.CheckHooks` protocol,
with `caps_memory`: whether the app's runs can ask for a memory cap.
See [The app's hooks](test-connection.md#the-apps-hooks).
