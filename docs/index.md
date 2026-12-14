# ComposeUI HPC: send long computations to a server, and get the results back later

A scientific app often starts a computation that takes hours: a finite element solve, a CFD
run, a training. ComposeUI HPC runs it on another machine, detached from the app. The app
follows the run, can close, and finds the run again later.

It is made for [ComposeUI](https://github.com/ehmoussi/composeui) apps, but **you don't need
ComposeUI to use it.** Its runner layer depends only on `attrs` and `cattrs`: any Python app,
script or command line can use it. ComposeUI comes in only with the app layer: the run records,
the jobs that start, follow, cancel, retry and retrieve the runs, and the views of the runs and
the machines are built.

ComposeUI HPC runs a computation in these places:

- **A Linux machine over SSH**, with the system's OpenSSH client and your `~/.ssh/config`.
- **Your computer**, detached, so that the run outlives the app.
- **WSL**, and later **a cluster's scheduler** such as SLURM: these are planned, not built.

> **Status:** early. No version is released yet; [the changelog](../CHANGELOG.md) lists the
> changes that users see. The runner layer is built and tested: machines, transports, Test
> connection, runs on a plain machine, sending and retrieving, core bookings, and the stored
> runs of a machine. On ComposeUI, the app layer records the runs, starts them, follows them,
> also after Open, cancels them, tries them again with other resources, and retrieves their
> results. Its views show the runs, their log, details and files, and the machines. The
> reference app, `examples/app.py`, runs a fake solver through all of it. WSL, SLURM and the
> `composeui-hpc` command are planned. The API can change in any release.

## Start here

[Getting started](getting-started.md) installs the library and runs a fake solver on your
computer, then on a server over SSH. It takes about ten minutes.

Then it takes you through [the reference app](getting-started.md#try-the-reference-app): the
same solver in a ComposeUI app.

## What you can do today

- **Start a run detached**, under caps on its time, memory and cores, follow its log, read its
  state, and cancel it. See [Run and follow](user-guide/runs.md).
- **Send the inputs and retrieve the results** safely: exclusions, free space, member checks,
  and no half-written folder. See [Send and retrieve](user-guide/transfers.md).
- **Describe your machines** in `machines.json`, share them with colleagues without the
  personal settings, and find a study's machine again on another computer. See
  [Machines and environments](user-guide/machines.md).
- **Keep one user's runs apart**: two apps never book the same cores of a machine. See
  [Wait for cores](user-guide/runs.md#wait-for-cores).
- **Test a machine** step by step, when a run can't start. Each failure comes with what to do,
  such as the command that installs your key. See [Test connection](user-guide/test-connection.md).

## How it works

![Your program gives a run request to a provider. The provider writes a run folder on the machine through a transport, and starts run.sh detached. Your program later reads the run's state from the folder's files.](images/how-it-works.svg)

Your program gives a run request to a *provider*. Through a *transport*, such as `ssh`, the
provider makes a run folder on the machine and starts the run there, detached. The run folder is
the authority on the run: your program, or another computer, reads the run's state from its
files.
Nothing is installed on the machine, no service and no open port.

The library never names a solver. An app plugs in through three hooks: the command to run, a
version probe for each environment, and extra checks for Test connection. The
[core concepts](user-guide/core-concepts.md) explain these words.

## Find your way

To use the library:

- [Getting started](getting-started.md): install, and a first run.
- The [user guide](user-guide.md): machines, runs, transfers, Test connection, and how runs
  work.
- The [examples guide](examples-guide.md): the reference app, the fake solver, and how to make
  it fail, last or hang.
- The [API reference](api/index.md): each module of `composeui_hpc.runner`.

To work on ComposeUI HPC:

- The [technical guide](technical-guide.md) explains the architecture, the tests, and the
  checks.
- The [roadmap](../ROADMAP.md) holds the design and the plan.
- The [changelog](../CHANGELOG.md) lists the changes that users see.
- The [implementation guide](implementation-guide.md) gives the build order, step by step.

```{toctree}
:hidden:

getting-started
user-guide
examples-guide
api/index
technical-guide
```
