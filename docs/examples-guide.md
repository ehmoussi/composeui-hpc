# Examples guide

The examples are not in the package: run them from a clone of the repository. Today the
examples hold one script, the fake solver. It is the reference workload of the documentation
and of the tests. The example app on ComposeUI comes with the app layer.

## The fake solver

[`examples/solver.py`](../examples/solver.py) plays a solver. It uses the standard library
only, as a solver on a machine has nothing else. It:

- writes a first log line with its threads (`OMP_NUM_THREADS`) and the cores it may run on;
- holds the memory that it is given, filled;
- writes a log line per step, with a residual;
- writes `result.json` in its working folder;
- exits with the code that it is given.

| Option | Effect | Default |
| --- | --- | --- |
| `case` | A JSON file of settings, in place of the options: `steps`, `step_time`, `exit_code`, `memory_mb` | none |
| `--steps N` | The number of steps | `3` |
| `--step-time S` | The seconds per step | `0` |
| `--exit-code N` | The code to exit with | `0` |
| `--memory MB` | The memory to hold until the end, in MB | `0` |
| `--wait-for FILE` | Wait until this file exists, then end: a run held running | none |
| `--ignore-term` | Ignore `TERM`, as a hung run does | off |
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
| A run past its memory cap | `--memory 512`, with `Resources(memory_mb=64)` | `failed`, "The command was killed (signal KILL).", exit code 137 |
| A run held running | `--wait-for release` | `running` until `run/release` exists |
| A hung run that a cancel kills | `--wait-for release --ignore-term` | `canceled`, after `cancel_grace` |

The memory cap needs `systemd-run --user` on the machine. Without it, the run isn't capped, and
the solver holds its memory until it ends: `completed`.
