# Architecture

This page shows how the parts of ComposeUI HPC fit together. The design of each part, with its
reasons, is in the [roadmap](../../ROADMAP.md): this page links to its sections as "§N".

## The modules

The runner layer, `composeui_hpc.runner`, is built. The app layer, `composeui_hpc.app`, holds
the run records, the jobs and the views. The command line and WSL are planned.

| Module | Holds |
| --- | --- |
| `runner.model` | The domain model: machines, environments, requests, runs, attempts, states (§6) |
| `runner.serialization` | The one `cattrs` converter, JSON text with a format version |
| `runner.cores` | Core lists in `taskset` syntax: pure functions |
| `runner.machines` | `machines.json`, export and import, a study's choice (§7) |
| `runner.transport` | The `Transport` protocol, `SSHTransport`, `LocalTransport`, the error kinds, `LoggingTransport` (§8) |
| `runner.login` | `open_connection` and `close_connection`: the login of a person who types a password or a code, and the connection that it keeps (§8) |
| `runner.keys` | `install_key`: the user's key, made if there is none, and added to the account of a machine (§8) |
| `runner.providers` | The `Provider` protocol, `provider_for`, which chooses one, `PlainProvider` for plain machines, and `SlurmProvider` for a SLURM cluster; `shared`, the rules that they share (§9) |
| `runner.windows` | The provider of this computer under Windows, and the watcher of its runs (§9) |
| `runner.runfolder` | `run.sh`, `request.json`, the run folder's creation (§10) |
| `runner.transfers` | File lists, free space, safe unpacking, the transfer queue (§11) |
| `runner.inputs` | The big inputs that a machine keeps, so that the next runs don't send them again (§11) |
| `runner.inputs_remote` | The script that keeps them and gives them to a run, run by the machine's `python3` |
| `runner.bookings` | Core bookings under `flock`, the queue of waiting runs (§9) |
| `runner.bookings_remote` | The booking script, run by the machine's `python3` |
| `runner.watch_remote` | `watch.py` of the run folder, run by the machine's `python3`: it runs the command, and ends it at its time limit or by a cancel |
| `runner.worker` | `report_progress` and `report_metrics`, which a solver calls: they write marked lines in the run's log (§19) |
| `runner.reports` | `ReportReader`, which takes these lines out of the log as it comes (§19) |
| `runner.locks` | Locks on files of this computer, which a crash releases: `machines.json`, the claims of the transfers |
| `runner.check` | Test connection and its help (§8) |
| `runner.slurm` | What the provider and Test connection share for a SLURM cluster: the options of `sbatch`, and the command of `slurm_remote` |
| `runner.slurm_remote` | The script that submits, reads and cancels the runs of a cluster, run by the login node's `python3` |
| `runner.hooks` | The app's version probe and checks (§3) |
| `testing` | `fake_ssh` and `fake_slurm`: the fake `ssh` and the fake SLURM of the library's tests and of the apps' (§16) |
| `app.records` | `RunRecords`: the local record of each run, in a `shared` ComposeUI database (§12) |
| `app.checks` | `RunChecks`: how this computer reaches the machines, and the app's service that checks the machines' runs (§13) |
| `app.jobs` | `RunJobs`: the ComposeUI jobs that start the runs, retrieve them, and find them after Open (§13) |
| `app.login` | The job of Test connection: a test, a login, the installation of a key, or a disconnection, and the questions that it asks the user (§8) |
| `app.views` | The views: the runs and their log, the progress of a solver, the details of a run, its attempts, the machines, Test connection, the choice of a machine and its resources, the preview of a request, the inputs that a machine keeps, the transfers (§14) |

## The rules between the parts

- **The runner layer never imports ComposeUI or the app layer** (§4).
  `tests/test_boundaries.py` checks it.
- **`runner.bookings_remote` runs on the machine**, on its `python3`, which can be as old as 3.6.
  It uses the standard library only, no syntax newer than 3.6, and ASCII only. ComposeUI HPC
  sends it on the standard input of a command. The command reads it whole, takes the bookings'
  lock with `flock`, then runs it with `python3 -c`.
- **`runner.watch_remote` runs on the machine too,** under the same limits. Each run folder holds
  its copy, `watch.py`, sent with `run.sh`: a run keeps the version that sent it.
