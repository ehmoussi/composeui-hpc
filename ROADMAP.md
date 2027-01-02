# ComposeUI HPC

**Status:** the runner layer and the app layer are built (steps 1 to 22 of
`docs/implementation-guide.md`). The command line and WSL are planned.
**Date:** 2026-11-28 (fourth version).
**Package:** `composeui-hpc`, import `composeui_hpc`. The name and the "companion" status are
the ComposeUI maintainer's decision.

> Run a computation on another machine from a ComposeUI app, follow it, close the app, and find
> it again when the study opens: on a Linux machine over SSH, on a SLURM cluster, on this computer,
> and later in WSL.

**History of this plan:**

1. A first draft, written without ComposeUI's source, designed again what ComposeUI already has.
2. The second version drew the frontier with ComposeUI and planned SLURM first.
3. This version follows the first real user: Code_Aster Studio's plan "Running studies on other
   machines over SSH" (`research/ssh-runner-plan.md` in that repository). That plan needs plain
   Linux machines, WSL and detached local runs first, and puts schedulers later. Most of what it
   builds is not specific to code_aster: it is this companion's generic layer.
4. This version makes the companion a library of its own, built in its own repository. Code_Aster
   Studio is one use case among others: it no longer builds the code first for the companion to
   extract later. The companion's own example app drives the API (section 20), and Python 3.9 is
   supported, like ComposeUI (section 4).

## Contents

