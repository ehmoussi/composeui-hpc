# Providers

A *provider* starts, follows and cancels runs on a machine. Each kind of machine has its provider.
They all have the same methods, so the code that starts and follows a run doesn't change from one to
the other.

The example uses `server`, a `Machine` that [Machines and environments](machines.md) describes:

```python
import composeui_hpc as hpc

provider = hpc.provider_for(server)
```

`hpc.provider_for(machine)` chooses the provider from the machine's kind, with the transport that
reaches it, if it needs one. It takes [the settings of the provider](#the-plain-provider) except
`windows`, such as `timeout`, and raises `MachinesError` for a machine that this version can't
reach. To give a transport of your own, such as a `LoggingTransport`, make the provider yourself:
`hpc.PlainProvider(server, transport)`.

| Provider | Machines | Status |
| --- | --- | --- |
| `PlainProvider` | A Linux machine without a scheduler: `local`, `ssh`, and later `wsl` | Built |
| [The one of your computer under Windows](#your-computer-under-windows) | `local`, on Windows | Built |
| A SLURM provider | A cluster whose jobs SLURM schedules | Planned, not built |

## The methods of a provider

Each method blocks until the machine has answered, and each command it runs has a timeout.
`check`, `new_attempt`, `next_attempt` and `script` run nothing on the machine:

| Method | What it does |
| --- | --- |
| `check(request)` | Refuses a request that the machine can't run. Runs nothing on the machine |
| `new_attempt(request)` | Gives the first attempt of a new run: a run ID and a folder |
| `next_attempt(previous, resources)` | Gives the attempt after `previous`, with other resources, in a folder of its own. Runs nothing on the machine |
| `script(attempt)` | Gives the script that `send` writes to start the attempt: `run.sh` on a plain machine, `start.json` on Windows. Runs nothing on the machine |
| `reach(timeout)` | Raises a transport error if the machine doesn't answer |
| `cores()` | Gives the number of the machine's cores that runs may use. A core list is counted without a command |
| `free_cores()` | Gives a `CoreCount`: the cores that runs may use (`total`), and those that none of your runs holds now (`free`). It books nothing |
| `check_earlier(request)` | Checks that the machine can copy the inputs that the request takes from earlier runs, and gives their size in bytes |
| `start(attempt, inputs, progress)` | Calls `send`, then `launch` |
| `send(attempt, inputs, progress)` | Makes the run folder and sends the inputs, without starting the run. A failure removes the run folder, if the machine still answers and nobody took the run over |
| `launch(attempt)` | Starts a run whose inputs are sent. On a plain machine, it books the run's cores first: call it again for a run that waits for them |
| `states(refs)` | Reads the states of many runs in one command |
| `observe(refs)` | Reads the same states, each with the computer that holds the run, and whether another app of yours on it took the run over |
| `wait(ref, poll, timeout)` | Reads the state until the run has ended, and returns it |
| `follow_log(ref, offset)` | Gives the command that streams the run's log until the run ends. It ends with `LOG_GONE` once the run folder no longer exists |
| `stored_runs()` | Lists the run folders of the machine's workspace, with their states |
| `stored_sizes(timeout)` | Reads the disk space that the workspace uses, and that of each of its folders |
| `take_over(ref)` | Makes your computer hold a run that another computer, or another app on yours, started or held |
| `results(ref)` | Lists the files of the run's working folder, with its holder and the files retrieved by each computer |
| `retrieve(ref, files, destination, progress)` | Retrieves the results of a run that your computer holds |
| `copy(ref, files, destination, progress)` | Copies the files of a run that goes on, as they are now. Records no retrieval |
| `remove(ref)` | Removes the run folder of a run that your computer holds and that has ended |
| `remove_failed_send(ref)` | Removes the folder that a failed send left, unless its run was launched or taken over |
| `cancel(ref)` | Stops a run that your computer holds, and returns once it has ended |

The `Provider` protocol declares these methods, and two attributes: `machine`, and `computer`, the
name of your computer in the run folders. Annotate with `hpc.Provider` the code that works with any
provider.

## The plain provider

`PlainProvider` runs on a *plain machine*: a machine without a scheduler, such as your
computer, a workstation or a lab server. On a cluster, a scheduler decides when and where a job
runs; on a plain machine, the run starts at once, as a process of your account.

**How it runs a command.** `start` makes a run folder in the machine's workspace, sends the
inputs there, and starts `run.sh` in it. `run.sh` is a small shell script, written for each
run. It runs the command under its caps, and writes the run's state into files of the folder:
`pid`, `state`, `exit_code`. It starts detached (`setsid nohup`), so it outlives the connection
and your program. Every later call reads these files again: the run folder is the authority on
the run, not your program. [How runs work](how-runs-work.md) shows the folder and the script.

**What the machine needs.** Linux, `sh`, and these tools: `tar`, `taskset`, `timeout`,
`setsid`, `nohup`, `flock`, `tail`, `pgrep`, `pkill` and `python3` (3.6 or newer). To cap a run's
memory, also a cgroup that the administrator gives the account (`memory_cgroup`), or
`systemd-run --user` on a machine in cgroup v2. Nothing is installed there: no service, no daemon,
no open port. [Test connection](test-connection.md) checks each tool.

**What it doesn't do.**

- **It doesn't share a machine between people.** It books cores between your own runs only,
  across your apps and computers (see [Wait for cores](runs.md#wait-for-cores)).
- **It keeps no queue of its own.** A run that waits for its cores starts when your program
  calls `launch` again: nothing starts it while your program is closed.
- **It never retries on its own.** A call that fails raises, and the run goes on as it was.

**Its settings**, all optional keyword arguments:

- **`computer`** names your computer in `request.json` and in the bookings. By default,
  `platform.node()`.
- **`app`** names your app among those of your computer: see [Stored runs](stored-runs.md).
- **`timeout`** bounds each command of the provider, and the wait for `run.sh` to start (30 s by
  default). Some commands can take longer, as they wait for a lock: a launch three times as long,
  and `free_cores`, a takeover, a removal and the record of a retrieval twice. A cancel adds its
  graces: see [Cancel a run](runs.md#cancel-a-run). `stored_sizes` has a timeout of its own.
- **`cancel_grace`** is the time between `TERM` and `KILL` in a cancel (30 s by default).
- **`clock`** gives the time of each observation and of each new run ID. By default, the UTC
  time now. A test gives a fixed time.
- **`windows`** says that your computer runs Windows: by default, whether it does. Then a local
  machine refuses each request in `check`: `run.sh` needs Linux. `provider_for` makes the provider
  that runs there.

## Your computer under Windows

On Windows, `hpc.provider_for(machine)` gives a `local` machine a provider of its own. It has the
methods and the settings above, except `windows`, and the same run folder, states and errors. It
needs nothing installed: no WSL, no service, no administrator.

<!-- not run -->
```python
from pathlib import Path, PurePosixPath

home = PurePosixPath(Path.home().as_posix())  # C:/Users/me
machine = hpc.Machine(
    name="local",
    kind=hpc.Local(),
    workspace=home / "my-app" / "workspace",
    tmpdir=home / "my-app" / "tmp",
    environments=(
        hpc.Environment(
            name="stable",
            path=PurePosixPath("C:/solver/1.0"),
            setup=('call "C:\\solver\\1.0\\env.bat"',),
        ),
    ),
)
provider = hpc.provider_for(machine)
```

**How it runs a command.** `launch` starts a *watcher*: a small program, in your app's own Python,
that goes on without your app. The watcher books the cores, runs the setup lines and the command,
and writes the run's state into the run folder. It keeps the computer from sleeping by itself
meanwhile. Windows holds the command and all that it starts in a *job*: the job keeps them to the
run's cores, and ends with the watcher.

- **A cancel sends Ctrl+Break to the command,** in place of `TERM`, and ends the job after
  `cancel_grace`. A time limit does the same, with 30 s. A Python solver catches Ctrl+Break with
  `signal.signal(signal.SIGBREAK, ...)` to save its results. A solver that ignores it, or that has
  windows only, is ended without a save.
- **What the command leaves in the background** has 5 s to end, then ends with the job. After a
  cancel or a time limit, it has the rest of the grace.
- **A watcher that doesn't answer a cancel** is ended, and the run with it, 15 s after the
  grace. A grace shorter than 30 s counts as 30 s here.
- **`script(attempt)` gives `start.json`,** which says what the watcher runs. The preview of a
  request shows it in place of `run.sh`.
- **A batch file (`.bat`, `.cmd`) can be the command.** `check` then refuses an argument with a
  quote, a `%` or a new line: `cmd.exe` would read it as something else. Write the suffix: without
  it, the run fails at its start instead, with a line in its log.
- **A cancel ends a batch file at once,** before its next line. The solver that it runs still has the
  grace to save. The run shows `canceled`, also when the solver then ends with 0.
- **Your app can close, or be ended.** Some programs, such as a terminal or an editor, end with them
  all that they started. The watcher leaves them. When Windows refuses it, the run starts all the
  same, a warning goes to the log of Python, and the state's `reason` says that the run ends with
  the app.

**What it doesn't do.**

- **It doesn't cap the memory.** The state's `memory_cap` is `uncapped` for a request with a memory
  limit.
- **It uses at most 64 logical processors,** as the first group of Windows holds.
- **A run ends with your Windows session.** When you sign out or restart, the run shows
  `machine_stopped`, or `failed` when Windows ends the command first.
- **A removal needs the folder's files closed.** `remove` raises `ProviderError` with the name of a
  file that another program holds open, and keeps the whole folder.
- **A path of more than 260 characters** needs the setting "Enable Win32 long paths" of Windows.

### From a packaged app

An app packaged in an `.exe` has no `python.exe`: its own `.exe`, started again, is the watcher.
This second start runs the watcher in place of your app's code, so that no second window opens.

- **With PyInstaller, there is nothing to write and no option to give,** for a folder or for one
  file. PyInstaller finds the hook that ComposeUI HPC brings, and runs it before your app's code.
- **With Nuitka, give these two options,** for a folder (`--mode=standalone`) or for one file
  (`--mode=onefile`). Nuitka doesn't find by itself the modules imported by their name, and the two
  scripts that a server runs:

  ```bash
  python -m nuitka --mode=onefile --include-package=composeui_hpc.runner "--include-package-data=composeui_hpc.runner:*_remote.py" app.py
  ```

- **With Nuitka, import `composeui_hpc` at the top of your app's first file,** before it opens a
  window or a file. The watcher takes over at this import: the code above it runs at each start of a
  run too.
- **The solver doesn't get the variables of the package.** A variable that leads to the files of
  your app, such as `TCL_LIBRARY`, is removed from the run's, and so is their folder from `PATH`.
- **A run holds the `.exe`.** Windows doesn't replace a file in use: an update of your app waits for
  the end of the runs on your computer.

## SLURM, later

A provider for SLURM is planned for a later stage, after the first version. It is not built,
and its design can still change ([ROADMAP §9](../../ROADMAP.md#9-providers)). The plan:

- **The scheduler starts and stops the runs.** `sbatch` submits a job, `squeue` and `sacct`
  follow it, and `scancel` cancels it, in place of `run.sh`'s start, its `pid` and `kill`.
- **SLURM's queue replaces the core bookings.** A run waits in the state `pending`, which
  SLURM decides, rather than `waiting_for_cores`.
- **The same transports.** The commands run on the cluster's login node through `SSHTransport`.
- **The same methods.** It is planned as another implementation of the `Provider` protocol, so
  that code written for `PlainProvider` keeps working with it.
- **SLURM's options go in the machine's settings:** the partition, the account, the QoS, the
  constraint.

Other schedulers may come later through optional providers, such as PSI/J.
