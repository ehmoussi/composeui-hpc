# Core concepts

This page explains the words of the library: the layers, the domain model, the run folder, and
the states of a run. The other pages of the guide use them.

## Two layers

The companion has two layers:

| Layer | Package | Depends on | Holds |
| --- | --- | --- | --- |
| Runner | `composeui_hpc.runner` | `attrs`, `cattrs` | The domain model, machines, transports, providers, the run folder, transfers, core bookings, Test connection |
| App | `composeui_hpc.app` (`ui` extra) | ComposeUI | The run records, the ComposeUI jobs that drive the runner, the views (planned) |

- **The runner layer never imports ComposeUI.** An app's own runner, a script, a command line or
  a test uses it without a UI.
- **Each call of the runner layer blocks.** Each command that it runs on a machine has a
  timeout. In an app, call it from a worker thread, such as a ComposeUI job, never from the
  main thread.

## Machines, requests, runs and attempts

The domain model is in `composeui_hpc.runner.model`. Its classes are frozen `attrs` classes:
change one with `attrs.evolve`.

| Class | Holds |
| --- | --- |
| `Machine` | A name, a kind (`local`, `ssh` or `wsl`), an address, a workspace, a core list and its settings |
| `Environment` | A solver installation on a machine: its name, its folder, its setup lines, its version |
| `Resources` | Threads, MPI ranks, memory in MB, time limit in seconds |
| `Command` | A program and its arguments, as a list, never one shell string |
| `RunRequest` | What to run, where and with what: frozen when the user clicks Run |
| `Run` | A stable run ID, its request, the computer that started it |
| `Attempt` | One start of a run: its number from 1, its effective request, its folder on the machine |
| `RunRef` | Where to find a started run: its machine and its folder |
| `RunState` | One observation of a run's execution: the state, the native state, a reason, the exit code, the time |

A request names its machine and its environment by name. A retry, such as with more memory,
adds an `Attempt` with the next number, and leaves the earlier attempts as they are. "Run again
on…" makes a new run from an old run's request.

`new_run_id` gives a run ID such as `20261128-142501-3f9a2c7e`: the UTC time, then random hex.
The IDs sort in the order of their times, and two runs started in the same second get different
IDs.

## The run folder is the authority

On a plain machine, each attempt has a run folder in the machine's workspace. The run folder is
the authority on the run, not a record in the app. So another computer can take a run over, and
a newer app can follow an older app's runs.

```text
<workspace>/<run-id>/
  inputs/           the copy of the input folder
  external/         inputs from outside the input folder, if any
  run/              the command's working folder, and its log run/log
  run.sh            the wrapper that runs the command under its caps
  request.json      the attempt, the computer that started it, a format version
  cores             the run's booked cores, on a machine with a core list
  launched          written once, when run.sh starts: a run never starts twice
  boot_id           the machine's boot when run.sh started, written before pid
  pid               run.sh's process, the leader of the run's session
  cancel_requested  written by a cancel, or by run.sh when it gets TERM
  canceled          the cancel reached the run before its command ended
  exit_code         written when the command ends
  state             sent, running or ended
```

- **The folder is private.** It is made with `umask 077`: only the account can read it.
- **Each file is written beside, then moved.** A reader never finds an empty `pid` or
  `exit_code`.
- **Format versions.** `request.json` carries a format version. A newer version of the
  companion reads the folders of an older one. An older version refuses a newer folder's
  `request.json` with `NewerFormatError`, and leaves the folder alone.

## Four states, kept apart

A computation can succeed while its results fail to come back. It can run on while the app has
lost its connection. So a run has four states, each with its own values:

| State | Enum | Values |
| --- | --- | --- |
| Execution | `ExecutionState` | `waiting_for_cores`, `submitting`, `unknown`, `pending`, `running`, `completed`, `failed`, `canceled`, `timeout`, `out_of_memory`, `machine_stopped` |
| Transfer | `TransferState` | `waiting_to_send`, `sending`, `sent`, `waiting_to_retrieve`, `retrieving`, `retrieved`, `partly_retrieved`, `failed`, `destination_missing` |
| Connection | `ConnectionState` | `connected`, `reconnecting`, `lost` |
| Request | none yet | none, `cancel_requested` |

- **A lost connection never fails a run.** A transport error, such as `ConnectionFailedError`,
  changes the connection state only. The run goes on on the machine.
- **A failed retrieval never fails a computation.** The execution state stays `completed`; the
  transfer state is `failed`.
- **`waiting_for_cores` is the companion's own queue** on a plain machine.
  `pending` is a scheduler's queue.
- **`machine_stopped`:** the run's process is gone and no exit code was written, such as after
  a reboot.
- **The native state stays readable.** `RunState.native` holds what the provider read, such as
  the folder's `state` file, beside the normalized `execution`.

The library gives the execution state today (`PlainProvider.states`). The transfer and
connection states are for the app to keep, from the errors that the calls raise.

## The three hooks of an app

The library never names a solver, a solver's file format, or an app's folder layout. An app
plugs in through three hooks:

- **The command** to run, in the request: `Command("python3", ("../inputs/solver.py",))` for
  the fake solver.
- **A version probe** for an environment: a command whose output is the solver's version.
- **Extra checks** for Test connection, such as "the solver's program exists".

The version probe and the extra checks are the `CheckHooks` protocol of
`composeui_hpc.runner.hooks`. See [The app's hooks](test-connection.md#the-apps-hooks).
