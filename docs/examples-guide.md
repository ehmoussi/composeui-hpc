# Examples guide

The examples are not in the package: run them from a clone of the repository. They hold two
scripts:

- [`examples/app.py`](../examples/app.py), the reference app: a ComposeUI app that runs the fake
  solver on your computer or on a server over SSH, with every view of the app layer.
- [`examples/solver.py`](../examples/solver.py), the fake solver: the reference workload of the
  app, the documentation and the tests.

## The reference app

The reference app shows what an app on ComposeUI HPC does, from the case to its results. Its
code is the wiring that [In a ComposeUI app](user-guide/app.md) describes, in one file: start
from it for your own app.

[Try the reference app](getting-started.md#try-the-reference-app) starts it, then takes you
through a run, its log, its results, a retry, and a server, step by step.

### Its files

The app keeps its files in `composeui-hpc-example/`, in your user data folder:
`~/.local/share/` on Linux. On Windows, it is in your home folder: a Python of the Microsoft Store
writes into a copy of `AppData` of its own. Set `COMPOSEUI_HPC_EXAMPLE_HOME` to use another folder,
such as an empty one to start again. The folder holds:

- `machines.json`, the machines that you added;
- `runs.sqlite`, the run records of your computer, shared by every study;
- `solver/bin/composeui_hpc_worker.py`, the module that the fake solver reports its progress with;
- `solver/bin/fake-solver`, the fake solver, installed as the app starts: the environment `dev`
  of the local machine. On Windows, it is `fake-solver.py`, and `fake-solver.bat` starts it;
- `workspace/`, the run folders of the local machine.

The study (`.hpcexample`) holds the views' state and the IDs of its runs.

## The fake solver

[`examples/solver.py`](../examples/solver.py) plays a solver. It uses the standard library
only, as a solver on a machine has nothing else. It:

- writes a first log line with its threads (`OMP_NUM_THREADS`) and the cores it may run on;
- holds the memory that it is given, filled;
- writes a log line per step, with a residual;
- with `--report`, reports its progress and its residual, which the app shows in the **Progress**
  tab;
- writes `result.json` in its working folder;
- exits with the code that it is given.

| Option | Effect | Default |
| --- | --- | --- |
| `case` | A JSON file of settings, in place of the options: `steps`, `step_time`, `exit_code`, `memory_mb`, `report` | none |
| `--steps N` | The number of steps | `3` |
| `--step-time S` | The seconds per step | `0` |
| `--exit-code N` | The code to exit with | `0` |
| `--memory MB` | The memory to hold until the end, in MB | `0` |
| `--wait-for FILE` | Wait until this file exists, then end: a run held running | none |
| `--ignore-term` | Ignore `TERM`, as a hung run does | off |
| `--report` | Report the progress and the residual, with `composeui_hpc_worker.py` beside the solver | off |
| `--version` | Print `fake solver 1.0`, for a version probe | |

Its log, for `--steps 3` and two threads:

```text
fake solver · 2 threads · 3 steps · cores 4,5
step 1/3 · residual 1.0e-01
step 2/3 · residual 1.0e-02
step 3/3 · residual 1.0e-03
done, exit code 0
```

## Run it

[Getting started](getting-started.md) runs the fake solver detached on your computer, then on a
server over SSH. The solver is sent as an input, so the command is
`python3 ../inputs/solver.py`.

## Make a run fail, last, or hang

The solver's options play the cases that an app must handle:

| Case | Command | What the provider reads |
| --- | --- | --- |
| A run that fails | `--exit-code 3` | `failed`, "The command ended with exit code 3." |
| A run that lasts | `--steps 100 --step-time 1` | `running`, then `completed` |
| A run past its time limit | `--steps 100 --step-time 1`, with `Resources(time_limit_s=5)` | `timeout` |
| A run past its memory cap, in the machine's `memory_cgroup` | `--memory 512`, with `Resources(memory_mb=64)` | `out_of_memory`, "The run went past its memory limit." |
| A run past its memory cap, under `systemd-run --user` | `--memory 512`, with `Resources(memory_mb=64)` | `failed`, "The command was killed (signal KILL).", exit code 137 |
| A run held running | `--wait-for release` | `running` until `run/release` exists |
| A hung run that a cancel kills | `--wait-for release --ignore-term` | `canceled`, after `cancel_grace` |

The memory cap needs a cgroup under the machine's `memory_cgroup`, or `systemd-run --user`
on a machine in cgroup v2. Without either, the run isn't capped (`memory_cap` is `uncapped`), and
the solver holds its memory until it ends: `completed`.