- **`runner.slurm_remote` runs on the login node of a cluster,** under the same limits, with
  `python3 -c`. One command answers for all the runs, so that a check asks SLURM once.
- **`runner.inputs_remote` runs on the machine,** under the same limits, with `python3 -c`.
- **Nothing solver-specific in the library.** A solver enters only through the three hooks: the
  command, the version probe, the extra checks (§3).
- **`PlainProvider` and the checks use the `Transport` protocol**, never a transport class. So the
  same code runs on `ssh` and `local` machines, and on the fake `ssh` of the tests.

## A run, from start to end

![Your program gives a run request to a provider. The provider writes a run folder on the machine through a transport, and starts run.sh detached. Your program later reads the run's state from the folder's files.](../images/how-it-works.svg)

1. **The app makes a request**, and an attempt with a new run ID and a folder in the workspace.
2. **`PlainProvider.start` checks the request** against the machine: its environment, its
   resources, its cores.
3. **It makes the workspace if it is missing** (`mkdir -p`, `umask 077`), **checks the free
   space**, then makes the run folder with one command: `mkdir`, then a tar of `lock`, `holder`,
   `cannot_start`, `request.json`, `run.sh` and the app's files, if any, on the command's standard
   input. The app's files go to `run/`, where the command starts.
4. **The machine copies the big inputs that it kept** (§11). The provider sends the others in one
   tar stream, lets the machine keep the new big ones, and writes `sent` to `state`.
5. **`launch` books the cores** with the booking script, under `flock`. The script writes the
   folder's `cores` file.
6. **The same command starts `run.sh`,** under the same lock. It creates `launched` if it doesn't
   exist, locks it, starts `run.sh` with `setsid nohup`, and waits until `run.sh` writes `pid`. So
   no other run can take the cores between the booking and the start. A `run.sh` that can't write
   `pid`, such as on a full disk, removes `launched` and never starts the command: the run waits to
   be launched again. When `run.sh` ends without its `pid`, such as without `setsid`, the launch
   removes `launched`. In both cases, the launch also removes `cores`, which frees the cores. When
   `run.sh` dies once no launch waits, its lock on `launched` is free: `states` then says that the
   run waits, and its next booking removes both files.
7. **`run.sh` runs the command** under its caps, ends the processes that it left, then writes
   `exit_code` and `ended`.
8. **`states` reads every run folder of a machine in one command**: its files, such as `state`,
   `exit_code`, `command_ended`, `cancel_requested`, `canceled`, `time_limit_reached`,
   `out_of_memory`, `launched`, `cannot_start` and `holder`, and whether `run.sh`'s session goes on.
9. **`list_results` and `PlainProvider.retrieve`** bring the results back through
   `.<run folder>.partial/`. The remote `tar` runs under the run folder's `flock`, once `holder`
   names this computer. Then `retrieved` records the files.

Each step that writes a file of the run folder writes it beside, then moves it. Another process that
reads the folder never sees a half-written file. `cannot_start` is an exception. It is written in
place, which a full disk accepts, so a reader can find a part of the reason until its next read.
`launched` is another on a file system without hard links: it is created empty, then filled.
`cancel_requested`, `term_sending` and `term_sent` are created in place too, and stay empty: only
their existence counts.

## Why these choices

- **The system's OpenSSH, as a process, never an SSH library** (§8). The user's
  `~/.ssh/config`, agent and `ControlMaster` work exactly, and the security code is never our
  own. The fake `ssh` of the tests replaces it on `PATH`.
- **The run folder is the authority, not a local record** (§10). Another computer, or a newer
  version of the app, reads the same files.
- **A detached `run.sh` instead of a service on the machine** (§9). Nothing is installed, and no
  port is open. The run outlives the connection and the app.
- **Four states, kept apart** (§6). A lost connection or a failed transfer never changes a
  run's execution state.
- **JSON for ComposeUI HPC's files, not TOML.** Python has no TOML writer, and `tomllib` needs
  Python 3.11.
- **Python 3.9, like ComposeUI** (§4). The `attrs` classes that `cattrs` reads use
  `Optional[...]`, as `cattrs` can't evaluate `X | None` on 3.9.
- **No unsafe unpacking** (§15). Results are unpacked with `filter="data"` and our own member
  checks. Without `tarfile.data_filter`, the retrieval is refused.
