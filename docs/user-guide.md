# User guide

This guide is for developers who add remote runs to their app or script with ComposeUI HPC. It
covers the runner layer, `composeui_hpc.runner`, which is built today. The runner layer doesn't
need [ComposeUI](https://github.com/ehmoussi/composeui): any Python program can call it, from a
worker thread in an app with a UI. The app layer on ComposeUI is not built yet.

New here? Start with [Getting started](getting-started.md): a first run in one script.

## Do

- [Machines and environments](user-guide/machines.md): describe a machine, save it, share it
  with colleagues.
- [Providers](user-guide/providers.md): what starts the runs on a machine, today without a
  scheduler, later with SLURM.
- [Run and follow](user-guide/runs.md): start a run, read its state, follow its log, cancel it.
- [Send and retrieve](user-guide/transfers.md): choose the inputs, get the results back safely.
- [Stored runs](user-guide/stored-runs.md): list the runs kept on a machine, take one over,
  remove one.
- [Test connection](user-guide/test-connection.md): when a run can't start, check the machine
  step by step.

## Understand

- [Core concepts](user-guide/core-concepts.md): the two layers, the classes of a run, the four
  states, the app's three hooks.
- [How runs work](user-guide/how-runs-work.md): the run folder, `run.sh`, the caps, the core
  bookings, the transports.

The examples use the fake solver of [`examples/solver.py`](../examples/solver.py) as the app's
solver. A machine named `server` stands for a Linux machine that you reach over SSH.

```{toctree}
:hidden:

user-guide/machines
user-guide/providers
user-guide/runs
user-guide/transfers
user-guide/stored-runs
user-guide/test-connection
user-guide/core-concepts
user-guide/how-runs-work
```