1. [Goal and scope](#1-goal-and-scope)
2. [The frontier with ComposeUI](#2-the-frontier-with-composeui)
3. [The frontier with the apps](#3-the-frontier-with-the-apps)
4. [Two layers](#4-two-layers)
5. [What the companion uses from ComposeUI](#5-what-the-companion-uses-from-composeui)
6. [Domain model](#6-domain-model)
7. [Machines and environments](#7-machines-and-environments)
8. [Transports](#8-transports)
9. [Providers](#9-providers)
10. [The run folder](#10-the-run-folder)
11. [Sending and retrieving](#11-sending-and-retrieving)
12. [Where the runs are recorded](#12-where-the-runs-are-recorded)
13. [The life of a run](#13-the-life-of-a-run)
14. [Views](#14-views)
15. [Security](#15-security)
16. [Tests](#16-tests)
17. [Packaging](#17-packaging)
18. [First version](#18-first-version)
19. [Later stages](#19-later-stages)
20. [Order of the work](#20-order-of-the-work)
21. [Open questions](#21-open-questions)
22. [References](#22-references)

## 1. Goal and scope

A scientific app built with ComposeUI often starts a computation that takes hours: a finite
element solve, a CFD run, a training. Today `Job.run_program` runs it on this computer, and the
computation ends with the app. The companion runs it elsewhere, detached from the app, and finds
it again.

| In scope | Out of scope |
| --- | --- |
| A computation on a Linux machine over SSH, in WSL, or detached on this computer | Installing the solver on a machine: its administrator's job |
| Sending its inputs, following it, cancelling it, retrieving its outputs | A scheduler or a workflow engine of our own |
| Caps on time, memory and cores, and core bookings between one user's apps | Booking cores between people (a booking site does it) |
| Finding the runs again after a restart, and from another computer | Replacing MPI or a scientific library |
| SLURM, and later other schedulers, behind the same interface | Multi-user web deployment with per-person accounts (needs a login) |
| Views: machines, test connection, run table, transfers, stored runs | Widgets that ComposeUI should own (see section 2) |

The first target is one user, on Qt first, then the web with one service account.

## 2. The frontier with ComposeUI

**The rule:** if an app with no remote machine needs it, it belongs in ComposeUI. What knows a
machine, a transport, a scheduler or a run folder belongs in the companion.

### What ComposeUI adds (in its `ROADMAP.md`)

| ComposeUI item | Horizon | What the companion does with it |
| --- | --- | --- |
| Repeating jobs | Landed | Checks machines and schedulers every N seconds, with a backoff; the service starts them as the app starts |
| Services of the app | Landed | One checker per machine for the whole app, shared by its sessions: the service of `RunChecks` |
| Following a log file | Next | Local logs; remote logs use the transport's stream (section 8) |
| Points added to a series | Next | Sends only the new points of a solver's curves: until then, each drawing sends the whole chart (section 19) |
| A folder browser | Next | Shows a run's output folder, with download |
| Programs that outlive the app | To research | Maybe not needed: the companion's local transport detaches runs (section 9) |
| Catalogs of a library | Next | Ships the translations of its views' text, which the app's catalogs can override |

### What the companion asks ComposeUI for

These are generic too, so they are ComposeUI's, not the companion's. Code_Aster Studio raised them
first, as requests #33 to #38 of its `composeui-requests.md`, except the last one, which the
companion's own locks need:

| Need | Used by the companion for |
| --- | --- |
| A system notification, on the desktop and in the browser | A run ended, or needs the user |
| Copy a text to the clipboard: a button that copies a given text | The commands of Test connection's help, "Copy diagnostic" |
| A text field that can be selected but not edited | The commands of Test connection's help, until the copy button comes |
| Ask before the window closes, on the app's condition | Runs going or waiting |
| Know when a list opens | Checking the machines when the selector opens |
| An item shown but not selectable, with its reason | A machine that doesn't answer |
| A step-by-step dialog | "Add a machine" (ComposeUI's "A wizard" item). Until it comes, one form dialog adds, edits and imports a machine |
| Emit a table's `changed` later than its commit, in every session | A run's state written under a lock: `changed` must come once the lock is free, or a click can freeze the page. Until ComposeUI offers it, `changed_after` inserts a row and deletes it, once the lock is free, to emit `changed` |

A task that waits without holding a thread, and tasks restarted on reopen, are ComposeUI's
"Repeating jobs": a `Task` with `every`, `backoff` and `max_wait`. The companion's checking job
per machine is one. It runs in a "Service of the app", once for the whole app: the app passes
`RunChecks.service` to `run(services=[...])`, and each session's `RunJobs` gets the same
`RunChecks`. The sessions still retrieve the runs that ended, each in its own jobs.

## 3. The frontier with the apps

**The rule:** what any app that runs a solver elsewhere needs goes in the companion. What knows
one solver stays in the app. The companion never names a solver, a solver's file format or an
app's folder layout.

| Goes in the companion | Stays in the app | Example: Code_Aster Studio |
| --- | --- | --- |
| `Transport`: OpenSSH, WSL and local, error kinds and their help | The solver's command and its options | `run_aster`, `--wrkdir` |
| A detached run: wrapper script, `pid`, `exit_code`, `state`; where each input lands on the machine | The solver's input files, written with those paths | The export file |
| Following a remote log from byte N, reconnecting | Checks of the inputs' content | The `.comm` absolute-path warning |
| Caps: the time limit, `systemd-run`, `taskset`, the MPI binding variables | The solver versions the app was tested with, and how to read one | `TESTED_VERSIONS` |
| Core bookings under `flock` on the machine | Installing the solver | `install-solvers.sh` |
| Sending and retrieving: exclusions, sizes, space, queue per machine, checks, `.partial` | Where results go, and what is done with them | `aster_runs/<run-id>/`, rewriting `result.json` |
| The big inputs that a machine keeps, by their content | The app's exclusion patterns | The study's profile |
| Machines and environments, export and import, Test connection's generic checks | The solver's checks (a hook of Test connection) | `run_aster` and `mpiexec` |
| The remote run's files with a format version, stored runs, takeover | The app's history and results views | The history, the results view |
| `remote.log` | What a diagnostic adds about the app | The request and the app's version |
| The fake `ssh` and `wsl.exe`, the `sshd` test image, a fake solver for its own tests | A fake of its own solver; the fake `ssh`, from `composeui_hpc.testing` | The fake `run_aster` |

An app plugs into the companion through three hooks:

- **The command** to run, with its environment and its files: `python3 solver.py case.json` in
  the companion's example, `run_aster study.export` in Code_Aster Studio. The app's files of
  each attempt, such as Code_Aster Studio's `study.export` with the paths of the inputs on the
  machine, are written into the run's working folder before the launch (section 11).
- **A version probe** for an environment: a command whose output is the solver's version.
- **Extra checks** for Test connection, such as "the solver's program exists".

**Use cases check the API.** Each use case's needs are written down as a short sketch: Code_Aster
Studio, a plain Python script, and later a solver of another kind, such as an OpenFOAM case. A
public API comes in when the example app needs it, or when it serves more than one use case.

## 4. Two layers

An app's own runner, such as Code_Aster Studio's `aster_runner`, never imports the app's UI,
and a command line or a test must run without a UI. So the companion has two layers:

| Layer | Package | Depends on | Holds |
| --- | --- | --- | --- |
| Runner | `composeui_hpc.runner` | `attrs`, `cattrs`, `typing-extensions` | Domain model, machines, transports, providers, the run folder, transfers, bookings, the worker side |
| App | `composeui_hpc.app` (`ui` extra, or a renderer's) | ComposeUI | The run records in a `SqliteDatabase`, the jobs that drive the runner, the views |

- The runner layer imports nothing from the app layer, and nothing from ComposeUI. A test checks
  it.
- An app's runner, a script or a command line uses the runner layer alone.
- The worker module (section 19) is the exception: it imports only the standard library, because
  it runs on compute nodes, inside the solver's own Python.
- JSON for the files the app writes, not TOML: Python has no TOML writer, and `tomllib` needs
  Python 3.11.
- **Python 3.9 and later**, every version that ComposeUI supports. CI runs the oldest and the
  newest. The `attrs` classes that `cattrs` reads use `Optional[...]`, not `X | None`, which
  `cattrs` can't evaluate on 3.9.

## 5. What the companion uses from ComposeUI

The app layer uses these as they are:

| Need | ComposeUI today |
| --- | --- |
| Blocking calls without freezing the UI | `Jobs.start`, `Task` (one run at a time), `JobSlots` |
| Results on the main thread | A job's `finished`, `Job.report_progress`, `Job.call_on_main_thread` |
| A command's output streamed | `Job.run_program`: the transport's `ssh` or `wsl.exe` process, followed like a local one |
| Versioned storage | `SqliteDatabase` with `schema_version` and `migrations` |
| Storage for every session | `shared(...)` database of a `DatabaseModel`, with a `location` |
| Storage in the study | `per_session(...)` database, saved and opened with the study |
| Views that follow the stored runs | The `changed` signals of database writes, `SqliteSource`, `SourceTableView` |
| Restart after New and Open | `MainView.loaded`, after `Model.loaded` |
| Stop on study switch and close | `Jobs` cancels running jobs on New, Open and closing the app |
| No double submission | A `Task` runs once at a time; `start_latest` for refreshes |
| Logs, state, progress | `ConsoleView` (`max_lines`), `LogView`, `MetricView`, `ProgressBarView`, `ChartView` |
| Forms and dialogs | Form rows, `FormView`, `FormDialogView`, `ContentDialogView`, `OkCancelDialogView`, `DialogView`, `PasswordInputView` |
| Lists to choose files | `CheckListView`, `SourceTableView`, `FolderPathInputView` |
| Downloads on the web | `DownloadView` |
| In-app messages | `MainView.notify` |

ComposeUI is pre-alpha: these names can change in any release before 1.0. The companion pins a
range of ComposeUI versions, and its CI runs against the lowest and the latest of the range.

## 6. Domain model

Frozen `attrs` classes in the runner layer, serialized with `cattrs`, with no ComposeUI import.

| Class | Holds |
| --- | --- |
| `Machine` | Name, kind, workspace, settings (section 7). The kind is a class per kind (`Local`, `SSH`, `WSL`, `Slurm`) with only its own fields, such as the address |
| `Environment` | Name, path, setup lines, the version read by the app's probe |
| `Resources` | Cores (threads × ranks) and the machine's cores that the run may use, memory, time. On a cluster, nodes and GPUs are options of the machine |
| `Command` | The program and its arguments as a list, never one shell string |
| `RunRequest` | Machine, environment, command, resources, inputs, exclusions, parameters, a label for the run's ID: frozen at Run |
| `Run` | A stable ID, its request, the computer that started it |
| `Attempt` | One start of a run: its number, its effective request, its remote folder, its provenance |
| `RunRef` | Machine and remote folder. On a scheduler too: the job is found by its name (section 9) |
| `RunState` | One observation of the execution state by a provider: the normalized state, the native state, reason, exit code and observation time. The transfer, connection and request states stay apart |

A "Run again on…" makes a new run from an old run's request, on another machine or environment,
with other resources if the user changes them.
A retry with more memory adds an `Attempt`. Neither changes the first run.

A `Resources` field that a provider ignores is refused when the request is checked, not dropped.

**A run's ID** is the request's label, if the app gives one, then the UTC time and a random
part: `beam-20261213-142501-3f9a2c7e`. The label lets a person find a study's runs in a
workspace. The time sorts the runs of one label, and the random part keeps two runs of one
second apart. The label holds letters, digits, `_`, `.` and `-`, from a letter or a digit, at
most 32 of them: a leading `-` reads as an option, and a leading `.` hides the folder. Its
part before the first `.` can't be a name that Windows keeps for a device, such as `con` in
`con.study`: Windows refuses a folder named `con.study-…`, where the results come back. The app gives a label, never a whole ID: an ID is a folder's
name and a systemd unit's name, and must stay unique. The run records order runs by the time
this computer recorded them, not by ID: a run taken over comes after those made before. A request with a label is written in `request.json`'s format 2; one
without, in format 1, which an older version reads.

### Workloads

| Workload | Purpose | When |
| --- | --- | --- |
| `Command` | A program and its arguments | First version |
| `Script` | An existing Python or shell script | Early |
| `BatchScript` | An existing, trusted `sbatch` script, sent as it is | Later |
| `PythonCall` | An importable Python function, run through Submitit, not a protocol of our own | Later |
| `MPICommand` | A program started by `mpiexec`, `srun` or `mpirun`, with the ranks of the resources | Later |
| `Container` | A program in an Apptainer image, with its bind mounts | Later |

### States, kept apart

A computation can succeed while fetching its results fails. It can run on while the app has
lost its connection. So a run has four states, each with its own values:

| State | Values |
| --- | --- |
| Execution | `waiting_for_cores`, `submitting`, `unknown`, `pending`, `running`, `completed`, `failed`, `canceled`, `timeout`, `out_of_memory`, `machine_stopped` |
| Transfer | `waiting_to_send`, `sending`, `sent`, `send_canceled`, `waiting_for_choice`, `waiting_to_retrieve`, `retrieving`, `retrieved`, `partly_retrieved`, `failed`, `destination_missing`, `taken_over`, `removed`, `abandoned` |
| Connection | `connected`, `reconnecting`, `lost` |
| Request | none, `cancel_requested` |

The request state is the file `cancel_requested` of the run folder, which a cancel writes on the
machine. `RunRecords` doesn't record it yet.

- The native state, its reason, the exit code and the time of the observation stay readable
  beside the normalized execution state.
- A view shows "completed, results not retrieved" or "running, last seen 10 min ago", never one
  merged state.
- `pending` is a scheduler's queue. `waiting_for_cores` is the companion's own queue on a plain
  machine (section 9).
- `machine_stopped`: the process is gone and no exit code was written, such as after a reboot.
- `taken_over`: another computer, or another app of this one, took the run over (section 10). It
  follows the run and retrieves the results; this computer doesn't, and it is no failure. The
  execution state stays the last one read here, such as `running`, and the run no longer holds its
  machine here.
- `removed`: the user removed the run folder from the machine, from the Machines screen or the
  run's files. Nothing is left to retrieve or to check: the run no longer holds its machine, also
  when its last execution state read here still says that it goes on.
- A run folder removed after its retrieval (section 11) leaves the transfer `retrieved`: the
  results are here, which is what an app asks. The record notes the removal apart.
- `abandoned`: the user stopped following the run, such as one whose machine no longer answers.
  Its execution state stays the last one read, never `failed`: nobody knows how the run ended.
  Nothing is done on the machine, where its folder stays. The run no longer holds its machine,
  which the user can then remove or change. "Follow again" reads the folder once the machine
  answers: the run is followed to its end, or `taken_over` if another computer or app holds it now.
- Schedulers also suspend and preempt jobs: a suspended run stays `running`, and a preempted one is
  `failed`. The native state is kept.
- Each transfer shows its bytes: "Sending: 120 / 450 MB".

### Provenance

Each attempt records what is needed to understand its result later:

- The effective request, and the machine's settings without personal or secret values, so that a
  later edit of the machine doesn't rewrite the history.
- The effective environment: setup lines, Python environment, variables (secret values left out
  or masked), the version read by the probe.
- The cores, the caps applied, and those that couldn't be (memory where no cap works).
- The code's revision and a container's digest, when they can be read.

A recorded environment helps to reproduce a result. It doesn't guarantee it.

## 7. Machines and environments

A machine, in JSON:

```json
{
  "name": "server",
  "kind": "ssh",
  "address": "user@server.example.org",
  "workspace": "/scratch/user/my-app",
  "tmpdir": "/tmp",
  "cores": "0-15",
  "compress": true,
  "send_confirm_mb": 2048,
  "retrieve_choose_mb": 2048,
  "remove_after_retrieval": true,
  "workspace_warn_gb": 100,
  "keep_inputs_gb": 20,
  "memory_cgroup": "/sys/fs/cgroup/runs",
  "environments": [
    {"name": "stable", "path": "/opt/solver/18.1.0", "setup": []},
    {"name": "dev", "path": "/home/user/venvs/solver-dev", "setup": ["module load openmpi/4.1"]}
  ]
}
```

- `kind` is `local`, `ssh`, `slurm` or `wsl`. `local` is always there: the app gives it, with the
  environments that it finds. The file keeps only what the user changed of it, under a key of
  its own (see "The local machine's settings" below). In Python, each kind is a class
  that holds the fields of that kind (`hpc.SSH(address, cores)`), so a machine without the
  fields of its kind can't be written. In the file, these fields sit beside the others.
- `workspace`, `tmpdir` and `memory_cgroup` are full paths, from `/`. The local machine's
  folders may start with a drive instead, on Windows. A machine with a relative one is refused
  when it is saved or loaded.
- `address` is, for an `ssh` machine, anything `ssh` accepts, so a `Host` alias of
  `~/.ssh/config` works, with its `ProxyJump`, port and key.
- `cores` is a list in `taskset` syntax (`0-15`, `0-7,32-39`), or `all` (`hpc.ALL_CORES`): the
  cores that the account's processes may use on the machine, read at each booking. Required for
  a remote machine. A local machine has `all` by default.
- `memory_cgroup`, optional, is a cgroup v2 folder that the machine's administrator gave the
  account: each run with a memory limit is capped in a cgroup of its own there (section 9).
  A file with one is in format 4, and an export with one in format 2: an older version leaves
  them alone, as a newer version's. Without one, the file and the export keep their format. An
  export keeps it: it is the administrator's, the same for each account.
- A cluster has the options of its runs in place of `cores`: `partition`, `account`, `qos`,
  `constraint` and `options`. A file with one is in format 5, and its export in format 3.
- `keep_inputs_gb`, 10 by default, limits the inputs that an SSH machine or a cluster keeps for the
  next runs (section 11). 0 keeps none. A file with another limit than the default is in format 6,
  and its export in format 4.
- An environment's `setup` lines run before anything else in it: `module load …`, `source …`.
- The app's version probe reads each environment's version when the machine is tested. Versions
  are saved with the machine; a change at the next test is shown. The cores that the account may
  use, for a machine with `all`, show until the app closes: a container's cores can change at
  each start.
- Environment names are unique per machine. Two environments may have the same version.

**The local machine's settings.** The app builds the local machine at each start: its folders,
and the environments that it finds, such as the solvers of its own folder or of variables. The
user may change three settings of it, and `machines.json` keeps them under `"local"`:

```json
"local": {
  "workspace": "/data/my-app/workspace",
  "cores": "0-7",
  "environments": [{"name": "dev", "path": "/home/user/dev/install"}]
}
```

- The load applies them to the app's local machine. An environment of the user wins over the
  app's of the same name; the others are added after the app's.
- The save keeps only what differs from the app's local machine: a setting changed back is
  removed, and the app's environments that the user didn't edit follow the app. A version
  alone isn't an edit. Test connection's version of an app's environment that has none is
  kept under `"versions"`, with the environment's path and setup: it holds while the app gives
  the environment alike, and the app's own version wins.
- The removal of an environment that the app gives is refused: the app would give it again.
  Removing one that the user edited removes the edit. The local machine's name, kind,
  temporary folder and transfer settings stay the app's.
- A study on a data disk is thus copied into a workspace on that disk, not into the home
  folder.
- A file with these settings is in format 2, or 3 with versions read. An older version leaves
  it alone, as a newer version's file. A file without them has no `"local"` key and stays in
  format 1, so an older version still reads it.

**Where machines are kept:**

- Desktop: `machines.json` in the user's config folder, written by the Machines screen and
  editable by hand. The app names the folder. The file carries a format version, as the run
  folder's files do (section 10): an older app leaves a newer app's file alone.
- Web: a file named by an environment variable, written by the administrator, read-only for the
  app. Web users choose among its machines.
- The same variable works on the desktop, for an installation script that sets machines up for
  everyone.
- Two apps can edit `machines.json` at once. Each edit is applied to the file as it is now,
  under a lock on `machines.json.lock`, so one app's edit doesn't erase another's. A file the
  app can't write beside, such as the administrator's, is read without the lock.

**Editing:**

- Removing a machine, or changing its name, address, workspace or kind, is refused while it has
  runs going, waiting, or not completely retrieved. The message lists them. The name is in the
  list because a run's request and its `RunRef` find their machine by name.
- An edit can come while a run starts: the run holds the machine only once it is recorded, after the
  checks. The app then reads the machine again. If one of these settings changed, or the machine is
  gone, it refuses the run, and nothing of it stays. The same holds for Retry, "Take over", "Follow
  again", and a check that reads that this computer holds a run again (section 13).
- Everything else can change at any time, and applies to runs that haven't started yet.
- **Export** writes a machine's shared settings: the address without the user name, environments
  with their setup, tmpdir, compression, limits. It leaves out the user name, workspace and cores,
  and the account of a cluster.
- **Import** reads such a file. The user fills in the personal settings, then Test connection
  runs.

**A study's choice** saves the machine's name and host (without the user name), and the
environment's name and version. On another computer, the machine is found by host, then by name;
the environment by name, then by version. Nothing matches: the app says so and selects `local`.
A machine found by name on another host may be another cluster: the app says so and asks before
it runs there.

## 8. Transports

A transport runs commands and moves files. It doesn't schedule:

```python
class Transport(Protocol):
    def run(
        self, command: Sequence[str], *, timeout: float, stdin: Optional[bytes] = None
    ) -> Completed: ...
    def stream(self, command: Sequence[str]) -> tuple[str, ...]: ...  # the argv to stream with
    def send_tar(
        self, files: Iterable[LocalFile], destination: PurePosixPath, progress=None
    ) -> None: ...
    def receive_tar(
        self,
        files: Sequence[PurePosixPath],
        source: PurePosixPath,
        consume: Callable[[BinaryIO], None],
        progress=None,
    ) -> None: ...
```

- `stream` gives the command line to run, so that the app layer runs it with `Job.run_program`,
  which streams, cancels and times out.
- `run` gives the command an empty standard input when `stdin` is `None`, never the app's: a
  terminal app would otherwise lose its keys to `ssh`.
- `receive_tar` gives the tar stream to `consume` and never unpacks it. The caller checks each
  member before anything is written (section 11).
- `progress` gets the number of bytes moved so far.
- A command that fails returns its exit code. The transport raises only when it can't bring the
  command to its end: past the timeout, when `ssh` fails (its exit code 255), or when `tar`
  fails.

### OpenSSH, as a process

The system's `ssh`, not a Python library:

```
ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=15 -o ServerAliveCountMax=4
    -o ControlMaster=auto -o ControlPath=<dir>/%C -o ControlPersist=60 [-C]
    -- <target> <command>
```

- **Why OpenSSH:** the user's `~/.ssh/config` exactly, with its aliases and `ProxyJump`; the
  user's agent; `ControlMaster` for the many short commands of a run; no dependency.
- **`BatchMode=yes`:** never a prompt. A key with a passphrase works through an agent; the app never
  asks for it, except in `open_connection` and `install_key` (below). Host keys are never accepted
  for the user.
- **`ControlMaster`** isn't available on Windows' OpenSSH: there each command opens its own
  connection, slower but working.
- **A machine that asks for a password or a code** needs a person. `open_connection` lets `ssh` ask,
  only when the user clicks, and keeps the connection open: 8 hours without use. No answer is kept.
  Four rules, checked by `specs/Login.tla`: the `ssh` that logs in ends when another connection has
  the socket; the machine is noted as needing a person before the first secret answer goes; a
  command to such a machine never connects by itself; and the note goes only when a new connection
  works with the key alone: Test connection tries it, and so do `install_key` and a login that asked
  nothing.
- **`install_key` ends the need of a password.** It logs in as above, adds the public half of the
  user's key to the account, then tries the key alone. It takes a key that `ssh` offers and that
  logs in without a person. Without any key, it makes one without a passphrase, after the login. A
  key that exists is never changed: a new one is made beside, then linked to its name, which fails
  when the name is taken. Not on Windows: its `ssh` asks through a program only, and a batch file
  would pass the text of the server to `cmd`, which can run it.
- **Test connection asks these questions in a window,** in an app that allows it (`can_log_in`). Not
  on the web, where the connection is the server's and would serve every user. Five rules, checked
  by `specs/LoginScreen.tla`: a question gets one answer; no question shows once its login is
  canceled; none stays after the end of its login; another machine, or another study, cancels the
  login; and a cancel wakes the login that waits for the user.
- **The sockets' folder** is `$XDG_RUNTIME_DIR/chpc`, or `/tmp/chpc-<uid>` when that path is
  too long: a socket's path is limited to 104 bytes on macOS and 108 on Linux. The folder must
  belong to the account and have mode 700, or `ssh` isn't run: another account could use the
  open connections through its sockets.
- **`ConnectTimeout`** makes `ssh` end with its own message before the command's timeout, so
  that a machine that doesn't answer gets the kind "timeout".
- **`--` before the target:** a target that starts with `-` is never read as an option.
- **`-C`** when the machine's `compress` is on.
- **Commands** are built with `shlex.quote`. Remote paths are `PurePosixPath`, whatever the
  client's OS.
- **Errors are sorted into kinds**, each with its help: login refused, login needed (a person must
  log in), key locked (no agent), key file open to others, unknown host key, changed host key, name
  not found, timeout, connection refused, connection lost.
- **A locked key looks like a refused login.** With `BatchMode=yes`, `ssh` prints
  "Permission denied (publickey)" for both. Only `ssh -v` tells them apart: the server
  accepts the key, then the login fails. Test connection runs `ssh -v` again after a refused
  login to find out.
- **Windows' OpenSSH** writes its lines with CRLF, and translates the system's reasons in the
  console's code page ("Hôte inconnu"). The kinds are read from OpenSSH's own words, which
  stay in English.

### WSL and local

- **WSL:** `wsl.exe -d <distro> --exec sh -c '<command>'` instead of `ssh`. Tar streams go through
  its standard input and output. The workspace is inside WSL's own disk, not `/mnt/c/…`, which
  is much slower.
- **Local:** `subprocess` on this computer. Its runs are staged in its workspace, as on a remote
  machine (section 13). It runs the same POSIX commands, `sh`, `setsid`, `flock` and `taskset`,
  so it needs Linux. On Windows, the local machine has no transport: it has a provider of its
  own (section 9), which `provider_for` chooses. `transport_for`, and a `PlainProvider` made by
  hand, refuse it.
- **The local machine's paths on Windows** keep their drive: `PurePosixPath("C:/Users/...")`,
  written from a `Path` with `as_posix()` and read back with `Path(str(path))`. No type of their
  own: the form is one line, and only the local machine's lists use it on Windows.

### Test connection

Checks in order, stopping at the first failure:

1. `ssh` exists on this computer (Windows: "Install the OpenSSH client from Optional features").
   For WSL: WSL is installed, the distribution exists and starts.
2. The login works.
3. The machine is Linux, and has `tar`, `taskset`, `timeout`, `setsid`, `nohup`, `flock`, `tail`,
   `pgrep`, `pkill` and `python3` (for the core bookings and `watch.py`). `tail` is checked by the
   options that a run needs, `-F` and `--pid`, not by its vendor: GNU's and uutils' coreutils
   (Ubuntu from 25.10) both have them. `python3` must be 3.6 or newer.
4. The cores in the list exist (`/sys/devices/system/cpu/online`). With `all`, the count of the
   cores that the account may use (`taskset -cp`), as the booking counts them with
   `sched_getaffinity`: a container or a cgroup can allow fewer cores than are online.
5. The workspace exists or can be made, can be written to, and its free space. Same for `tmpdir`.
   A workspace that other accounts can open is a warning.
6. Each environment, after its setup: its folder, the app's extra checks of that environment,
   and the app's version probe. A missing solver then fails the app's check, with the app's help,
   not the probe with a generic one.
7. The app's other extra checks.
8. Whether `systemd-run --user --scope` works with the properties of a run's cap, and its scope
   has the memory limit. If not, a warning: "Memory is not capped on this machine." With the
   machine's `memory_cgroup`, whether that cgroup works in its place: a cgroup made there, its
   limits written, and a process moved into it. If not, a warning that says whether `systemd-run
   --user` caps the runs instead. An app whose runs never ask for a memory cap skips this step: the
   warning would only ask an administrator to change the machine for nothing.

On a SLURM cluster, a step comes after step 3: SLURM's commands answer, its version is 17.11.1 or
newer, `sbatch --test-only` takes the machine's options, and `sinfo` gives the most cores of a node.
Step 4, the check of `tmpdir` and step 8 are left out.

This computer under Windows skips steps 1 and 2, and needs none of the tools of step 3: Test
connection runs its commands there as a run's are, without a transport.

When it succeeds: "ready: 64 cores, stable — 18.1.0, dev — 18.1.0". When it fails, it shows what
to do:

| Failure | Help shown |
| --- | --- |
| Login refused | Make a key (`ssh-keygen -t ed25519`), install it (`ssh-copy-id <target>`, or the Windows command), test again |
| Login needed | Log in again from the app, with the password or the code. The runs go on meanwhile |
| Key locked by a passphrase | Linux: `ssh-add` once per session. Windows: start the "OpenSSH Authentication Agent" service, then `ssh-add` |
| Key file open to others | `ssh` ignores the key. Linux: `chmod 600 <key>`. Windows: remove the other users from the key file's permissions |
| Unknown host key | Connect once in a terminal, `ssh <target>`, check and accept the key |
| Changed host key | Ask the machine's administrator before removing the old key (`ssh-keygen -R <host>`) |
| Name not found, timeout, connection lost | Check the name, the network or VPN, and `~/.ssh/config` |
| Missing tool | Which tool, and that the machine's administrator must install it |
| Missing environment | The path tried, the setup's output. A missing folder: `mkdir -p <folder>`, to run on the machine. Test connection never makes it: the folder is the solver's |

Each command in the help has a copy button (ComposeUI request: clipboard). On the web, the help
names the service account and shows its public key, for the administrator.

## 9. Providers

A provider starts, follows and cancels runs on a machine:

```python
class Provider(Protocol):
    machine: Machine  # read only, as computer
    computer: str  # this computer's name in the run folders

    def reach(self, *, timeout: Optional[float] = None) -> None: ...  # raises without an answer
    def cores(self) -> int: ...
    def free_cores(self) -> Optional[CoreCount]: ...  # books nothing; None on SLURM
    def check(self, request: RunRequest) -> None: ...
    def new_attempt(self, request: RunRequest) -> Attempt: ...  # its run ID and its folder
    def next_attempt(self, previous: Attempt, resources: Resources) -> Attempt: ...  # a retry
    def check_earlier(self, request: RunRequest) -> int: ...  # the inputs from earlier runs
    def script(self, attempt: Attempt) -> str: ...  # what send writes, such as run.sh
    def start(
        self, attempt: Attempt, inputs: Optional[FileList] = None, progress=None, files=None
    ) -> RunRef: ...  # sends, then launches
    def send(
        self, attempt: Attempt, inputs: Optional[FileList] = None, progress=None, files=None
    ) -> None: ...  # the folder, its inputs and the app's files, not launched; a failure
    #                 removes the folder
    def launch(self, attempt: Attempt) -> RunRef: ...  # a sent run, such as one that waited
    def states(self, refs: Sequence[RunRef]) -> dict[RunRef, RunState]: ...  # one call for all
    def observe(self, refs: Sequence[RunRef]) -> dict[RunRef, ObservedRun]: ...  # and its holder
    def wait(self, ref: RunRef, *, poll=1, timeout=None) -> RunState: ...  # its end
    def cancel(self, ref: RunRef) -> None: ...  # only by the computer that holds the run
    def follow_log(self, ref: RunRef, offset: int = 0) -> tuple[str, ...]: ...  # an argv
    def stored_runs(self) -> StoredRuns: ...  # the workspace's run folders, read or not
    def stored_sizes(self, *, timeout=300) -> StoredSizes: ...  # each folder's disk space
    def kept_inputs(self) -> tuple[KeptStudy, ...]: ...  # those of section 11, by study
    def remove_kept_inputs(self, studies=None) -> None: ...  # or all, at any moment
    def take_over(self, ref: RunRef) -> Attempt: ...  # this computer holds the run now
    def results(self, ref: RunRef) -> RunResults: ...  # its files, and who retrieved them
    def retrieve(
        self, ref: RunRef, files: Sequence[RemoteFile], destination: Path, progress=None
    ) -> None: ...  # only by the computer that holds the run
    def copy(
        self, ref: RunRef, files: Sequence[RemoteFile], destination: Path, progress=None
    ) -> None: ...  # of a run that goes on
    def remove(self, ref: RunRef) -> None: ...  # the remote copy, by its holder
    def remove_failed_send(self, ref: RunRef) -> None: ...  # unless launched or taken over
```

The app layer uses this protocol alone, never a provider's own class, but in two places that need a
transport: the `remote.log` of a run, which holds its commands, and Test connection.
`provider_for(machine)` chooses the provider.

Each call blocks, and runs in a ComposeUI job, never on the main thread. Each command has a
timeout.

### Plain machine (first version)

For `local`, `ssh` and `wsl` machines. Nothing is installed on the machine: no service, no open
port. The companion writes a wrapper, `run.sh`, for each run:

- `cd` into the run's working folder, `run/` (section 10).
- Run the environment's `setup` lines.
- Set `OMP_NUM_THREADS`, `TMPDIR` to the machine's `tmpdir`, and the environment's `bin` first on
  `PATH`.
- Start the app's command under the caps:

  ```
  python3 watch.py <time limit> \
    [systemd-run --user --scope -p MemoryMax=<total> -p MemorySwapMax=0 --] \
      taskset -c "$(cat cores)" <command>
  ```

  The cores are booked after `run.sh` is written: the booking writes them to the folder's
  `cores` file. With a memory limit, a cgroup under the machine's `memory_cgroup` takes the
  place of `systemd-run`, and a cap that doesn't work is left out (see "Memory" below).
  `watch.py` holds the time limit (see "Time" below).

- Write the output to the run's log, then the exit code to `exit_code`, and `state`. `sh` runs
  no `EXIT` trap when a signal kills it, so `run.sh` traps `TERM`, `INT` and `HUP`, passes
  `TERM` on to `watch.py`, and writes `exit_code` itself, also after a cancel.
- Once the command has ended, `run.sh` ends the processes that it or a setup line left in the run's
  session, before it writes `exit_code`, which frees the cores: they would compute beside the next
  run. They have 1 s to end alone, then get `TERM`, and `KILL` 5 s after the command's end: 30 s
  after a time limit or a cancel, as a solver under a shell can still save its results. A line in
  the log gives their number. One that `KILL` can't end, such as on a file system that doesn't
  answer, is left 5 s later. One that made a session of its own (`setsid`) isn't seen.
- `watch.py` first writes the command's exit code, or `124` after the time limit, to
  `command_ended`, which frees nothing. When `run.sh` is killed as it ends these processes, the run
  keeps this code.

It starts detached, so that it doesn't depend on the connection. The start waits until `run.sh`
has written its `pid`: from then on, a cancel reaches it.

```
ssh <target> "setsid nohup sh <dir>/run.sh </dev/null >/dev/null 2>&1 &
              <wait until <dir>/pid exists>"
```

- **The end:** the run has ended when `exit_code` exists. The session gone without `exit_code` is
  the end that `command_ended` gives, else `machine_stopped`, or `canceled` after a cancel. A `pid`
  alone is not the run: the process `pid` must be the folder's `run.sh`, by any path of the folder,
  or be gone with processes left in its session.
- **Cancel:** `cancel_requested`, then `TERM` to `run.sh`, which passes it on to `watch.py`, the
  script that runs the command. The command gets one `TERM` in all: a second cancel, or the time
  limit, would break the save that the first one started. When `run.sh` was killed, the cancel
  signals `watch.py`. Without `watch.py` either (killed too, or a folder of version 0.1.0), it
  signals the run's session, unless `term_sent` says that what goes on there got its `TERM`. In
  doubt, it gives a grace first: a command that got its `TERM` saves its results meanwhile, and one
  that goes on gets `TERM` then. The doubt comes from `term_sending` without `term_sent`, or from an
  earlier cancel that left neither, such as one of an older app. When `run.sh`, or `watch.py`
  without it, is killed with this `TERM` before it passes it on, the cancel sends it again at once.
  Then `KILL` to what is left of `run.sh`'s session, a grace after the cancel sees `term_sent`,
  whoever sent `TERM`, or after its own `TERM` when the file never comes. In the folder of an older
  version, whose `watch.py` doesn't write `term_sent` or is missing, only the first cancel signals
  the session, and `TERM` isn't sent again. A run that has ended, or whose session is gone, is left
  as it is. Killing the local `ssh` alone doesn't stop the remote run.
- **Following:** `tail -c +<N+1> -F --pid=<watcher> <log>`, streamed with `Job.run_program`. It
  starts once `run.sh` has made the log: `tail` exits with 1 when the log comes after it. The
  watcher ends once `run.sh` has, also where nothing reaps it. N is the number of bytes already
  received. A dropped stream shows "Connection lost, reconnecting…" and starts again from N: after
  1 s at first, then every 30 s at most.

### This computer under Windows

A run on this computer under Windows is always local: a Windows computer is never a server. Its
code has a package of its own, `runner/windows/`, behind the `Provider` protocol: nothing of Linux
changes. The run folder, its files and the rules that turn them into a state are the same.

- **A watcher per run,** in place of `run.sh` and `watch.py`: a detached process of the app's own
  Python. It books the cores and writes `pid` under one lock, runs the command, decides alone how
  the run ends, and writes it. So no booking waits for a start, and `launched` and the 5 minutes of
  Linux aren't needed.
- **A job of Windows holds the command,** from its creation. The job keeps the command to the booked
  cores, and ends when its last handle closes: only the watcher has one. A watcher that dies ends
  its run, a moment later. A run goes on while its watcher or its command does: until then, its
  cores stay booked.
- **A process is its `pid` and its creation time:** Windows gives a `pid` again soon.
- **A cancel writes `cancel_requested`,** with its grace. The watcher sends one Ctrl+Break, then
  ends the job after the grace. A watcher that hangs is killed by the cancel, which writes the end
  in its place. A time limit does the same as a cancel.
- **A stop ends each `cmd.exe` of the job before the Ctrl+Break.** Else `cmd.exe` goes on with the
  next line of its batch file, and a run stopped in the middle can end with 0.
- **The watcher leaves the job of the app,** when a terminal or an editor put the app in one that
  ends with it: by a flag at its start, else through Windows' management service (WMI). When both
  are refused, the run starts attached, and its state says so.
- **A packaged app has no Python to start:** its `.exe` starts again as the watcher, before the
  app's code. PyInstaller finds a hook of the library by its entry point, which runs first. With
  Nuitka, the import of `composeui_hpc` does it. The app's developer calls nothing: a call such as
  `multiprocessing.freeze_support()` is easy to forget, and each run would open a window.
- **The bookings are in the home folder,** `~/.local/state/composeui-hpc`: the Python of the
  Microsoft Store sees a copy of `AppData` of its own.
- **The memory isn't capped:** a limit of the job would refuse memory to the solver, not end it.

### Caps

- **Cores.** `taskset -c` on the whole process tree: OpenMP threads and MPI ranks inherit it. The
  wrapper turns off the MPI library's own binding (`OMPI_MCA_hwloc_base_binding_policy=none`,
  `PRTE_MCA_hwloc_default_binding_policy=none` for Open MPI 5, and the MPICH equivalent), so
  that the ranks stay on the run's cores. A test reads each rank's
  `Cpus_allowed_list` in `/proc`. Binding each rank to its own cores comes later, only if measured
  faster.
- **Time.** `watch.py`, a script in the run folder, runs the command and holds the limit: one clock,
  and one place that decides. What comes first, a cancel or the limit, says how the run ended. At
  the limit, `watch.py` sends `TERM` to the command, then `KILL` 30 s later. It writes the exit code
  `124`, whatever the command's, and `time_limit_reached`: the state is `timeout`, also after the
  `KILL`. A command that ends with `124` by itself is `failed`. A cancel that comes later changes
  nothing. When a cancel came first, the limit sends no `TERM`, but its `KILL` stays: the cancel's
  own may never come. `watch.py` goes on when `run.sh` is killed. Only a `cancel_grace` shorter than
  the 30 s can still cut the save, and the run is then `canceled`.
  - **Python, not the shell:** in `dash`, a signal that comes during a trap changes the result of
    the trap's commands, and `bash` can miss the end of a child that crosses a signal. Python takes
    the signals one at a time (`sigtimedwait`).
  - **Not `timeout`,** which held the limit in 0.1.0: uutils' gives `124` for a cancel too, so that
    `run.sh` needed a second clock, and the two could disagree.
  - **The machine's Python,** 3.6 or newer, found before the setup lines and started with the
    libraries of then (`LD_LIBRARY_PATH`, `LD_PRELOAD`): a solver's environment often brings its
    own. The command gets the environment that the setup lines made.
- **Memory.** A cap on the whole run, without swap: with swap, a run past its limit would go on in
  the swap, never killed. Killed for memory in a cgroup of its own, the run is `out_of_memory`:
  `watch.py` reads the kernel's count of kills, `oom_kill` in the cgroup's `memory.events`, before
  the cgroup goes, and writes the folder's `out_of_memory` before `exit_code`. This wins over a
  cancel or a time limit that crossed it, not over the exit code `0`. Under `systemd-run`, the scope
  is gone when `watch.py` could read it: a run killed for memory there is `failed`, with the exit
  code `137`. `run.sh` tries two ways, in this order, and writes `cgroup`, `systemd` or `uncapped`
  to the folder's `memory_cap` file:
  - **A cgroup of the run's own,** under the machine's `memory_cgroup`. A folder without
    `cgroup.procs` isn't a cgroup, such as a workspace given by mistake: `run.sh` makes nothing
    there, and goes on to the next way. Otherwise, `run.sh` makes the run's cgroup, writes
    `memory.max`, `memory.swap.max` (`0`) and `memory.oom.group` (`1`: the whole run ends on its
    limit, not one of its processes), and moves the command into it. The administrator puts the
    memory controller in `memory_cgroup`'s own `cgroup.subtree_control`. A process moves only
    between two cgroups of the account's: the account's sessions must start in a cgroup under
    `memory_cgroup`, not in it, as a cgroup that gives its controllers to its children holds no
    process. In a container, the entrypoint needs `--cap-add SYS_ADMIN` to make the cgroups
    writable, not `--privileged`.
  - **The run's cgroup goes once its command has ended.** The kernel frees the processes of a
    run killed for memory, or canceled, a moment after the command's end: `run.sh` tries
    `rmdir` again, 0.1 s apart, for 3 s at most. It writes the cgroup's path to the folder's
    `cgroup` file: the removal of the run folder removes a cgroup that `run.sh` couldn't, as
    after a `KILL` of `run.sh`. A process that `run.sh` didn't end, such as one with a session of
    its own, keeps the cgroup until a removal after its end, or the machine's reboot.
  - **`systemd-run --user --scope -p MemoryMax= -p MemorySwapMax=0`.** `run.sh` first runs
    a check under it with the run's properties, bounded by `timeout`: the check reads the
    memory limit of its own scope. `run.sh` uses `systemd-run` only if the limit is there. On a
    machine in cgroup v1, or where the account doesn't get the memory controller, `systemd-run`
    succeeds and limits nothing, except for root in cgroup v1. Where `systemd-run` knows
    `--expand-environment=no`, `run.sh` adds it: from systemd 258, `systemd-run` replaces `$$` and
    variables such as `${x}` in the command's arguments.

  Where neither works, memory isn't capped, and Test connection and the views say so. The run goes
  on without the cap rather than fail: the cap protects the machine's other runs from an accident,
  and the user can't fix the machine for one run. `prlimit --as` isn't used: it caps virtual memory,
  which MPI and BLAS reserve generously, and kills healthy runs.

### Core bookings

Between people, cores are booked outside the app. The companion keeps one user's runs from
overlapping, across all their apps and computers:

- Bookings are kept on the machine, per account, in one file outside the workspace, shared by
  every app that uses the companion (`~/.local/state/composeui-hpc/bookings.json`). A file per
  app would let two apps book the same cores.
- Each booking: the run's folder, its cores, the computer, the time. The run's `pid` and
  `boot_id` are read from its folder.
- The app books and starts the run in one command, under `flock` on a lock file beside the
  bookings: it reads the bookings, frees the stale ones, writes its new booking and the run's
  `cores` file, then starts `run.sh` and waits for its `pid`. Two apps can't book the same cores,
  and another booking waits for the start of a run just booked. The computer that launches the run
  can sleep, or lose its connection, meanwhile: the command goes on without it, on the machine.
  The machine reads the whole booking script before it takes the lock. A launch holds the lock until
  `run.sh` writes its `pid` or ends, for the provider's timeout at most, 30 s by default. A stale
  booking is one whose run is proven gone:
  - its folder is gone, or `exit_code` is written;
  - its `pid` is unreadable, from another boot, or no longer its `run.sh` and its session holds
    no process;
  - it has no `pid`, and no `cores` file: its launch saw that `run.sh` can't start, and removed it;
  - it has no `pid` 5 minutes after its last booking, and no `run.sh` is seen starting: its launch
    was stopped before it started `run.sh`, or `run.sh` died. A `run.sh` that is only slow holds the
    lock on `launched`, and keeps its cores. The 5 minutes decide alone where this lock isn't seen:
    for a run that version 0.1.0 launched, for a booking that a computer with version 0.1.0 makes,
    and on a cluster whose nodes don't see each other's locks. A start that died there would else
    hold its cores for ever.
- A run booked again, such as by a retry after a drop, keeps the cores of its booking: its
  `run.sh` may already read them. The 5 minutes start again: another run can't take the cores while
  the new launch starts.
- A damaged `bookings.json` is left alone, and no run starts: with an empty one, a run could take
  the cores of another that goes on. The error names the file, and says when to remove it.
- A run whose start failed holds no core. Its launch removes the `cores` file, which a full disk
  allows, unlike a write. Otherwise, its own booking would count its cores as taken: behind a
  waiting run, it would not be tried, and the other runs couldn't use them.
- A launch starts `run.sh` once: it creates the folder's `launched` file only if it doesn't exist,
  and a booking refuses a run that has it. The file holds the machine's name before a hard link
  names it `launched`, then the launch locks it: a launch killed meanwhile leaves a run that waits.
  On a file system without hard links, the launch creates `launched` with `noclobber`, then fills
  it: killed between the two, it leaves the run `submitting`. Two computers that launch the same run
  start it once.
- A `run.sh` that can't write its `boot_id` or its `pid`, such as on a full disk, never starts the
  command. Without a `pid`, the command would compute unseen, and another run could take its cores.
  `run.sh` removes `launched` under the run folder's lock, then ends: the run waits, and the app
  launches it again at its next checks, until the disk has space. A full disk refuses an
  `exit_code` too, so the folder can't say that the run failed.
- A `run.sh` that ends before it writes its `pid`, such as without `setsid` on the machine, never
  starts the command either. The launch, which waits for the `pid`, sees that its process has ended,
  and removes `launched`: the run waits in the same way. A `run.sh` of version 0.1.0 can have run
  the command without a `pid`: its `launched` stays, so that the command never runs twice.
- When no launch waits any more, such as after a reboot, the kernel tells whether the start goes on.
  The launch locks `launched` with `flock`, and `run.sh` inherits the lock, which it closes once its
  `pid` is written. A free lock without a `pid` means that `run.sh` died, on the machine that
  `launched` names: the run waits, and the next booking removes `launched` and `cores`. A `launched`
  beside a `run.sh` of version 0.1.0 stays. So does an empty one: it comes from a version that takes
  no lock, or from a launch killed on a file system without hard links. One that names another
  machine stays too: nodes that share the folder may not see each other's locks. A signal before the
  `pid`, as a shutdown sends, is no cancel: only the app's cancel writes `cancel_requested` then.
- A launch that fails writes why in the run folder, in `cannot_start`, under the bookings' lock,
  unless `run.sh` may still start. So the Machines screen of another computer says it too. The next
  launch clears it.
- Every run is booked, on every machine, the local one included.
- The app can count the machine's cores, and the free ones, without a booking: the booking
  script reads the bookings under the lock and prints `{"total": n, "free": m}`. A view uses it
  to show "12 cores free of 64". The count can change as soon as it comes: only a booking
  holds cores.
- A run takes `threads × max(ranks, 1)` cores of the machine's cores, the lowest free ones. With
  `all`, the booking reads the cores that the account's processes may use, on the machine.
- A run can give the cores that it may use, `Resources.allowed_cores`, such as the cores that
  an administrator gives each user of a shared machine. The booking chooses among them only.
  When too few of them are free, the run waits, even when other cores of the machine are free.
  `run.sh` starts the command under `taskset` on the booked cores. A process can change its own
  affinity, so Linux doesn't hold the run on them: a cgroup's `cpuset.cpus` would.
- A run that takes more cores than the machine has would wait forever: it is refused. So is a run
  that allows cores that the machine hasn't. `check` refuses it for a core list. With `all`,
  `start` refuses it before it sends the inputs: the command that makes the workspace also reads
  the cores, so no command is added. The booking refuses a run that takes more cores than it may
  use there, for a machine that lost cores since.
- A run that doesn't fit is `waiting_for_cores`, in its app's queue for that machine. The app
  tries again when one of its runs ends, and every 30 s.
  - Each time cores free up, the waiting runs that fit start, in line order: a small run may pass
    a big one, so that cores aren't left idle. A run behind a waiting one takes only the cores
    that were free when the run ahead was refused, among those that it may use: a run that ends
    during the check frees its cores for the run ahead, at the next check. The queue shows how
    long each run has waited.
  - So a big run can wait as long as small ones come: its cores are never all free at once. The
    app doesn't keep cores for it by itself: beside a run of ten days, nearly all the machine could
    stay idle for as long, without a word.
  - "Start next" moves a waiting run to the front. The app's records keep the order: the last
    run moved comes first, then the others moved, then the rest as they were made. The order
    holds after Open, and is this app's only.
  - The cores that the last run moved may use are kept for it while it waits: no other run of the
    app takes one, nor does a run just sent, which waits for the next check. They are no longer kept
    once a check has read that it started, or once the user starts another run next: this is how to
    let small runs pass again. Nor are they while it can't start for another reason than its cores,
    such as a full disk. A check or a launch under way at the click goes on with what it read: a few
    runs can still pass then.
  - Between two apps, the first to find free cores gets them.
  - A run bigger than all the machine's cores is refused at Run.
  - The run folder says it waits: it is `sent`, without a `launched` file, or with that of a start
    that died. So the queue comes back after Open, and another computer sees it. A launch that
    booked, then was stopped before it started `run.sh`, leaves a `cores` file: the run still waits,
    and books again.
- The app's record keeps the cores that a run got, in `taskset` syntax, so that a view can show
  "cores 8-15". They are read from the run's `cores` file, in the command that reads the states:
  also for a run taken over, or whose launch a drop cut. Before `launched`, the run can be booked
  again on other cores: none are read. Once read, they stay in the record after the folder is gone.
- On `local`, the runs are booked as on a remote machine, among all the cores of the computer
  by default (`all`). Two apps of one user never run on the same cores there either.

### SLURM

The scheduler replaces the wrapper's start, `pid` and `kill`, and its queue replaces the core
bookings. The commands run on the cluster's login node, through the SSH transport. The workspace is
on a file system that the compute nodes share. The command-line tools are used, not PSI/J:

- `sbatch` submits `run.sh`. `squeue` follows the jobs. `sacct` says how a job ended when the run
  folder can't. `scancel` cancels. `scontrol` gives the version of the controller.
- The tools are small to wrap, and run through the same transports. Accounting delays and jobs
  started twice need code of our own in either case.
- PSI/J comes back as an optional provider (`psij` extra) for other schedulers.

**What SLURM does,** as seen in containers, on SLURM 22.05 unless the row says otherwise, and
what follows from it:

| What SLURM does | What the provider does |
| --- | --- |
| A node no longer answers: SLURM queues the job again under the same ID, while the command can go on there | `--no-requeue`, and the `claim` below: the command never starts twice |
| `sbatch` can fail for its caller though SLURM took the job | The job is found by its name |
| `scancel` sends `TERM` to every process of the job at once, the solver included | A cancel sends `USR1` to `run.sh` alone, so that the solver gets one `TERM` |
| `scancel` succeeds for a job that doesn't exist, and `squeue` leaves an unknown job out without a word | Neither answer proves anything alone |
| `sacct` says `CANCELLED` while the command still saves its results | A run goes on for as long as `squeue` shows it |
| Before 17.11.1, SLURM says `COMPLETED` of a job whose script a signal killed | Test connection and the launch refuse such a version. One that can't be read is taken |
| The user's `SBATCH_*` variables win over the script's `#SBATCH` lines | The launch keeps only those that say where the run goes, such as `SBATCH_PARTITION`, and that the script doesn't set |

**Rules of the provider:**

- **The run folder decides who runs the command, not SLURM.** `run.sh` makes the file `claim`
  before the command, and only one process can make it. A job that finds a claim ends at once: a
  second job of the run, or the same one started again. A cancel makes the claim too: no job can
  then start the command, also one that SLURM shows later.
- **Jobs are found by their name,** `chpc-<run folder's name>`, not by their ID: SLURM gives an ID
  again to a later job, and never this name. So a `RunRef` needs no job ID, and another computer
  that takes the run over finds its job. What looked like a refusal can have left a job, which shows
  later: a cancel and a removal look for it all the same.
- **A cancel** writes `cancel_requested`, makes the claim if nobody has it, then ends the jobs with
  `scancel`. When a job has the claim, it sends `USR1` to `run.sh` alone (`scancel --batch`), which
  passes it on to `watch.py`: the command gets its one `TERM`. A grace later, `KILL` to the whole
  job. SLURM refuses such a signal to a job that it suspended or queued again: a plain `scancel`
  ends that one.
- **A `TERM` that `run.sh` or `watch.py` gets is SLURM's:** its time limit, a preemption, or a
  `scancel` typed by hand. The command got its own already, so none is sent.
- **The exit code decides the end,** with what ended the command beside it in the same file. SLURM's
  own word decides in three cases only: SLURM ended the run, which the file says; the code is `137`
  or `143` and nothing says what ended the command; or neither `exit_code` nor `command_ended` is
  there, as when the node failed. A run that ended by itself with `0` as a cancel came is
  `completed`, though `sacct` says `CANCELLED`. Without accounts, a run that SLURM ended after a
  cancel was asked is `canceled`: a plain `scancel` ends a suspended job.
- **A cancel ends each doubt.** When SLURM ended the run and its accounts no longer show why, the
  run is `unknown`. A cancel then writes `CANCELLED` as SLURM's word, in `slurm_end`. When the
  accounts give no answer, it fails instead: they can still know.
- **`watch.py` notes the end before it ends what the command left.** This can outlast the grace of a
  cancel, whose `KILL` then comes after the command saved its results. The cancel writes the noted
  end in `exit_code`, not `137`. So does `run.sh` when `watch.py` was killed. When the node failed,
  the check takes the noted end.
- **The time limit is `watch.py`'s,** as on a plain machine. `--time` asks SLURM for a little more,
  so that the command saves its results after one `TERM`.
- **`squeue` first, then the files, then `sacct`.** A run whose job has left `squeue` without an
  `exit_code` shows `running` for 90 s more, then `sacct` decides.
- **The login node asks the file server, not its own memory.** With NFS, it can miss a file that a
  compute node wrote for 30 s, and sometimes for more than a minute. `statx` with
  `AT_STATX_FORCE_SYNC` refuses that memory: for the run folder at each check, and for each folder
  of the results before they are listed. A listing without its last files would let the app remove
  them from the machine.
- **The end that SLURM gives is kept** in the run folder by the first check that finds it: SLURM
  forgets a job. A cancel that comes later doesn't change it.
- **Neither `sacct` nor the folder knows how it ended:** the state is `unknown`, never `completed`
  or `failed`.
- **A timeout on every command.** An error of the check is a connection state. It never changes an
  execution state.
- **A line of `squeue` that can't be read is no answer:** the states of the runs asked for stay as
  they were. Read without it, a run that computes would seem to have left the queue.
- **Timeout, out of memory and a lost node keep their states:** `timeout`, `out_of_memory` and
  `machine_stopped`. A preemption is `failed`. The native state stays beside.
- **Values go into the script's `#SBATCH` lines only once checked:** SLURM's options hold no space,
  quote or line end. The other values go through `shlex.quote`, in an unquoted place.

A command on a node cut from the cluster can go on: nobody can stop it. It writes in its own run
folder until it ends. SLURM limits the memory and the cores where the cluster is set up to do so:
`allowed_cores` is refused.

**What the PSI/J spike found.** A read of `psij-python` 0.9.11 (2025-05-30, the latest on PyPI
on 2026-11-26), its SLURM executor and its batch base. The code was read, not run on a cluster.

| Finding | Where | Effect for us |
| --- | --- | --- |
| A job missing from `squeue` is `COMPLETED`; `sacct` isn't used. Only a non-zero exit-code file makes it `FAILED`, and the script writes that file only if it reaches its last line. | `_get_job_status`, `slurm.mustache` | A job killed by its time limit or memory, purged from `squeue` (`MinJobAge`, 300 s by default) while the app was closed, shows as completed after a re-attach |
| An exception while running `squeue` marks every followed job `FAILED` at once, and stops following them. Three parse errors in a row do the same. | `_QueuePollThread._handle_poll_error` | A network or scheduler hiccup fails every job |
| `squeue --me -t all` lists every job of the user. The parser `assert`s three columns and a known state and reason on each line. | `get_status_command`, `parse_status_output` | An unrelated job with an unexpected reason can break the parse; whether a reason holds a space in `-O` output is to check on a cluster |
| `subprocess.run` has no timeout | `_run_command` | An `sbatch` or `squeue` that doesn't answer blocks the caller or the polling thread forever |
| `TO`, `OOM` and `PR` all map to `FAILED`; only a message tells them apart | `_STATE_MAP` | Our separate states would be guessed from a message |
| The exit-code file and the output file are deleted when first read, unless `keep_files` | `_read_aux_file` | A second reader, or a re-attach after a crash, gets no exit code |
| Values go through `shlex.quote`, then inside double quotes in the template | `bash_escape`, `slurm.mustache` | A work folder with a space in its path breaks the script; no injection found, as `#SBATCH` lines aren't run by bash |
| A daemon thread per executor polls every 30 s and calls the status callbacks on it | `_QueuePollThread` | A second poller beside ComposeUI's jobs |
| `attach(job, native_id)` registers the ID with the poller and reads the exit-code file if it is there | `BatchSchedulerExecutor.attach` | The same idea as finding the runs again after Open |
| `packaging<=25.0` and `psutil<=7.0.0` as upper bounds | PyPI metadata | Conflicts with the other libraries of an app |

What to take from PSI/J without depending on it: the exit-code file, made reliable; the table of
SLURM's pending reasons (`_REASONS_MAP`), to explain why a job waits; the launchers (`single`,
`srun`, `mpirun`) for the later `MPICommand` workload.

## 10. The run folder

On a plain machine, **the run folder on the machine is the authority** on a run. The local record
is an index of it (section 12). That is what lets another computer take a run over, and a newer
app follow an older app's runs.

```
<workspace>/<run-id>/              web: <workspace>/<browser-id>/<run-id>/
  inputs/         the copy of the input folder
  external/       inputs from outside the input folder, if any
  earlier/        copies of the inputs from earlier runs, if any (section 11)
  run/            the command's working folder and its log
  run.sh          the wrapper
  cannot_start    why the last launch failed, or blanks. Made with the folder, then written in
                  place, as a full disk refuses a new file
  holder          the computer that holds the run: the one that started it, or took it over
  request.json    the request, the computer that started it, a format version
  cores           the run's booked cores, in taskset syntax
  memory_cap      cgroup | systemd | uncapped: how run.sh capped the memory, with a memory limit
  cgroup          the path of the run's cgroup, when run.sh made one
  launched        made by the launch, once, before run.sh starts: the command is
                  never started twice. Locked by run.sh until its pid is written. Removed
                  once run.sh has ended without its pid
  boot_id         the machine's boot when run.sh started, written before pid
  pid             run.sh's process, the leader of the run's session
  cancel_requested  written by a cancel, or by run.sh when it gets TERM, INT or HUP
                  once its pid is written
  watch.py        runs the command, holds its time limit, and passes a cancel on to it
  watch_pid       watch.py's process, which a cancel's TERM must reach: written by watch.py
  term_sending    a TERM is about to be sent: made just before it, empty, by the process that sends
                  it. Without term_sent, nobody knows whether it was sent. Removed with term_sent
  term_sent       what goes on in the run got its TERM: made just after it, empty, by the
                  process that sent it: watch.py, run.sh for what the command left, or a cancel
                  when both are gone. Removed by watch.py once the command has ended
  canceled        the cancel reached the run before the command ended: written by watch.py,
                  by run.sh when the command never started, or by the cancel after KILL
  time_limit_reached  the time limit ended the command: written by watch.py
  out_of_memory   the kernel killed the run for its memory limit: written by watch.py, from
                  its cgroup's memory.events
  command_ended   the command's exit code, or 124 after the time limit, written by
                  watch.py, or by run.sh in its place, before run.sh ends what is left
  exit_code       written by run.sh once what the command left has ended too, or by the cancel
                  after KILL: the code of command_ended, else 137
  state           sent | running | ended: ended by run.sh, or by the cancel after KILL
  taken_over      <computer>/<app>, the last that took the run over; empty for an app without a name
  retrieved       which files have been retrieved, by which computer and when; a format version
  lock            flock's lock: a takeover, a retrieval, a removal, or run.sh's pid, at a time
```

On a SLURM cluster, `launched` says that `sbatch` was called, and there is no `pid`, `boot_id` or
`cores`. The folder also holds:

```
  slurm           the name of the run's SLURM job. Made with the folder
  claim           who decides whether the command starts: a job of SLURM, a cancel, or a check that
                  found every job ended before the command. Made once, never changed
  exit_code       the code, and what ended the command: cancel, limit or slurm, if anything did
  command_ended   the same line, written before watch.py ends what the command left
  left_queue      made by a check that finds the job gone from squeue without an exit_code. Its age
                  says when a file that a compute node wrote can no longer be late
  slurm_end       SLURM's word for the end of the job, such as TIMEOUT. Kept by the check that
                  finds it
  slurm.log       what SLURM itself prints about the job
```

When the machine may have kept an input of the run, the folder also has `send_id`, which tells the
tries of a send apart (section 11).

Beside the run folders, the workspace holds `.inputs/`, the inputs kept for the next runs (section
11). It is hidden, as the `.never-sent-` files are: the list of the stored runs leaves it out, and
the workspace's total counts it.

- **One folder per attempt.** A retry runs in `<workspace>/<run-id>.2/`, then `.3`: the first
  attempt keeps its folder, its holder and its results. Each folder is taken over, retrieved and
  removed apart.
- **Format versions.** `request.json`, `retrieved` and the bookings carry a format version. `state`
  and `holder` hold one word: their format is the format of the folder's `request.json`. A newer app
  follows and retrieves runs started by an older one. An older app shows a run from a newer one as
  "started by a newer version" and leaves it alone. The `request.json` of a run on a SLURM cluster
  is in format 5: an older version, which would start it on the login node, leaves it alone.
- **The app names the folders' contents**: Code_Aster Studio's `run/` holds `study.export`,
  `console.log` and `results/`.
- **Files of a running run.** `RemoteFiles` lists what the run has written so far. "Fetch a copy"
  gets the files ticked as they are now: see "A copy of a run that goes on" in section 11.

### Stored on a machine

The Machines screen lists the run folders of each machine, read from their
`request.json`, `holder`, `taken_over`, `retrieved` and their state, in two commands. A folder that
can't be read, such as one without `request.json` or from a newer version, is listed with the
reason, and left alone: nothing proves that the companion made it, so the companion never removes
it.

- Remove one run, several, or all completely retrieved ones.
- **Take over** a run started from another computer of the same user: follow it, cancel it, and
  retrieve it into a folder the user chooses. It is then recorded on this computer too.
- **One computer holds a run at a time**, named in `holder`: the one that started it, or the
  last one that took it over. Only it retrieves the run, cancels it, or removes it: a late click
  on another computer never stops the run that this one follows. Any computer of the user can
  still read the run's state and log.
- **The computer that held the run before** learns it at its next check, which reads `holder` with
  the state, or when its cancel, its retrieval or the removal of its failed send is refused, "held
  by <computer>". Its transfer state is then `taken_over`, not `failed`. It no longer checks the
  run, nor launches it once its cores are free. To act on the run, it takes it over again.
- **One app of that computer holds a run taken over.** Two apps of one computer that share a
  workspace have the same `holder`, and each its records. So a takeover also writes its app in
  `taken_over`, as `<computer>/<app>`: the other app is then refused as another computer is, and its
  transfer state is `taken_over`. `RunChecks` names the app by a digest of the path of its records:
  its sessions have one name. When the records move, the name changes: the user takes over again the
  runs that the app had taken over. An empty `taken_over`, or one that names another computer than
  `holder`, leaves the run to every app of the holder: version 0.1.0 writes `holder` alone. So does
  a run that nobody took over: the records of the app that started it follow it.
- **A cancel checks `holder` without the run folder's lock,** in the command that stops the run.
  The copy of a run that goes on holds the lock until its stream ends, and a cancel can't wait for
  it. A takeover between the check and the `TERM` gets a canceled run.
- **The run folder's lock.** A takeover, a retrieval for the whole of its `tar` stream, and
  the record in `retrieved` run under `flock` on the folder's `lock`. The check of `holder` is
  in the same command as the `tar`. So no takeover happens during a retrieval, and two
  retrievals never run at once. The lock is the kernel's: a dropped connection ends the
  processes that hold it, and frees it. A lock that stays taken past the timeout refuses the
  action, "try again once it has ended". A folder removed by another app before the lock is
  taken, or while the action waits for it, is gone: a state, not a failure.
- **Removing a run** is refused while the run goes on: cancel it first. Only the computer that
  holds the run removes it, under the lock, and only a folder whose `request.json` is in the
  companion's format. A run canceled before `run.sh` wrote its `pid` is removed at once.
  `run.sh` writes its `pid` under the same lock: either the removal finds `pid` and refuses, or
  `run.sh` finds the folder gone and starts nothing.
- **A run canceled or removed is never sent again.** The computer that sends it can sleep between
  two tries, and not know it. The removal of a run that never wrote its `pid`, or that was
  taken over, leaves a hidden file, `.never-sent-<run folder's name>`, in the workspace.
  The send that finds it is refused. A send that fails leaves none, unless the run was canceled, so
  that its next try works.
  The app doesn't try a send again a day after it began, and a removal that leaves such a file
  deletes those older than 30 days: a send makes no folder that long after it began.
- **Two attempts of a run never go on together.** The machine refuses to make an attempt's folder
  while an earlier attempt goes on, or can still start, and once a later one is there. It reads the
  folders beside it: the records of one computer don't say what another one tried.
- **Sizes.** The size of each folder, also one that can't be read, and the workspace's total,
  with a warning past the machine's `workspace_warn_gb`. They are read in a command of their
  own, after the list: on a large workspace it can be slow or pass its timeout, 5 minutes,
  and the list must stay usable without them. No run is deleted without a click. The inputs that
  the machine keeps go by themselves, or with "Remove kept inputs…" (section 11).
- **The remote copy** is removed once everything is retrieved, if the machine says so. Otherwise
  "Remove remote copy". It is always kept while something isn't retrieved, or is no longer on this
  computer.
- A remote copy that is gone shows "The remote copy no longer exists (perhaps retrieved from
  another computer)", not an error.
- **Web:** a "mine / all" switch. Any browser can act on any web run; a run started by another
  browser is marked, and cancelling or removing it asks for confirmation. These limits prevent
  mistakes, they don't protect (section 15).

## 11. Sending and retrieving

### Sending

1. The list of files is made locally: the input folder, minus the default exclusions (the app's
   output folders, `.git/`, `__pycache__/`, editor files), minus the app's own exclusions, plus
   the inputs outside the folder, which go to `external/`. An app that knows its inputs names
   them instead (`RunRequest.input_paths`): the files and folders of the input folder to send,
   by their paths relative to it. Each goes to the same place under `inputs/`, and the rest of
   the folder is never read, so a stray link elsewhere in a study refuses nothing. A named path
   that an exclusion leaves out, itself or through a folder that holds it, is refused, and so is
   a named folder with no file to send: either would be sent empty.
   A path from Windows such as `D:/x` or `..\x` is refused when the request is made.
2. Checks before sending:
   - inputs exist; links pointing inside the folder are kept, links pointing outside are refused
     with their name;
   - above the machine's `send_confirm_mb`, a dialog shows the total and the biggest files, and
     asks to confirm; exclusions can be added from it;
   - less free space in the workspace than the files refuses the run, with both sizes, once the
     inputs kept there are removed;
   - the app's own checks (Code_Aster Studio: absolute paths in `.comm` files).
3. The machine copies the big inputs that it kept from earlier sends (below). The others go in one
   tar stream through the transport, with a byte counter.
4. The app's files (Code_Aster Studio: the export with the inputs' paths on the machine), into
   `run/`, then `run.sh` and `request.json`.
5. `state` becomes `sent`. The run then waits for its cores.

- A dropped connection while sending: up to 3 retries from the start, with a growing delay, and none
  once the send began more than a day ago (§10), then the run is `failed` with the reason, and the
  remote folder is removed.
- A send can fail here once the machine has marked the run `sent`, such as when the computer slept
  before the answer. Another computer can have taken the run over, and launched it, since. So the
  removal checks `holder` under the run folder's lock, as any removal does (section 10), and keeps a
  run that another computer holds. It also keeps a run that was launched, or taken over and back by
  another session of this computer: the takeover leaves the file `taken_over`.
- Cancelling while sending removes the remote folder: the transfer state is `send_canceled`, not
  `failed`. The local `ssh` ends the stream and waits a few seconds for the remote `tar` before
  the removal, or `tar` would still write into the folder. A run canceled while it waits
  for its cores is `canceled`, and its folder goes as an ended run's does.

### The inputs that a machine keeps

A study often sends the same big file again, such as a mesh of 4 GB beside a case of a few kB. An
SSH machine and a SLURM cluster keep the inputs of 1 MB or more in `<workspace>/.inputs/`. Each
study has a folder there, and each input is under the SHA-256 of its content. So a file is known
under another name, and in another study. On this computer, a send is a copy already: nothing is
kept.

1. Before the run folder is made, the machine says the sizes of what it keeps. The app hashes only
   its files of these sizes. Without a big input, nothing is asked.
2. The machine copies the inputs that it has into the run folder, and hashes what it writes. The app
   sends the others.
3. The machine copies the new big inputs into `.inputs/`, before `state` is `sent`.

- **Copies, never hard links.** A command that writes in its input would change what the next runs
  get, and the input of a run that goes on. The copy shares its blocks on XFS or btrfs.
- **Each copy is checked as it is written.** One that the disk damaged is removed, and the file is
  sent: a run never starts with another input than the one that its user sent.
- **No lock.** A copy gets its name once it is whole, by a rename, and never changes. It can go at
  any moment: a send that no longer finds it sends the file.
- **A copy goes into the run folder of its own try.** After a dropped connection, the script can go
  on while the next try makes a folder of the same name: it stops as soon as its folder is gone. On
  a slow machine, it can also start once the next try has its folder. It then finds another
  `send_id` there than its own, and does nothing.
- **The limits.** An input that no run used for 30 days goes, then the oldest ones above the
  machine's `keep_inputs_gb`. The inputs kept never take more space than they leave free, beyond
  what the run still copies at its start from earlier runs. All this happens during a send with a
  big input only. A limit of 0 removes them all at any send of files.
- **A run comes first.** The inputs kept all go when a send lacks the space: too little free space,
  a run folder that can't be made, or a stream that fails. They go too when the disk or the
  account's quota is full as an input is kept. The free space of a disk doesn't tell the quota. So
  the inputs kept can still take the space that a run's results need, or its copies from earlier
  runs. Under a small quota, the user lowers `keep_inputs_gb`.
- **The user removes the inputs of the studies that are finished,** with "Remove kept inputs…" on
  the Machines screen, which shows the space that they take. Without it, those of a machine that
  gets no more sends would stay. A choice by run would serve rarely: the run's folder is often gone,
  and the runs of a study share their inputs.
- **A study is the input folder of its runs,** on their computer: each run has one, and the app has
  nothing to give. `study.json` holds both, in the study's folder. A study that moved is another
  one. An app that makes a new folder for each run gets a line for each: a name that the app gives
  could take the place of the folder later, without a change of the store.
- **An input of two studies is one file,** with a hard link in both folders. The removal of one
  study leaves it to the other. On a file system without hard links, it stays with the first study
  only, and is sent again once that one goes.
- **A study removed stays removed.** Its folder first gets another name, so that a copy that goes on
  leaves nothing. A script makes the folder once, before its first copy, never after. But a send of
  the study that is under way can still keep the files that it has yet to copy. The next send that
  looks for its inputs, the next list or the next removal finishes a removal that was cut.
- **Never needed.** A machine that can't keep an input, or give it, gets it as before. Two things
  fail the try, which is then sent again: a connection that drops, and a copy into the run folder
  without an answer in time.
- **A cancel waits for the machine's copy at most for 1 GB,** or for one file when it is bigger: the
  machine copies in batches.
- **A send that is cut keeps nothing:** the next try sends everything that the machine didn't have.
- **The size dialog shows the size of all the inputs:** it opens before the machine is asked.

`Inputs.tla` checks these rules.

### The app's files and the inputs' paths

An app can write files of its own for each attempt, such as a solver's case file that names
the inputs. Their content depends on the attempt: its folder on the machine, its resources.

- **The files** are given as bytes, by their path in the run's working folder `run/`:
  `{"study.export": b"…", "commands/main.comm": b"…"}`. A path may hold folders. An empty or
  absolute path, a path with `..`, a backslash or a NUL, `log` (the command's log) or a path
  under it, two names of one path, and a file that is the folder of another are refused before
  anything is sent.
- **A script** passes them to `send` or `start`, as `files=`, once `new_attempt` has given the
  attempt. **An app** gives `RunJobs` a function once, `run_files(attempt) -> files`. `RunJobs`
  calls it in the job's thread, for each attempt, the first one and each retry, before the
  send. So a retry gets files with its own folder and resources.
- They are written into `run/` with the inputs, before `state` is `sent`, and sent again from
  the start after a drop, like the inputs. As every file of `run/`, they come back with the
  results: the app finds its case file beside the log.
- **An input's path on the machine** comes from `machine_path(attempt, local_path)`: the path
  on the machine of a file or folder under the input folder (`inputs/…`) or under an external
  input (`external/<name>/…`, or `external.<n>/<name>/…` for the n-th external input of
  one name, such as two earlier runs' `base`). The app writes it into its files. The rule is
  the companion's: an app that wrote `inputs/` itself would break if the rule changed.
- `machine_path` answers `None` for a path that isn't sent: outside the input folder and the
  external inputs, missing, or excluded, or above them. A path that it gives is a path that
  the send makes, when the send gets the request's own list of files. A file left out of the
  list alone, such as in the size dialog, keeps its path. So an app finds, before the run,
  that a file it names won't be there, such as a result of an earlier run in the excluded
  `results/` folder. It can then add it to the external inputs.
- **Inputs from an earlier run.** A run that continues an earlier one, such as a code_aster
  continuation from its database or an OpenFOAM restart from its last time step, needs a file
  that the earlier run wrote. Sent as an external input, it would make a round trip, tens of GB
  each way, while it was on the machine all along. `RunRequest.earlier_inputs` names it instead:
  `EarlierInput(folder, path)`, the earlier attempt's run folder (its `RunRef`'s) and the path
  in its `run/`. `earlier_path(attempt, earlier)` gives its place,
  `earlier/<earlier folder's name>/<path>`.
  - **A copy, never a hard link:** a solver that writes the file in place must never change the
    earlier run's results. `cp -R -P --reflink=auto`, instant on btrfs or XFS.
  - **`run.sh` copies, before the command,** in the background so that a cancel ends it. The
    copy is detached as the run is: no timeout through the connection, no orphan `cp` after a
    drop. The cores are booked during the copy, and the time limit doesn't count it.
  - **Checked twice:** by `check_earlier` before the run is recorded, so that the app can fall
    back to an external input, and by `run.sh` before it copies. The earlier run has ended
    (`exit_code`, or its session gone); no part of the path is a link, and no link in it is
    absolute or leads out of it, or the copy would share the earlier run's files.
  - **No lock on the earlier folder:** a retrieval holds it for its whole tar stream, and a copy
    only reads. A removal during the copy fails the run: it moves the folder first, and `run.sh`
    looks after the copy whether the folder is still there. `cp` alone can miss it. The holder
    isn't needed: any computer of the account can read the folder.
  - **The earlier run must still be on the machine.** `RunRequest.keep_on_machine` keeps a run
    folder that `remove_after_retrieval` would remove. A big file left out of the choice of
    files keeps it too. Later, patterns of files left on the machine, the mirror of
    `always_retrieve`, would also avoid the download.
- **One list of exclusions.** `machine_path` and the list of files read the same exclusions:
  the default ones and the request's. `RunJobs` adds its results folder to the request's
  exclusions before it records the run, so no exclusion lives outside the request.
- `attempt.working_folder` is `run/` of the attempt's folder: where the command starts, and
  where its outputs go.

### Retrieving

- When the run has ended, the app lists the remote files of `run/` with their sizes, in the
  same command as the holder and the `retrieved` file. The files that this computer retrieved
  before, and that are still in the run's results folder, are left out: `retrieved` says which
  computer got a file, not where, nor whether the user deleted it since. The inputs, in `inputs/`,
  never come back.
- At or below the machine's `retrieve_choose_mb`, everything is retrieved. Above it, the run is
  `waiting_for_choice`, with a notification, and the user ticks the files to retrieve; the run's
  log and the app's always-retrieved files are ticked and locked. The others stay on the
  machine, listed with "Retrieve".
- The results go to `<input folder>/results/<run ID>/`, one folder per run. The app can give
  the folder `results` another name. This folder is never sent with a later run.
- **A copy of a run that goes on:** "Fetch a copy" gets the files as they are now into
  `results/<run ID>/copies/<local time>/`. It isn't a retrieval: `retrieved` doesn't change. The
  copies stay until the user removes them, with "Remove copies", also while the run goes on. A
  copy and a removal of the copies never overlap on one computer: each holds the claim of the
  attempt's copies, a file lock beside the one of its transfers (section 13).
- **Destination gone:** if the app's folder was moved or deleted since the run started, nothing
  is retrieved automatically: "Retrieve into…" picks where. The remote copy is kept until then.
- **Another folder:** "Retrieve into…" gives each run a folder of its own there, `<folder>/<run
  ID>/`, as in a study: the files of two runs never replace each other's. It serves one retrieval,
  up to its end, also after a stop of the app. A takeover forgets the choice.
- **A study moved:** `RunJobs.relocate` writes the study's new folder in the record of the run and
  of each of its attempts. Every later step then starts from it: a retrieval, a copy, the retrieved
  log, a retry. It is refused while a job of this session sends, retrieves, copies or takes over the
  run, or while another session with the same records retrieves, copies or takes it over, because
  that job keeps the old folder. At Open, it comes before `follow`, which starts the retrievals. No
  file moves, external inputs keep their paths, and `request.json` on the machine stays as it was
  sent.
- **A run taken over:** `request.json` names the input folder of the computer that started the
  run. That path can be missing here, or hold another study. So `RunJobs.take_over` needs a
  folder of this computer, and records the run with it. Nothing of the run is retrieved until the
  app's `add_to_study` has returned, even when the machine's checking task runs already. The files
  that this computer retrieved before into another folder come again, into the new one. A takeover
  is refused in the cases that refuse `relocate`.
- **Local space:** not enough refuses the retrieval, with "N GB needed, M GB free".
- Written first into `.<run folder>.partial/`, such as `.<run-id>.2.partial/` for a second
  attempt, then moved into place, so a failed download never leaves a half-filled folder. A
  move that fails, such as on a file that another program holds open, leaves the files moved
  before it in place: the run is `partly_retrieved`, and the other files stay on the machine.
  The app decides what goes where (Code_Aster Studio: only the files the run created or
  changed).
- **Unpacked with `tarfile`'s `filter="data"`**, plus our own checks: no absolute path, no `..`,
  no links pointing outside, names valid on the local OS (on Windows, `a:b.txt` is refused and
  listed).
- The remote `retrieved` file records what was retrieved, and by which computer, once the files are
  on that computer's disk (`fsync`): a power cut never leaves a file recorded and incomplete.
- A failure: 3 retries, then "Ended, results not retrieved", with the reason and "Retrieve
  again". The remote copy is kept.
- **The remote copy is removed once every file came to this computer, and is still there,** when the
  machine's `remove_after_retrieval` says so. Each file is in the run's results folder, or in the
  folder of this retrieval, with its size on the machine. Two results that are one file here keep
  the remote copy, such as `Log` and `log` on Windows. The app first asks the system to put the
  files on the disk (`fsync`), so that a power cut just after the removal keeps them; a disk that
  refuses keeps the remote copy. The record notes it, and the transfer stays `retrieved`. A partial
  choice keeps the copy. "Remove all retrieved" on the Machines screen removes the retrieved runs'
  folders later. It asks first. A run stays when a file retrieved from it is no longer whole here,
  and the screen names it.
- **The app's work after a transfer:** once an attempt's transfer ends as `retrieved`,
  `partly_retrieved`, `failed`, `send_canceled`, `destination_missing` or `taken_over`, `RunJobs`
  calls the app's
  `transfer_ended` with its record, at the end of the job that wrote it, and again at each Open.
  Nothing records that the call was made: the records are shared by every study of the app,
  and the app's work, such as a diagnostic written into the study, belongs to one study. So the
  call is made at least once, often more, and the app's work must stand a second call. The calls
  of a run come one at a time, in the order of its states. A send or a retrieval doesn't keep
  its run during the call: a state that the user sees allows the clicks that it names at once.

### The queue per machine

One send and one retrieval at a time per machine, each in a line of its own, in the order they
came: "waiting to send", "waiting to retrieve". A run never waits for the results of another to
come back before it is sent. Different machines transfer in parallel. Transfers under 5 MB don't
wait. The lines belong to one `RunJobs`: two sessions of the app can send at once.

### Diagnosis: `remote.log`

Each attempt can have its `remote.log`, at the place that the app gives
(`RunChecks(remote_log=...)`): the commands that the companion ran for it through a transport,
with their time, duration, exit code and error output, and the size of each transfer. No key and
no environment values.

- **It starts before the run has its ID.** The commands that check the machine are held, then
  written once the run is recorded. A run refused before that leaves no file.
- **What repeats isn't written:** the reads of the states, which concern every run of the machine,
  and each new try of a run that waits for its cores.
- **It never fails a run.** A log that can't be written is left out, with a warning. The companion
  doesn't make its folder: in a study that moved, it would make the old folder again, and the
  retrieval would find a destination there.

## 12. Where the runs are recorded

The app keeps a local record of each run, in a `shared` database in a file of its own:

- **Written before anything is sent**, so that a crash never lets the app start the same run
  twice. A `per_session` database is a scratch copy until the user saves the study: a run there
  could be lost.
- **An index of the machines' run folders**, not their authority (section 10). On Open, the app
  reads the run folders of its unfinished runs and updates its record.
- The study holds only the IDs of its runs, as study data.

```python
from composeui.core.sqlitemodel import DatabaseModel, per_session, shared

from composeui_hpc.app import RunRecords


class Model(DatabaseModel):
    # every study, every session; the app chooses the file, as it does for machines.json
    runs = shared(RunRecords, location=lambda: app_folder() / "runs.sqlite")
    study = per_session(Study)  # the app's own data, with the IDs of its runs
```

`RunRecords` is a `SqliteDatabase` with the tables `runs`, `attempts`, `states` (each attempt's
transfer, connection and execution states, kept apart, section 6) and `events` (the state changes
and the takeovers), and its `migrations`. The request state stays on the machine for now
(section 6). The transfer views need no `files` table: they read the files of a run from its
machine, with what each computer retrieved. Later stages add `campaigns` and
`workflow_runs`. The metrics stay in the run's log (section 19). Large files stay in folders: the database holds their paths.

- **Before the first observation, a run has no execution state.** Its transfer state says where
  it is: `waiting_to_send`, `sending`. The checking job reads a run once a provider has read it,
  until its execution state has ended.
- **An ended execution state is final.** An observation older than the stored one, or equal to
  it, is not written.

An app with its own database, such as Code_Aster Studio, can keep its own record instead, and use
the runner layer alone. Its `is_running` then asks the machine about a remote run, instead of
marking it `unknown`.

## 13. The life of a run

### Run

1. The user clicks Run. A job runs the start, one per run: a run can start while another is sent.
   The app's dialogs keep a second click from starting a second run.
2. The machine must answer: a machine that doesn't refuses the run, with the reason and "Test
   connection". No run is made.
3. The request is checked: environment, resources, a run bigger than the core list.
4. The run is recorded locally, and the study adds its ID, before anything is sent. So Open
   finds a run whose send a crash cut. The database's `changed` signal updates the run table.
5. It is sent (section 11), then launched apart (`send`, then `launch`): an error of the send
   removes the run folder, when the machine answers; an error of the launch leaves the run sent.
6. It waits for its cores, then starts detached. On a scheduler, it is submitted.

A retry follows the same steps for the run's next attempt, once the last one ended without
success, on the computer that holds it, or once its send failed or was canceled. Only its
resources change. Its send doesn't wait for the retrieval of the earlier attempt.

### Follow

- The run's log is streamed, from byte N after a reconnection.
- Once the run folder is gone, such as removed after its retrieval, the log comes from its
  retrieved copy. Without a copy, the view says so: it isn't an error.
- One checking job per machine, for the whole app, reads the states of its unfinished runs in one
  command: `state`, `exit_code`, whether `pid` is alive, and `holder`: a run that another computer
  or app took over is no longer followed here (section 10). On a scheduler, `squeue` and `sacct`.
- It writes only the states that changed. Each command has a timeout. A failed check changes the
  connection state, never the execution state.

### Find the runs again after Open

1. You close the app. Its jobs are cancelled. The remote runs go on.
2. You open the study the next day. `loaded` fires.
3. Its callback reads the study's run IDs and their run folders. Since the app started, its
   service checks each machine that has runs going on, whatever the study that is open.
4. Runs still going are shown running, and their log is followed again from byte 0.
5. Runs ended while the app was closed are retrieved, or wait for the user's file choice, with a
   notification.
6. Waiting runs come back in their order, already sent, and start when cores are free. Nothing
   starts while the app is closed.

Closing the app with runs going or waiting says so: they go on, or resume on reopen (ComposeUI
request: asking before the window closes).

### Local runs, detached

With the local transport, a local run goes through `run.sh` like a remote one, so that it
survives the app too. The caps apply locally. ComposeUI's "Programs that outlive the app" may
then be unnecessary: an app that needs it uses the companion. On Windows, a watcher takes the
place of `run.sh` (section 9).

A local run is staged as a remote one: its inputs are copied to the workspace, and its results
retrieved. It costs a copy of the study on the same disk, and gives a lot back:

- **The inputs are frozen at Run.** An edit of the study while the run waits or goes on
  doesn't reach it.
- **Two runs of one study never share a folder.** Each writes in its own run folder.
- **One path for every machine.** A run on this computer behaves as on a server: the same
  folders, the same command and the same states. An app tested locally works on a server.
- **The rules stay simple.** The run folder is the companion's alone. Its removal never
  touches the user's study, and a moved study is only a destination that is gone (section 11).

A run in the study's own folder, without a copy, was weighed and left out. It needed a second
layout of the run folder, a transfer state of its own, other removal and booking rules, and a
command that started in another folder than on a server.

### Recovery rules

| Case | Behavior |
| --- | --- |
| The machine doesn't answer at Run | Run refused, with the reason; no run made |
| The connection drops while sending | 3 retries from the start, each after removing the folder that the drop left, and none a day after the send began, then `failed`, and the remote folder removed when the machine answers |
| Another computer takes the run over before the send fails here, such as while this computer sleeps | The run folder stays: the run is the other computer's. If the inputs were not all sent, the app never launches it: that computer cancels it, then removes it. Here its transfer is `taken_over`, also when the user canceled the send or the app stopped during it: no Retry starts a second attempt beside it. Take the run over to follow it. When the machine doesn't answer after the send either, nobody says who holds the run: it is `failed`. Retry then asks the machine first: a run that another computer holds becomes `taken_over`, and nothing starts. A folder that this computer still holds is removed before the next attempt. If its run was launched, or taken over and back, it is kept, and Retry is refused: take the run over to follow it. |
| Another computer removes the run, canceled or ended, before the send's next try here | The machine refuses to make the folder again: the run is `failed`, "canceled or removed". Retry makes a new attempt, which computes: the user asks for it. A run canceled and not removed yet keeps its folder: it is `taken_over` |
| Another session of this computer takes the run back, or removes it, during its send | A try that fails is the last, and the send's end is not recorded: the run is that session's. The user's cancel of the send says so, and the user cancels again. A Retry that waited in line for this attempt fails, and forgets nothing |
| The machine refuses the send, such as for its free space | `failed` at once, with the reason; the run folder is removed |
| The app stopped while sending | On Open, `failed` ("the app stopped while it sent the run"), and the remote folder removed. A machine that doesn't answer, or a run folder that another app locks: tried again at the next Open. A send that this app still runs is left alone, and its machine is checked. A run of a study never saved has no Open: "Take over" is enabled for it on the Machines screen. Take it over, cancel it, then remove it |
| Another session or window of the app on this computer sends, launches or retrieves the run | Each transfer holds its attempt's claim, a file lock in the folder `<records' file>-transfers` beside the records' file, until its last state is written, and a retrieval until the folder that it removes is gone. Open and a check don't end, mark or retrieve a claimed attempt, and read the record again once they claim it. Open doesn't follow a run that another session sends: the session that sends it does, and this one at its next Open. The system releases the claim of an app that crashed, on Windows maybe a little later: its transfer is then a cut one. A cut send ends at the next Open; a cut retrieval goes on in an open session, about 2 s later, or at the next Open |
| Two sessions or windows of the app on this computer try one run again at once | The first claims the new attempt and sends it. The other's retry is refused, and nothing of it is recorded |
| A send is cut while the machine copies an input that it kept | The copy stops once the run folder is gone. One that starts later still does nothing. The next try makes its own copy |
| An input that the machine kept is damaged, or goes during a send | The file is sent. The damaged one is removed |
| An input changes before its send | `failed`, with the file's name, and the remote folder removed: never sent in silence. Not tried again. The small files that the app holds (`FileList.holding`) are sent as they were at Run |
| The machine's name, address, workspace or kind changes, or the machine is removed, while a job starts a run on it, tries one again, takes one over or follows an abandoned one again | Once the run is recorded, the job reads the machine again, and fails. The record of a new run or attempt is removed, and nothing is sent. A run taken over gets back the record that it had here, or has none. This computer holds it: once the machine has its old settings back, take it over again. The attempts that would be followed again stay `abandoned` |
| Another study is opened while a run is started | A send that goes on isn't stopped, but a dropped connection then fails it without another try, or makes it `taken_over` when another computer holds the run. A run that waits for its turn is `failed`, with the reason, and Retry sends it. A run whose checks go on isn't recorded |
| Cancel before the launch | The job that sends the run stops, removes the remote folder, and records `send_canceled`. A machine that doesn't answer: the reason says that the folder may remain. Refused for a run that another session sends |
| Cancel during the launch | The same job cancels the run on its machine once the launch has answered. If the machine doesn't answer, the run is followed, and the user cancels again |
| The app stopped between the send and the launch | On Open, execution `unknown`; the checking job reads the folder, and launches the run when its cores are free |
| The computer sleeps, or the connection drops, during the launch | The booking and the start are one command, which goes on without the computer once the machine has the whole script: the run starts, or waits for its cores. Before that, nothing is booked, and the run stays `sent`. The checking job reads which |
| The launch fails after the send, such as with bookings written by a newer version | The run stays `sent`, not `failed`; the checking job reads it and launches it again, and the run's reason says why it can't start. When `run.sh` still goes on without its `pid`, the run is `submitting`, without a reason, until it writes it |
| `run.sh` dies before its `pid` once no launch waits for it, or the launch is killed before it starts `run.sh`, such as when the machine restarts | The kernel frees its lock on `launched`: the run waits again, and starts at the next check. Its cores stay booked until then, 5 minutes at most |
| `run.sh` ends before it starts, such as without `setsid` on the machine | The run stays `sent`, without `launched`: it waits as on a full disk, and starts at a check once the tool is there |
| The machine's disk is full as the run starts | The command never starts. The run stays `sent`, without `launched`: `waiting_for_cores`. The checking job launches it again at each check, unless a run ahead waits and leaves too few cores. The run's reason says why its last launch failed, until such a wait. A cancel ends it |
| The connection drops while following | The log says "Connection lost, reconnecting…"; the stream restarts from byte N, every 30 s at most, until the run has ended and its log is whole; the execution state stays. The run's connection state is the checking job's |
| The machine of a running run leaves the list of machines, or can't be reached from this computer | Connection `lost`, the execution state stays; the checking job reads the run again once the machine is back |
| The machine never comes back | The user abandons the run: transfer `abandoned`, the last execution state stays, and the machine is free to remove. A check that reads the machine after the abandon doesn't check, launch or retrieve it, also after Open, and it can't be canceled. Refused while the session's `RunJobs` sends or retrieves it; another session's send or retrieval leaves it abandoned. "Follow again" is refused while another session sends the run. It reads every folder first: a folder gone, for a run whose state was read, or a machine that doesn't answer leaves the run abandoned, and a cut send ends as Open ends it, unless the run was sent whole, launched or taken over: it is then `sent` |
| The log stream fails while the machine answers, also once the run has ended | 3 tries in a row with nothing new, then the stream stops, with its errors. A run that goes on isn't stopped |
| The process is gone without `exit_code` or `command_ended` | `machine_stopped`: "the machine stopped during the run" |
| `sbatch` gave no answer | The check looks for the job by its name. Found: the run is followed. Not found: `unknown`, and the user decides. A cancel ends the doubt: the run is `canceled`, also if a job shows up later, and Retry makes a new attempt |
| `sbatch` refuses the run, such as past a quota or for an unknown partition | The run stays `sent`, and is submitted again at each check. The run's reason has SLURM's words. A cancel ends it |
| The run folder of a cluster takes no new file, such as past a quota | A job that can't make its claim ends without the command: `unknown`, with the reason, until the check can make the claim. A cancel still empties the queue, and fails: the user cancels again |
| A cancel is cut after its claim | `canceled`. The job that waits in the queue ends as it starts, or leaves with the run folder at its removal |
| A machine changes kind, and its runs stay | `unknown`, with the reason. Neither provider starts, cancels or removes a run of the other that goes on |
| A job ID used again by the cluster | No effect: jobs are found by their name |
| SLURM starts a run's job again, such as after a node that stopped | The second start finds the claim, and ends without the command: `machine_stopped` when a check read that the node failed, else `failed`. Retry makes a new attempt |
| A job of the run ends before the command, such as by a `scancel` typed by hand while it waits | `canceled`, or `failed` with SLURM's reason. The check makes the claim: the command never starts after it |
| SLURM kills a run, and the cluster has no accounting | `unknown`, with the reason: nobody knows how it ended. A cancel makes it `canceled` |
| The controller of SLURM doesn't answer | Connection `lost`: the execution state stays |
| Out of memory, timeout | Their own states, with the native reason |
| The command ends and leaves processes, such as a solver's in the background | `run.sh` ends them, then writes `exit_code`: the run goes on until then, about 10 s at most, or 35 s after a time limit or a cancel, and keeps its cores. The exit code is the command's, or `124` after the time limit, also when `run.sh` is killed meanwhile |
| A setup line ends `run.sh`, by `exit` or by failing under its own `set -e` | `failed`, exit code `92`, the reason and the line's code in the log; the command never starts |
| Cancel at the end of the run | The exit code wins |
| Cancel after the time limit, while the command saves its results | Ignored by `watch.py`: the run is `timeout` |
| A second cancel, or the time limit after a cancel, while the command saves its results | No second `TERM`: the run is `canceled`, or `completed` if the command ends with `0`. 30 s after the limit, `KILL` |
| `run.sh` is killed alone, and its command goes on | The run stays `running`. `watch.py` goes on: it holds the time limit, takes a cancel, writes how the command ended, and ends what it left. The state is the same as with `run.sh`. Only the cancel of an app of an older version sends the command a second `TERM`, which can break its save |
| `run.sh` and `watch.py` are both killed, and the command goes on | The run stays `running`, without its time limit. A cancel ends it: `TERM`, unless the command got one already (`term_sent`), then `KILL` after the grace. In doubt (`term_sending` alone, or an earlier cancel), a grace comes before this `TERM`. A second `TERM` breaks a save only in three cases: the file system refuses a new empty file; its locks fail as two cancels come at once; or an app of an older version, which doesn't look at `term_sent`, cancels the run during the save |
| `run.sh`, or `watch.py` without it, is killed as a cancel's `TERM` reaches it | The cancel sends `TERM` again at once, or after a grace in doubt, such as for a second cancel. Its grace counts from there |
| The command is a shell that ends at once on `TERM`, and `run.sh` is killed before it ends the solver that the shell left | `watch.py` has removed `term_sent`: a cancel sends the solver its own `TERM` |
| A cancel is cut on the machine before its end | The user cancels again: the command gets its `TERM` if it had none, after a grace when `run.sh` and `watch.py` were killed |
| `watch.py` is killed alone, and its command goes on | `run.sh` ends the command, and the run is `failed` with the exit code `137`, or `canceled` after a cancel. A command that got its `TERM` (`term_sent`) has 30 s to save, then `KILL`. In doubt (`term_sending` alone), it has 30 s, then gets `TERM`, and `KILL` 30 s later. A `watch.py` killed just as the command ends, before it removes the two files, is the exception: what the command left then gets `KILL` without a `TERM` |
| A state older than the one stored | Dropped |
| Retrieving failed | Transfer `failed`, retried alone; the execution state stays `completed` |
| The retrieval of a run already `retrieved` fails, such as when its machine has a new address or its folder is gone | The run stays `retrieved`, with the reason, and with its choice of files of before if the new files aren't here, also when the app stopped during the retrieval. A notification says why. With `failed`, the run would hold its machine again, and its old address could not be set back |
| The app stopped while retrieving | On Open, the run is listed again, and the files not retrieved yet come. A choice of the user goes on as it was made, whatever its size: the record keeps the files and the folder of "Retrieve into…" (`RunRecord.choice`). If that folder is gone, the transfer is `destination_missing`, unless the run was `retrieved` before (above): nothing comes into a folder that the user didn't choose |
| A newer version of the app updates the records while a window of the old one is open | The old window neither reads nor writes them any more: ComposeUI refuses, and asks the user to restart the app. Its checks and its looks for the ended runs stop. It removes no run folder: it couldn't record it. A cancel asked during a launch still reaches the machine, and the newer app reads the run's end. Once its job has stopped, a send or a retrieval that it had started counts as one that the app's stop cut (above): the send ends at the newer app's next Open, and the retrieval goes on in an open session, or at the next Open. A window of version 0.1.0 doesn't check: close it before the update |
| The user removes an ended run whose end no check read | The end that the Machines screen read is recorded, if it had read it. The run is `removed`, and nothing checks it any more |
| The user removes the run folder while it is retrieved | The transfer stays `removed`: the retrieval's end never writes over it |
| The run folder is gone before its retrieval | Transfer `failed`, with the reason; its log says that no copy of it is left, without an error |
| The app stops between the removal of a retrieved run's folder and its record | The run stays `retrieved`, its removal not noted. A view that reads its files finds the folder gone, and says so without an error |
| The user deleted retrieved files, or takes the run over into another folder | `retrieved` names the files, but the app looks at its disk too: the missing files come again, and the remote copy stays until they are here |
| A session takes the run over, or gives it a new input folder, while another session with the same records retrieves or copies it | Refused with the reason: the files would go to the old folder, and the remote copy could then be removed |
| The destination folder is gone | Transfer `destination_missing`, unless the run was `retrieved` before; "Retrieve into…", or `RunJobs.relocate` to the study's new folder, then retrieve again |
| The app crashed | The local record and the run folders are on disk; Open finds the runs again |
| A run from a newer app | "Started by a newer version", left alone; it can't be taken over |
| Another computer took the run over while it goes on | The next check, or a refused cancel, says so: transfer `taken_over`, and the run goes on for the other computer |
| This computer takes a run back while a check reads it | The holder that the check read may be the one before. A takeover by this app: it is dropped, and the next check reads it again. A takeover by another window of this app, with the same records: the check reads the holder again after it writes `taken_over`, and the run is `sent` again. If the machine doesn't answer then, or has moved or been removed meanwhile, the run stays `taken_over`: take it over again |
| Another app of this computer took the run over | As another computer: the next check, the cancel or the retrieval says "Another app on this computer holds the run", transfer `taken_over` |
| Another computer took the run over | Retrieving refused, "held by <computer>"; transfer `taken_over`. Take it over again to retrieve it here |
| Another computer tried the run again first | The folder of the attempt exists: the retry is refused, and its record forgotten here. Take the other computer's attempt over to follow it |
| Another computer goes on with an attempt that this computer's records don't have, or have as ended, at Retry | The machine refuses the new attempt: `failed`, "take it over to follow it" |
| Two apps take over or retrieve one run at once | One at a time, under the run folder's lock; the last takeover holds the run. A retrieval in progress refuses a takeover |
| The app stops during a takeover, before the run is recorded | This computer holds a run that its records don't follow. "Take over" stays enabled for it on the Machines screen |
| The app stops during a takeover, once the run is recorded | The run is `sent`, not a cut send: its folder stays on the machine. Open follows it if the study has it; else take it over again, which the Machines screen allows. A run recorded here before with a state stays `taken_over`: take it over again |
| `add_to_study` fails during a takeover | The job fails, and this computer holds the run. Nothing is retrieved until it is taken over again |
| Open during a takeover | The takeover goes on, and so do the checks of the machines. Whatever the study opened, a run that has ended is retrieved as soon as the takeover ends |
| Open during a cancel, "Follow again" or a retrieval | The job goes on, and the session looks for the ended runs again as soon as it ends. A retrieval that the connection cuts after the Open doesn't try again itself: this look starts it again |
| The session that takes a run over closes meanwhile, such as a web page | The takeover goes on. Another session of the same app, open or opened since, retrieves a run that has ended as soon as the takeover ends. Another window of the desktop app, which has its own process, does so at its next look, about 2 s later |
| The session that retrieves a run closes meanwhile | A web page: the retrieval goes on in the server. It stops only while it waits for its turn, when the connection drops, or when the server drops the page's session, idle for too long: its last state isn't written then. A window of the desktop app: it stops with the window. A retrieval that stopped leaves the run as it is: another session or window goes on with it at its next look, about 2 s later. Without one, the next Open does |
| A retrieval fails for a reason that ComposeUI HPC doesn't know, such as a defect | Transfer `failed`, with the reason. A run that was `retrieved` before stays so, with the reason. The app reports the error. The retrieval isn't tried again by itself: the user can retrieve the run again |
| This computer can't write the record of a retrieval, such as on a full disk | The run stays as it is, and the app's log has the error. The looks try it again after 2 s, then after a wait that doubles, up to 30 s. An Open tries it again at once. So does the next look once the run was taken over, or has another input folder. It doesn't hold up the other ended runs: each is tried too. When another process keeps the records locked, the others wait for a later look |
| The connection drops during a takeover or a retrieval | The lock goes with the session. `holder` names one computer, whole; nothing is retrieved; try again |
| Another app removes the run folder just before a takeover, a retrieval or a removal | The remote copy is gone: a takeover or a retrieval says so, a removal does nothing |
| An input from an earlier run is gone, still runs, or holds a link out of it, at Run | Run refused before it is recorded, with the reason: `EarlierRunGoneError` for a folder gone, so that the app can send the file as an external input instead |
| An earlier run is removed between the send and the copy, such as while the run waits for its cores | `run.sh` checks again before it copies: `failed`, exit code `91`, the reason in the log; the command never starts. So does a removal during the copy, or just after it, also when `cp` says that it succeeded |
| Cancel during the copy of an input from an earlier run | The copy runs in the background, as the command does: it ends, and the run is `canceled` |

## 14. Views

Compositions of ComposeUI's views, in `composeui_hpc.app.views`, behind the `ui` extra or a
renderer's:

- **`MachinesScreen`**: the machines, add (step by step), edit with its rules, remove, test, export,
  import. Two tabs are about the machine selected: the runs stored on it, in one table sorted by
  folder, with Remove and Take over, and Test connection. A folder that can't be read shows its
  reason. The table shows each folder's size and, above it, the workspace's total with its warning.
  Until ComposeUI's wizard comes, one form dialog adds, edits and imports.
- **`TestConnection`**: the checks and their help, with copy buttons. Until ComposeUI's copy
  button comes, each command is in a field to select. A successful test gives the versions
  found, and shows those that changed. When the app allows it, "Log in…", "Install my key…" and
  "Disconnect" show when they can help (section 8).
- **`MachineSelector`**: machines with their state (reachable, not reachable with the reason,
  checking), checked when the list opens; then the environments, `stable — 18.1.0`, with a
  warning for a version the app wasn't tested with. It opens on the study's choice, found as
  `match_choice` finds it, so that "Choose" without a click keeps it when it is found.
- **`RunTable`**: a `SourceTableView` over the run records, filtered to the study's runs, with
  the number of its last attempt, the machine, the environment, the cores, the execution,
  transfer and connection states each in a column, and the time the state was last read.
  "Cancel run" acts on the run selected.
- **`RunDetails`**: who started the run, where, its command and its inputs, with "Cancel run",
  "Abandon run…", "Follow again" and "Run again on…".
- **`RunAttempts`**: a table of the run's attempts, with their resources, their execution state and
  their transfer state, and Retry. Each row opens on the details of its attempt, such as its
  folder, its native state and its reason, with its log and its Retrieve.
- **`RunLog`**: a `ConsoleView` of the run's log, with "Connection lost, reconnecting…", read
  from its retrieved copy once the run folder is gone. It leaves out the lines in which the solver
  reports its progress and its metrics. A run tried again has a list of its attempts, for the one
  to show: the last one, until the user chooses another.
- **`RunProgress`**: what the solver reports in this log, with the same list of attempts: a
  `ProgressBarView` when it gives its total, and a `ChartView` with a curve per metric (section 19).
- **`TransferDialogs`**: the size confirmation before sending, and the file choice before
  retrieving.
- **`RemoteFiles`**: the files left on the machine, each with a box, with "Retrieve", and "Fetch a
  copy" for a running run. "Remove copies" deletes the copies from the user's computer, "Remove
  from the machine…" the run folder of an ended run.
- **`ResourcesDialog`**: the resources of a request before it runs, checked by its machine: after
  "Run again on…" and the choice of a machine, and for Retry.
- **`SubmissionPreview`**: `run.sh` or the `sbatch` script before it is sent.

They are built from ComposeUI's views only. ComposeUI draws them on Qt, Textual and the web, and
each backend is ComposeUI's: ComposeUI HPC tests their behavior without a backend. A view
that a backend draws wrong is a report to ComposeUI's maintainer (section 2).

- **No plugin system is needed for them.** Each one is a component, as in ComposeUI's "Structure
  an app": a subclass of an existing view, with child views and signals of its own. The app
  imports them: nothing is registered or discovered.
- **Their text is translated by the companion's catalogs**, through ComposeUI's "Catalogs of a
  library" item. Until it lands, an app that is translated puts the companion's text in its own
  catalogs. The runner, which has no ComposeUI, gives Test connection's texts, and why a core
  list is refused, as a template and its values (`Message`): the view translates them.
- **A new widget, which no composition can build, is ComposeUI's work**, through its "A renderer
  extension contract" item. The only candidate here is the workflow graph of section 19, which
  ComposeUI's "A workflow diagram" item covers.

## 15. Security

The first target is one trusted user, and a web app with one service account. These rules hold
from the first version:

- **A run runs any code it is sent**, such as a solver's Python input, as the user's account, or
  the service account on the web.
- **Commands built from lists.** Remote commands are built with `shlex.quote`. Resources and
  options are checked before they reach a command.
- **Trusted inputs said so.** Setup lines and a batch script run as given: the API names them as
  trusted, and the preview shows them.
- **No stored secrets.** Private keys stay on the user's computer, and the companion never copies or
  prints them. Only `install_key` touches them (section 8): `ssh-keygen` reads their public half,
  which goes to the machine, and makes a key without a passphrase when the user has none. Passwords,
  keys and tokens never go in a machine file, a study, a log or the database.
- **Host keys are never accepted by the companion.** `BatchMode=yes` never prompts. When the user
  logs in with `open_connection` or `install_key`, the app shows them the fingerprint, and they
  accept it or not.
- **An answer is never kept.** The password or the code goes from the app's memory to `ssh`, through
  a named pipe: never in a file, an argument, the environment or a log.
- **Private run folders.** Run folders on the machine are made readable by the account only
  (`umask 077`, mode 700), since inputs may hold clients' data. The workspace is checked for it.
- **Inputs stay after their run.** A machine keeps the big ones, readable by the account only
  (section 11), up to `keep_inputs_gb`. For clients' data that must go with the run, the user sets
  it to 0: the next send removes those already there. "Remove kept inputs…" removes them at any
  moment.
- **Names coming back are checked** before anything is written locally (section 11).
- **No pickle.** Results are never read with `pickle` or another format that runs code.
- **Folders of their own.** The companion never deletes a folder it didn't make, and deletes
  nothing without a cleanup rule that the user set or a click. The inputs that a machine keeps are
  copies: they go by themselves, by age, above `keep_inputs_gb` or when a send lacks the space, or
  with "Remove kept inputs…" (section 11).
- **Bounds everywhere.** Polling, command timeouts, retries and log buffers have limits.
- **No surprise run.** A change of a parameter never starts a run. Only an action of the user
  does.
- **Failures kept apart.** A failed transfer is not a failed computation (section 6).

**The web app's service account:**

- A dedicated account on each machine, with access only to its workspace.
- Its key and `known_hosts` are mounted read-only into the container. `ssh` uses them through a
  generated `ssh_config`.
- Any input that the web app runs locally can read that key. So its line in `authorized_keys`
  is restricted to the server:
  `from="<server's address>",no-agent-forwarding,no-port-forwarding,no-X11-forwarding`.
- Without a web login, anyone who can open the web app can use the machines as the service
  account. The per-browser views only prevent mistakes. Real limits come with a login: users,
  access control, ownership of runs per user, separate credentials, quotas.

## 16. Tests

| Level | What it covers |
| --- | --- |
| Unit | Requests, machines, core lists, state changes, events, file lists, tar checks |
| Transport | The fake `ssh` and `wsl.exe`: each error kind, a locked key, a drop after N bytes, timeouts |
| Provider contract | Start, states, cancel, take over: the same tests on each provider |
| Records | Migrations, recovery after a restart, writes from two threads, uncertain submissions |
| ComposeUI | Updates on the main thread, New and Open, closing the app, the UI staying responsive, without a backend: ComposeUI tests its backends |
| End to end | A real `sshd`, a real run, its caps; a real SLURM in a container |

- **The fake `ssh`:** a script put first on `PATH`. It reaches no machine: of the options, it reads
  only those of the shared connection and of the login. It runs the command with `sh -c` in a
  temporary folder that plays the machine. A test makes it fail in a given way. It ships in
  `composeui_hpc.testing`, so that an app tests what it does over SSH without a copy that drifts. A
  fake `wsl.exe` works the same way. With a fake solver, they cover everything but the caps, without
  a network.
- **The `sshd` image:** Debian, OpenSSH server, the tools, `systemd` for `--user` scopes or not,
  and a test key. It runs the end-to-end tests: a real run, sequential, OpenMP and MPI, each
  process's cores checked; a run ended by its time limit; one killed by the memory cap, or
  `uncapped` in cgroup v1; `TMPDIR` honored; a run followed by a second app instance. Marked, so
  that they're skipped without it.
- **The TLA+ specs** of `specs/` model a state that several actors read or change, such as machines,
  apps, sessions, or a run and its cancel, or that a crash can leave half done. A wrong order of
  events there is rare and silent. A model checker tries every order. The first one, `Bookings.tla`,
  holds the core bookings and the start of a run (section 9): two runs never share a core, and a
  command never starts twice. A run whose processes have all ended frees its core, and one that
  computes keeps it, also killed or canceled. The spec leaves out a process with a session of its
  own, one that `KILL` doesn't end, and a `run.sh` slower than 5 minutes whose lock the booking
  can't see (section 9). `RunFolder.tla` holds the run folder, from its send to its removal
  (sections 10 and 11): only the computer that holds a run removes it, a run that goes on keeps its
  folder, a send that fails removes no results, and a canceled run never computes. `Inputs.tla`
  holds the inputs that a machine keeps (section 11): a run never computes with another input than
  the one that its user sent, also when sends, removals, a damaged disk and copies of a cut send
  cross. `Records.tla` holds what the apps of two computers record of a run, and what they decide
  from it (sections 6 and 13): a send that fails removes no results, and the user can always act on
  a run that their computer holds. `Retries.tla` adds the next attempt: two attempts of a run never
  compute at once. `Retrieval.tla` holds the retrieval of an ended run by the sessions of an app,
  and `TwoApps.tla` by two apps of one computer (sections 10 and 11): the last copy of a file never
  goes, the files of a run come into the folder of its study or where the user chose, also after a
  stop, and a run that shows as retrieved without a byte received has its files there. `Queue.tla`
  holds the line of the runs that wait for their cores (section 9): the run started next starts in
  the end, whatever the small runs that come, and none behind it passes it. `MachineEdit.tla` holds
  the edit of a machine while a run starts on it, is taken over or is followed again (section 7): a
  run that this computer follows is where its machine is. `Login.tla` holds the connection that a
  person opens with a password or a code (section 8): the user can close each one that stays open,
  and once a person had to answer, no command tries to log in by itself. `LoginScreen.tla` holds the
  questions that Test connection shows: each answer goes to the question that the user read.
  `AttemptLog.tla` holds the log of a run tried again, as the views read it (section 14): the
  attempt that the user chose stays until a later one comes, and no view says that a log is gone
  while its attempt is sent.
  `RunEnd.tla` holds the end of a run, by itself, at its time limit or by cancels, and the state
  that shows it (sections 9 and 13): a run that succeeded never shows `canceled`, and one that its
  time limit ended shows `timeout`, also when `run.sh` is killed. In both cases, the command gets
  one `TERM`, and a cancel's `KILL` comes only a grace after it, also when `run.sh`, `watch.py` or
  an earlier cancel was killed on the way. A second `TERM` never comes in the grace of an earlier
  one, except from an older app's cancel (section 13). `WindowsStart.tla` and `WindowsEnd.tla` hold
  the start and the end of the runs of this computer under Windows (section 9). `SlurmStart.tla`
  holds the submission of a run to SLURM, its cancel and its removal (section 9): its command starts
  once at most, also when SLURM makes two jobs or starts one again, and never after a cancel.
  `SlurmEnd.tla` holds the end of such a run: the command gets one `TERM` from ComposeUI HPC, and
  the state shown is the true one, though `squeue`, `sacct` and the files are late, each in its own
  way. Runs of the real code are checked against each spec.
- **The fake SLURM** plays `sbatch`, `squeue`, `sacct`, `scancel`, `sinfo` and `scontrol`. A job
  really runs, and a test holds the queue, loses an answer or ends a job. The provider's contract
  tests run on it, and it ships in `composeui_hpc.testing`, as the fake `ssh` does.
- **A SLURM in a container** runs the main cases on the real commands: the options, the queue, the
  signals of a cancel, the limits and the accounts. It doesn't replace a test on a real cluster:
  accounting, file systems and policies differ between sites.
- **The cases found so far**, each a test:
  - two apps booking at once never get the same cores; a stale booking is freed; a small run
    passes a big one; "Start next";
  - the app closed and reopened in each phase; the process killed without `exit_code`;
  - a second app instance takes a run over and retrieves it; the first then shows "remote copy no
    longer exists";
  - a SLURM job that its time limit ended, purged from `squeue` while the app was closed, with no
    exit-code file: `sacct` gives `timeout`; without `sacct`, `unknown`;
  - a `squeue` that fails once, or hangs past its timeout: the connection changes, the jobs keep
    their states;
  - a line of `squeue` that doesn't parse: the jobs keep their states;
  - two readers of the same exit-code file: both get the exit code.
- **Windows and macOS:** the client-side tests (paths, names, tar, help texts) run on Windows in CI,
  and so do the runs of this computer there, its Test connection, the reference app, and an app
  packaged with PyInstaller. On Linux, the runs of this computer run on a fake of the calls of
  Windows, `tests/windows/fake.py`. On macOS, only the tests of the write to the disk
  (`F_FULLFSYNC`), of the login with a password and of the installation of a key run.
- **The runner layer imports nothing from ComposeUI:** a test checks it. The worker module
  imports only the standard library: a test checks it too.

**Before a release:**

- Lint, type checks and tests pass in CI.
- Each provider passes the contract tests, and its docs list what it doesn't support.
- The runner layer imports and runs without ComposeUI.
- Each extra installs and imports alone.
- The views use only ComposeUI's views, which ComposeUI draws on Qt, Textual and the web.
- A provider is called stable only after tests on real machines.

## 17. Packaging

### Which libraries

**The rule:** use a library for a hard problem whose state we don't need to own. Write our own
code where the state is the product: what was sent, what the run is doing, what the app shows.

| Part | Choice | Why |
| --- | --- | --- |
| Runner layer | `attrs`, `cattrs` and `typing-extensions`, no ComposeUI | Apps' runners, scripts and command lines use it without a UI (section 4) |
| App layer | ComposeUI, with its `attrs` and `cattrs` | The records and views are built on it |
| SSH | The system's OpenSSH, as a process | `~/.ssh/config`, the agent and `ControlMaster` exactly; security code that is never our own; testable with a fake `ssh` |
| SLURM provider | Our own, no dependency | Its behavior in failures is the product, and PSI/J's differs (section 9) |
| Python functions as workloads | Submitit | Running a pickled function on a node and returning its result is hard to get right |
| Schedulers other than SLURM | PSI/J, with our provider's rules around it | We have no PBS, LSF or Flux cluster to test our own code on |
| Default folder of the run records | `platformdirs`, or a folder that the app names | Small and stable; the choice is open (section 21) |

A library comes in an extra, for the stage that needs it, never in the base. A new library is
checked before it comes in: its last release, its upper bounds on other libraries (PSI/J caps
`packaging` and `psutil`), and its Python versions against ComposeUI's.

### Extras

| Extra | Contents |
| --- | --- |
| (base) | The runner layer: machines, transports, the providers for a plain machine and for SLURM, transfers, bookings |
| `ui` | The app layer: records, jobs and views on ComposeUI, without a renderer |
| `web`, `pyside6`, `tui` | The app layer with one renderer of ComposeUI, under the name of ComposeUI's own extra |
| `submitit` | Python functions as workloads |
| `psij` | Schedulers other than SLURM |
| `all` | Every extra that is supported |

The SLURM provider needs no extra. The companion uses the same tools as ComposeUI: uv, Ruff, mypy
in strict mode, pytest.

### Layout

A layout to grow into, made a module at a time as the stages need it:

```text
composeui-hpc/
├── pyproject.toml
├── README.md, CHANGELOG.md, LICENSE
├── src/composeui_hpc/
│   ├── __init__.py      # the `hpc` namespace: the public names, imported on first use
│   ├── errors.py        # every error, in one place
│   ├── _pyinstaller/    # the hooks that PyInstaller finds, for a packaged app
│   ├── runner/          # no ComposeUI
│   │   ├── model.py     # machines, environments, requests, runs, states
│   │   ├── cores.py     # core lists in taskset syntax
│   │   ├── machines.py  # the JSON files, export and import
│   │   ├── transport/   # ssh, wsl, local, error kinds
│   │   ├── login.py     # the login of a person, and the connection it keeps
│   │   ├── keys.py      # the installation of the user's key
│   │   ├── providers/   # plain machine, slurm, later psij and submitit
│   │   ├── windows/     # the provider of this computer under Windows, and its watcher
│   │   ├── runfolder.py # run.sh, request.json, state, format versions
│   │   ├── slurm.py     # the options of sbatch, and the command of slurm_remote.py
│   │   ├── slurm_remote.py  # the script that drives SLURM, run by the login node's python3
│   │   ├── watch_remote.py  # watch.py of the run folder, run by the machine's python3
│   │   ├── transfers.py # file lists, tar streams and their checks, the queue
│   │   ├── inputs.py    # the big inputs that a machine keeps for the next runs
│   │   ├── inputs_remote.py  # the script that keeps and gives them, run by the machine's python3
│   │   ├── bookings.py  # cores under flock, the queue of waiting runs
│   │   ├── bookings_remote.py  # the booking script, run by the machine's python3
│   │   ├── locks.py     # file locks of this computer, which a crash releases
│   │   ├── check.py     # Test connection and its help
│   │   ├── hooks.py     # the app's version probe and checks
│   │   ├── reports.py   # reads what a solver reports in its log
│   │   └── worker.py    # report_progress, report_metrics
│   ├── testing/         # the fake ssh and the fake SLURM, for the apps' tests too
│   ├── app/             # ComposeUI (`ui` extra)
│   │   ├── records.py   # RunRecords
│   │   ├── jobs.py      # the jobs that drive the runner
│   │   ├── login.py     # the job of Test connection, which asks the user
│   │   └── views/
│   └── cli.py
├── examples/            # a small solver: local, over SSH, in WSL
├── tests/               # unit, transport, contract, records, composeui, end_to_end
│   └── fake/            # wsl.exe
├── specs/               # TLA+ specs, and the scripts that check them
└── docs/
```

### License

MIT, as ComposeUI. The `LICENSE` file is at the root of the repository, and `pyproject.toml`
declares it (`license = "MIT"`).

## 18. First version

The first version is the smallest one that an app can run real computations with, on a plain
machine over SSH and on this computer:

- The runner layer: machines and environments, the OpenSSH and local transports, Test
  connection, the plain-machine provider with `run.sh`, the caps, the core bookings, sending and
  retrieving with their checks, the run folder with format versions, stored runs and takeover,
  `remote.log`.
- The app layer: `RunRecords`, the jobs that drive the runner, the views of section 14.
- The rules of section 15, and the tests of section 16 but SLURM's.
- The example app: a fake solver run locally and over SSH, with the three hooks. It can be made
  to fail, run long or use too much memory.

**Done when**, against the `sshd` image:

1. The user adds a machine; Test connection tells exactly what to fix for each failure kind.
2. A run is sent, pinned to its cores, followed live, and can be cancelled.
3. Its results are retrieved, with the file choice above the limit, and never half-written.
4. The user closes the app during each phase, opens the study again, and finds the run: still
   running, or ended and retrieved, with no second run.
5. A dropped connection shows as a connection state, never as a failed run.
6. A second app instance takes a run over and retrieves it.
7. Two apps never book the same cores.

Not in the first version: WSL, the inputs that a machine keeps, SLURM, and the stages of section
19.

## 19. Later stages

Each stage starts with its plan, checked against real users' needs. The detail below is a
starting point, not a decision.

### WSL

A `wsl` machine kind and its transport (section 8): staging, `run.sh` with the time and memory
caps, detached runs, following, cancel, retrieving, `remote.log`. No core list: a slot count. No
compression and no size dialogs: same disk. No takeover: one computer. Test connection checks WSL
and the distribution, then steps 3, 5, 6, 7 and 8.

### Reusing unchanged files

Built: see "The inputs that a machine keeps" in section 11. Later: a send that is cut could keep the
files that arrived whole.

### SLURM

The provider of section 9 is built, through the same transports, with SLURM's options (partition,
account, QoS, constraint, and others as they are) in the machine's settings. Later: a `BatchScript`
workload, and fields of `Resources`: a GPU type, an exclusive allocation, temporary storage and CPU
affinity. A plain machine already has its own: `allowed_cores` (section 9).

### Environments

Beyond setup lines: Environment Modules or Lmod, conda environments, an Apptainer image and its
bind mounts.

```python
environment = Environment(
    name="fem",
    path="/home/user/venvs/fem",
    setup="module load gcc openmpi petsc",
    variables={"OMP_NUM_THREADS": "4"},
)
```

### Progress and metrics from the solver

Built. A scheduler knows the job's state, not how far the solver is. The solver reports it:

```python
from composeui_hpc.runner.worker import report_metrics, report_progress

for i in range(iterations):
    solver.step()
    report_progress(current=i + 1, total=iterations, message="Solving thermal system")
    report_metrics(step=i + 1, residual=solver.residual)
```

- **A report is a marked line of the run's log,** such as
  `::chpc:: {"step": 12, "residual": 0.0003}`, not a file of its own. The log already comes live
  from each kind of machine, goes on after a drop, and comes back with the results. So the run
  folder and the providers have nothing more to do, and a solver in any language prints the same
  line. A solver that sends its standard output elsewhere has no reports.
- **`composeui_hpc.runner.worker` imports only the standard library:** it runs on compute nodes, on
  Python 3.6 or newer, also as a file copied beside the solver.
- **With MPI, rank 0 alone reports:** `mpiexec` can mix the lines of the ranks.
- **For a solver that writes only text,** the app gives `RunJobs` a `line_reader`, a class whose
  objects read the progress and the metrics in each line. Each read of a log makes a new object: one
  that counts the iterations starts from zero again.
- **An unknown total is shown as unknown.** A percentage is never guessed from the time spent.
- **`RunProgress` has limits:** 2000 points per curve, 20 curves, and one drawing per second. On the
  web, each drawing sends the whole chart until ComposeUI has "Points added to a series".

Later: the progress of each run in `RunTable`, which needs a read of each log at each check.

### Sweeps and campaigns

```python
sweep = ParameterSweep.grid(temperature=[300, 350, 400], pressure=[1.0, 2.0, 3.0])
campaign = submit_sweep(template=simulation, parameters=sweep, machine="server", max_concurrent=4)
```

- Grids, and lists of explicit combinations.
- A stable ID for the campaign and for each of its runs.
- On a plain machine, the core bookings limit the runs at once. On SLURM, job arrays when the
  cluster allows them; else a bounded number of submissions at once.
- The campaign's state from its runs' states, and each run's details.
- Cancel the campaign, and retry the failed runs only.
- Results gathered in a table, to compare parameters and results.
- Later, sampling and optimization libraries that choose the next parameters.

The campaign is the companion's. A SLURM array is one way to submit it, not its identity.

### Workflows

Dependent steps, such as mesh, then three simulations, then postprocessing, then a report:

```mermaid
flowchart TD
    G[Geometry] --> M[Mesh generation]
    M --> C[Coarse simulation]
    M --> N[Medium simulation]
    M --> F[Fine simulation]
    C --> P[Postprocessing]
    N --> P
    F --> P
    P --> R[Report]
```

Start with SLURM's own dependencies. For caching and complex scheduling, follow a workflow
engine, such as Parsl or Snakemake, and show its runs. The companion never becomes a workflow
engine itself.

### A command line

The runner layer's API, for scripts, batches and diagnosis:

```bash
composeui-hpc machines
composeui-hpc check server
composeui-hpc run request.json --machine server --env stable [--detach]
composeui-hpc runs server
composeui-hpc logs <run-id> --follow
composeui-hpc cancel <run-id>
composeui-hpc retrieve <run-id>
```

It reads the same machine files. Its runs show in the app's records. `check` masks secrets in
its report.

Until this command exists, an app's own command line can call `run_check_command`: it prints the
steps of Test connection with the app's hooks, and returns the exit code. It masks nothing.

### Other schedulers, per-person accounts

- PBS, LSF or Flux through PSI/J, and Submitit for Python functions, only when a user asks and
  a machine is available to test on.
- Per-person accounts in the web app, once ComposeUI has users: each person mapped to their own
  `user@host`. The transport doesn't change.
- Cores read from a booking site, if one has an API.

## 20. Order of the work

**A library of its own, driven by its example.** The companion is built here, in its own
repository, with its own example app and tests. It doesn't wait for an app to build the code
first. The use cases (section 3) check each step's API; they don't decide it alone.

1. Agree on the companion's name and frontiers with the ComposeUI maintainer.
2. The runner layer, a step at a time, each with its tests: the domain model, machines, the local
   transport, the run folder and the plain-machine provider with the example's fake solver, then
   the fake `ssh` and the OpenSSH transport, Test connection, sending and retrieving, the core
   bookings, and the `sshd` image. The steps are in `docs/implementation-guide.md`.
3. Once a remote run works from a script, the first use cases try it: Code_Aster Studio's
   runner uses the runner layer, through the three hooks. What they find changes the API before
   it is called stable.
4. The app layer: `RunRecords`, the jobs and the views, in the example app.
5. Move the checking loops to ComposeUI's "Repeating jobs" and "Services of the app" when they
   land.
6. The stages of section 19, one at a time. Each one starts when a use case needs it. SLURM came
   first, then the inputs that a machine keeps. WSL is next.

## 21. Open questions

- **Unpacking on old patch releases.** `tarfile`'s extraction filters (`filter="data"`) exist
  from Python 3.9.17, 3.10.12 and 3.11.4. The companion supports 3.9 (section 4). Its own checks
  always run, and on an older patch release it refuses to retrieve, without an unsafe fallback.
  To decide: is the refusal acceptable, or should the companion check each member itself
  thoroughly enough to unpack without the filter?
- **`systemd-run --user`** needs a user session (`loginctl enable-linger`) on some machines, and
  cgroup v2 on all, except for root. How many have both decides how often memory is capped.
  Elsewhere, an administrator can give the account a cgroup (`memory_cgroup`): how many will is not
  known.
- **Waiting between two apps** isn't first in, first out: the first app to find free cores gets
  them. Fine while one person rarely runs from two computers at once.
- **Notifications on the web** need the tab open, without a service worker.
- **Where `runs_location` points.** A folder of the user's data, or beside the study. The first
  keeps the runs when a study is copied; the second moves them with it.

## 22. References

- A use case: Code_Aster Studio, "Running studies on other machines over SSH",
  `research/ssh-runner-plan.md`
- [OpenSSH `ssh_config`](https://man.openbsd.org/ssh_config)
- [`tarfile` extraction filters](https://docs.python.org/3/library/tarfile.html#extraction-filters)
- [SLURM commands](https://slurm.schedmd.com/man_index.html)
- [SLURM job state codes](https://slurm.schedmd.com/job_state_codes.html)
- [SLURM accounting (`sacct`)](https://slurm.schedmd.com/sacct.html)
- [SLURM job arrays](https://slurm.schedmd.com/job_array.html)
- [PSI/J](https://github.com/ExaWorks/psij-python)
- [Submitit](https://github.com/facebookincubator/submitit)
- [Parsl](https://parsl-project.org/)
- [Snakemake](https://snakemake.github.io/)
