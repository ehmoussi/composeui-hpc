# composeui-hpc: run an app's computations on other machines

composeui-hpc is a companion library of [ComposeUI](https://github.com/ehmoussi/composeui). A
scientific app often starts a computation that takes hours: a finite element solve, a CFD run,
a training. The companion runs it on another machine, detached from the app. The app follows
the run, can close, and finds the run again later.

The companion runs a computation in these places:

- **A Linux machine over SSH**, with the system's OpenSSH client and your `~/.ssh/config`.
- **This computer**, detached, so that the run outlives the app.
- **WSL**, and later **a cluster's scheduler** such as SLURM: these are planned, not built.

> **Status:** early. The runner layer is built and tested: machines, transports, Test
> connection, runs on a plain machine, sending and retrieving, and core bookings. The app layer
> on ComposeUI (records, jobs and views) and the `composeui-hpc` command are not built yet. The
> API can change in any release.

## What you can do today

- **Describe your machines** in `machines.json`, share them with colleagues without the
  personal settings, and find a study's machine again on another computer. See
  [Machines and environments](user-guide/machines.md).
- **Test a machine** step by step. Each failure comes with what to do, such as the command that
  installs your key. See [Test connection](user-guide/test-connection.md).
- **Start a run detached**, under caps on its time, memory and cores, follow its log, read its
  state, and cancel it. See [Runs](user-guide/runs.md).
- **Send the inputs and retrieve the results** safely: exclusions, free space, member checks,
  and no half-written folder. See [Sending and retrieving](user-guide/transfers.md).
- **Keep one user's runs apart**: two apps never book the same cores of a machine. See
  [Core bookings](user-guide/runs.md#core-bookings).

## Start here

1. Install composeui-hpc: see [Installation](../README.md#installation) in the README.
2. Run the [Quickstart](../README.md#quickstart) of the README: the fake solver of the
   examples, run detached on this computer.
3. Read the [core concepts](user-guide/core-concepts.md): machines, requests, runs, the run
   folder, and the four states.
4. Read the [examples guide](examples-guide.md), and run the same solver over SSH.

## How it works

![The app gives a run request to a provider. The provider writes a run folder on the machine through a transport, and starts run.sh detached. The app later reads the run's state from the folder's files.](images/how-it-works.svg)

- **The runner layer has no UI.** `composeui_hpc.runner` needs only `attrs` and `cattrs`. An
  app's runner, a script or a test uses it without ComposeUI.
- **A transport runs commands and moves files.** `SshTransport` runs the system's `ssh`.
  `LocalTransport` runs a process on this computer.
- **A provider starts, follows and cancels runs** through a transport. `PlainProvider` does it
  on a plain machine: nothing is installed there, no service and no open port.
- **The run folder on the machine is the authority on a run.** `run.sh`, the wrapper of the
  run, writes the files that tell the run's state: `pid`, `state`, `exit_code`. Any computer
  that reads the folder sees the same run.
- **The app plugs in through three hooks:** the command to run, a version probe for each
  environment, and extra checks for Test connection. The library never names a solver.

The [architecture](technical-guide/architecture.md) page explains how the parts fit together.

## Find your way

To use the library:

- The [user guide](user-guide.md) explains the machines, Test connection, runs, and transfers.
- The [examples guide](examples-guide.md) describes the fake solver and how to run it.
- The [API reference](api/index.md) documents each module of `composeui_hpc.runner`.

To work on composeui-hpc:

- The [technical guide](technical-guide.md) explains the architecture, the tests, and the
  checks.
- The [roadmap](../ROADMAP.md) holds the design and the plan.
- The [implementation guide](implementation-guide.md) gives the build order, step by step.

```{toctree}
:hidden:

user-guide
examples-guide
api/index
technical-guide
```
