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

### Start it

Install the development dependencies and the renderers of ComposeUI, then start the app on the
renderer of your choice:

```bash
uv sync --group dev --group screenshots --all-extras
uv run python examples/app.py --backend qt
```

`--backend textual` shows it in the terminal. Without `--backend`, the app serves a web page:
open the address that it prints.

### Run a case

The sidebar holds the case: its folder, and the fake solver's settings.

1. In **Case folder**, choose a folder of your computer. The app sends this folder to the
   machine.
2. Set the solver's **Steps**, **Seconds per step**, **Exit code** and **Memory used (MB)**.
3. Click **Run…**. The app writes the settings into `case.json` in the case folder.
4. Select the machine and its environment, then click **Choose**. The local machine, `local`,
   is your computer: it needs Linux, as a server does.
5. Change the resources if necessary, such as a time limit. Click **Continue**.
6. Read the script that starts the run, then click **Run**.

The run shows on the **Runs** page. Select it to see its details, its log as it comes, and its
files on the machine. The app reads the states of a machine's runs every 5 s. Once the run
ends, its results come back into `results/<run ID>/` of the case folder: `<run ID>.2/` for its
second attempt. Results bigger than the machine's `retrieve_choose_mb` (2048 MB by default) wait
for your choice of their files: click **Retrieve…**.

Save the study (**File > Save**), then close the app while a run goes on. When you open the
study again, the app finds the run: still running, or ended, and retrieves its results.

### Make a run fail, then try it again

The solver's settings play the cases that an app must handle:

- **An exit code other than 0** makes the run `failed`.
- **A time limit shorter than the steps**, in the resources, makes the run `timeout`.
- **More memory used than the memory limit** makes the run `failed`, killed by the machine.
  This needs `systemd-run --user` on the machine (see below).

Select the run, then click **Retry…** in its details. Change its resources, such as no time
limit, then click **Continue**. The run's next attempt starts on the same machine, with the case
folder as it is now.

### Add a server

On the **Machines** page, click **Add…**, then fill in the server's address, its workspace and
its environment. On a new server, the environment's folder doesn't exist yet: Test connection
stops at the environment, and its help gives the command that makes it, such as
`mkdir -p /opt/fake`. Run it on the server, then click **Test connection** again.

The fake solver isn't on the server yet, so Test connection stops at the check
`fake-solver in <environment>`. Its help gives the commands that install the solver from your
computer, such as:

```bash
ssh alice@server 'mkdir -p /opt/fake/bin'
scp examples/solver.py alice@server:/opt/fake/bin/fake-solver
ssh alice@server 'chmod +x /opt/fake/bin/fake-solver'
```

Copy them into a terminal, then click **Test connection** again. The test reads the solver's
version, `fake solver 1.0`, and the app saves it with the machine.

### Its files

The app keeps its files in `composeui-hpc-example/`, in your user data folder:
`~/.local/share/` on Linux. Set `COMPOSEUI_HPC_EXAMPLE_HOME` to use another folder, such as an
empty one to start again. The folder holds:

- `machines.json`, the machines that you added;
- `runs.sqlite`, the run records of your computer, shared by every study;
- `solver/bin/fake-solver`, the fake solver, installed as the app starts: the environment `dev`
  of the local machine;
- `workspace/`, the run folders of the local machine.

The study (`.hpcexample`) holds the views' state and the IDs of its runs.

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
