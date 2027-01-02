# Implementing ComposeUI HPC: a guide

This guide turns `ROADMAP.md` into steps you can build one at a time. Every step ends with
something you can run and test. The section numbers (§) point to the roadmap.

## 0. Before you start: three decisions

1. **A library of its own.** ComposeUI HPC is built here, for any app that runs a solver
   elsewhere. Code_Aster Studio is one use case among others, not the place where the code
   starts. What this means:
   - **The examples drive the API.** `examples/` holds the reference app: a small fake solver
     (a Python script that writes a log, uses N threads, writes result files and can be made to
     fail, run long or use too much memory), run locally and over SSH. Each step's API is
     checked against it first.
   - **Nothing solver-specific in the library.** A solver enters only through the three hooks of
     §3: the command, the version probe, the extra checks. If a step needs a word like
     `export`, `.comm` or `run_aster`, it belongs to the app, behind a hook.
   - **Use cases check the API, they don't shape it alone.** Write each use case's needs as a
     short sketch: Code_Aster Studio, and a second kind of app, such as a Python script or an
     OpenFOAM case. Add an API only when it serves more than one of them, or when the example
     needs it.
   - Build **only what the first version needs (§18)**. A public API is harder to take back
     than to add.

2. **Python version: 3.9, like ComposeUI.** The companion supports every Python that ComposeUI
   supports. This has three effects:
   - `filter="data"` only exists from 3.9.17 and 3.10.12 (§21). Our own member checks (step 8)
     always run. Where `hasattr(tarfile, "data_filter")` is false, the retrieval is refused with
     a message that names the running Python and the release needed for each series: "Python
     3.10.6 can't unpack results safely. Use Python 3.9.17, 3.10.12, 3.11.4 or a later release of
     the same series, or Python 3.12 or newer." There is no unsafe fallback.
     CI runs one old patch release (3.9.16) to test the refusal.
   - **No `X | Y` in annotations that `cattrs` reads.** `cattrs` evaluates the annotations at
     runtime, and `int | None` fails on 3.9 even with `from __future__ import annotations`. In
     the `attrs` classes, use `Optional[int]`, `Union[...]`, `Tuple[...]` and `Dict[...]` from
     `typing`. Everywhere else, `from __future__ import annotations` makes `X | Y` safe. Ruff's
     `UP007` rule would rewrite them, so leave it off.
   - No `match`, no parenthesized context managers, no `zip(strict=True)`, no
     `itertools.pairwise`, no `tomllib` (§4 already uses JSON). Set Ruff's and mypy's targets to
     3.9 so that they catch these.
3. **Python on the machine.** The core bookings (§9) need "read, compute, write" in one command
   under `flock`. In plain `sh` that is fragile. A short standard-library Python script, sent on
   the standard input and run with `python3 -c` under the lock, is much simpler (step 9). So Test
   connection checks `python3` with the other tools (§8, step 7). Machines that run a Python
   solver have it anyway.

## 1. Project setup

`pyproject.toml` holds the project, its extras, its groups and the settings of the tools: read it
there rather than here. Its choices that cost a day to find:

- **`requires-python = ">=3.9"`**, and `.python-version` at `3.9`, so that you develop on the
  oldest version. CI runs each Python from 3.9 to 3.15, and 3.9.16 for the tar refusal (§21).
- **The base dependencies are `attrs`, `cattrs` and `typing-extensions` only.** ComposeUI comes in
  the `ui` extra, or with a renderer in `web`, `pyside6` or `tui`, below its next minor version
  (§5, §17). `[tool.uv.sources]` takes a commit of its repository while the code needs a change that
  no release has.
- **Ruff selects `ALL`, with lines of 100 characters.** It ignores `UP007` and `UP045`: keep
  `Optional[...]` and `Union[...]` in the `attrs` classes, because `cattrs` evaluates their
  annotations at run time, and `X | Y` fails there on 3.9.
- **The `sshd` marker** marks the end-to-end tests, which skip without the `sshd` image.

Also create `src/composeui_hpc/{runner,app}/__init__.py`, and add `py.typed`.

**First test**, `tests/test_boundaries.py` (§4, §16). It walks `composeui_hpc/runner/**.py` with
`ast` and fails if any of them imports `composeui` or `composeui_hpc.app`. Write it now, while it
passes for free.

```bash
uv sync --group dev --extra ui
make check test
```

## 2. The build order

Build a vertical slice on the **local transport** first, then add SSH. The fake `ssh` of §16 runs
the command with `sh -c` in a temporary folder, so once `run.sh` works locally it nearly works
over the fake `ssh`.

| Step | Module | Result you can see |
| --- | --- | --- |
| 1 | `runner/model.py` | Requests and states round-trip through JSON (done) |
| 2 | `runner/machines.py` | `machines.json` loads, core lists parse, export leaves out personal values (done) |
| 3 | `runner/transport/` | `LocalTransport` and `SSHTransport` run `echo` and move a tar (done) |
| 4 | `runner/runfolder.py` | `run.sh` and `request.json` are generated and checked in tests (done) |
| 5 | `runner/providers/plain.py`, `examples/solver.py` | The fake solver runs detached locally: it is followed, cancelled, and survives the test process (done) |
| 6 | `testing/` | The fake `ssh` fails as OpenSSH does, and a drop never fails a run (done) |
| 7 | `runner/check.py` | Test connection, with each failure kind and its help (done) |
| 8 | `runner/transfers.py` | Send, retrieve, safe unpacking, `.partial/` (done) |
| 9 | `runner/bookings.py` | Two concurrent bookings never overlap (done) |
| 10 | `tests/sshd/` | End to end on a real `sshd`: caps, timeout, out of memory (done) |
| 11 | `runner/providers/plain.py` | The stored runs are listed; a second app takes a run over and retrieves it (done) |
| 12 | `app/records.py`, `app/jobs.py` | `RunRecords`, `RunJobs`: start, check, recovery on `loaded` (done) |
| 13 | `app/views/` | The views of §14 in a small example app, with Cancel, the log streams, the retrieval and Retry (done) |
| 14 | `examples/app.py` | The reference app: the fake solver, locally and over SSH, with the three hooks (done) |
| 15 | `runner/transfers.py`, `app/jobs.py` | The app's files in the run folder, and an input's path on the machine (done) |
| 16 | `runner/machines.py`, `app/views/machines.py` | The local machine's settings: workspace, cores and environments (done) |
| 17 | `runner/machines.py`, `runner/providers/plain.py` | The local machine on Windows: its paths, and its runs refused by the plain provider (done) |
| 18 | `runner/windows/` | Runs on this computer under Windows, from a script (done) |
| 19 | `runner/windows/`, `app/`, `_pyinstaller/` | Test connection, the app and the packaged apps on this computer under Windows (done) |
| 20 | `runner/providers/slurm.py`, `runner/slurm_remote.py` | Runs on a SLURM cluster: a command starts once at most, and its end is the true one (done) |
| 21 | `runner/worker.py`, `runner/reports.py`, `app/views/progress.py` | A solver's progress and metrics show live, from its log (done) |
| 22 | `runner/inputs.py`, `runner/inputs_remote.py` | A big input that the machine already has isn't sent again (done) |

Steps 1 to 11 need no ComposeUI. After step 8 the runner is usable from a script, by any app.

## 3. Step by step

### Step 1: the domain model (§6)

Done: `runner/model.py` and `runner/serialization.py`.

- Frozen `attrs` classes, `@attrs.frozen`, with tuples instead of lists so they stay hashable
  (`RunRef` is a dict key in `Provider.states`).
- One `cattrs.Converter`, `CONVERTER`, in `runner/serialization.py`, built with
  `forbid_extra_keys=True`, and hooks for `PurePosixPath` and `datetime` (ISO 8601, written in
  UTC). `cattrs` reads and writes the enums by their values without a hook. `to_json` and
  `from_json` turn an object into JSON text and back; `from_json` raises `UnreadableError`.
- The classes:
  - `Machine` and `Environment` (§7). A machine's `kind` is one class per kind, `Local`, `SSH`,
    `Slurm` or `WSL`, with only the fields of that kind: an `SSH` machine can't be written without
    its address and cores. `MachineKind` names the kinds as `machines.json` stores them.
  - `Resources`: `threads` (from 1), `ranks` (0 for a program without MPI), `memory_mb` and
    `time_limit_s` (`None` sets no limit), and `allowed_cores` (`None` allows all the machine's
    cores; step 9). On a SLURM cluster, nodes and GPUs are options of the machine (step 20).
  - `Command`: `program` and `arguments`, never one shell string.
  - `RunRequest`: `machine` and `environment` by name, `command`, `input_folder`, `resources`,
    `external_inputs`, `exclusions`. The input paths are `LocalPath`, a `NewType` of `str`: a
    `Path` read on another system changes (Windows writes `/home/user/case` back as
    `\home\user\case`), and mypy still tells them apart from other text. Step 8 makes them a
    `Path` where it opens the files.
  - `Run`: `id`, `request`, `computer`.
  - `Attempt`: `run_id`, `number` (from 1), the effective `request`, `folder` on the machine.
  - `RunRef`: `machine`, `folder`. The SLURM provider finds a job by its name (step 20).
- The states are `enum.Enum`s with string values: `ExecutionState`, `TransferState`,
  `ConnectionState`. A `RunState` is one observation of the execution by a provider:
  `execution`, `observed_at`, then `native`, `reason`, `exit_code` and `cores`, which may be
  `None`.
- `new_run_id(now)` gives run IDs a time prefix, such as `20261128-142501-3f9a2c7e`: they sort
  in order and are readable in a folder listing. The caller gives the time, so tests set it.
  The 8 random hex digits make a collision rare, even in a sweep. A collision is still possible,
  so steps 4 and 11 check for it: then a collision costs a retry, never two runs mixed up.
- `FORMAT_VERSION = 1`. `to_versioned_json` writes `format_version` as the first key, and
  `from_versioned_json` reads it before the rest (§10). A newer version raises
  `NewerFormatError`, a kind of `UnreadableError` that keeps the version, so the app can show
  "Started by a newer version". `request.json`, `state` and the bookings use these (steps 4 and
  9).
- `Resources.check(supported)` raises `UnsupportedResourcesError` with every field that is set
  but not supported, instead of dropping it (§6). A field left at its default is never refused.
- Left for later, each with a default so that older files still read: `RunRequest`'s
  parameters, `Attempt`'s provenance (§6: it needs steps 2, 4 and 9), and the request state
  `cancel_requested` (with cancel).
- Left for later: `RunState.exit_code` belongs to an ended run
  only, and nothing stops a `running` state with one. Split `RunState` into a run that goes on
  and a run that has ended, which alone has `exit_code`.

Pitfalls:

- **A naive `datetime` is refused**, on write and on read. Written as UTC, a time without a zone
  could be hours off.
- **`cattrs` converts by default instead of refusing.** It calls `str()`, `bool()` and `int()`
  on any value, and reads any iterable as a tuple: `"compress": "false"` reads as true, and
  `"setup": "module load x"` as one line per character. `CONVERTER` has strict hooks for `str`,
  `bool`, `int` and homogeneous tuples, which must be JSON lists.
- **`bool` is an `int` in Python.** `format_version: true` would pass an `isinstance(v, int)`
  check, so the check refuses `bool` explicitly.
- **A state left out of a decision is a silent bug.** `ExecutionState.ended` names every state,
  then calls `assert_never`: mypy refuses a new state that is in neither list. A `frozenset` of
  the ended states would make a new state "not ended" without a word, and `wait` would wait for
  it until its timeout. Write each decision on a state enum in this form, also
  `check.py`'s answer to each `SSHErrorKind`. Coverage skips the `assert_never` line.
- **`cattrs` replaces a `ValueError`'s message with "invalid value".** `UnreadableError` keeps
  the message instead, through `transform_error`'s `format_exception`: a stored `threads: 0`
  reports "'threads' must be >= 1: 0 @ $".

Tests: round-trip every class; read a hand-written stored form, which a round trip alone doesn't
check; reject unknown keys, also in a nested class; check that a newer `format_version` is
refused before the other keys; refuse naive times.

### Step 2: machines (§7)

Done: `runner/cores.py` and `runner/machines.py`.

- `parse_cores("0-7,32-39") -> tuple[int, ...]`, and the reverse `format_cores`, in
  `runner/cores.py`: `serialization.py` needs them, and `machines.py` imports
  `serialization.py`. Reject duplicates, reversed ranges, empty lists and items, and cores above
  `MAX_CORE` (a typo such as `0-150000000`), with `CoreListError`. Its `message` and its `help`
  are `Message`s (`runner/hooks.py`), which the machine's dialog translates. `machines.json` stores
  the cores of a machine's kind as this text, which is easy to edit by hand (§7). The fields
  of the kind sit beside the machine's own in the file, as a user writes them: a hook of
  `serialization.py` reads them into the kind's class, and its errors name the field's path,
  such as `$.machines[0].address`.
- `load_machines(path, local)`, `save_machines(path, local, machines)`, and
  `update_machines(path, local, change)`, which applies `change` to the file as it is now. All three
  hold `machines.json.lock` (`fcntl.flock`, or `msvcrt.locking` on Windows), so two apps never erase
  each other's edit; the app edits with `update_machines`. A file the app can't write beside is read
  without the lock. The save writes atomically: write `machines.json.tmp`, `fsync` it, then
  `Path.replace`. `local` is given by the app, which names its folders: it is always added first and
  never saved whole (step 16 saves the user's settings of it). `machines.json` is a versioned file,
  `{"format_version": 1, "machines": [...]}` (step 16 adds `"local"`): a save refuses to replace a
  newer version's file, and replaces one that can't be read. `check_machines` refuses, with
  `MachinesError`, two machines or two environments of one machine with the same name, cores that
  can't be written and read back, and a relative `workspace`, `tmpdir` or `memory_cgroup`: the
  machine would read it from a folder that nobody chose. The local machine's folders may start with
  a drive, as this computer's do on Windows; a `memory_cgroup` never does. A remote machine without
  an address or cores can't be written: its kind's class needs them, and a file that lacks them is
  unreadable. The save and the update check with `local`, so that no app writes a file that won't
  load; the load also refuses a saved local machine. The load's errors start with the file's path.

  Pitfalls:
  - **A lock around the write alone doesn't prevent a lost edit.** The edit is lost when an app
    writes back the list it loaded minutes earlier. So the change is a function applied to the
    file read under the lock.
  - **Never delete the lock file.** Two apps could then lock two different files.
  - **On Windows, a file open in another process can't be replaced.** Reading under the lock
    keeps the companion's own readers out of the way of `Path.replace`.
  - **`msvcrt.locking(LK_LOCK)` gives up after about 10 s.** Retry until it succeeds, as
    `flock` waits.
- `export_machine(machine) -> str` and `import_machine(text) -> SharedMachine` (§7: no user name,
  workspace or cores). `SharedMachine` holds the shared fields only, so a field added to `Machine`
  stays out of exports until it is added there. `memory_cgroup` is there: it is the administrator's,
  the same for each account. An empty one is left out of `machines.json` and of an export, which
  keep their format. With one, `machines.json` is in format 4 and an export in format 2, so that an
  older version reports a newer version's file. After an import, the user fills in the rest:
  `shared.to_machine(workspace=..., cores=..., user=...)`. `address_without_user` strips `user@`,
  also from `ssh://user@host:port`. The local machine is neither exported nor imported.
- `choose_machine(machine, environment) -> MachineChoice` is what a study saves: names, the host
  without the user name, and an `EnvironmentChoice` with the environment's name and version, so
  that no version is written without its environment. `match_choice(choice, machines)` finds the
  machine by host, then by name (among machines of one host, the same name wins), and the
  environment by name, then by version. It returns a `ChoiceMatch`, or `None` when no machine
  matches, and no environment when none matches: the app says so. `host_differs` marks a machine
  found by name on another host, so the app asks before it runs there. `to_machine` puts the user
  name into an `ssh` address only, in place of any user name already there.
- The editing rules (refuse while runs are active) need the records, so they belong to the app
  layer. Here, `diff_machine(old, new) -> set[str]` gives the changed fields. The fields of the
  kind are named as fields of the machine (`address`, `cores`); `kind` is named only when the
  machine changes kind.
- `transport_for(machine) -> Transport` makes the transport from the machine's kind, with
  `isinstance` and `assert_never`. It is a function of `machines.py`, not a method of `Machine`:
  `model.py` and `transport/` don't import each other. A WSL machine raises `MachinesError`
  until the WSL transport lands.

### Step 3: transports (§8)

Done. The package `runner/transport/` holds:

- `base.py`: `Completed`, `LocalFile` and the `Transport` protocol of §8.
- `process.py`: `ProcessTransport`, the base of the two transports. It runs each command as a
  process on this computer, and moves files with `tar` through its standard input or output.
- `local.py`: `LocalTransport`, which runs the argv itself, without a shell.
- `ssh.py`: `SSHTransport` and `control_folder()`, the folder of the shared connections.
- `errors.py`: `SSHErrorKind`, `classify_ssh_error()`, and the errors `CommandTimeoutError`,
  `ConnectionFailedError` and `TransferError`, all `TransportError`s.
- `remotelog.py`: `LoggingTransport`, which writes `remote.log` (§11).

The protocol has `stdin=` and `progress=` beyond the first sketch of §8: the bookings script
needs a standard input, and §11 needs a byte counter. `stdin`, not `input`, which is a
built-in. `receive_tar` gives the stream to a `consume` function: the safe unpacking of step 8
plugs in there.

Pitfalls:

- **`ssh` joins its arguments with spaces**, and the remote shell parses the result again. So
  always pass one string, `shlex.join(command)`, never the list as separate argv items. Put
  `--` before the target, not after it: a target that starts with `-` is then never an option.
- **The `ControlPath` length limit.** A Unix socket's path is limited to 104 bytes on macOS
  and 108 on Linux; `ssh` fails with "ControlPath too long" past it. `control_folder()` uses
  `$XDG_RUNTIME_DIR/chpc`, or `/tmp/chpc-<uid>` when that is too long or the runtime folder is
  gone (WSL can end the account's session and remove it), and `%C` (a hash). It
  refuses a folder that isn't the account's or not mode 700. Windows has no `ControlMaster`.
- **`ControlPersist` didn't block `subprocess.run`.** The first `ssh` starts the master in
  the background, and a master that kept the error output open would make the caller wait
  60 s. Checked against a real `sshd` with OpenSSH 8.9: the first call took 0.13 s, the next
  ones 7 ms.
- **A person logs in through `runner/login.py`** (§8). Its rules are those of `specs/Login.tla`.
  `ssh` runs `true`, not `-N`: a second login would otherwise stay open without the socket, and
  nothing could close it. The question and the answer go through two named pipes, in a private
  folder beside `SSH_ASKPASS`'s program: `ssh` closes the descriptors that it inherits, and the
  `ssh` of a `ProxyJump` shares neither the input nor the error output of the first one. The program
  opens each pipe without a wait, then keeps one end only: an app that crashes ends it. A machine
  writes its questions: the program removes the character that ends one, and only the first words of
  `ssh` make a question about a host key.
- **`runner/keys.py` reads the keys with `ssh-keygen -y -P ""`:** it gives the public half, also
  without the `.pub` file, and fails on a key with a passphrase instead of asking. `ssh -G` gives a
  line `identityfile` for each key that `ssh` offers, also for a file that doesn't exist.
- **`ConnectTimeout` also counts the login on a gateway:** the machine behind it answers only after.
  `open_connection` makes it longer when `ssh -G` shows a `ProxyJump` or a `ProxyCommand`. A first
  value of `none` changes nothing: `ssh` then keeps the next one.
- **`ControlPersist` hides the error output of a `ProxyCommand`.** So a command that must not
  connect by itself sets it to `no`: its `ProxyCommand` writes the line that gives `login_needed`.
  The path of the socket comes from `ssh -G`, without the `ProxyCommand`: a newer OpenSSH also
  hashes the `ProxyJump` into `%C`, and a `ProxyCommand` removes it.
- **A command without `stdin` gets an empty one**, never the app's: in a terminal app, `ssh`
  would read its keys.
- **Error kinds** come from `ssh`'s exit code 255 plus its stderr. `classify_ssh_error(stderr)`
  is a pure function, tested against the real samples of `testing/ssh_errors/`, from
  OpenSSH on Linux and on Windows. `.gitattributes` keeps their bytes: Windows writes CRLF,
  and translates the system's reasons in its code page. A locked key gives the same output as
  a refused login; only `ssh -v` tells it (§8), which step 7 needs.
- **A consumer that stops before the end of a received stream** would leave `tar` blocked on a
  full pipe: `receive_tar` reads the rest.
- **A remote `tar` that fails early**, such as on a missing folder, closes its standard input:
  `send_tar` then gets `BrokenPipeError`, and reports `tar`'s error instead.
- **Remote paths** are always `PurePosixPath`. Never build one with `Path` or `os.path`.
- **`remote.log`** records the command, time, duration, exit code and error output (cut past
  4000 characters), and the bytes of each transfer. It leaves out standard input and output.
  An entry that can't be written is left out with a warning: raised, its error would make a send
  that worked remove its folder.

Tests: `tests/test_transport.py` runs the same tests on `LocalTransport` and on `SSHTransport` over
a minimal fake `ssh` (`testing/_ssh.py`, which runs the command with `sh -c`): arguments through the
remote shell (a Hypothesis property), standard input, timeouts, tar both ways and their failures.
`tests/test_ssh_transport.py` checks the exact `ssh` command line and the sockets' folder;
`tests/test_ssh_errors.py` the samples; `tests/test_remote_log.py` the log; `tests/test_login.py`
and `tests/sshd/test_login.py` the logins of a person; `tests/test_keys.py` and
`tests/sshd/test_keys.py` the installation of a key. The fake `ssh`'s failure modes came with step
6.

### Step 4: the run folder and `run.sh` (§9, §10)

Done: `runner/runfolder.py`.

- `RequestFile`: what `request.json` holds, the `attempt` and the `computer` that started it.
  It is written with `to_versioned_json`, so a newer app's file reads as "started by a newer
  version". The run's cores are in its `cores` file, written by the booking (step 9).
- `FolderState`: the values of the `state` file, `sent`, `running` and `ended`. `state` holds
  one word: its format is the format of `request.json` (§10).
- `run_script(request_file, environment, tmpdir, *, memory_cgroup=None) -> str`: the text of
  `run.sh`, filled with `shlex.quote`d values. `watch.py` runs the command, with the
  time limit or `-`. With `memory_mb` comes a cgroup under `memory_cgroup`, else
  `systemd-run --user`. `taskset` is always there: every run is booked. A provider that
  can't apply a cap refuses the request first, with `Resources.check`.
- `runner/watch_remote.py` is the script `watch.py` of the folder: it runs the command, ends it at
  its time limit or by a cancel, and writes how it ended. It is like the booking script of step 9:
  Python 3.6 or newer, the standard library, ASCII.
- `create_run_folder(transport, request_file, script, *, timeout, ...)`: one command makes the
  folder, its `run/`, an empty `lock`, `holder`, `cannot_start`, `request.json`, `run.sh` and
  `watch.py`, readable by the account only. The files come as a tar stream on standard input. It
  raises `RunFolderExistsError` when the folder exists, and `RunFolderError` when it can't be made,
  such as without a workspace.
- The same command refuses an attempt that must not start (§10), with `RunFolderError`: the file
  `.never-sent-<name>` is there, an earlier attempt goes on, or a later one is on the machine.
  - Pitfall: two computers can make two attempts at once. Each makes its own folder first, with its
    `request.json`, and reads the others last: one at least then finds the other.
  - Pitfall: a folder without `request.json` can be what a cut send left. It would refuse every
    later attempt, so it doesn't count.
  - Pitfall: version 0.1.0 could leave the folder of a failed send, then make the next attempt. It
    would refuse every later attempt too. So Retry first removes the folder of each earlier attempt
    whose send ended without a launch, not only the last one's.
- Writing `state=sent` and starting `run.sh` are step 5's (`PlainProvider.start`): with step 8,
  the inputs are sent between the creation and `sent`.

The generated `run.sh`, for a run with each cap. The snapshot in `tests/test_runfolder.py`
(`test_run_sh_matches_its_snapshot`) is the reference:

```sh
#!/bin/sh
# composeui-hpc wrapper, format 1
umask 077
chpc_dir=/scratch/user/my-app/20261128-142501-3f9a2c7e
chpc_put() { echo "$2" > "$chpc_dir/$1.tmp" && mv -f "$chpc_dir/$1.tmp" "$chpc_dir/$1"; }
chpc_lives() {
  chpc_stat=; { read -r chpc_stat < "/proc/$1/stat"; } 2>/dev/null
  case ${chpc_stat##*) } in
    ''|X*) return 1 ;;
    Z*) set -- ${chpc_stat##*) }; [ "${18}" -gt 1 ] ;;
  esac
}
chpc_left() {
  chpc_pids=; chpc_count=0
  for chpc_p in $(pgrep -s "$$"); do
    if [ "$chpc_p" != "$$" ] && chpc_lives "$chpc_p"; then
      chpc_pids="$chpc_pids $chpc_p"; chpc_count=$((chpc_count + 1))
    fi
  done
  [ -n "$chpc_pids" ]
}
chpc_end_left() {
  chpc_n=0; chpc_alone=10
  if [ -e "$chpc_dir/term_sending" ] || [ -e "$chpc_dir/term_sent" ]; then chpc_alone=$1; fi
  while chpc_left && [ "$chpc_n" -lt "$chpc_alone" ]; do chpc_n=$((chpc_n + 1)); sleep 0.1; done
  [ -n "$chpc_pids" ] || return 0
  [ "$chpc_count" -eq 1 ] && chpc_what="1 process" || chpc_what="$chpc_count processes"
  echo "The run left $chpc_what in the background: ended with it, to free its cores."
  if [ ! -e "$chpc_dir/term_sent" ]; then
    touch "$chpc_dir/term_sending" 2>/dev/null || :
    for chpc_p in $chpc_pids; do
      kill -TERM "$chpc_p" 2>/dev/null || :
    done
    touch "$chpc_dir/term_sent" 2>/dev/null || :
    [ "$chpc_alone" -eq 10 ] || chpc_n=0
  fi
  while chpc_left && [ "$chpc_n" -lt "$1" ]; do chpc_n=$((chpc_n + 1)); sleep 0.1; done
  while [ -n "$chpc_pids" ] && [ "$chpc_n" -lt $(($1 + 50)) ]; do
    kill -KILL $chpc_pids 2>/dev/null || :
    chpc_n=$((chpc_n + 1)); sleep 0.1; chpc_left || :
  done
  return 0
}
chpc_finish() {
  if [ ! -e "$chpc_dir/command_ended" ]; then
    [ -z "$chpc_cancel" ] || chpc_put canceled 1
    chpc_put command_ended "$1"
  fi
  if [ -e "$chpc_dir/canceled" ] || [ "$1" -eq 124 ] ||
    [ -e "$chpc_dir/term_sending" ] || [ -e "$chpc_dir/term_sent" ]; then
    chpc_end_left 300
  else
    chpc_end_left 50
  fi
  chpc_put exit_code "$1"; chpc_put state ended
}
chpc_setup_ended() {
  [ -n "$chpc_setup" ] || return 0
  set +eu; unset IFS
  echo "The environment's setup lines ended the run (exit code $1): the command never started."
  [ ! -e "$chpc_dir/cancel_requested" ] || chpc_cancel=1
  chpc_finish 92
}
chpc_sync() {
  sync -d "$@" 2>/dev/null || python3 -c 'import os, sys
[os.fsync(os.open(path, os.O_RDONLY)) for path in sys.argv[1:]]' "$@" 2>/dev/null
}
chpc_cancel=
chpc_child=
chpc_ended=
chpc_on_signal() {
  [ -n "$chpc_child" ] || [ -e "$chpc_dir/pid" ] || exit 1
  touch "$chpc_dir/cancel_requested"
  [ -z "$chpc_ended" ] || return 0
  chpc_cancel=1
  [ -z "$chpc_child" ] || chpc_end_child
}
chpc_end_child() {
  chpc_watch=$(cat "$chpc_dir/watch_pid" 2>/dev/null) &&
    kill -TERM "$chpc_watch" 2>/dev/null || kill -TERM "$chpc_child" 2>/dev/null
}
trap chpc_on_signal TERM INT HUP
chpc_wait() {
  wait "$chpc_child"; chpc_code=$?
  while kill -0 "$chpc_child" 2>/dev/null; do wait "$chpc_child"; chpc_code=$?; done
  wait "$chpc_child" 2>/dev/null; chpc_again=$?
  [ "$chpc_again" -eq 127 ] || chpc_code=$chpc_again
}
command exec 9>> "$chpc_dir/lock" && flock 9 && [ -e "$chpc_dir/request.json" ] || exit 90
chpc_put boot_id "$(cat /proc/sys/kernel/random/boot_id 2>/dev/null)" && chpc_put pid $$ || {
  rm -f "$chpc_dir/launched"; exit 1; }
chpc_sync "$chpc_dir/pid" "$chpc_dir"
exec 8>&- 9>&-
cd "$chpc_dir/run" || { chpc_finish 90; exit 90; }
exec >> "$chpc_dir/run/log" 2>&1
chpc_put state running

chpc_python=$(command -v python3)
chpc_libraries=${LD_LIBRARY_PATH-} chpc_preload=${LD_PRELOAD-}
chpc_setup=1
trap 'chpc_setup_ended "$?"' EXIT
# the environment's setup lines, as given (trusted)
module load openmpi/4.1
set +eu; unset IFS; chpc_setup=
trap chpc_on_signal TERM INT HUP

export OMP_NUM_THREADS=4 TMPDIR=/local/tmp PATH=/opt/solver/18.1.0/bin:"$PATH"
export OMPI_MCA_hwloc_base_binding_policy=none HYDRA_BIND=none
export PRTE_MCA_hwloc_default_binding_policy=none

# the memory cap, where systemd-run --user sets it: the run goes on without it elsewhere
case $(timeout 10 systemd-run --help 2>/dev/null) in
  *--expand-environment*) chpc_literal=--expand-environment=no ;;
  *) chpc_literal= ;;
esac
if timeout 10 systemd-run --user --scope --quiet -p MemoryMax=8192M -p MemorySwapMax=0 \
    $chpc_literal -- sh -c 'p=$(sed -n "s/^0:://p" /proc/self/cgroup)
[ -n "$p" ] && read -r v < "/sys/fs/cgroup$p/memory.max" && [ "$v" != max ] && exit 0
s=$(sed -n "s/^[0-9]*:name=systemd://p" /proc/self/cgroup)
m=$(sed -n "s/^[0-9]*:memory://p" /proc/self/cgroup)
[ -n "$m" ] && [ "$m" = "$s" ] && read -r v < "/sys/fs/cgroup/memory$m/memory.limit_in_bytes" &&
  [ "$v" -lt 9000000000000000000 ] && exit 0
echo "systemd-run works, but sets no memory limit here."; exit 3' >/dev/null 2>&1; then
  set -- systemd-run --user --scope --quiet --unit=chpc-20261128-142501-3f9a2c7e-1 \
    -p MemoryMax=8192M -p MemorySwapMax=0 $chpc_literal --
  chpc_put memory_cap systemd
else
  set --
  echo "The memory isn't capped: systemd-run --user can't cap it on this machine."
  chpc_put memory_cap uncapped
fi
if [ -n "$chpc_cancel" ] || [ -e "$chpc_dir/cancel_requested" ]; then
  chpc_cancel=1; chpc_finish 143; exit 143
fi
LD_LIBRARY_PATH="$chpc_libraries" LD_PRELOAD="$chpc_preload" \
  "$chpc_python" -I -S "$chpc_dir/watch.py" 3600 30 $$ \
  "${LD_LIBRARY_PATH+LD_LIBRARY_PATH=$LD_LIBRARY_PATH}" \
  "${LD_PRELOAD+LD_PRELOAD=$LD_PRELOAD}" \
  "$@" \
  taskset -c "$(cat "$chpc_dir/cores")" \
  python3 solver.py 'case one.json' </dev/null &
chpc_child=$!
[ -z "$chpc_cancel" ] || chpc_end_child
chpc_wait
chpc_ended=1
! chpc_n=$(cat "$chpc_dir/command_ended" 2>/dev/null) || chpc_code=$chpc_n
chpc_finish "$chpc_code"
```

Why it looks like this:

- **The command runs in the background,** and `run.sh` waits for it: a trap runs only between two
  commands, so a command in the foreground would hold the cancel's `TERM` until its end. A cancel
  sends `kill -TERM <pid of run.sh>`, and `pkill -KILL -s <sid>` after the grace period.
- **`sh` runs no `EXIT` trap when a signal kills it.** That is why `chpc_finish` is called
  explicitly and `TERM` is trapped.
- **A trap runs between two commands, not inside one.** A trap that runs after `cmd &` but
  before `chpc_child=$!` sees no child. So the trap only marks the cancel. `run.sh` checks the
  mark before the start, and again after it. A cancel during the setup lines then ends the run
  with `143`, and the command never starts.
- **A trapped signal interrupts `wait`.** The loop waits again while the command lives, so that
  `exit_code` is the command's code, not the signal's.
- **The shell can reap the command during the trap.** The trap runs commands of its own, such as
  `touch`. If the command ends during one of them, `dash` reaps both. `kill -0` then fails, the
  loop doesn't run, and the code stays the signal's, `143`. So `chpc_wait` waits once more after
  the loop: the shell still gives the code of a child that it has reaped. `127` means that the
  shell has forgotten the child, as `bash` does as `sh` once a `wait` gave its code. The code
  already read is then the right one.
- **The command can end before its processes.** A solver that leaves one in the background would
  compute beside the next run, as `exit_code` frees the cores. `chpc_end_left` ends what is left in
  the session, before anything else of `chpc_finish`. It waits 1 s first: `bash` doesn't wait for a
  `> >(tee log)`, which `TERM` would cut before its last lines. Then `TERM`, and `KILL` 5 s after
  the command's end. After a time limit or a cancel, `KILL` comes 30 s after it: a shell ends at
  once on `TERM` while its solver, which has had none, gets its own from `chpc_end_left` and saves
  its results. The same holds when the shell itself needed `KILL`: a shell that traps `TERM` waits
  for its solver first, which then hears of the end only here.
  - A cancel's `KILL`, or a reboot, can end `run.sh` meanwhile, and the command's code with it. So
    `watch.py` writes the verdict first, with the code in `command_ended`, which frees nothing.
    The cancel, and `states` once the session is gone, take the code from there. The kernel's kills
    are read before too: one of a process left behind isn't the command's.
  - The setup lines run in the same shell. With `set -e`, `run.sh` would end at the `wait` of a
    command that fails, before its `exit_code`. With `IFS=:`, the pids of `pgrep` make one word,
    and no process is found. So `set +eu; unset IFS` follows them. A setup line that fails under
    its own `set -e`, or that calls `exit`, ends `run.sh`: an `EXIT` trap then writes the end of
    the run, with a code of its own, `EXIT_SETUP` (`92`): the line's could mean another end, such
    as `124`. It reads `cancel_requested` too, which a cancel that found no `pid` left.
  - A zombie counts as ended. A process that a setup line started is `run.sh`'s child, and a
    container without an init reaps no orphan: `pgrep` would list them for ever.
  - The booking doesn't count these processes instead: a run that shows as ended would keep its
    cores, for as long as a forgotten process lives, and nothing would say so.
  - A process with a session of its own (`setsid`) isn't seen: only the session tells whose it is.
- **Every file goes through `.tmp` and `mv`**, so a reader never sees an empty file. `boot_id`
  is written before `pid`, and both before `state=running`: a reader that finds `pid` finds
  the boot it belongs to, and a reader that sees `running` finds both.
- **Without `boot_id` and `pid`, the command never starts.** On a full disk, the command would
  compute without a `pid`: no state shows it, no cancel reaches it, and its booking turns stale. An
  `exit_code` can't tell this end: the disk refuses it too. A removal still works, so `run.sh`
  removes `launched`, and the run waits to be launched again. It does so under the folder's lock,
  and only exits after it: the next launch can't meet a `run.sh` that goes on. A limit remains: a
  network disk can report a full quota only as the file closes, which the shell may not see.
- **`watch.py` writes the verdict of a cancel: `canceled`.** `run.sh` writes it only when the
  command never started, or when `watch.py` was killed. `cancel_requested` says that a cancel was
  asked; `canceled` says that it reached the run before the command ended. A cancel that comes after
  the end leaves the exit code alone. `canceled` is written before `exit_code`: a reader that finds
  `exit_code` finds it too. Only `watch.py` knows the order: the cancel runs in another process,
  without a lock.
- **The trap decides nothing.** It writes `cancel_requested`, and passes `TERM` on to `watch.py`. In
  `dash`, a signal that comes during a trap replaces the exit status of the command that the trap
  runs: a decision on this status goes wrong. After the reap, `chpc_ended=1` makes the trap stop
  there, so a `TERM` during `chpc_finish` never sends `kill -TERM` to a pid that another process may
  have taken.
- **A cancel that finds no `pid`** can't signal `run.sh`: it only writes `cancel_requested`.
  `run.sh` reads that file before the command starts, after it has written `pid`. So a cancel
  either finds `pid` and sends `TERM`, or comes before and is read by `run.sh`.
- **The setup lines run in `run.sh`'s own shell**, so that `module load` changes the command's
  environment. They could change any variable or function of `run.sh`: these all start with
  `chpc_`. Their output goes to the log, after the `exec >>`.
- **Open MPI 5 binds in its launcher, PRRTE,** which ignores
  `OMPI_MCA_hwloc_base_binding_policy`. Its default binding puts a rank even off the cores of
  `taskset`: on Ubuntu 26.04, the ranks of a run on cores 2 and 3 ran on 0-1 and on 2-3.
  `PRTE_MCA_hwloc_default_binding_policy=none` turns it off. Open MPI 4 reads the first one.
- **`run/` missing** ends the run with `90` and `exit_code`, never as `machine_stopped`.
- **Two runs can get the same ID.** The folder is made with `mkdir`, without `-p`: it fails
  when the folder exists. Then draw a new ID and try again. With `-p`, the second run would
  write into the first run's folder. A folder half made, such as when `tar` fails, is removed.
- **The `systemd-run` unit** is `chpc-<run ID>-<attempt>`: a retry gets its own unit. A run ID
  with a character that a unit name refuses is refused.
- **`boot_id`**: after a reboot, the old `pid` may belong to another process. "Alive" needs
  the same `boot_id` first (step 5). Otherwise, without `exit_code`, the state is
  `machine_stopped`.
- **`watch.py` alone ends the command.** `timeout` held the limit first, and `run.sh` had to guess
  whether the limit had come before a cancel. The exit code doesn't tell: GNU `timeout` gives the
  command's code for a `TERM` that it forwards, and uutils', the default of Ubuntu from 25.10, gives
  `124`. A timer in the shell needs a decision in a trap (see above), and `bash`'s `wait` can hang
  when a signal crosses the child's end.
  - **It blocks its signals, and takes them with `sigtimedwait`,** one at a time. It first looks
    whether the command has ended (`waitpid`): a command that ended first keeps its own end.
  - **The first of a cancel and the limit sends `TERM`,** once: a second one would break the save of
    a solver. The limit's `KILL` comes also after a cancel. A `TERM` that isn't the app's cancel has
    no `KILL` after it: a command that ignores it would pass its limit.
  - **It reads `cancel_requested` once its signals are blocked.** A `TERM` that comes before ends
    the child of `run.sh`, or is lost: `dash` keeps the trap of `run.sh` in a child that hasn't
    started its program. `run.sh` writes the file before it sends `TERM`.
  - **The command has a process group of its own.** A `kill 0` in a shell script would else reach
    `run.sh`, as a cancel.
  - **It makes `term_sending` just before its `TERM`, and `term_sent` just after.** If it is killed
    between the two, nobody can know whether the command got its `TERM`. `run.sh` or a cancel then
    gives a grace before it sends one: at once, it would break a save, and without one, `KILL` would
    come with no `TERM`. The files are empty, as a full disk still takes an empty file. `watch.py`
    removes both once the command has ended: what the command left got no `TERM`, and gets its own
    from `run.sh`, `watch.py` or a cancel, which makes the files again. So when `run.sh` finds one
    of the files at the end, `watch.py` was killed.
  - **When `run.sh` was killed,** it ends what the command left itself. `run.sh` gives it its pid.
  - **It tries its marks again for 5 s,** `canceled`, `time_limit_reached` and `out_of_memory`: a
    full disk refuses them, and the end of the command can free it.
- **The setup lines can break Python.** An environment often has a `python3` of its own, and sets
  `LD_LIBRARY_PATH`, `LD_PRELOAD` or `PYTHONHOME`. `run.sh` finds `python3` before these lines,
  starts it with the first two as they were then, and with `-I -S`: no `PYTHON*` variable, no
  package of the environment. The command gets the environment of the setup lines. From 3.7, Python
  sets `LC_CTYPE` in its own environment in the locale `C`: the command's comes from
  `/proc/self/environ`, which lacks it.
- **`python3` can be a script** that starts Python as its child, and would get the signals in its
  place. `watch.py` writes its own pid in `watch_pid`, and a cancel sends `TERM` there.
- **The trap is set again after the setup lines,** which can set or remove one of their own.
- **Telling the exit codes apart** (step 5 reads them): `0` means completed, even with `canceled`.
  Any other code with `canceled` means canceled: often `143` after `TERM`, `137` after a `KILL`.
  With `time_limit_reached`, `124` means timeout, else the command gave it itself. A folder of
  version 0.1.0 has no `watch.py`: `124` alone means timeout. `137` without it can mean that
  `systemd-run` killed the run for memory. Check this on the `sshd` image (step 10). In the run's
  own cgroup, `watch.py` reads `oom_kill` in `memory.events` before the `rmdir`, and writes
  `out_of_memory` before `exit_code`: any code but `0` with it means `out_of_memory`. Under
  `systemd-run`, the same would need `systemctl --user show -p Result chpc-<id>.scope` before the
  scope goes away: not done.
- **`systemd-run` can change the command's arguments.** From systemd 258, it replaces `$$` and
  variables such as `${x}` there, unless it gets `--expand-environment=no`. Before systemd 254, it
  refuses this option: `run.sh` looks for it in `systemd-run --help`.
- **`run.sh` tries `systemd-run --user` itself** (§9), at the launch, rather than rely on a Test
  connection of the past. Without the try, a run with a memory limit would fail at once on a machine
  without a user session of systemd. The try gives the run's properties: a `systemd-run` that
  refuses one leaves the run uncapped too. The try reads the limit in its scope (`MEMORY_PROBE`):
  in cgroup v1, `systemd-run` succeeds and limits nothing, except for root, whose swap stays free.
  The try is bounded by `timeout`: a user bus that doesn't answer must not hold the run, and `sh`
  runs a trap only once its foreground command ends. It comes before the last check of
  `cancel_requested`, which catches a cancel during the try. Its output goes nowhere: only one line
  in the log says that the memory isn't capped.
- **The cap's words are the positional parameters,** set with `set --`, and given as `"$@"`.
  A variable expanded without quotes would split on the `IFS` of a setup line. The setup lines
  run before the try: they can't change them.
- **A machine's `memory_cgroup`** comes first. `run.sh` makes `<memory_cgroup>/chpc-<run
  ID>-<attempt>`, writes its limits, and moves a first process into it, all in one `if`. Only
  then do the positional parameters hold a `sh` that moves itself into the cgroup and runs the
  rest of the command line. Any failure tries `systemd-run` instead, with a line in the log: a
  cgroup that the account can make but can't move a process into would fail the run.
  `run.sh` writes the cgroup's path to the folder's `cgroup` file.
- **`chpc_finish` tries `rmdir` of the cgroup again, for 3 s at most.** The kernel frees the
  processes of a run killed for memory, or canceled, a moment after `wait` returns: a single `rmdir`
  left the cgroup of most of these runs. A process that `chpc_end_left` didn't end, such as one with
  a session of its own, keeps it: the tries end, and the run ends. The provider's `remove` removes
  the cgroup of the `cgroup` file before the folder, for a `run.sh` killed before its end.
- **`memory_cap`** holds `cgroup`, `systemd` or `uncapped`. The states command reads it, and gives
  it as `RunState.memory_cap`. A missing file, or a value of a newer version, gives `None`: not
  known, never "not capped". The records keep it once the folder is gone, as the cores.

Step 5 starts `run.sh` with `setsid nohup sh "$dir/run.sh" </dev/null >/dev/null 2>&1 &`.
`setsid` with no `-f`: in a non-interactive `sh` the background job isn't a group leader, so
`setsid` doesn't fork. `run.sh` writes `pid` itself, and that file is the authority.

Tests: `tests/test_runfolder.py` checks a snapshot of `run.sh` with each cap, and the quoting. It
runs `run.sh` with `sh` on Linux: the command's exit code, `pid` and `boot_id`, a `TERM` that
reaches the command, a cancel during the setup lines, `run/` missing, a `boot_id` or
a `pid` that a link to `/dev/full` refuses, where the command never starts, and a run with a memory
limit where `systemd-run` fails: it ends with `0`, and `memory_cap` says `uncapped`. A `systemd-run`
that works without a limit in its scope, as in cgroup v1, gives `uncapped` too: files of the test's
stand in for `/proc/self/cgroup` and `/sys/fs/cgroup`. Another fake, old or new, refuses or needs
`--expand-environment=no`. A `systemd-run` that doesn't answer is given up at its bound, cut to 1 s,
and a cancel during the try never starts the command. A plain folder with a `cgroup.procs` stands in
for a memory cgroup: `run.sh` writes its limits there and moves the command in. A folder without
`cgroup.procs`, or missing, leaves the cap to `systemd-run`, and nothing is made there. A fake
`rmdir` that fails at first shows the tries, and their bound. The contract tests check that `remove`
takes a cgroup left. The real cgroup needs a container where the account's sessions start under it.
It makes the folder on `LocalTransport` and on the fake `ssh`: the modes, an existing folder left
unchanged, a missing workspace, and a folder half made removed. It reads a hand-written
`request.json`. No process that the command left goes on once `exit_code` is written: after its own
end, the time limit, a cancel, and setup lines that set `IFS` or `set -e`. One that ends alone gets
no signal, and one that no signal ends doesn't hold the run for ever. The command notes each `TERM`:
one for two cancels, and for a cancel before or after the time limit. A setup line puts a clock that
the test moves before `watch.py`'s own code: no test waits for a time limit. A cancel that comes
before `watch.py` runs its program isn't lost: the command never starts. The time limit's `KILL`
gives `124`, or `canceled` after a cancel. The limit and the command's code hold once `run.sh` was
killed. A `watch.py` that is killed leaves no command. The setup lines' own `python3`, `PYTHONHOME`
and `LD_LIBRARY_PATH` reach the command alone. `watch.py` is ASCII, and parses as Python 3.6.

### Step 5: the plain-machine provider (§9)

Done: `runner/providers/`, and the fake solver `examples/solver.py`.

- `base.py`: the `Provider` protocol of §9, `RequestRefusedError` (a `ValueError`) and
  `ProviderError`. The protocol has `follow_log(ref, offset)` beyond the first sketch of §9:
  it returns the argv of the log's stream, which the app layer runs with `Job.run_program`.
- `choose.py`: `provider_for(machine, *, computer, app, timeout, cancel_grace, clock)` gives the
  provider of a machine, with its transport. The app layer gets each provider from it, and calls
  the methods of the protocol alone. `RunChecks.held` and `logged` leave a provider without a
  transport as it is: it has no command to write to `remote.log`.
- `plain.py`: `PlainProvider(machine, transport, *, computer, app, timeout, cancel_grace,
  clock)`, for `local` and `ssh` machines. Each method runs one command, with a timeout.
  - `check(request)`: refuses a request for another machine, or with an environment that the
    machine lacks. A plain machine applies each field of `Resources`.
  - `new_attempt(request)`: the first attempt of a new run, its run ID from `clock`, its folder
    `<workspace>/<run-id>`. It runs nothing on the machine.
  - `start(attempt)`: makes the run folder (step 4), sends the inputs (step 8), writes
    `state=sent`, then calls `launch(attempt)`. `launch` books the cores (step 9), starts
    `run.sh` detached, and waits until `run.sh` has written `pid`, at most `timeout`. It raises
    `ProviderError` when `run.sh` hasn't written it by then, and keeps the folder: `run.sh`
    may still start. It raises it at once when `run.sh` never will: it has ended without a `pid`,
    such as without `setsid`, or couldn't write it. The run can then be launched again.
  - `states(refs)`: one command for all runs. It prints one line per run folder:
    `<index>\tfolder\t<state>\t<exit_code>\t<cancel_requested>\t<canceled>\t<out_of_memory>\t<time_limit_reached>\t<pid written>\t<alive>\t<launched>\t<cores>\t<memory_cap>\t<holder>\t<taken_over>\t<why the last launch failed>`
    (`_LINE` in `providers/plain.py`),
    or
    `<index>\tmissing`. A line that doesn't parse leaves its run out, and is logged: its last
    known state stays (the same rule as for `squeue`, §9). A command that fails, such as
    without `sh`, raises `ProviderError`: no run is left out in silence.
    The cores are those of the run's `cores` file once it is launched. A `cores` file that can't
    be read leaves them out, and keeps the run's state.
  - `wait(ref, *, poll, timeout)`: calls `states` every `poll` seconds until the run has ended
    (`ExecutionState.ended`) or is `unknown`, and returns that state. It never launches a run
    that waits for its cores. After `timeout`, it raises `TimeoutError` with the last state
    seen; a transport error is raised as it is. The run goes on in both cases.
  - `cancel(ref)`: leaves a run that has ended, or whose process is gone, as it is. Otherwise it
    writes `cancel_requested`, sends `TERM` to `run.sh`, and waits until the session is empty, at
    most `cancel_grace`. Then `KILL` to the session, and `canceled` and `exit_code` 137 written in
    `run.sh`'s place, or only the code of `command_ended` when it exists. It returns once the run
    has ended. Without a `pid`, it writes `cancel_requested`, reads `pid` again, and returns at once
    if there is still none. When `run.sh` alone is gone, `TERM` goes to `watch.py`. Without it
    either, it goes to the session, unless `term_sent` exists. The cancel makes `term_sending`
    before and `term_sent` after, as `watch.py` does. In doubt, it gives a grace first: with
    `term_sending` alone, or when an earlier cancel made `cancel_requested`, which can have been
    cut, or be an older app's, which writes neither. When another process makes `term_sending` again
    meanwhile, its time changes, and the grace starts again. A living `run.sh` whose `watch.py` was
    killed has this doubt itself: the cancel waits for its `TERM`, also past its own grace. A lock
    on `cancel_requested` holds the two together when two cancels cross. A cancel that can't take it
    in 5 s sends `TERM` all the same: two are better than a `KILL` with none. While it waits, the
    cancel sends `TERM` again as soon as the process that held it was killed without either file, or
    gives the grace of a doubt first when an earlier cancel made `cancel_requested`. Its grace
    starts again once it sees `term_sent`: another cancel, or its own second `TERM`, can come at the
    end of the first grace. It starts again too when the file goes away: what the command left gets
    its own `TERM` 1 s later. In the folder of an older version, whose `watch.py` doesn't write
    `term_sent`, or is missing (0.1.0), only the cancel that made `cancel_requested` sends `TERM`:
    `set -C` tells which one. `touch` makes the files, not `: >`: a refused redirection of `:` ends
    `dash`.
  - `follow_log(ref, offset)`: `tail -c +<N+1> -F --pid=<watcher> <dir>/run/log`, whose watcher
    ends with `run.sh`, or without `-F` once `exit_code` exists, when `boot_id` is of another boot,
    or when `run.sh` is gone. It waits for `run/log` while `run.sh` lives: `run.sh` writes `pid`,
    puts it on the disk, then makes the log. A `tail -F` that starts between the two shows the
    whole log, and still exits with 1.
- `examples/solver.py`: the fake solver. It writes a log line per step, `result.json` in its
  working folder, and exits with a given code. `--wait-for <file>` holds it running until the
  file appears; `--ignore-term` makes it ignore `TERM`; `--memory <MB>` makes it hold that
  memory, filled, past a memory cap.

The states that the run folder's files give. The first row that matches gives the state:

| Files | Execution state |
| --- | --- |
| `exit_code` 0 | `completed`, also with `canceled`: the command ended on its own |
| `exit_code` other, with `out_of_memory` | `out_of_memory`: the kernel killed the run's cgroup for its memory limit, also during a cancel or past the time limit |
| `exit_code` other, with `canceled` | `canceled`, also with 124, which the `run.sh` of version 0.1.0 can write for a cancel |
| `exit_code` 124, with `time_limit_reached` or without `watch.py` | `timeout` |
| `exit_code` 90, 91, 92, 137 or other | `failed`, with a reason |
| No `exit_code`, process gone, `command_ended` | as the rows above, with its code |
| No `exit_code`, process alive | `running` |
| No `pid`, `cancel_requested` | `canceled`: `run.sh`, if it starts, never starts the command |
| No `pid`, `sent` without `launched`, or with the `launched` of a start that died | `waiting_for_cores` |
| No `pid` | `submitting`: `run.sh` is starting |
| No `exit_code`, process gone, `cancel_requested` | `canceled`: killed before the cancel wrote `exit_code` |
| No `exit_code`, process gone | `machine_stopped` |
| No folder | `unknown`, with "The run folder no longer exists" |

"Alive" means: the same `boot_id` as now, and `run.sh`'s session goes on. If the process `pid`
exists, it must be this folder's `run.sh` (its `/proc/<pid>/cmdline`), by this path or another one
of the same file: two computers can name the workspace through a link. If it doesn't, the session
must still hold a process (`pgrep -s <pid>`). The `native` state is the word of the `state` file.
`observed_at` is the time before the command runs.

Pitfalls:

- **Read "alive" before `exit_code`.** `run.sh` writes `exit_code` before it ends. A process
  found gone has then written `exit_code` by the time it is read, or never will. In the other
  order, a run that ends between the two reads would show as `machine_stopped`.
- **Validate `pid` before `kill`.** A damaged file that holds `-1` would make `kill -TERM -1`
  end every process of the account; `0` would signal the cancel's own group. The cancel
  refuses anything but a positive number.
- **A cancel that comes too late changes nothing.** The cancel reads `exit_code`, `boot_id` and
  whether the process lives before it writes `cancel_requested`. A run that has ended stays
  as it is; one that crosses the end gets its verdict from `run.sh` (step 4).
- **After `KILL`, the cancel writes `canceled` and `exit_code` itself,** or only the code of
  `command_ended` when the command had ended (step 4). `sh` runs a trap
  only between two commands. During a setup line that blocks, such as a slow `module load`,
  `run.sh` never runs its trap before `KILL`. Between the `KILL` and these writes, the process
  is gone without `exit_code`: `cancel_requested` makes that read `canceled`, not
  `machine_stopped`.
- **A `pid` is not an identity alone.** `run.sh` can be killed without `exit_code`, such as by
  `kill -9`, and Linux can give its `pid` to another process, even to the leader of another
  session. `kill -0` would then show the run `running` forever, and the cancel would send
  `TERM` to that process. Linux gives a `pid` again only once no session holds it as its ID.
  So a process `pid` that is not this folder's `run.sh` means the run's session is gone. A
  session without its `run.sh` is the run's: its command goes on, and a cancel ends it.
- **A cancel can cross the start of `run.sh`.** The cancel finds no `pid`, then `run.sh`
  writes `pid` and reads `cancel_requested` before the cancel writes it. The command then
  starts. So the cancel reads `pid` again after it writes `cancel_requested`, and sends `TERM`
  if `pid` is there.
- **After a reboot, `--pid` can name another process.** `tail` would then follow the log
  forever. `follow_log` leaves out `-F` when `boot_id` differs, or when the run isn't alive.
- **Wait for the session to empty, not for `exit_code`.** `run.sh` ends what its command left before
  it writes `exit_code` (step 4). A `run.sh` of version 0.1.0 doesn't, nor one that is killed or
  blocked in a setup line. After the grace, `KILL` goes to every process of the session
  (`pkill -s`).
- **A file's tab or newline must not split a line.** The states command turns them into
  spaces, so that a damaged `exit_code` never gives its text to the next run's line.
- **The time of an observation is taken before the command.** A check that crosses a cancel
  is then the older observation, and the app drops it (§13).
- **Cancelling a run that is sent but not started** (waiting for its cores, or while sending)
  removes the folder instead (§11). The app holds such a run, not the provider: it comes with
  step 12. Until then, the cancel leaves `cancel_requested`, and a later launch's `run.sh`
  reads it before the command starts.
- **A container without an init** never reaps the processes of an ended run: `pgrep -s` goes on
  finding zombies. So the cancel, the states and the booking read each process's state in
  `/proc/<pid>/stat`: a zombie has ended, also when it is `run.sh`, killed while its command goes
  on. A process whose main thread alone has ended is in state `Z` too, with more than one thread:
  it goes on. `tail --pid` takes a zombie for a live process: `follow_log` gives it a process of
  its own shell, which reaps it, and which ends once `run.sh` has.
- **`137` without a cancel,** under `systemd-run`, is the memory cap, or a `KILL` from outside: the
  code alone doesn't tell which, so the run is `failed`. In a cgroup of `memory_cgroup`,
  `out_of_memory` tells them apart.

Tests: `tests/contract/test_every_provider.py` holds what any provider keeps: it uses the
`Provider` protocol and the run folder alone. `tests/contract/test_provider.py` holds what is
specific to `run.sh`. Both take a `provider` fixture, local and over the fake `ssh`, and run the
fake solver for real. A solver held by `--wait-for` keeps a run `running` while the
test acts. The tests cover: the log followed live until the run ends, and resumed from a byte
offset; a log that comes after its stream, followed whole; a `run.sh` killed before it makes its
log, in a folder or a folder gone; the empty log of a run without its `pid`; a log that can't be
read, which fails its stream; exit codes 0 and 3; `request.json`; a refused request that makes no
folder; a `run.sh` that ends before it starts, or can't write its `pid`, whose run waits, then runs
once when it is launched again, or is canceled; a `run.sh` slow to start, never launched twice; a
start that dies once no launch waits, by `KILL` or `TERM`, whose run starts again, or is removed
without a cancel; a run that survives the session of the app that started it; a second provider that
follows and cancels a run from its folder alone; a line that doesn't parse, a folder gone, and a
states command that fails; the table above from hand-written files; `machine_stopped` after `KILL`
and after a reboot, and a log not followed after a reboot; a cancel by `TERM`, by `KILL` after the
grace, and during a setup line that blocks; a cancel after a `completed`, `failed` or
`machine_stopped` end, before `run.sh` writes `pid` (the run is `canceled` at once, even if `run.sh`
never starts), and of a folder gone; a damaged `pid`; a `pid` that another process took, a session
leader, which is neither followed nor signaled; a run whose `run.sh` alone was killed, `running`
until a cancel ends its session, also where nothing reaps `run.sh`; a run whose `run.sh` was killed
as it ended what the command left, `completed` all the same. Tests kill `run.sh` and `watch.py`,
before and after they pass `TERM` on: the command gets one, a whole grace before `KILL`, also after
a cancel that was cut, at the end of a grace, from two cancels at once, and in the folder of an
older version. So does a solver whose shell ended at once. In doubt, a grace comes before `TERM`,
from a cancel and from `run.sh`.

The orders that a reader relies on are tested with a process held at the exact step, by a
fake tool first on `PATH` or by a function of the setup lines. A fake `mv` holds `run.sh`
while it writes `exit_code` or `canceled`. A `kill` function holds it after the command is
reaped, before `chpc_finish`. A fake `cat` holds it between `boot_id` and `pid`, or ends the
run in the middle of the states command. A fake `sync` holds it between its `pid` and its log.
A fake `touch` holds a cancel that found no `pid` while `run.sh` starts the command. Each test fails
when the order is swapped. A Hypothesis property writes any text into a run's `exit_code` and
`state`: the runs before and after it read the same.
`tests/test_plain_provider.py` checks `check()` without a machine.

### Step 6: the fake `ssh` and `wsl.exe` (§16)

Done for `ssh`: `composeui_hpc/testing/`. The fake `wsl.exe` comes with the WSL transport, which it
tests.

- `testing/_ssh.py` is a Python script. It ships in the package, so that an app tests what it does
  over SSH with the same fake. `composeui_hpc.testing.fake_ssh(folder)`, a context manager, writes a
  launcher named `ssh` in a private folder and puts it first on `PATH`. The `fake_ssh` fixture of
  the tests calls it. The script reads only the options of the shared connection and of the login,
  `cd`s into `$FAKE_SSH_ROOT`, makes it the command's `HOME`, and runs `sh -c "$cmd"`.
- The fixture uses the real path of a temporary folder as the machine's folder. Remote absolute
  paths then work without a mapping.
- `FAKE_SSH_FAIL` chooses a failure, named by its `SSHErrorKind`: `login_refused`,
  `key_locked`, `key_permissions`, `host_unknown`, `host_changed`, `name_not_found`,
  `timeout` or `refused`. The fake prints the real Linux sample of `testing/ssh_errors/`
  and exits with 255. The command never runs.
- `FAKE_SSH_FAIL=drop_after=<bytes>` runs the command. The connection drops once that many
  bytes have passed, standard input and output together. The fake sends `HUP` to the command's
  process group, as `sshd` does, prints the `connection_lost` sample, and exits with 255.
- `FAKE_SSH_LOGIN` holds the answers that the machine asks for, set with `FakeSSH.require_login`. A
  file plays the open connection. Once its `authorized_keys` has the key that `FAKE_SSH_KEY` names,
  the machine asks only for those of `with_key`.
- An app chooses a failure with `FakeSSH.fail`, typed by the `SSHFailure` literal. `hang` and
  `drop_after` stay internal, until an app needs them.

Pitfalls:

- **An installed package can lose a script's permission to run.** That is why the launcher is
  written at each use.
- **`HOME` changes inside the fake only.** Without it, an app's test books cores in the user's
  own bookings. Changed for the whole process, it would move the app's own files.
- **A drop during `receive_tar` cuts the stream.** The consumer then fails first, such as
  `tarfile` with "unexpected end of data". The caller must get the drop, not a damaged archive.
  So when the stream has ended, `receive_tar` waits for the process. A dropped connection
  raises `ConnectionFailedError`, and a failed `tar` raises `TransferError`, each with the
  consumer's error as its cause. A consumer that stops before the end still kills the process.
- **A drop during `send_tar` also makes the remote `tar` fail.** Check the connection before
  `tar`'s exit code, or the drop reads as a refused transfer.
- **The output read before a drop is never a result.** `ssh`'s 255 raises before the provider
  parses the output. `states()` then raises `ConnectionFailedError`, and each run keeps its
  last state (§13).
- **A locked key without `ssh -v`** prints what a refused key prints, and so does the fake:
  `key_locked` reads as `login_refused`. Step 7 adds `-v`, and teaches the fake to print the
  verbose sample.

Tests: `tests/test_ssh_transport.py` checks that a failure raises its kind, and that a drop
during a send or a receive raises `ConnectionFailedError`. `tests/test_transport.py` checks
that a consumer that refuses the whole stream keeps its own error when `tar` succeeds.
`tests/test_testing.py` checks what `fake_ssh` adds: the machine's `HOME`, each failure of
`SSHFailure`, and the environment put back.
`tests/contract/test_provider.py` drops the connection during `states()` while a run is
`running`: the run goes on, and a later check finds it `running`, then `completed`.

### Step 7: Test connection (§8)

Done: `runner/check.py` and `runner/hooks.py`.

- `check_machine(machine, transport=None, hooks=None, *, timeout, windows) ->
  Iterator[CheckResult]` gives each step as it ends, for the view. Without a transport, it makes the
  machine's, and raises `MachinesError` at the call, not at the first step. The steps stop at the
  first failure; a warning doesn't stop them. The last result is `ready`, such as
  "ready: 64 cores, stable — 18.1.0, dev — 18.1.0".
- `CheckResult` is `Union[CheckSucceeded, CheckWarning, CheckFailed]`, a class per outcome
  (step 13 split it):
  - `CheckSucceeded(step, message, subject, found)`: `found` is an environment's version.
  - `CheckWarning(step, message, help, subject, output)` and `CheckFailed(...)`, with the same
    fields: `help` is a tuple of `HelpLine(text, is_command)`, and a command has a copy button.
    `output` is the output of the command that failed, cut to its last 4000 characters.
  - `step` is a `CheckStep`: `ssh_client`, `login`, `system`, `cores`, `workspace`, `tmpdir`,
    `environment`, `extra`, `memory_cap`, then `ready`. `subject` names the environment or the
    app's check.
  - `found_versions(results)` gives the versions found, by environment name.
  - `message` is a `Message` (`runner/hooks.py`): a `str` that remembers its template and its
    values, so that `TestConnection` translates it. The runner can't use ComposeUI's `T` (§4).
    The field's type makes mypy refuse an f-string. Write whole sentences: a translator can't use
    a piece of one, such as ", version {version}".
- `windows` chooses the help for this computer's system: `ssh-copy-id` or its PowerShell
  equivalent, `chmod 600` or `icacls`, and the agent's service. A `Local` machine is then checked
  without a transport (step 19).
- The steps of §8, in order:
  1. `ssh_client`: `shutil.which("ssh")`, for an `ssh` machine only.
  2. `login`: `true` through the transport. A refused login runs again with `ssh -v`
     (`SSHTransport(verbose=True)`), which tells a locked key.
  3. `system`, `cores`, `workspace` and `tmpdir` read the output of one remote command, which
     prints `key=value` lines: the system, the missing tools from `TOOLS`, whether `tail` takes the
     run's options (`tail -c +1 -F --pid` of a process that has ended), whether `python3` is 3.6 or
     newer, `/sys/devices/system/cpu/online`, the cores that the account may use
     (`taskset -cp $$`), and for each folder whether it can be made and written to, its free space
     and its mode. It makes the workspace, mode 700.
  4. `environment`, for each environment: its setup lines, a check that its folder exists, then
     the app's version probe, with the environment's `bin` first on `PATH`. The app's checks
     that name the environment run after it. When the probe fails, they run first: the first
     that fails is shown in place of the probe's failure.
  5. `extra`: the app's other checks.
  6. `memory_cap`: `systemd-run --user --scope --quiet` with a run's properties and `MEMORY_PROBE`,
     as `run.sh` does: a systemd that refuses a property, or a scope without the limit, caps no run.
     The exit code `NO_MEMORY_LIMIT` tells a scope without the limit from a `systemd-run` that
     fails: the help isn't the same. With a machine's `memory_cgroup`, a cgroup made there, its
     limits written, a process moved into it, then removed, as `run.sh` does; where it fails,
     `systemd-run` is tried, and the warning says whether it caps the runs. A failure is a warning.
     Hooks whose `caps_memory` is `False` skip it.
- `runner/hooks.py` holds what the app gives: `CheckHooks`, a `Protocol` with
  `version_probe(environment) -> Optional[Command]`, `extra_checks(machine) ->
  Sequence[ExtraCheck]` and the property `caps_memory -> bool`. A `Protocol` gives no default to
  a class that doesn't inherit it: each app's hooks give `caps_memory`. An
  `ExtraCheck(name, command, environment, help)` passes when its command
  exits with 0. The example's probe is the fake solver's `--version`.
- `run_check_command(machines, name, hooks=None) -> int` (done) is the check of an app's command
  line. It prints each result of `check_machine` as it ends, and returns 0 for a machine that is
  ready, 1 for a step that failed, and 2 for a test that can't start. A text that the terminal
  can't encode is escaped: a `UnicodeEncodeError` would stop the test.
- Left for later: caching the versions, the tools and the memory cap with the machine (§7) is
  the app's (step 12). `run.sh` tries `systemd-run --user` itself at each launch (step 4).

Pitfalls:

- **A locked key looks like a refused login.** With `BatchMode=yes`, `ssh` prints
  "Permission denied (publickey)" for both. Only `ssh -v` shows "Server accepts key" before the
  refusal. The second login runs only after a refusal, so a working machine costs one login.
- **Check a tool by its options, not by its vendor.** Ubuntu installs uutils' coreutils from
  25.10, not GNU's: a check of "GNU" in `tail --version` refused these machines. The probe runs
  `tail -c +1 -F --pid=<pid> -- /dev/null` for a process that has ended, so that `tail` ends at
  once. GNU's and uutils' pass; BusyBox's lacks `--pid`.
- **The help takes its values from `ssh`'s own words** where they are exact: the key's path
  from "Permissions … for '<key>' are too open", and the host from "Host key for <host> has
  changed", such as `[127.0.0.1]:2222` for a port other than 22.
- **A setup line can change the positional arguments.** A sourced script may run `set --`. So
  the environment's script holds its values, the folder and the probe's command, as quoted text,
  never as `$1` or `"$@"`.
- **The setup's output must not read as the version.** The setup lines run in a group whose
  standard output goes to the error output: the standard output is the probe's alone. The
  group starts with `:`, because `sh` refuses an empty group.
- **A missing solver fails the probe first.** The probe ran before the app's checks, so an app
  never showed its own help, such as the command that installs its solver: Test connection
  stopped at "The version … couldn't be read". The app's checks of an environment now run when
  its probe fails, after the folder's check: a missing folder still shows its own message, with
  `mkdir -p <folder>` in its help. Test connection never makes that folder: it is the solver's,
  and a mistyped path must show. A machine that passes runs one command per environment, as
  before.
- **A program that doesn't exist fails differently on each transport.** The machine's shell
  answers 127; `subprocess` raises `FileNotFoundError`. `LocalTransport.run` answers 127 too,
  or 126 for a program that can't run, as a shell does. Otherwise a local machine without
  `systemd-run` would end the checks with an exception.
- **The cores online are not the cores that the account may use.** A container started with
  `--cpuset-cpus`, or a cgroup, allows fewer. With `ALL_CORES`, the `cores` step counts those of
  the affinity (`taskset -cp $$`), as the booking does with `sched_getaffinity`. `nproc` would
  follow `OMP_NUM_THREADS` too. A core list is still checked against the cores online: a core
  of the list that the affinity leaves out passes the check, though the run can't use it.

Tests: `tests/test_check.py` runs each step on the local machine and over the fake `ssh`. A fake
tool first on `PATH` plays a machine that isn't fit: another system, a `tail` without `--pid` (as
BusyBox's), an old `python3`, cores that can't be read, no `sh`, no `systemd-run` or one that sets
no limit, no free space or mode. A copy of `PATH` without one program plays a missing tool.
`FAKE_SSH_FAIL` plays each failed login, with the Linux and the Windows samples
(`FAKE_SSH_SYSTEM=windows`), and `hang` a login that doesn't answer. Other tests cover the cores,
the workspace, the environments, the app's checks, and a command past its timeout. Those of
`run_check_command` cover its text, its codes, and a stream in ASCII that must hold each step before
the next one starts. `tests/test_transport.py` checks the 127 of a missing program on both
transports.

### Step 8: sending and retrieving (§11)

Done: `runner/transfers.py`, and the inputs in `PlainProvider.start`.

- `build_file_list(root, exclusions, external_inputs, paths) -> FileList` lists the files to
  send, sorted by name, with their sizes. The input folder goes to `inputs/`, or only its
  `paths`; each external input to `external/<name>`, and the n-th of one name to
  `external.<n>/<name>`; an external folder keeps its tree. `FileList.total` and
  `FileList.biggest(count)` serve the dialog of §11.
- **The exclusions** are `fnmatch` patterns on POSIX relative paths. A pattern without `/`
  matches a file's or a folder's name at any depth (`__pycache__`, `*.pyc`). A pattern with `/`
  matches the path from the input folder, or a folder that holds the file (`results/*`,
  `mesh/old`). `DEFAULT_EXCLUSIONS` always apply: `.git`, `__pycache__`, `*.pyc` and editors'
  files.
- **Links:** a link that leads inside its folder is sent as the file it leads to, under its own
  name; a folder reached through a link is listed again. A link out of the folder, a broken link
  and a missing input are refused, all at once, in an `InputsError`.
- `check_free_space(transport, folder, needed, *, timeout)` reads `df -Pk`, and raises
  `NotEnoughSpaceError` with both sizes.
- `PlainProvider.start(attempt, inputs=None, progress=None)` makes the workspace if it is missing
  (`umask 077; mkdir -p`), checks its free space, makes the run folder, sends the inputs in one tar
  stream (step 22 leaves out those that the machine has), then starts `run.sh`. A send that fails
  removes the folder, so that a retry starts again from the start (§11). The removal
  (`remove_failed_send`, step 11) keeps a run that a computer took over meanwhile, also this one.
- `list_results(transport, folder, *, timeout)` lists the files under the run folder's `run/`,
  with their sizes, as `RemoteFile`s. `find -printf '%s %P\0'` separates them with NUL, the only
  byte a name can't hold.
- `retrieve(transport, folder, files, destination, run_id, *, windows, progress)`:
  1. Refuse on a Python without `tarfile.data_filter`, with a message that names the running
     Python and the release needed for each series (step 1's pitfalls).
  2. Refuse a name that this computer can't hold, or the partial folder's, before anything
     is received.
     `name_problem(name, windows=...)` tells which, so that the app lists them and retrieves
     the others.
  3. Raise `DestinationMissingError` when `destination` is gone, and `NotEnoughSpaceError`
     when this computer lacks the space. Raise `RetrievalError` when a folder of `destination`
     takes the place of a result file, or a file the place of a result folder.
  4. Unpack into `destination/.<run folder>.partial/`, each member checked before it is written,
     with `extract(filter="data")`. Then move each file into place, and remove the partial
     folder, also on a failure. A move that fails raises `PartlyRetrievedError`, with the
     names in place (`retrieved`) and the others (`missing`): the run is `partly_retrieved`.
- `next_transfers(waiting, running) -> tuple[QueuedTransfer, ...]` is the queue's pure logic: one
  transfer at a time per machine, in order; machines in parallel; a transfer under
  `SMALL_TRANSFER_BYTES` (5 MB) never waits and never holds a machine. The app layer drives it
  from its jobs.
- The fake solver reads an optional case file, `python3 solver.py ../inputs/case.json`: the
  example sends an input and reads it on the machine.
- Left for later: "Fetch a copy" of a running run's file, the retries with a growing delay,
  and the removal of the folder on a cancel while sending (§11). They need the records of
  step 12. Step 11 writes the remote `retrieved` file (§10).

Pitfalls:

- **A member is checked before it is written.** A stream (`mode="r|"`) can't be read twice, so
  the check and the unpacking go member by member. A member written before a hostile one stays
  in the partial folder, which is removed: nothing reaches the destination.
- **Only the requested files are accepted:** each name once, a regular file, or a hard link to a
  file received before. A remote `tar` given a list of regular files writes nothing else, so
  anything else is hostile: an absolute name, `..`, a symbolic link, a device, a folder.
  `filter="data"` checks again.
- **`tar` writes a hard link for two names of one file.** A solver that links its results
  would otherwise fail its retrieval. The link must lead to a member already unpacked.
- **A partial folder can outlive its app,** when the app is killed during a retrieval. The next
  retrieval removes it before it starts: the companion made it, and its files are incomplete.
- **A folder half-sent by an app that crashed** has no `state` and no `pid`: it reads as
  `submitting`. The records of step 12 tell it from a run that starts.
- **The move into place can fail half-way,** as for a result file that another program holds
  open on Windows. The files can't all move at once, so the files moved before it stay. The
  places are checked before the first move, so that a folder or a file in the way changes
  nothing.
- **Two retrievals of one run into one folder** would share the partial folder. The records of
  step 12 hold one retrieval per run.

Tests: `tests/test_transfers.py` checks the file list, the links and the names, also on
Windows, and the queue with a Hypothesis property. Through each transport, it checks the free
space, the listing, a retrieval that lands in place, a destination gone or too small, a result
whose place a folder or a file takes, a move that fails half-way, and a hostile stream sent by
a fake `tar`: an absolute name, `..`, a file not requested or sent twice, a symbolic link, a
hard link out, a device, a folder, a file missing. Each hostile stream must leave nothing in
the destination, or beside it. `tests/contract/test_provider.py` sends a case to the
fake solver and retrieves its results, and checks that a send that fails removes the run folder.
`tests/contract/test_every_provider.py` refuses inputs bigger than the free space.

### Step 9: core bookings (§9)

Done: `runner/bookings.py`, `runner/bookings_remote.py`, and the bookings in `PlainProvider`.

- `runner/bookings_remote.py` is the booking script. It is sent on the standard input of one
  command, so nothing is installed on the machine. The command reads the whole script, takes the
  lock, books, then starts the run if it got its cores. In short:

  ```sh
  script=$(cat) && mkdir -p -- "$HOME/.local/state/composeui-hpc" &&
    exec 9>> "$HOME/.local/state/composeui-hpc/bookings.lock" && flock 9 || exit
  answer=$(python3 -c "$script" <args>) || exit
  # print the answer, then start run.sh if it holds cores, with 9>&-
  ```

  Under the lock, the script reads `bookings.json`, frees the stale bookings (§9), chooses the
  lowest free cores among those that the run may use, writes the run's `cores` file, then the
  bookings. It prints `{"cores": [...], "free": [...]}`, with `null` cores when the run doesn't
  fit; `free` lists the machine's free cores, those that the run may not use included. The
  machine's cores are a core list, or `all`: then the script reads `os.sched_getaffinity(0)`,
  the cores that the account's processes may use. The run's allowed cores are a core list, or
  `all`. A run that takes more cores than the machine has, or than it may use there, is
  refused, with its own exit code.
- `book_cores(transport, folder, wanted, cores, *, computer, timeout, then, allowed=None) ->
  Booking` runs it. `then` is the command that starts the run, run under the same lock once the
  cores are booked. When it exits with `EXIT_NOT_STARTED`, `book_cores` raises
  `NotStartedError`, which `launch` turns into a `ProviderError`. A `Booking` is
  `Booked(cores, free)` or `NoFreeCores(free)`, where `free` holds the free cores themselves: a
  booking without cores can't be written.
  `BookingError` says why it failed: no `python3` or `flock`, bookings of a newer companion or
  damaged ones, a run that was launched already, a run bigger than the machine, or an answer that
  `CONVERTER` can't read. A shell startup file that prints a line, such as `~/.bashrc`, puts it
  before the answer.
- `PlainProvider.send(attempt, inputs, progress)` makes the folder, sends the inputs and writes
  `state` `sent`. A failure up to `sent` removes the folder, unless another computer took the run
  over (step 11). `start` calls `send`, then
  `launch(attempt)`. An app calls the two apart (step 12): an error of `send` removes the folder
  when the machine answers, an error of `launch` leaves the run `sent`.
- `PlainProvider.launch(attempt)` books the cores, on every machine, and starts `run.sh` as in
  step 5, in one command. When the cores aren't free, it raises `WaitingForCoresError(ref, free)`:
  the run stays `sent`, and the app calls `launch` again later.
- `PlainProvider.states` reports `waiting_for_cores` for a run that is `sent`, without a
  `launched` file, or with that of a start that died.
- `PlainProvider.check` refuses a run that takes more cores than the machine's list holds, or
  that allows cores that the list doesn't hold: `cores_wanted(resources)` is
  `threads × max(ranks, 1)`. With `ALL_CORES`, `check` can't read them: `start` does, in the
  command that makes the workspace (`taskset -cp $$`, the affinity that the booking reads),
  before it sends the inputs.
- `count_cores(transport, cores, *, timeout) -> CoreCount` runs the booking script with
  `--count`: under the lock, it counts the machine's cores and those of no live booking, and
  writes nothing. `CoreCount(total, free)` refuses a `free` above `total`.
  `PlainProvider.free_cores()` calls it. `PlainProvider.cores()` gives the count alone: the
  length of a core list, without a command, or `nproc` without `OMP_NUM_THREADS` for
  `ALL_CORES`, the affinity's count. The `Provider` protocol declares both, so
  that an app counts them through `RunJobs.provider`.
- The queue of waiting runs belongs to the app layer: each launch tries to book, so a small
  run may pass a big one. "Start next" and the line's order are in the records (step 12).
  `started_next(records, machine)` gives the run whose cores are kept: the last one moved, while it
  waits. Once it lacks cores in a check, the runs behind it take none of those that it may use.
  `RunJobs` launches no run just sent meanwhile: it leaves it to the check, which knows the cores
  that it may take. It launches it when the last launch of the run started next failed for another
  reason than its cores.
- **Each launch books on its own.** A run that ends between two launches of one check frees
  its cores: without a limit, the run behind would take them from the run ahead. Once a run
  waits, a run behind it is tried only if it fits in the cores free at that wait
  (`WaitingForCoresError.free`), among its allowed cores, less those launched since. It is
  booked among these cores only: the booking takes the lowest free cores, and a core freed
  during the check could be one that the run ahead waits for. A count alone isn't enough with
  allowed cores either: a run behind would be held back by cores that it may not use.
- The fake solver prints the cores it may run on, from `os.sched_getaffinity`.
- Left for later: the 30 s retry of the waiting runs and the queue's order across Open belong
  to the records and jobs of step 12.

Pitfalls:

- **The machine's `python3` can be 3.6** (RHEL 8). The script uses no syntax newer than 3.6:
  no `from __future__ import annotations`, and the generics of `typing`. Ruff's `FA`, `I002`
  and `UP` rules are off for this file only.
- **One file for every app.** A file per app would let two apps book the same cores. The
  bookings live in `~/.local/state/composeui-hpc/`.
- **The cores are known only once booked,** after `run.sh` is written. So `run.sh` reads them
  from the `cores` file when it starts the command, and `request.json` no longer holds them.
  The booking writes the `cores` file before the booking: a booking always has its file.
- **A second booking of one run must keep its cores.** A retry after a drop books again, and
  the first launch's `run.sh` may already read the `cores` file. New cores would leave it on
  cores that no booking holds.
- **A second booking of one run must start its 5 minutes again.** With the time of the first one, a
  run launched again after 4 min 58 s has 2 s to write its `pid`. If its command is stopped on the
  machine meanwhile, or stops waiting for `pid`, the lock on the bookings is free. Where the lock on
  `launched` can't be seen, another run then takes the cores that it starts on.
- **A slow start must keep its cores.** Once no launch waits for it, a `run.sh` that takes more than
  5 minutes to write its `pid`, such as on an overloaded machine, would find its cores given to
  another run. So the script looks whether `run.sh` holds the lock on `launched`. A free lock
  isn't enough: `run.sh` frees it once `pid` is written, so the script reads `pid` again. When the
  lock can't be seen, such as that of a run launched by version 0.1.0, the 5 minutes decide alone.
- **A start that failed must free its cores.** Its booking would last 5 minutes more: the run,
  behind a waiting one, would find its own cores taken and not be tried. The launch removes the
  run's `cores` file, and a booking without `pid` nor `cores` is stale. A full disk refuses a new
  `bookings.json`, but not a removal.
- **The booking and the start are one command.** In two commands, a computer that slept between
  them for more than 5 minutes found its booking stale and its cores given to another run. It
  then started its run on them all the same.
- **The script is read before the lock is taken.** `python3 -` under the lock reads the script
  from the connection: a computer that sleeps while it sends it would hold the lock.
- **The script inherits the lock, `run.sh` doesn't.** What outlives the launch must not hold the
  lock: the start closes it for `run.sh`, with `9>&-`. The script must hold it. With `flock -o`,
  only the process `flock` does. A launch past its timeout on `local` kills that process: the lock
  is free while the script goes on, and a booking made then is lost.
- **`printf` can end the command before the start.** On a connection that has ended, it gets
  `SIGPIPE`. The answer is printed in a subshell, so that the run still starts.
- **A cut script ends with the exit code 0.** Python runs the part that came, which can define
  functions and call none. A comment ends the script: without it, the script isn't run, and the run
  folder keeps no reason, such as a `SyntaxError`. The run starts only after an answer that holds
  cores.
- **A booked run can still wait.** A command stopped on the machine between the booking and the
  start, or an older version's connection that dropped there, leaves a run `sent`, with a `cores`
  file and no `launched`. The `cores` file stays when the booking turns stale, so it doesn't say
  that the run started: `launched` does.
- **Two launches of one run would run the command twice.** `run.sh` writes its `pid` only once it
  runs, so the `pid` can't guard. The launch fills a temporary file, then names it `launched` with
  `ln`, which only one launch can do. A launch that stops waiting keeps it, as `run.sh` may still
  start. It is removed only once nothing can start the command: by a `run.sh` that can't write its
  `pid`, by a launch whose `run.sh` has ended without one, or by the next booking once `run.sh`
  died.
- **A `run.sh` that has ended is seen by its process.** `setsid` doesn't fork here (step 5), so the
  background process of the launch is `run.sh`'s. The launch reads whether it goes on before it
  reads the `pid`: a quick run has ended too, with its `pid` written.
- **A `run.sh` that dies once no launch waits is seen by its lock.** A process number in `launched`
  could be another process's after a reboot, or never be written. A lock on `launched`, which
  `run.sh` inherits on the descriptor 8, ends with the process, whatever ends it (`START_DIED`).
  `launched` has its text before its lock: an empty one comes from an older version, or is
  being made where `ln` fails (see below). Read the `pid` after the lock: `run.sh` frees the lock
  once its `pid` is written.
- **A launch killed as it makes `launched` must not block the run.** Created, then filled, the file
  would stay empty for ever, and nothing would tell it from an older version's. `ln` names it once
  it holds the machine's name: killed after that, the launch leaves a file that nobody locks. On a
  file system without hard links, the launch creates it with `noclobber` (`set -C`), then fills it:
  there, a launch killed between the two still leaves the run `submitting`.
- **A hard link can hide a lock.** On WSL's `/mnt/c`, `flock` on one name isn't seen by the other:
  the start would look dead, and the command would run twice. The launch locks `launched` by that
  name.
- **Each launch needs its own temporary file.** Two nodes that share the folder, and not their
  locks, would replace each other's: `ln` would name the other's file. Its name holds the machine
  and the process.
- **A reader's lock can meet the launch's.** `states` tries the lock for a moment. The launch waits
  for it (`flock -w`): with `flock -n`, it could fail, and say that the disk is full.
- **A lock can be unseen from another node.** The login nodes of a cluster can share the run folder
  and not its `flock`s: a start on one would look dead from the other, and the command would run
  twice. `launched` holds the machine's name (`uname -n`), and only that machine believes a free
  lock.
- **A shutdown sends `TERM` before `KILL`.** Before the `pid`, `run.sh` must not take a signal for a
  cancel: the run would be `canceled`, and never start again. The app's cancel sends no signal then.
- **A power cut can lose what isn't on the disk yet.** Without its `pid`, a run that computed would
  start again. `run.sh` puts it on the disk before the command, and the launch does so for
  `launched`. `sync -d` needs coreutils 8.24: before, `python3` calls `os.fsync` (`SYNC`).
- **A full disk refuses the text that says so.** `cannot_start` is made with the folder, 1024
  blanks, and the launch writes over them in place (`1<>`): no block is added. A file system that
  copies on write, such as Btrfs, can still refuse it: the records of the computer then have the
  reason alone. Each booking blanks the file first, so that a run that only waits for its cores
  shows no old reason. The reason is written under the bookings' lock, before the command ends: a
  slow computer can't write it over a newer launch.
- **A `pid` is not proof of life.** A booking is freed only when its run is proven gone, with
  the same rules as `states()`: `boot_id`, the `cmdline` of `run.sh`, by any path of its folder, or
  a process left in its session.
- **A run bigger than the machine would wait forever.** With `ALL_CORES`, only the machine knows
  its cores. Refuse the run in `start`, before the inputs go, not only in the booking: a refusal
  there comes after gigabytes of inputs are sent.
- **`nproc` alone follows `OMP_NUM_THREADS`.** Unset it, and `OMP_THREAD_LIMIT`, so that the
  count is the affinity's, as the booking's.
- **`taskset -cp`'s text follows the machine's language.** `ssh` can send `LANG` to the
  machine, and util-linux translates the text before the list: zh_CN has a full-width colon,
  ko has none. Run it with `LC_ALL=C`, in `start` and in Test connection, before the list is cut
  at `": "`.
- **`coverage` can't follow the script,** which runs as `python3 -c` in another process. It is
  left out of the measure (`omit`), and the tests run it through each transport instead.

Tests: `tests/test_bookings.py` runs the script through each transport, with `HOME` in the test's
folder. Twenty bookings at once on sixteen cores never share one. A booking waits while the test
holds the lock, and doesn't wait for another booking whose script is half sent. A command killed
keeps the lock until its script ends, and a run starts after its connection has ended. Each kind of
stale booking is freed, and each kind of live one is kept. A run booked again keeps its cores, and
has 5 minutes from then to write its `pid`. After them, a start that holds the lock on `launched`
keeps its cores, and one that died frees them. A `pid` written while the script looks at the lock
keeps them too, and a look that fails leaves the 5 minutes to decide. A Hypothesis property checks
the queue, and another checks that the script reads and writes core lists as `runner/cores.py` does.
A run with allowed cores books them while lower cores are free, and waits while they are booked and
others are free. `ALL_CORES` books among the affinity's cores, and a run bigger than the machine, or
than its allowed cores there, is refused. A count leaves out the cores of a live booking, counts
those of a stale one, and writes nothing; a count that can't be read is a `BookingError`. So is a
booking with a damaged `bookings.json`, or on a full disk. `tests/contract/test_provider.py` books
every run, with `ALL_CORES`. It runs a run on its core while the next one waits as
`waiting_for_cores`, keeps the core of a run whose start is slower than the 5 minutes of its
booking, frees that of a run whose start failed, shows a run booked and never launched as
`waiting_for_cores` and starts it on its cores, refuses a run bigger than all the
cores, or with allowed cores off the machine, before its folder is made, runs a run on its allowed
cores, counts the cores and the free ones while a run holds one, and removes a folder that
can't be marked `sent`. A run whose launch can't lock `launched` waits, without its cores. A launch
waits for a reader of this lock. A launch killed as it makes `launched` leaves a run that waits. The
start is on the disk also with an old `sync`. A start goes on where a hard link hides its lock. A
start whose `launched` names another machine, or comes from an older version meanwhile, is left
alone. A run removed as it starts says so. A launch that can't lock the bookings says why in the run
folder. Why a launch failed is read on every computer until the next launch, and is cut to its size.
`tests/contract/test_every_provider.py` refuses a second launch.
`tests/app/test_jobs.py` checks the line with allowed cores: a run behind starts on its own free
core, and doesn't take a core freed during the round of the run ahead. A run that can't start behind
a waiting one is tried at each round. The cores are kept for the run started next, until another one
is. A run behind it takes the cores that it may not use. One whose last launch failed for another
reason keeps none.

### Step 10: the `sshd` image (§16)

Done: `tests/sshd/`.

- `tests/sshd/Dockerfile`: Debian, `openssh-server`, `procps`, `util-linux`, `coreutils`,
  `tar`, `python3` and `openmpi-bin`, with systemd, `dbus-user-session` and `libpam-systemd`:
  systemd starts `sshd`, and each login gets the user's systemd, so `systemd-run --user` caps a
  run's memory as on a server. The build argument `BASE` picks another system:
  `COMPOSEUI_HPC_SSHD_BASE=ubuntu:26.04` runs the tests on Ubuntu 26.04, with uutils'
  coreutils and Open MPI 5. The CI runs both. Its entry point installs the tests' key for `user`
  (`AUTHORIZED_KEY`), makes the host keys, and starts systemd.
- `tests/sshd/conftest.py`: the session fixture `sshd_config` builds the image, starts it with
  `--privileged`, a private cgroup namespace and a `tmpfs` on `/run` and `/run/lock`, as
  systemd needs, on a
  free port of `127.0.0.1`, and writes an `ssh` config file with a generated key
  and a throwaway `known_hosts`. `COMPOSEUI_HPC_SSHD_CONFIG` names another config file instead,
  whose `Host composeui-hpc-sshd` reaches a machine of the tester's. Without Docker or that
  variable, the tests are skipped.
- The fixture `real_ssh` puts first on `PATH` an `ssh` that reads that config file alone: the
  tester's `~/.ssh/config`, keys and agent are never used.
- `tests/sshd/test_end_to_end.py`, marked `sshd`, sends the fake solver as an input and runs it
  on the machine:
  - a run ends with its exit code, and its results come back through the real OpenSSH;
  - two threads run on the two booked cores, with `OMP_NUM_THREADS=2`;
  - each of two MPI ranks runs on the run's cores;
  - a run past its time limit is `timeout`, with 124;
  - a run past its memory cap ends with 137. The image must cap it: the test fails there
    without `systemd-run --user`, and skips only on a machine of `COMPOSEUI_HPC_SSHD_CONFIG`, or
    in cgroup v1, where another test checks that the run is `uncapped`;
  - under the memory cap, a command gets its arguments as they are;
  - `TMPDIR` is the machine's `tmpdir`;
  - a second app, on another connection, follows the run, takes it over and cancels it.
- `tests/test_runfolder.py` also checks the cap on the computer that runs the tests, where
  `systemd-run --user` caps memory.

Pitfalls:

- **systemd in a container** needs `--privileged`, its own cgroup namespace and a `tmpfs` on
  `/run` and `/run/lock`. A privileged container shares the computer's kernel, and systemd
  would write its settings: `systemd-sysctl` changed the host's `kernel.core_pattern` and
  `vm.max_map_count` until the image masked it, with `systemd-binfmt`, `systemd-modules-load`
  and udev. `STOPSIGNAL SIGRTMIN+3` stops it for `docker stop`; the fixture's `rm --force`
  kills it. `systemd-run --user` also needs the user's
  systemd: the image keeps it running (`/var/lib/systemd/linger/user`), and logins reach it
  through `libpam-systemd`. `KillUserProcesses=no`, systemd's default, keeps a run after its
  login ends.
- **`MemoryMax` alone doesn't kill a run where the machine has swap.** The run goes on in the
  swap, slowed down, until its time limit. `run.sh` adds `-p MemorySwapMax=0`, so that a run
  past its cap is killed (§9).
- **Tests in parallel share the machine's bookings** when they use one machine. A test waits
  for the cores of another: `launch` again until a deadline, as the app will.
- **A real `sshd` doesn't prove the run is detached.** Without a terminal, and without
  logind's `KillUserProcesses`, `sshd` leaves the processes of a session that ended. A run
  that stays attached passes here: the contract tests own `setsid` (step 5).
- **The machine is not this file system.** Every file of the run folder is read through the
  transport, with `cat`, never with `Path`.

Tests: the tests of `tests/sshd/` themselves. Run them with Docker, or with
`COMPOSEUI_HPC_SSHD_CONFIG=<config> uv run pytest -m sshd`.

### Step 11: stored runs and takeover (§10, §13)

Done: `PlainProvider.stored_runs`, `stored_sizes`, `take_over`, `retrieve` and `remove`.

- `create_run_folder` writes `holder`, the computer that holds the run, with `request.json`.
  The computer that starts a run holds it.
- `PlainProvider.stored_runs() -> StoredRuns` lists the folders of the workspace. One command
  reads each folder's `request.json`, `holder`, `taken_over` and `retrieved`; `states()` then reads
  the states of the runs that could be read. `StoredRuns.runs` holds a `StoredRun` per folder whose
  `request.json` is read: the `ref`, the `attempt`, the `computer` that started the run, the
  `holder`, `other_app`, the `state`, the `retrieved` list of `Retrieval`s, and the `problem` of an
  unreadable `retrieved`. `StoredRuns.unreadable` holds an `UnreadableFolder` per other folder, with
  its `problem`. Each list is sorted by name.
- Two types, not one `StoredRun` with `Optional` fields: an unreadable folder then can't hold an
  attempt or a state, and a readable one can't lack them. mypy checks it, not a test. Two lists,
  not one tuple of both types, so that a caller needs no `isinstance`. No caller needs the two
  kinds in one order; a view that shows them in one table sorts them again by `ref.folder`.
- `PlainProvider.stored_sizes() -> StoredSizes` reads the disk space of each folder with `du`,
  in a command apart from the list: the `total`, the `folders` and their `size`, and `complete`.
  `kept_inputs` is the part of the inputs of step 22.
- Pitfall: `du` prints a size and exits with 1 when it can't read a part of a folder. So `du`
  runs once per folder: its exit code says which one wasn't read whole. `folders` leaves that
  one out, and `total` is then a minimum.
- Pitfall: `du -s` writes nothing until it ends, so a lost connection doesn't stop it. The
  machine's own `timeout` does, under a shell: `LocalTransport` kills the command that it
  started, and killing `timeout` itself would leave `du`.
- `retrieved` is versioned JSON, `RetrievedFile` in `runner/runfolder.py`: each retrieval with
  its computer, its time and its files.
- `PlainProvider.take_over(ref) -> Attempt` runs one command under `flock` on the folder's
  `lock`: it prints `request.json`, checks its format version line, writes `taken_over`, then
  `holder`.
  Python reads the attempt from the output. A newer version's run raises `NewerFormatError`,
  and a folder without a valid `request.json` raises `UnreadableError`: `holder` stays.
- **The format line must accept every format this version reads** (`REQUEST_FORMAT`, 2 since
  the label, 3 since the inputs from earlier runs, 4 since the allowed cores). The shell checks
  of take over and remove are the guard: an older version whose check passed would write
  `holder` on a run it then can't read. So `request.json` is written in the oldest format that
  holds its request (`request_format`), and an unset new field is left out of the JSON.
- `PlainProvider.retrieve(ref, files, destination, *, progress)` calls `transfers.retrieve` with a
  `wrapper`: the remote `tar` runs under the lock, after a check that `holder` names this computer.
  `Transport.receive_tar` and `transfers.retrieve` take the `wrapper`, a command put before `tar`.
  Then `sync_files` puts the files on this computer's disk, and the machine's `python3`, under the
  lock, adds a `Retrieval` to `retrieved`. After `PartlyRetrievedError`, only the files in place are
  recorded.
- `PlainProvider(app=...)` names the app among those of its computer; `RunChecks` gives it. The
  takeover writes `<computer>/<app>` in `taken_over`. The cancel, the retrieval and the removal read
  it after `holder` (`_OTHER_APP`), and `ObservedRun`, `RunResults` and `StoredRun` say `other_app`.
  Without `app`, a provider acts for the whole computer, and takes a run over for all its apps.
- The errors: `RunTakenOverError(ref, holder, other_app=...)`, `RunBusyError(ref)` when the lock
  isn't free within the provider's `timeout` (`flock -w`, `-E 75`), and `RemoteCopyGoneError(ref)`.
- `PlainProvider.remove(ref)` removes the run folder under the lock, if this computer holds
  the run and the run can't go on: `exit_code` is written, or the session is gone, or `run.sh`
  was never launched, or was canceled before it started. A run that goes on raises
  `ProviderError`, "cancel it first". A folder gone already stays so.
- `states()` gives a folder that is gone the reason of §10: "The remote copy no longer exists
  (perhaps retrieved from another computer)."
- `PlainProvider.observe(refs)` gives an `ObservedRun` per run: its `RunState`, its `holder` and
  `other_app`, read in the same command. `states()` keeps the `RunState`s alone: the holder is no
  part of a run's execution state, and a record that compares two states must not see it.
- `PlainProvider.cancel(ref)` raises `RunTakenOverError` when another computer or app holds the run.
  A folder without `holder` is nobody else's: its run can be canceled.
- `TransferState.taken_over` is the transfer state of a run that another computer or app took over.
- `transfers.retrieve` is no longer in the package's namespace: it doesn't check the holder.

Pitfalls:

- **A folder name can hold any byte but NUL,** a line break included. The listing ends each
  field with NUL, and leaves out the NULs of a damaged file, so that the fields that follow
  never shift.
- **A folder that can't be read is listed, not skipped.** A folder without `request.json`
  may be one whose creation was cut, or someone else's. The user sees it; nothing proves that
  the companion made it, so the companion never removes it.
- **A folder of a newer version is left alone:** its `NewerFormatError` is the `problem`, and
  its state isn't read, as its files may mean something else.
- **The holder check and the `tar` are one command.** Checked in a command of its own, the
  holder could change before the `tar` starts: two computers would retrieve the run.
- **A cancel checks the holder before it writes `cancel_requested`.** A mark left by a refused
  cancel would stop a run that `run.sh` starts later. The check takes no lock: a copy of the
  running run holds it for as long as its stream.
- **A lock file, not a lock folder or a marker.** `flock` holds the lock in the kernel, for the
  processes that hold its file open. A dropped connection ends them, and frees the lock: there
  is never a stale lock to clean up. A marker file would outlive a crashed app.
- **`LoggingTransport` must pass the `wrapper` on.** A wrapper dropped there would retrieve
  without the lock and the check, and nothing would say so.
- **A record that the machine refuses doesn't fail the retrieval.** The files are in place
  already. A `retrieved` that is damaged or from a newer version is left as it is, and the
  refusal is logged. A dropped connection during the record raises: retrieving again is safe.
  The record doesn't check the holder: it says who retrieved, which stays true.
- **`remove` never removes what it can't prove it made.** A folder without `request.json`, or
  with one in another format, is kept: it may be someone else's. The check is the version line
  that `to_versioned_json` writes, read by `grep` under the lock.
- **A run launched without a `pid` may still start.** `run.sh` can be on its way: `remove`
  refuses it, unless a cancel came first, which `run.sh` reads before the command, or `run.sh` died
  (`START_DIED`).
- **`run.sh` writes `pid` under the folder's lock.** Without it, a `run.sh` that starts as
  `remove` deletes the folder writes `pid` after `remove` looked, misses the cancel that
  `remove` deleted, and starts the command in a folder gone. `run.sh` opens `lock` with
  `command exec 9>>`: a plain `exec` whose file can't be opened ends `sh` before the test of
  the folder. It closes the lock right after `pid`: a run that kept it would refuse each
  takeover and retrieval while it runs.
- **The folder can go between its test and `flock`.** Another app may remove it in that
  instant: `flock` then can't create `lock`, and exits with 66, as for any other error. So
  `flock` doesn't replace the shell (no `exec`): once `flock` fails, the shell tests the folder
  again, and a folder gone exits with the code of a folder gone. A folder removed while the
  action waits for the lock is found by the test that each command makes under the lock.
- **A send that fails may no longer hold its run.** The machine can have marked the run `sent`, and
  the computer slept before the answer. Another computer that took the run over since would lose it,
  with its results. So the removal of a failed send, `remove_failed_send`, checks the holder under
  the lock as `remove` does. It also keeps a run that was launched: this computer can have taken it
  back, with its results. The folder has its `lock` from the start: without room for a new file,
  `flock` couldn't create it, and the folder of a send that filled the disk would stay. `lock` comes
  before `request.json` in the archive: after it, `tar` could replace the one that a takeover holds.
- **A file can be written in the folder while `rm -rf` empties it.** `run.sh` writes `state` after
  `exit_code`, and `flock` creates `lock` again, both by the folder's path. `rm` then can't remove
  the folder: "Directory not empty". So `remove` moves the folder to a hidden name,
  `.removing-<run-id>`, in the same workspace, and removes it there. The `tar` of a cut send can
  still write in the moved folder for a moment, because it works in the folder and not by its path.
  So `rm` is tried again, 10 times at most. A hidden folder left by a removal that failed is removed
  first. The listing of the stored runs leaves it out.
- **A send can make a removed folder again.** The computer that sends the run sleeps between two
  tries. Meanwhile, another one takes the run over, cancels it, and removes it: nothing is left to
  tell the next try. So `remove` leaves `.never-sent-<name>` before it frees the name, or just
  after on a full disk without hard links. A send that fails on its own leaves none: its next try
  would be refused.
  - Pitfall: these files would fill the workspace. A file's age says that it is of no use only if a
    send can't outlast it. So `RunJobs` stops trying a send after `SEND_LIMIT`, a day of the wall
    clock, as `time.monotonic` stops while the computer sleeps. `PlainProvider.send` makes no folder
    after it either: the computer can sleep inside one try. `remove` deletes the files older than
    `NEVER_SENT_DAYS`, 30 days.
- **`holder` doesn't say that this computer took the run back.** Another computer takes the run over
  during its send, then another session of this one takes it back: `holder` is the sender again. The
  send that fails then removed the folder that this session follows, before the app read its
  records. So a takeover leaves `taken_over`, and the removal of a failed send keeps such a folder.
- **`holder` doesn't tell two apps of one computer apart.** After a takeover by the second one, both
  retrieved the run, and the first one could remove the folder before the second one had its files.
  `taken_over` names the computer beside the app: a takeover that is cut between the writes of
  `taken_over` and `holder`, or one by version 0.1.0, which leaves `taken_over` as it is, then
  names a computer that isn't the holder, and refuses nobody.
- **A `tar` that fails before its first byte is a `TransferError`; one that fails later is
  not always.** When a requested file is missing, `tar` still ends the archive: the check of
  the members fails first, with `UnsafeArchiveError`. Either way, nothing is written.

Tests: `tests/contract/test_provider.py` lists a run that ended, with a hand-written
`retrieved`, and a run that was sent; a plain file of the workspace is no run. Each kind of
folder that can't be read is listed with its problem. A Hypothesis property draws folder names
with spaces, line breaks, quotes and a dash, and `request.json` files that are valid, broken,
hold a NUL or come from a newer version: each folder is listed once, with its own file read.
A second app finds a held run, takes it over, retrieves it and removes it; the first app's
retrieval is refused and writes nothing, then the first app reads the remote copy gone. The
last of two takeovers holds the run. A folder without `holder` is retrieved once taken over, and
its run can be canceled. The first computer's cancel of a run taken over is refused and leaves no
mark, also before `pid` is written; the new holder's cancel ends the run. Two apps of one computer
do the same with `app=`. In `tests/contract/test_every_provider.py`, the holder removes an ended
run, twice without an error.
With the lock held by the test, a takeover, a retrieval and a removal raise `RunBusyError` and
change nothing. A takeover during a retrieval's stream, held by a result bigger than the pipes,
is refused. A fake `flock` removes the folder just before the real one: the takeover and the
retrieval raise `RemoteCopyGoneError`, and the removal does nothing. Over the fake `ssh`, a
connection dropped during a takeover or a retrieval leaves the lock free. A newer, missing or
hand-written `request.json` is never taken over. A `retrieved` that can't be read is never
overwritten. A partial retrieval records only the files in place. A takeover that can't
write `holder`, and a `tar` that fails on the machine, are errors that change nothing.
`tests/test_remote_log.py` checks that the log passes the `wrapper` on, and
`tests/test_namespace.py` that `__all__` names each export.
The holder removes an ended run, twice without error. A run that goes on, a run that may still
start, another computer's run and a folder not proven ours are kept; a run canceled before its
start, or never launched, is removed. An attempt canceled, or removed before its start or once taken
over, is refused when it is sent again; one whose send failed is made again. An attempt is refused
while an earlier one is sent, waits or runs, and once a later one is there. A send that loses its
answer while another computer takes the run over keeps the folder, launched or not: the run
completes for that computer. `tests/test_runfolder.py` holds the lock as a removal, starts `run.sh`,
checks that it waits without `pid`, then removes the folder: `run.sh` ends with `90`, and the
command never runs. `tests/sshd/` runs the case of §16 through the real OpenSSH, and checks that a
retrieval cut on this computer frees the lock on the machine.

### Steps 12 to 14: the app layer (§12 to §14)

Start these only once the runner is stable. Before that, check in `composeui-new` (or the
lowest version of the range the companion pins, §5) the real signatures of `SqliteDatabase`, `shared`,
`Jobs.start`, `Task` and `MainView.loaded`. ComposeUI is pre-alpha (§5).

- `RunRecords` (done): the tables of §12, in `app/records.py`. `RunRecords.records.add` writes
  the record **before** sending, in `waiting_to_send`. `observe` drops a state older than the
  stored one (§13), an unchanged one, and any state after an ended one. `unfinished(machine)`
  gives the checking job its runs.
- Each attempt has its own states: a write names its `Attempt`, never a run ID alone, so that
  the retrieval of a first attempt never writes over a second (§6). `get(run_id)` gives the
  last attempt, `attempts(run_id)` each one, and `add_attempt` adds one to a recorded run
  (`AttemptTakenError` for a number taken). The records' version 2 brings these states; its
  migration gives each run's states to its first attempt, the only one before.
- Pitfall: the migrations run in one transaction, without foreign keys. `commit` does nothing in
  them, `rollback` and `VACUUM` fail, and `ON DELETE CASCADE` deletes nothing: delete the rows that
  refer to a deleted row too.
- `add` refuses a run whose ID is already recorded (`RunIdTakenError`), and the app draws a new
  ID. The check of step 4 sees only one machine's workspace: two runs on two machines can still
  share an ID.
- Pitfall: a time is stored as ISO text with its zone, and compared as a `datetime`, never as
  text. A provider can read a time in another zone: `10:00+01:00` is before `09:30+00:00`.
- `RunJobs` (done), in `app/jobs.py`. `run(request, inputs)` starts a job per run: it
  checks the request, runs `true` on the machine (a machine that doesn't answer records
  nothing), records the run, calls `add_to_study`, then `provider.send` and `provider.launch`
  apart (§13). A dropped connection retries the send from the start, `SEND_RETRIES` times; any
  other error fails it at once.
- One checking job per machine, for the whole app (done): a ComposeUI `Task` with `every` (§2), in
  the service of `RunChecks` (`app/checks.py`), one per app. The app gives `RunChecks` the records'
  file, the machines, `every`, `computer`, `clock` and `remote_log`, then passes `checks.service` to
  `run(services=[...])` and the same `RunChecks` to each session's `RunJobs`. The service builds its
  own model on the records' file (`ServiceContext.use_model`). It starts a machine's task as it
  starts, at each `changed` of the records, and every `every` seconds, for each machine with
  `records.unfinished(machine)`. The task calls `provider.observe(...)` for these runs, writes only
  the states that changed, and launches the runs that wait for cores, in their order. A failure
  changes `ConnectionState` only, and the task's backoff slows the next read. It stops once no run
  of the machine goes on.
- Each `RunJobs` retrieves the runs that ended: a job reads those to retrieve (`ended_in` of
  `app/records.py`) at each `changed` of the records (`Task.start_latest`), and a repeating `Task`
  every 2 s (`_LOOK_EVERY_S`).
- Pitfall: a run can become free to retrieve without a signal here. A retrieval that stops as its
  page or window closes frees its claim without a write. So does a send whose run was canceled
  during its launch. Another process, such as another window, writes without a `changed` here. So
  the look comes often. It asks SQLite only for the runs to retrieve: reading every record took 50
  times as long, 53 ms for 1000 runs. When it finds one, it also reads their last sends and
  takeovers (`last_sent`). It asks nothing of the machines.
- Pitfall: a retrieval that an unknown error stops, such as a defect, would start again at each
  look. It is `failed`, with the reason, or stays `retrieved` when it was so before. A canceled
  one stays as it is: the next look, of this session or another, starts it again.
- Pitfall: on a full disk, the record itself can't be written, neither `retrieving` nor `failed`.
  The looks then leave this run for 2 s, then twice as long each time, up to 30 s (`_put_off`), and
  start the others. They forget this wait once another app retrieved the run, or once its input
  folder changed. They also forget it after a takeover, which leaves an event (`note_taken`) even
  when it changes nothing else: every session and app reads it (`last_sent`). When another process
  keeps the records locked, they leave the others to the next look: each write waits for a minute,
  on the main thread.
- Pitfall: a write emits `changed` as it commits. On the web, a job that emits waits for the lock of
  the session, which a request holds while it handles a click. A click that waits for a lock that
  the job holds, such as `retrieve` for `_transfers_lock`, then freezes the page for ever. It also
  happens without a click: the end of another job holds the session's lock too, such as the look for
  the ended runs, which takes `_transfers_lock` to retrieve them. On the main thread,
  the slots run at once, with every toolkit: one that takes the lock of the write, such as
  `relocate`'s, waits for ever. So a write under a lock of `RunJobs` or `RunChecks` is in a
  `changed_after` (`app/records.py`), entered before the lock: `changed` comes once the lock is
  free. The state is still written under the lock. To emit, `changed_after` inserts a row and
  deletes it: ComposeUI has no other way to tell every session.
- Pitfall: the service has no session's function: a run that it finds `taken_over` gets the call
  of `transfer_ended` at the next `follow` only.
- Pitfall: `changed` stays in one process. Another app on this computer writes the same file
  without a `changed` here, and Open no longer starts a check. So the service also looks at the
  records every `every` seconds.
- Pitfall: a newer app can update the records while an old window is open. ComposeUI then raises
  `DatabaseVersionError` at each use of them, and asks for a restart for each job that fails with
  it. A repeating task would fail at each round: the service's would log it every `every` seconds,
  and the session's look would show the message again every 2 s. So the service ends its tasks and
  says so once in the log, and a session ends its look for the ended runs (§13).
- Pitfall: a job that raises a programming error, such as a `TypeError`, ends its task's repeat
  without `finished`. The look starts a machine's task again when it no longer repeats.
- `RunJobs.follow(run_ids)`, from `MainView.loaded`: it starts the look for the ended runs again,
  which Open cancels. The checks of the service go on through Open. A run cut in `waiting_to_send`
  or `sending` is `failed` and its folder removed, or `taken_over` and its folder kept when another
  computer holds it; a run cut between the send and the launch gets `unknown`, which the check
  reads.
- `RunJobs.cancel(run_id)` (done): a job that calls `provider.cancel`, then reads the run's state
  and records it. One cancel per run at a time: a second returns `None`. `can_cancel(record)`
  refuses an ended run, an abandoned one, one taken over, and one removed.
- A run that another computer or app holds (done): the check, or the refused cancel, writes
  `taken_over`. So does a send whose removal is refused: one that failed, that the user canceled, or
  that the app's stop cut. `provider.send` raises its own error, not the holder's: `RunJobs` calls
  `remove_failed_send` again after each failure to learn it, except `RunFolderExistsError`, whose
  folder isn't this send's. It writes only over the state that the attempt had before: the user can
  take the run back meanwhile, from another session. The end of a send, `sent` included, is written
  over `waiting_to_send` and `sending` only, and a send whose run was taken back or removed isn't
  tried again, nor is a retry that waited in line while another session took its attempt over. The
  last look at a cancel comes just before `sent` is written: a later cancel ends the run on its
  machine, after its launch. When the holder has the folder's lock, such as for a retrieval, the
  removal is refused as busy: `RunJobs` then reads the holder without the lock. The cancel, the send
  and the retry call `transfer_ended`; the check can't (see the service above). `let_go(transfer)`
  in `app/records.py` names the three states, `taken_over`, `abandoned` and `removed`, that end
  the checks, the launches and the cancels of a run whose last execution state still says that it
  goes on.
- Pitfall: a check can read the old holder, then write after this app took the run back. Nothing
  would read the run again. The app's `RunChecks` (`app/checks.py`) counts the takeovers that
  the jobs of its sessions start and end: a holder read across one of them, or during the
  takeover of this run, is dropped. It doesn't see the takeover of another window of the app. So
  `taken_over` reads the holder again once it has written: when this computer holds the run, the
  run is `sent` again. When the machine doesn't answer that second read, or has moved or been
  removed meanwhile, the run stays `taken_over`: take it over again then.
- The transfers of another session or app on this computer (done): the records are shared, but
  `_sending` and `_retrieving` are one `RunJobs`'s. `RunRecordTable.claim(attempt)` takes the
  attempt's claim, a `flock` (`msvcrt.locking` on Windows) on a file of the folder
  `<records' file>-transfers`, with `try_claim` of `runner/locks.py`. A send takes it before it
  records the attempt, a retrieval before it starts. Both release it once their last state is
  written. A retrieval that removes the run's folder keeps it until the removal ends, or another
  session would retrieve from a folder that goes. Open, the end of a cut send and the start of a
  retrieval leave a claimed attempt alone (§13). `RunRecordTable.claim_copies(attempt)` is the claim
  of its copies, apart: a run can end, and be retrieved, during its copy. `take_over` and `relocate`
  take both claims of each attempt (`_FolderClaims`), so that no session holds the old folder.
- Pitfall: a session that sends a run holds its claim too, and a takeover must stay possible then:
  the sender can sleep. So `_FolderClaims` accepts a claim refused for a run that hasn't ended, and
  tries it again once the machine has made this computer the holder.
- Pitfall: a free claim doesn't prove a cut transfer. Its holder may have just written its last
  state: read the record again once claimed, also for a retrieval of the files that the user
  chose. The claim is held while the work goes on, never taken to test, released, then acted on.
  `followed` alone takes it for an instant, to know whether a send goes on: so Open tries the claim
  of a cut send up to three times before it leaves it to another session.
  A retry that claims an attempt that another session has just sent finds it recorded
  (`AttemptTakenError`): it is refused, without the call of `transfer_ended`, which is that
  session's.
- Pitfall: two opens of one file must conflict in one process too, since the sessions of a web
  app share it: `flock`, not `lockf`, whose POSIX locks are per process. A holder removes the
  file while it holds it, on Windows just after it releases it, since Windows refuses to remove
  an open file. `try_claim` takes the lock again when the file it locked was removed meanwhile,
  unlike `lock` of `machines.json.lock`, whose file is never removed for this reason.
- A cancel during a send (done): the job that sends the run owns it until the launch is over.
  `cancel` only marks its `_Send` (`asked`) and wakes the job, which stops, removes the folder and
  writes `send_canceled`, or `taken_over` when another computer holds the run. After the launch, the
  job reads the mark once more under the lock, and calls `provider.cancel` itself: no cancel falls
  between the two.
- Pitfall: a send can start long after Run. The job dates the inputs first (`FileList.dated`), and
  `send_tar` compares the date before and after it reads each file. The date isn't taken from the
  walk of `build_file_list`: on Windows, a folder's listing can give an old one, such as for a hard
  link, and the run would be refused each time.
- Pitfall: Open cancels every job too. A send must not read `Job.is_canceled` as the user's
  cancel: only `asked` is.
- Pitfall: killing `ssh` in a send leaves the remote `tar` writing for a moment, and `rm`
  then finds the folder not empty. `send_tar` closes the stream and waits for the process first,
  and `remove` tries `rm` again (step 11).
- Pitfall: `progress` is called again as `tarfile` closes its stream: a callback that stops a
  send must raise each time, not once.
- `RunJobs.abandon(run_id)` and `RunJobs.follow_again(run_id)` (done): the transfer state
  `abandoned` (§6, §13), for a run whose machine never comes back. `unfinished`, `ended` and
  `holds_machine` leave it out, so mypy's `assert_never` doesn't see every decision: the
  checking round also reads the record again before it launches a waiting run. The records'
  `schema_version` 3 changes no table: an older app then refuses records it can't read. Nor does
  5, for `send_canceled`.
  - Pitfall: another session can still send the run when the user follows it again. The run would
    be `sending` once sent, and the next Open would remove it as a cut send. So `follow_again`
    takes the attempt's claim first, and refuses when a send holds it. It then reads the record
    again, and keeps the claim until it has written: the send can end just after the click.
  - Pitfall: a record without an execution state isn't always a cut send. The app can stop once the
    run is launched, before it writes so. The machine then refuses to remove the folder, with
    `KeptRunError`, and the run is `sent` again. Or it can stop between the send and the launch: the
    folder reads `waiting_for_cores`, and the checks launch it. After any other refusal, such as for
    a folder without `request.json`, the send is `failed`: nothing would ever start this run.
- `RunRecord.cores` (done): the cores that the attempt got, from the last `RunState`. `observe`
  keeps the cores read before when a state comes without them. `schema_version` 6 adds their column.
  The memory cap of `RunState` is kept the same way: `schema_version` 8 adds its column.
  The migration from version 1 makes the table of version 2, not today's: a later migration would
  add a column that is there already.
- `note_launch(records, attempt, reason)` (done): the checking round writes why a waiting run
  can't start in the `reason` of its `RunState`, or `None` once a launch starts it or finds only its
  cores taken.
  - Pitfall: the run folder has a reason too, `cannot_start`, which another computer can have
    written. `observe` takes it when the run starts to wait, then keeps this computer's: with both,
    the reason would change at each check.
  - Pitfall: the records can change during the try, such as by a cancel. `note_launch` writes the
    reason only while they say that the run waits, in one statement.
  - Pitfall: another app can start the run between the read and the launch. The booking then raises
    `StartedAlreadyError`, a `BookingError`, which isn't a reason: the next check reads the run.
  - Pitfall: a run behind a waiting one isn't tried, and its last reason can be out of date. The
    round clears it.
- `RunRecordTable.cannot_start_yet(machine)` (done): these reasons, by the attempt's name, and
  `None` for a run that only waits, for `MachinesScreen.show`, which reads the run folders. Its
  answer comes before the folder's reason, which stays while the run isn't tried. A row shows a
  reason only while its folder says that the run waits: the records can be older than the folder.
- `RunRecord.removed_after_retrieval` and `removed_from_machine(record)` (done): the run folder is
  removed once every file came here (§11). `schema_version` 7 adds the column. It isn't a transfer
  state: each app that tests `retrieved` would miss most of its runs, as machines remove them by
  default. `removed_from_machine` leaves out `send_canceled`, whose folder can stay on a machine
  that doesn't answer.
- `RunRecord.choice` (done), a `RetrievalChoice`: the files that the user chose at the last
  retrieval, and the run's own folder in the one that they chose. A cut retrieval goes on with it
  (§13). `schema_version` 9 adds the column. It is written with `waiting_to_retrieve`, in one
  transaction: a stop just after can't send the files elsewhere. A second retrieval that fails
  without its files gives the choice before it back. A takeover forgets it, and so does an abandon,
  unless a stop cut the retrieval.
- `RunRecord.received` (done): each file that came whole to this computer. Pitfall: a machine whose
  disk is full doesn't note in `retrieved` a file that came. A removal looks for both.
- `RunChecks(remote_log=...)` (done): the `remote.log` of each attempt (§11). `RunChecks.held`
  (`app/checks.py`) keeps the commands of a provider in a `HeldTransport`, and `RunChecks.logged`
  writes them to the attempt's file, then logs there. The checks of a start are held until the
  run is recorded; the launch of a waiting run until it starts or fails. `RunJobs.provider` stays
  without a log: the views and the reads of the states use it. Tests: `tests/app/test_run_logs.py`.
- `RunJobs.log(run_id)` and `stream_log` (done): the run's `LogStream`, and the function of the
  job that streams it with `Job.run_program`. It reports `LogText`, `LogConnection` and
  `LogGone` values, and `LogReports` since step 21.
  After each stop, it reads the run's state: the stream of an ended run ends once its log is
  whole; a state read that fails reports `reconnecting`, and the stream tries again from its
  byte, every 30 s at most.
- Pitfall: the state is read after the stream stopped. A run waiting for its cores has no log
  yet: its stream stops at once, and the run can start and end before the state is read. So
  the log of an ended run is read once more, from its byte, before the stream ends.
- The retrieval (done, with its views): `RunJobs` retrieves each ended run in a job, once the
  check, a cancel or `follow` sees the end. `provider.results(ref)` lists `run/` with the
  holder and `retrieved` in one command; the files that this computer has are left out. Above
  `retrieve_choose_mb`, the run is `waiting_for_choice` and the main view notifies the user.
  `RunJobs.retrieve(attempt, files, into)`, `copy`, `copies` and `remove_copies` are the user's
  calls. One big transfer per machine at a time: ComposeUI's `JobSlots`, with the place in the
  reason.
- The folder of the results is `RunJobs(..., results="results")`: one folder's name, at the
  root of the input folder. `RunJobs.results_folder(record)` gives a run's, and the views get it
  from the app. `RunJobs.inputs(request)` lists the files without it, and `run` removes it from
  a list that the app built.
- `RunJobs.relocate(run_id, folder)` changes the input folder of a recorded run, whose study
  moved. `RunRecordTable.relocate` writes it in the run's request and in each attempt's, in one
  transaction: `results_folder` reads the run's, and a retry starts from the attempt's.
  `add_attempt` gives a later attempt the run's input folder: one taken over names the folder
  of the computer that made it. `RunJobs.take_over(run, folder)` records the run with `folder`.
- Pitfall: the machine's `retrieved` file names a computer, not a folder. Its files can be deleted
  since, or be in the folder of another study. So `missing_files` also looks at the results folder,
  before each retrieval and in `RetrieveDialog`, and `whole_files` before the removal of the run's
  folder and in `RemoteFiles`. `missing_files` looks for the file's name alone: an app or the user
  can change `result.json`, and a retrieval would replace it. `whole_files` compares the size too: a
  file that was cut has the name of a whole one, and keeping the run's folder loses nothing.
- Pitfall: Windows and macOS ignore the case of a name. The results `Log` and `log` are one file
  there, and both names are found. `whole_files` counts neither.
- Pitfall: a file moved into place isn't on the disk yet. `sync_files` calls `os.fsync` on the files
  and on their folders before the removal of the run's folder. `PlainProvider.retrieve` calls it
  before it writes `retrieved`: else a power cut between the two leaves a cut file that counts as
  retrieved. Windows refuses `os.fsync` on a file opened to be read, and on a folder. Some shared
  file systems refuse it on a folder too, with `EINVAL` or `ENOTSUP`: only then is it no error. On
  macOS, `fsync` leaves the content in the disk's own cache: `_sync` also asks for `F_FULLFSYNC`,
  which some disks don't have (`ENOTTY`). The CI job `macos` tests it.
- Pitfall: a transfer's job keeps the record that it started with, and the stored state can
  still be `sent` when it starts. So `RunJobs.relocate` reads its own jobs, under their locks,
  and takes the claims of the attempts, which another session holds as it uses the folder.
  It doesn't read the stored state: `retrieving` is also what the app's stop leaves, and `follow`
  would then retrieve into the old folder before the app can change it.
- Pitfall: the results are in the input folder. Without this exclusion, each run sends the
  results of the runs before it again.
- Pitfall: a retrieval's job wrote its last state, then called `transfer_ended`, then let the
  attempt go. Between the two, the run showed `destination_missing`, and "Retrieve into…" did
  nothing. `_last` writes the state, lets the attempt go and takes the call's turn in one step.
  The calls of a run wait for their turns: a click that starts a new retrieval can't make the app
  hear of a later state first. The folder's removal after the retrieval comes after `retrieved`:
  an app that stops between the two finds the run retrieved, never `retrieving` with its folder
  gone. During the removal, `retrieve` refuses with a reason, and the other clicks work.
- Pitfall: a send that failed showed `failed`, then called `transfer_ended`, then let the
  attempt go. Retry did nothing in between, and `relocate` refused. `_let_go` writes the state,
  removes the send's mark and the retry's, and takes the call's turn in one step.
  `RunFolderExistsError` on a retry forgets the attempt in that step too: the app never hears
  of an attempt that another computer made.
- Pitfall: a retrieval can end after the user removed the run folder. Its `failed` would then
  write over `removed`. `set_transfer(..., unless=(removed,))` reads the stored state and
  writes in one transaction.
- Pitfall: a run that was `retrieved` holds no machine, so its machine can move. Retrieved again, it
  would end `failed`, and hold the machine at its new address. `_last` writes `retrieved` again
  instead, with the reason, and with the choice of before unless the new files are here.
  `note_before` keeps that choice for a retrieval that a stop of the app cuts: `schema_version` 10
  adds its column.
- Pitfall: a run folder removed after its retrieval holds no log, and its state reads `unknown`: the
  stream would try forever. `_FOLLOW` exits with `LOG_GONE`. The stream then reads the rest from
  `LogStream.retrieved`, the copy in the folder of `RunRecord.choice` or in `results_folder`, from
  its byte, and ends. Without the copy, it reports `LogGone`: an event, not an error, because
  ComposeUI logs each job that fails with its traceback.
- The choice before a retrieval always keeps `run/log` (`runfolder.LOG`): the log of an old
  run is read from its copy, once its folder is removed.
- Pitfall: a test that waits for many tries of a stream lets its delay grow to 30 s. Hold
  `LOG_RETRY_MAX_S` short in such a test, or the log comes after the test's deadline.
- Pitfall: the stream's offset counts bytes (§13), but `run_program` decodes text. Decode as
  Latin-1, a character per byte, to count the bytes, then decode UTF-8 with an incremental
  decoder of your own. It keeps a character whose bytes come in two tries.
- Pitfall: `follow_log` ends with 0 for a run not started yet, such as one waiting for its
  cores: without `boot_id` or `pid`, `_FOLLOW` reads the whole log, which doesn't exist yet. A
  full disk can take `boot_id` and refuse `pid`. Only the state read after it tells the end.
  A log without `pid` comes from a `run.sh` of version 0.1.0, whose end nothing tells: the stream
  fails.
- Pitfall: a drop can cut the stream of a run that has just ended. The state then says ended,
  and the rest of the log is still to read: follow again at once while each try brings more.
  A second drop can bring nothing. Only a read that ends with 0 shows that the log is whole: after
  another one, `_follow` waits and tries again. It raises after `LOG_FAILURES` tries in a row with
  nothing new, while the machine answers. A stream that lasted `LOG_FOLLOWED_S` is no such try: a
  run can write nothing for hours between two drops.
- Pitfall: on Python 3.9, a `break` or `continue` alone in an `if` of a loop never reports its
  line to coverage: CPython 3.9 jumps past it. Write the loop with a condition instead.
- Pitfall: `BookingError` is not a `ProviderError`. A launch that can't book leaves the run
  `sent`: catch it with the provider's errors, or the run looks failed.
- Pitfall: Open can come while this app still sends a run of the study. `RunJobs` keeps the
  attempts it sends in a set, and `follow` leaves them alone: without it, Open would remove a
  folder mid-send. An attempt joins the set before it is recorded, never after: an Open between
  the two would find it `waiting_to_send`, and fail it.
- Tests: `tests/app/test_jobs.py` runs the fake solver through `RunJobs` and a `MainView` that
  no toolkit shows (`Jobs.wait(until=...)`), locally and over the fake `ssh`. The app of the
  tests is in `tests/app/runs.py`, and its fixtures in `tests/app/conftest.py`.
  `tests/app/test_retrieval.py` owns the retrieval: the folders, the choice, each end state,
  the retries, a cancel during a retry, Open, the jobs that Open drops, the end of a takeover, the
  looks (a closed page or window, another process, a defect, a record that can't be written), the
  queue, the copies, and the last copy of the results: files deleted here, a takeover into another
  folder, two sessions, the order of the `fsync` and the removal.
  `tests/app/test_page_locks.py` owns the locks: a click while a job writes a run's state, and an
  action that the app calls from `changed`. It also owns what happens when `changed` fails: an
  error of the app's slot, in a click and in a job, and a database that refuses the write that
  emits.
- Views: start with `RunTable` and `RunLog` (done, in `app/views/runs.py`), then
  `MachinesScreen` and `TestConnection`, then the dialogs. A view shows what the app gives it
  and tells the app with a signal: `RunTable.show(records)` and `cancel_clicked`,
  `RunLog.follow(stream)`. It holds no `RunJobs` and no records table.
- Pitfall: a view's field type must be read at run time: cattrs reads it when the study is
  saved. On Python 3.9, `Task[None, [LogStream], LogEvent]` can't be: keep such a task in a
  plain attribute set in `__attrs_post_init__`, not in a field.
- Pitfall: a click can come from a button shown before the run's last change, as on the web.
  `RunTable` checks `can_cancel` again before it emits `cancel_clicked`.
- Tests: `tests/app/test_views.py` shows records written by the test in `RunTable`, and the
  fake solver's log in `RunLog`, in a main view that no toolkit shows.
- `MachinesScreen` and `TestConnection` (done, in `app/views/machines.py` and
  `app/views/connection.py`). The screen emits `machine_saved`, `machine_removed`, `test_clicked`,
  `stored_runs_wanted`, `remove_runs_clicked`, `remove_retrieved_clicked` and `take_over_clicked`;
  the app gives it `show(machines, holding)` and `read_stored(provider)`. Its `connection` is a
  `TestConnection`, in a tab.
  `TestConnection.start(machine)` runs `check_connection` in a task, through `use_connection` of
  `app/login.py`, and emits `versions_found`, and `cores_found` for a machine without a core list.
  `MachinesScreen.show_cores` keeps those cores for the session, not in `machines.json`: the "Cores"
  column shows `all — 0-5` while the machine keeps the kind and the address that it was tested with.
- With `can_log_in`, `TestConnection` also logs in, installs a key and disconnects, through
  `app/login.py` (§8). Its orders are those of `specs/LoginScreen.tla`. One task does these and the
  test: the newer replaces the other. The job reports each question as an `AskedQuestion`, which
  holds its own answer: an answer can't reach the question that comes next.
- Pitfall: ComposeUI still hands the main thread what a canceled job reported before the cancel. So
  the view looks at `is_canceled` before it shows a question.
- Pitfall: an exception keeps the frames that it crossed, with what the user typed, and ComposeUI
  logs the one that a job raises. So `use_connection` returns a `LoginFailed` with the text alone.
- Pitfall: a login that failed or stopped can leave the connection open, such as when the key can't
  be installed. So the job asks `ssh` at its end, and the buttons show what it answers.
- Pitfall: a job canceled as the user selects another machine still reports its steps and its end.
  So `clear_test` leaves the view without a machine, and the view then shows nothing. A result of
  the machine before, with its "Disconnect", would look like the new one's.
- Pitfall: `SimpleQueue.get(timeout=0)` now and then waits for ever, on Python 3.9 and 3.10: about
  once in 20,000 calls. A login that the user stops would keep its thread and its `ssh`. Call
  `get_nowait()`.
- Pitfall: Qt's field keeps the line break of a password that the user pastes. The view removes it,
  as the answer of `ssh` is one line.
- The stored runs are one table, `StoredRow`, sorted by folder: `StoredRuns.runs` and
  `StoredRuns.unreadable` in their place by time, with a "Problem" column.
- `MachinesScreen.show` reads the runs again when the attempts followed or retrieved on the machine
  shown change, or while the list misses one that is followed.
- Pitfall: a run is recorded before its folder exists, and `retrieved` before its folder goes. A
  read between the two misses the run, or reads half a folder as `machine_stopped`. So a change
  during a read starts another one after it, and the first shows nothing of a run let go meanwhile.
- The screen reads the sizes in a second task, `sizing`, which starts once the runs show. Its
  failure changes only the line of the total. Another machine selected cancels it.
- Pitfall: a canceled task doesn't stop its `du` on the machine. So runs read again while the
  sizes are read, as after a removal, start no second `du`: the sizes are read again after it.
- Pitfall: a table sorts text as text, and "800.0 MB" comes after "1.2 GB". `StoredRow.size_mb`
  is a number, with its unit in the column's header.
- `CheckResult` is split by outcome: `CheckSucceeded`, `CheckWarning` and `CheckFailed`.
  `_Stop` takes a `CheckFailed` only.
- The rule of edits is `check_change(old, new, runs)` (runner) with `RunRecordTable.holding`
  (app). The dialog locks the fields, and the app checks again in `update_machines`: a run can
  start while the dialog is open.
- Pitfall: a job reads the machine, asks it for a few seconds, and only then records the run. An
  edit in between sees no run, and passes. The run would be sent to the old address and looked for
  at the new one. So each job that reads the machine before it writes such a record calls
  `refuse_changed` (`app/checks.py`) just after the write, never before: the edit reads the records
  under the file's lock, and the job reads the file under it. When it refuses, the job puts the
  records back as they were (`withdraw` and `put_back` in `app/records.py`).
- `RunJobs.remove(runs)` and `RunJobs.take_over(run, folder, add_to_study=...)`. A removed run
  gets the transfer state `removed`, which holds no machine, and the execution state that the stored
  run was read with.
- Pitfall: a removed run whose end no check read still says that it goes on. `let_go` and
  `holds_machine` answer from `removed` alone, or its machine would be checked for ever.
- `RunRecordTable.followed(machine)` (done): the attempts that the user can act on from this
  computer, for `MachinesScreen.show`. "Take over" is enabled for a run that this computer holds and
  that isn't among them.
- Pitfall: the machine names the new holder before the job records the run. An app that stops
  between the two leaves a run that this computer holds and nothing follows: with the holder alone,
  "Take over" would stay disabled.
- Pitfall: a send that the app's stop cut is ended by Open, for a run of the study. A run of a study
  never saved would hold its machine for ever. So `followed` leaves out a run being sent whose claim
  nobody holds: the user takes it over, cancels it, then removes it.
- Pitfall: the session's look for the ended runs can run already when a run is taken over. It would
  retrieve the run before the app's `add_to_study` has returned. `RunJobs` keeps the runs that it
  takes over in `_taking`: until the job ends, they aren't copied, relocated or tried again.
  `RunChecks.start_takeover` tells the service and every session: nothing of them is retrieved, and
  a holder read across the takeover writes no `taken_over`.
- Pitfall: a look during a takeover leaves the run, and the takeover's end may write nothing, so no
  look follows it: a run recorded as ended would wait for the next one, about 2 s later. So a
  session that finds a run taken over, by itself or by another session of the app, waits for the
  event of `RunChecks.takeover_of`, then looks again. `end_takeover` sets it last, once the claims
  are released, and `start_takeover` comes before the claims. Another session's takeover can so
  begin before the first one's end: each has its own event.
- Pitfall: Open drops the session's jobs. They go on, but ComposeUI no longer tells the session what
  they write: the end that a cancel records would wait for the next look. `RunJobs._start_job`
  notes the end of each job that can leave an ended run to retrieve, and `follow` waits for the ends
  of those that go on. One task, `_waiting`, waits for all the ends, and looks again after each one.
- Pitfall: a new record is `waiting_to_send`. An app stopped during `add_to_study` would leave a
  cut send, and `follow` removes the folder of one. So the record is `sent` at once.
- Pitfall: a read of the stored runs that the user left, by another selection, can still end
  with an error. `read_stored_runs` raises `JobCanceledError` when its job was canceled, whatever
  the outcome: the view then shows nothing of it.
- Pitfall: ComposeUI translates a `T()` text that a view holds when `set_language` runs, not one
  written later. A text that a view writes after it is built goes through `self.tr`, or
  `T(...).format(...).translated(self.tr)` when a value is a text to translate too, such as a
  size. The text inside a table's row isn't held by a field: `app/views/texts.py` has
  `text_column` for a `RecordTableView`, and `RowSource` for a `SourceTableView`. The view's
  `retranslate` calls `RowSource.show` again. The cells that it gives are plain `str`: a
  `TranslatedText` there makes Qt crash when the language changes. A test sets the language before
  the text is written: set after, it passes without the fix.
- Pitfall: a list of a `ListView` is not study data. The help's command fields are editable
  `InputView`s there: ComposeUI has no field that can be selected and not edited (§2).
- Tests: `tests/app/test_machine_views.py`, with the app of `tests/app/machines.py`, runs the screen
  and Test connection over the fake `ssh`: the steps and their roles, a warning's command, a stop,
  the dialog's checks, a refusal while runs hold the machine, export and import, and the stored
  runs' actions. `tests/app/test_login_views.py` owns the logins from Test connection, and
  `tests/sshd/test_login_views.py` runs one on a real `sshd`. `tests/app/test_jobs.py` owns remove
  and take over.
- `SendDialog`, `RetrieveDialog` and `RemoteFiles` (done, in `app/views/transfers.py`), and
  Retrieve… in `RunTable`. The dialogs are ComposeUI `ContentDialogView`s: a check refuses a
  stale run, and `accepting` emits the signal. The files of a choice are a `RecordTableView`
  with a check box column; the always-retrieved rows are disabled by `cell_styles`. The files of
  `RemoteFiles` have the same boxes. Its "Remove from the machine…" gives a `StoredRun`, for
  `RunJobs.remove`, and `can_retrieve` says when it can: no work uses the folder then. "Remove all
  retrieved" on the Machines screen takes `RunRecordTable.retrieved`.
- Pitfall: ComposeUI logs each job that fails. So the job that reads the files of `RemoteFiles`
  returns `None` for a folder gone, and the view shows it. `read_results` still raises.
- Pitfall: a view that trusts the machine's `retrieved` file says "Yes" for a file deleted from this
  computer, and its question before a removal promises that nothing is lost. So `RemoteFiles.read`
  takes the run's results `folder`, and `RetrieveDialog` looks in `into`.
- Tests: `tests/app/test_transfer_views.py` runs the dialogs and the files on the fake solver's
  runs; `tests/app/test_machine_views.py` owns "Remove all retrieved".
- `MachineSelector`, `SubmissionPreview` (done, in `app/views/selector.py` and
  `app/views/preview.py`) and `RunDetails` (done, in `app/views/details.py`). The selector runs
  `check_reachable` in a task: `true` on each machine at once, each answer reported as it comes,
  a `Reachable` or a `NotReachable`. The preview shows `provider.script(attempt)`, the text that
  `send` writes. Retry comes in a slice of its own: it adds an attempt to a recorded run.
- Pitfall: a task replaced by `start_latest` never reports again, but a task canceled still
  reports its outcome. "Check again" replaces the check: no answer of the check before reaches
  the table.
- Pitfall: a dialog's buttons are `accept_text` and `reject_text`. A field that the view doesn't
  have, such as `cancel_text`, raises nothing: it does nothing.
- Pitfall: a canceled check waits for the answer that runs, up to `REACH_TIMEOUT_S`, to see
  its cancel: `ssh` can't be stopped from the job. Its other checks end on their own.
- Tests: `tests/app/test_choice_views.py` runs the selector on this computer, the fake `ssh`
  and a WSL machine, and the preview on the fake solver; `tests/app/test_views.py` owns the
  details.
- Retry (done): `can_retry(record)`, then
  `RunJobs.retry(run_id, resources, inputs)`, one job per run at a time. `next_attempt` gives the
  attempt its folder, `<run ID>.<number>`; only its resources change (§6). The records keep
  each attempt's states (`add_attempt`), and Open follows each attempt of a run.
- Pitfall: an attempt whose send failed was never read on the machine: its execution state is
  `None`. `can_retry` accepts it, or a retry that the machine refused would leave its run
  without Retry.
- Pitfall: `failed` doesn't prove that the folder of such an attempt is gone, nor that nobody
  launched it: the machine didn't answer. The retry removes the folder under its lock before it
  records the next attempt. When another computer holds the run, it starts nothing, and the earlier
  attempt becomes `taken_over`. Reading the holder alone would let that computer take the folder
  over, and launch it, just after the read. When this computer took the run back without its
  records, such as from another app, the folder can hold results: it is kept, and the retry is
  refused.
- The sends wait in a line of their own (§11), apart from the retrievals and the copies: the send
  of a retry doesn't wait for the earlier attempt's retrieval.
- Pitfall: another computer can make the same attempt's folder first. `send` raises
  `RunFolderExistsError` before it writes anything: the attempt is forgotten here
  (`RunRecordTable.forget`), never failed, so that a takeover records the other computer's.
  After a try that failed, the folder can be the one that it left, when the drop also cut its
  removal: the attempt is then `failed`, and the next retry finds who holds the folder.
- Pitfall: "Remove all retrieved" names attempts (`Attempt.name`), not runs: a run ID would
  remove a later attempt whose results wait.
- Pitfall: the record `retrieved` doesn't say that the files are still here.
  `RunJobs.remove_retrieved` looks for them in its job, not on the main thread.
- Tests: `tests/app/test_jobs.py` owns Retry, on this computer and over the fake `ssh`, and
  `remove_retrieved`; `tests/app/test_machine_views.py` owns "Remove all retrieved" for a later
  attempt.
- The views of Retry: `RunAttempts.show(records)` (`app/views/attempts.py`) takes a run's attempts,
  and lists them. Each row opens on its `AttemptDetails`, the detail of a ComposeUI
  `RecordTableView`. Retry… emits `retry_clicked`. In each detail, Retrieve… emits
  `retrieve_clicked` and Log… `log_clicked`, for `RunLog.choose`. `RunTable` has the column
  of the last attempt's number. `RetrieveDialog`, `RemoteFiles` and `RunJobs.retrieve` name the
  `Attempt`, and `RunJobs.log(run_id, number)` reads an earlier attempt's log.
- Pitfall: the records have the next attempt before the machine has its folder. A log read then says
  that the folder is gone, and its stream ends for good while the attempt goes on. So
  `can_read_log(record)` waits for the send, for Log… and for `RunLog.follow_attempts`.
  `specs/AttemptLog.tla` checks the orders of a retry, its send and these views.
- Pitfall: `RunLog.follow_attempts` is called at each change of the records. It keeps the attempt
  that the user chose, until a later one comes, and comes back to the earlier attempt once the later
  one is forgotten. It notes the attempt before it calls `jobs.log`: a refusal would otherwise be
  asked again at each change.
- Pitfall: an app gives no attempt for a moment as a study opens. `RunLog` then keeps the names of
  the attempts: the same run shown again isn't a new one, and keeps the user's choice.
- Pitfall: `RunTable`'s "Run" column is its source's `id_field`, the key of the selection: the
  attempt's number goes in a column of its own, never in the ID's text.
- Pitfall: `transfer_progress` emits a run's ID, and its row shows the last attempt: an earlier
  attempt's bytes would show over the later one's state. Only the last attempt's are emitted.
- Pitfall: the stream of a retrieval counts `tar`'s headers too, so a count that reaches the total
  isn't the last one. `_FewReports` limits the reports, and the job reports the last count once
  the transfer has ended.
- Pitfall: Retry… stays enabled while the choice of the last attempt's files waits, though
  `can_retry` refuses it: the app opens the choice first, then the resources.
- Pitfall: `jobs.retrieve` recorded the user's choice only once its thread began. A Retry
  confirmed before then found the run still `waiting_for_choice`, and was refused. The call
  now records `waiting_to_retrieve` on the main thread, before the job starts.
- Tests: `tests/app/test_views.py` owns the attempts, their details and Retry…;
  `tests/app/test_jobs.py` an earlier attempt retrieved again and its log.
- `ResourcesDialog` (done, in `app/views/resources.py`): the resources of a request, between
  the choice of a machine and the preview, after "Run again on…". `provider.check` checks each
  change; nothing runs on the machine. Retry reuses it. Its allowed cores are a field too: a
  run again on another machine can't keep cores that the machine hasn't.
- Pitfall: a Qt spin box that had a value puts it back when the user empties it. An empty field
  can't then mean "no limit": the memory and the time limit are `ParsedInput` text fields,
  read by `memory_value` and `duration_value`, and written back by `memory_text` and
  `time_text`. A property test checks that each text shown reads back the same value.
- Tests: `tests/app/test_choice_views.py` owns the dialog: the fields, each refusal, and the
  texts of a memory and a time limit.
- Each label, icon or action that depends on a state names every value of its enum, then calls
  `assert_never` (see step 1's pitfalls). A new state then fails mypy in each view, instead of
  showing a blank cell.
- The reference app (done, in `examples/app.py`): the views of §14 in one ComposeUI app, as
  `docs/user-guide/app.md` and `app-views.md` wire them. A `SidebarView` holds the case and Run…; a
  `Router` has a Runs page (`RunTable`, then `RunDetails`, `RunAttempts`, `RunLog`, `RunProgress`
  and `RemoteFiles` in tabs) and a Machines page. The model has `RunRecords` as a `shared` database,
  and the study's run IDs as a `per_session` one: the study file holds them. `connect`
  is `run`'s `setup_model`: it builds `ExampleApp`, which holds `RunJobs` and the views' signals.
- The three hooks: the command is `fake-solver ../inputs/case.json`. The version probe is
  `fake-solver --version`, and the app's check is `command -v fake-solver`, a check per
  environment, whose help gives the `ssh` and `scp` commands that install it. The app installs
  the solver itself in the local machine's environment, in its own folder.
- Pitfall: the version probe ran before the app's checks, so a missing solver never showed the
  app's help. Step 7's order changed (§8): see its pitfalls.
- Pitfall: a machine whose runs are all retrieved can be removed, and its runs stay in the
  table. Selecting one, Retry and Retrieve then meet a `RequestRefusedError`. Each slot that
  acts on a run shows its refusal; Retry keeps its run only once its dialog is open.
- Pitfall: a `shared` database's file is opened as the model is built, before `setup_model`.
  At the first start, the app's folder doesn't exist yet: `records_file` makes it.
- Pitfall: `open_study` emits `loaded` itself. A test that emits it again calls `follow` twice.
- Tests: `tests/app/test_example.py` runs the app's case on this computer and over the fake
  `ssh`: the results, Retry with other resources, a study opened again, a Retry refused, and
  Test connection's help, each path of its commands quoted for the machine's shell. No test
  draws the app on a backend: ComposeUI tests its backends, and `make screenshots` draws each
  view on Qt, Textual and the web.
  `tests/sshd/test_example.py` plays the points 1 to 4 of §18 through the app on the `sshd`
  image. `tests/app/example.py` drives the app as a user does.

### Step 15: the app's files and the inputs' paths (§11)

Done: `machine_path` and `app_files` in the runner, `run_files` in `RunJobs`.

- `send` and `start` take `files`, the app's files by their path in the run's working folder,
  as bytes. `app_files` checks them before anything runs on the machine, and
  `create_run_folder` writes them into `run/`, in the tar that makes the folder. So a send
  tried again from the start writes them again.
- `Attempt.working_folder` is the attempt's `run/`: where the command starts, and where the
  app's files and the outputs are.
- `machine_path(attempt, local_path)` lists the inputs with `build_file_list`, from the
  attempt's request, and finds the path among them: a file by its own path, a folder by a file
  under it. `None` when no file sent matches.
- `RunJobs(run_files=...)` calls the function in `_send`, once per attempt, before the first
  try: an error fails the send with its reason. `RunJobs.run` records the request with the
  results folder among its exclusions, so `machine_path` leaves it out, as the send does.

Pitfalls:

- **One rule for the inputs' paths.** `machine_path` calls `build_file_list` rather than
  reading the exclusions again: a second walk of the input folder would drift from the send,
  with links, excluded folders and repeated external names. The price is a walk per call.
- **The results folder was excluded outside the request.** `RunJobs.inputs` added it to the
  list of files only, so `machine_path`, which reads the request, would have given a path to a
  result that the send leaves out. The request holds it now.
- **`run_files` runs in the job's thread.** It reads files, or data that the app kept on the
  main thread, never a view.
- **`log` is the command's log.** An app's file named `log`, or a folder `log/`, would take its
  place, and `run.sh`'s redirection would fail: it is refused. So are `..` and absolute paths,
  which leave `run/`, and backslashes: an app on Windows means folders by them, and the machine
  would make one file of that name. A NUL ends the name in `tar`, so `log\0x` would be `log`.
  A file that is the folder of another (`a`, `a/b`) would fail in `tar` on the machine, after
  the folder is made: `app_files` refuses it first.
- **A file and its folder in one tree.** A folder of the input folder can also be an external
  input, and its files are then sent twice. `machine_path` takes the first listed file under
  the path, for a file and for a folder alike, so both answers point into the same copy.

Tests: `tests/test_transfers.py` owns `machine_path`: each kind of input and each reason for
`None`. `tests/contract/test_provider.py` reads an app's file from the command, checks its
mode, and retrieves it with the results. `tests/contract/test_every_provider.py` refuses each bad
path, with no folder made.
`tests/app/test_jobs.py` gives each attempt, a retry's included, its own files and paths,
fails a run whose files can't be made, and sends them again after a drop.

### Inputs from an earlier run (§11)

Done: `EarlierInput`, `RunRequest.earlier_inputs` and `keep_on_machine`, `earlier_path`,
`PlainProvider.check_earlier`, and the copies in `run.sh`.

- `check_earlier` runs `EARLIER_CHECK` and `du` in one command; `send` adds the size to the free
  space it needs. `RunJobs` calls it before it records a run or an attempt.
- `run.sh` defines the same `chpc_earlier`, then copies each input once, after `state` is
  `running` and before the setup lines. `_ended` maps `EXIT_EARLIER_INPUT` (`91`) to `failed`.
- `_remove_after` leaves a run whose request has `keep_on_machine`.

Pitfalls:

- **A copy in `send` outlives its connection.** `Transport.run` kills its own `ssh` on a timeout,
  and a silent `cp` gets no `SIGPIPE` when `ssh` drops: it would go on writing into a folder
  that the failed send removes. In `run.sh`, the copy is detached, as the run is.
- **No lock on the earlier folder.** A retrieval holds the run folder's `lock` for its whole tar
  stream, and `flock -w` waits 30 s: a copy under that lock would refuse a continuation while
  the earlier run is retrieved, and a long copy would make that retrieval fail.
- **`cp` can't tell a removal.** Each file that is gone is an error, but a folder emptied just
  before `cp` lists it is copied empty, and `cp` succeeds. A removal moves the run folder before it
  deletes anything: `run.sh` looks after the copy whether the folder is still there.
- **"Ended" is `exit_code`, or the session gone.** A run that the machine's reboot ended never
  writes `state=ended`.
- **A link copied with `-P` stays a link.** A link at the top of the path, one in it that leads
  out of it, or an absolute one, even to a file inside it, would let the new run write into the
  earlier run's files: all three are refused.
- **A cancel without a signal.** A cancel that found no `pid` leaves only `cancel_requested`:
  `run.sh` reads it before each copy, or it would make every copy first.
- **The copy runs in the background, with `wait`,** so that the `TERM` trap runs and kills it.
  `chpc_child` is cleared once the copy is reaped, so that a later signal marks the cancel.

Tests: `tests/test_model.py` refuses each bad `EarlierInput` and a path inside another.
`tests/test_runfolder.py` writes format 3. `tests/contract/test_provider.py` copies a folder with a
link inside, changes the copy and checks the earlier run's file; refuses each case at the check;
fails a run whose earlier run is removed after the send, or during a copy that a fake `cp` says
whole; and cancels a copy held by a fake `cp`. `tests/app/test_jobs.py` continues a run through
`RunJobs` and refuses a gone one before the record; `tests/app/test_retrieval.py` keeps a run on the
machine.

### Step 16: the local machine's settings (§7)

Done: `_LocalSettings` in `machines.json`, the Machines screen's Edit on the local machine.

- `_MachinesFile` gets `local`, a `_LocalSettings`: an optional `workspace`, optional `cores`
  and `environments`. `_machines(local, file)` applies them to the app's local machine;
  `_split(local, machines, settings)` turns a list back into a file, through
  `_local_settings(local, edited)`, which keeps what differs from the app's.
- `load_machines`, `save_machines` and `update_machines` keep their signatures. `local` still
  means the app's local machine; the result holds the merged one.
- `MachineDialog.edit` locks the fields that the app gives, and `MachineDialog.machine()`
  builds the local machine from the app's, with the fields edited.

Pitfalls:

- **A version is not an edit.** Test connection saves versions with `with_versions` and
  `update_machines`. Compared with its version, an app's environment would then differ from
  the app's, be saved as the user's, and freeze its path: a later path of the app would never
  show. `_local_settings` compares without `version`.
- **An older version must leave the file alone.** It refuses an unknown key as an unreadable
  file, and its `save_machines` repairs such a file: the settings would be lost. A file with
  settings is written in format 2 (`_LOCAL_FORMAT`), so an older version raises
  `NewerFormatError` and leaves it. The unstructure hooks leave out the defaults, so a file
  without settings has no `"local"` key, stays in format 1, and an older version still reads
  it. An empty `"machines"` is left out too. An optional core list needs its own hooks
  (`_OptionalCores`).
- **A way back.** Removing an app's environment is refused, but removing one that the user
  edited removes the edit: `_local_settings` reads the saved settings to tell them apart.
- **This computer's paths.** On Windows, the app writes its folders with a drive, `C:/...`:
  the dialog accepts a drive for the local machine (`_is_folder`), and doesn't check the
  fields that it locks.
- **One local machine.** `_split` refuses two, and runs `check_machines` on the local machine
  edited before it merges: a merge by name would hide two environments of the same name.
- **A locked field passes its check.** The local machine has no address; `_required` skips a
  field that the dialog disables. Lock the fields before the dialog opens: ComposeUI's `open` runs
  again the checks that show an error.

- **A version read of an app's environment.** The selector asks to test the connection for a
  version unknown: on the local machine, the version read must then stay. `_LocalSettings.versions`
  keeps it with the environment's path and setup (`_ReadVersion`), and `_machines` applies it
  only when the app gives the same path and setup and no version: a version read of another
  install never shows. `_local_settings` rebuilds the list at each save of the local machine;
  `save_machines` without it keeps the list. A file with versions
  read is in format 3 (`_VERSIONS_FORMAT`).

Tests: `tests/test_machines.py` owns the file: the settings and nothing else written, the app's
machine of a later start showing through, a setting changed back removed, a version read kept
while the app's environment is alike, each refused change, and settings written by hand.
`tests/app/test_machine_views.py` edits the local machine through the dialog, and refuses the
removal of an app's environment.

### Step 17: the local machine on Windows (§8)

Done: a refusal in `transport_for` and in `PlainProvider.check`, and the form of the local machine's
paths on Windows, in the user guide.

- `transport_for` takes `windows`, by default whether this computer runs Windows, and raises
  `MachinesError` for a `Local` machine with it, as for WSL. Step 18 gives this machine its
  provider, and step 19 its Test connection.
- `PlainProvider` takes `windows`, as `check_machine` does: by default, whether this computer
  runs Windows. With it, `check` refuses every request for a `Local` machine with
  `RequestRefusedError`, after the request's own checks. `send` reaches `check` through
  `script()`, after `app_files`, and before any command: nothing is made.

Pitfalls:

- **`sh` is missing, and says so badly.** Without the refusal, a local run on Windows fails in
  `create_run_folder` on `sh`.
- **No path type.** `PurePosixPath(path.as_posix())` keeps the drive; `Path(str(p))` reads it
  back. A class of its own would serve one app and one line.

Tests: `tests/contract/test_provider.py` runs with `windows=True` on each kind: the local machine is
refused, a server goes on. `tests/test_machines.py` refuses the local machine's transport on
Windows, by default too. It keeps `C:/...` folders through `machines.json`, and reads them back with
`Path` on Windows.

### Step 18: runs on this computer under Windows (§9)

Done: the package `runner/windows/`, which `provider_for` uses for a `Local` machine on Windows.
What it shares with the plain provider moved from `plain.py` to `providers/shared.py`: the checks of
a request, the attempts, and the rules from the folder's files to a state.

- `system.py` declares the calls of Windows that the rest needs, as protocols: `System`, `Job`,
  `Command`, `Started`. `win32.py` makes them with `ctypes`, and is the only module that needs
  Windows. `make mypy` reads it again with `--platform win32`: elsewhere, mypy skips it.
- `watcher.py` is the program of a run: `watch` books, answers the app by a file, then follows the
  run to its end. `main.py` is the file that the app starts, by its path.
- `provider.py` is `WindowsProvider`. `bookings.py`, `earlier.py`, `command.py` and `folder.py` hold
  the bookings, the inputs from earlier runs, the command line, and the files.
- `transfers.place_results` checks the names, the space and the places, then moves the files. Both
  providers use it: one fills the partial folder from `tar`, the other from copies.

Pitfalls:

- **The `python.exe` of a virtual environment is a launcher.** It starts the real Python in a job
  that ends with it. `win32._main_program` starts the real one at once, with `__PYVENV_LAUNCHER__`,
  as `multiprocessing` does, and the watcher takes this variable out of the command's.
- **Start the watcher by the path of its file,** not with `-m`: `-m` puts the working folder first
  on the import path, and a file of the user could take a module's name.
- **A process can't leave a job after its start without its permission.** The command is created
  suspended, in its job, by an attribute list: there is no moment when what it starts escapes.
- **Windows doesn't rename a folder that holds an open file.** The folder's lock is beside it, the
  log is opened for each read, and the watcher works in another folder.
- **A `.bat` goes through `cmd.exe`,** which reads `%` and `"` before the batch file does.
- **After Ctrl+Break, `cmd.exe` goes on with the next line of its batch file:** it asks whether to
  stop, and reads no answer from an empty input. The next step then starts, and the run can end with
  0. `interrupt` ends each `cmd.exe` of the job first, then sends Ctrl+Break: the solver that it
  ran has the rest of the grace to save.
- **`conhost.exe` counts among the processes of the job,** so the log doesn't give their number.

Tests: `tests/windows/` runs with the real calls on Windows, and with those of `fake.py` on Linux,
where a watcher is a thread. `test_win32.py` checks on Windows what the fake promises, and kills an
app whose run goes on. `tests/contract/test_every_provider.py` runs the same tests on each provider.
`specs/WindowsStart.tla` and `specs/WindowsEnd.tla` hold the start and the end, and
`specs/windows_start_traces.py` and `specs/windows_end_traces.py` compare the code with them.
`specs/retrieval_traces.py` and `specs/two_apps_traces.py` compare the retrievals, takeovers and
removals of `WindowsProvider` with `specs/Retrieval.tla` and `specs/TwoApps.tla`, as they do for a
plain machine.

### Step 19: apps on this computer under Windows (§8, §9, §14)

Done: Test connection, the app layer, the reference app and the packaged apps on this computer under
Windows.

- `check_machine` checks a `Local` machine on Windows through `WindowsCommands`
  (`runner/windows/check.py`), in place of a transport. The steps are the same: `_steps` takes the
  machine's facts from `_linux_facts` or `_windows_facts`, and each command from a `_Commands`.
- `WindowsCommands.run` runs a command as a run's: its setup lines through `cmd.exe`, then the
  program in a job, with a time limit. `runner/windows/command.py` holds what it shares with the
  watcher. A program that isn't there, or can't run, gives 127 or 126, as a shell does.
- `app/jobs.py` reads the log of such a run in its own thread, with `WindowsProvider.read_log`: no
  process is needed. `follow_log` stays the way of a script.
- The run table shows "Running while the app is open" for a run whose watcher couldn't leave the app
  (step 18), and the preview shows `start.json`.
- The reference app installs its solver as a `.bat` beside the script, and keeps its files in the
  home folder.
- `runner/windows/packaged.py` starts the `.exe` again with `ROLE` as its first argument, in place
  of `python.exe main.py`. `play_role`, called at the import of `composeui_hpc`, then runs `main`
  and ends the process. The entry point `pyinstaller40` gives PyInstaller the hooks of
  `composeui_hpc/_pyinstaller/`: one adds the modules imported by their name, the scripts of a
  server and the worker module, the other imports `composeui_hpc` before the app's code.

Pitfalls:

- **A one-file `.exe` that starts itself reuses the files of the first one,** which go when the app
  closes. `PYINSTALLER_RESET_ENVIRONMENT=1`, or no `NUITKA_*` variable, makes it unpack its own.
- **`sys.executable` of Nuitka names a `python.exe` that isn't there.** The `.exe` is
  `sys.argv[0]`, read at the import: the app can change its working folder later.
- **PyInstaller sets the DLL folder of its process,** and a program that starts gets it.
  `win32._own_dll_folder` clears it while the watcher or the command starts.
- **An `.exe` without a console has no `sys.stdout`.** The log's reader then writes to the file
  descriptor 1.
- **For a bare name, `shutil.which` looks in the working folder first on Windows,** even with a
  `path`. Test connection runs in the app, whose working folder can hold another version of the
  solver: `find_program` gives `which` whole paths only.
- **`Path(PurePosixPath("C:/..."))` loses the drive's root before Python 3.12.** Write
  `Path(path.as_posix())`.

Tests: `tests/windows/test_check.py` runs each step on the fake Windows, and on Windows.
`tests/app/test_windows.py` drives a run through `RunJobs`: its log, a stream that stops, and
its results. `tests/app/test_example.py` drives the reference app there. The CI runs both on Windows.
`tests/windows/test_packaged.py` packages an app with PyInstaller on Windows, and kills it: its run
goes on. Nuitka is tried by hand.

### Step 20: runs on a SLURM cluster (§9, §10, §13)

Done: `SlurmProvider`, Test connection and the Machines screen for a cluster.

- `Slurm` is a kind of machine: the login node's address, a partition, an account, a QOS, a
  constraint and other options. `machines.json` is then in format 5, and an export in format 3,
  without the account.
- `RunFolderProvider` (`providers/plain.py`) holds what the two providers share: the send, the
  results, the takeover, the removal, the stored runs. `PlainProvider` and `SlurmProvider` add the
  launch, the states, the cancel and the log.
- `slurm_script` (`runfolder.py`) makes the `run.sh` that `sbatch` submits: the options, the claim,
  the setup lines, then `watch.py`. `watch.py` gets `slurm` as its third argument: `USR1` is then a
  cancel's signal, and `TERM` is SLURM's.
- `slurm_remote.py` runs on the login node, with `python3 -c`. Its modes are `launch`, `states`,
  `cancel`, `over`, `shown`, `refresh`, `cores` and `check`. `states` asks `squeue`, reads the
  folders, then asks `sacct`, once for all the runs. The provider decides the state from what it
  prints (`_state`).
- `composeui_hpc.testing.fake_slurm` puts fake commands on `PATH`. A job really runs its script, in
  a session of its own.

The states that the run folder's files and SLURM give. The first row that matches gives the state:

| Files and SLURM | Execution state |
| --- | --- |
| No `slurm`: a plain machine's run | `unknown` |
| `exit_code` with `limit` | `timeout` |
| `exit_code` with `cancel` | `completed` with 0, else `canceled` |
| `exit_code` with `slurm`, or 137 or 143 alone | SLURM's word: `timeout`, `canceled`, `out_of_memory`, `machine_stopped` or `failed`. `completed` with 0, unless SLURM's limit ended the run. The code alone decides when SLURM says `COMPLETED` or `FAILED`, or keeps no accounts: then `slurm`, with a code other than 0, is `canceled` with `cancel_requested` |
| `exit_code` alone | `completed` with 0, else `failed` |
| `claim` of a cancel | `canceled` |
| `claim` settled by a check | SLURM's word: the command never started |
| No `claim`, every job ended, and the folder refuses the check's claim | `unknown`: the disk is full |
| No `launched` | `canceled` with `cancel_requested`. `waiting_for_cores` once sent, with the words of a refusal, else `submitting` |
| `squeue` shows the job | `pending` without a claim, else `running` |
| No claim, and no job | `submitting` for 90 s, then `unknown` |
| A claim, no job for 90 s, and `command_ended` | as the rows of `exit_code`, with its line |
| A claim, and no job | `running` for 90 s, then SLURM's word, else `canceled` with `cancel_requested`, else `unknown` |

Pitfalls:

- **`scancel --signal=TERM` reaches every process of the job.** The solver then gets a `TERM` from
  SLURM, and another from `watch.py`: the second one breaks its save. `--batch --signal=USR1`
  reaches `run.sh` alone. SLURM refuses it for a job that is `PENDING` or `SUSPENDED`, which needs a
  plain `scancel`.
- **`sbatch` fails, and the job exists.** Look for the job by its name before you call it a refusal.
  The job can also show later: a cancel looks for it once more, and the claim stops it.
- **`sacct` says `CANCELLED` while the job completes.** Ask `squeue` first, and believe `sacct` once
  the job has left the queue.
- **SLURM forgets a job in some minutes,** and `sacct` can lack it. The first check that finds the
  end keeps it in `slurm_end`.
- **Two providers can see the same folder,** such as when a machine changes kind. Each one refuses
  to act on the other's run: the file `slurm` tells them apart. `run.sh` starts nothing without
  `SLURM_JOB_ID`, and `request.json` is in format 5, which version 0.2.0 leaves alone.
- **`sigtimedwait` gives the signal with the lowest number first.** A cancel's `USR1` then hides
  SLURM's `TERM`: `watch.py` looks for it before it sends its own.
- **`scancel` can fail for a moment.** The grace of a cancel starts once `USR1` is sent, not at the
  first try.
- **NFS answers from the login node's memory.** Measured with Linux 7.0: `exit_code` was missing for
  29 s with NFS 3 and 4.0, and for more than 75 s with NFS 4.2. A new `ssh` login sees it at once,
  but `ControlMaster` keeps one login open. `refresh` (`slurm_remote.py`) asks the server with
  `statx`. Where the C library has none, it makes a file in the folder and removes it, which has the
  same effect, but needs a folder that takes a new file: a read-only one, or a full quota, then
  refuses the retrieval. Call it before you read what a compute node wrote.
- **What the command left can outlast the grace of a cancel.** The `KILL` then comes after the end
  of the command: read `command_ended` before you write `137 cancel`.
- **The clocks differ.** The age of `left_queue` compares two times of the login node, never the
  time of a file that a compute node wrote.
- **`SBATCH_*` variables win over the script's lines.** `launch` gives `sbatch` only those that say
  where the run goes, and that the script doesn't set.

Tests: `tests/contract/` runs the shared tests on a cluster of the fake SLURM, and
`tests/contract/test_slurm.py` holds the queue, the lost answers and the ends that SLURM gives.
`tests/app/test_slurm.py` drives an app's runs there. `tests/slurm/` runs the main cases on a real
SLURM, in a container: `COMPOSEUI_HPC_SLURM=1 uv run pytest tests/slurm`. No test has an NFS: they
check that the file server is asked. `specs/SlurmStart.tla` and
`specs/SlurmEnd.tla` hold the order of the events, and their recorders run the real provider.

### Step 21: the progress and the metrics of a solver (§14, §19)

Done: the worker module, the reader of the reports, and the view `RunProgress`.

- `runner/worker.py` writes a report as one marked line of the standard output. In a terminal, it
  writes nothing.
- `ReportReader` (`runner/reports.py`) takes the reports out of the log's pieces, and returns the
  text to show. `stream_log` feeds it, and reports `LogReports`.
- `RunProgress.follow` connects the view to a `RunLog`, which reads the log for both. Another log
  first gives a `LogReports` that `restarts`: the view then forgets the run before.
- `RunJobs` takes `line_reader`, for a solver that writes only text. It is a class whose
  objects read a line, never a function. Each read of a log makes a new object, because a log is
  read again from its start at each selection, and by two web sessions at once.

Pitfalls:

- **A drop cuts a line anywhere.** The reader lives as long as the stream, over its tries, as the
  decoder does. A reader per try would lose the cut report, and show its two halves as text.
- **A report can start in the middle of a line.** A progress bar leaves its line without an end,
  and a C library writes its buffer cut anywhere. The reader looks for the mark in the whole
  line, and the text before it goes on after the report.
- **Only what can still be a report is held.** Text shows before its line ends, such as a row
  of dots.
- **A line can have no end.** Past 64 K characters it is text, or the reader would keep it all.
- **A solver can report a thousand times a second.** The view draws the first report at once, rests
  for a second, then draws what came meanwhile. The first reports of another run don't wait for the
  end of this rest. The last report must show without another one after.
- **Ruff adds `from __future__ import annotations`,** which Python 3.6 refuses: `pyproject.toml`
  exempts the worker module, as it does the other scripts that run on a machine.
- **A toolkit's bar counts up to 2³¹.** The bar gets a percentage, and the label the steps.

Tests: `tests/test_reports.py` runs a copy of the worker module alone, and cuts a log anywhere.
`tests/app/test_progress.py` shows real runs live, after drops and from the retrieved log.
`tests/app/test_slurm.py` and `tests/app/test_windows.py` do it on their machines.

### Step 22: the inputs that a machine keeps (§11)

Done: `runner/inputs.py`, `runner/inputs_remote.py`, and the machine's `keep_inputs_gb`.

- `KeptInputs(transport, workspace, study, most, timeout)` is what `send` uses:
  `sizes(inputs)` before the run folder is made, `take(folder, inputs, sizes, progress)`, which
  returns the files left to send, then `keep(folder, inputs, sent, check)`. `empty()` makes room
  when the send lacks the space.
- `inputs_remote.py` runs with `python3 -c`. Its modes are `sizes`, `take`, `keep`, `list` and
  `empty`. The names go on its standard input, in JSON: a command line can't hold thousands of them.
- `study_text(input_folder, computer)` names a study. Its SHA-256 names the study's folder in
  `.inputs/`, and `study.json` there holds it.
- `Provider.kept_inputs()` returns a `KeptStudy` for each study, and
  `Provider.remove_kept_inputs(studies)` removes some, or all. `KeptInputsDialog` of
  `app/views/kept.py` shows them, for the button "Remove kept inputs…" of the Machines screen.
  `Remove` of the spec has this removal: it can come at any step.
- `machines.json` with a `keep_inputs_gb` other than the default is in format 6, and an export in
  format 4.
- `specs/Inputs.tla` came first. Its constants are the rules of the code: turn one off, and the
  check fails.

Pitfalls:

- **A `take` can outlive its send.** The script works in the run folder that it entered, and looks
  before each block whether the folder of that path is still the same (`st_dev`, `st_ino`). By path,
  it would write into the next try's folder. Without the look, it would keep the removal from
  ending.
- **A `take` can also start late,** once the next try has its folder: the look then finds nothing
  wrong. The folder's file `send_id` tells the tries apart. An inode number can't: the next folder
  can get the same one.
- **`df` doesn't tell a quota.** A stream that fails, or a run folder that can't be made, removes
  the inputs kept: without this, each try would fail as the first.
- **The script stops before this computer gives up.** Once `take` has answered, only the tar stream
  writes in the run folder. A `take` without an answer fails the try, which starts again in a new
  folder. A `keep` without an answer fails nothing: it only reads there.
- **A file can change while it is kept,** once the send stopped waiting and the command runs. The
  copy gets its name from what was written, never from what this computer hashed.
- **A `continue` in the script's loop skips the mark of a file taken.** A damaged copy that falls
  through would be removed, then reported as taken: the run would lack its input.
- **The folder of a study is made before a copy, never after.** Else a copy that goes on would bring
  back a study that the user removed. It gets its name with `study.json` in it, so that the list can
  name each folder.
- **A study without inputs isn't always unused.** A copy can be going on for its first run: only a
  study unused for a day goes when it is empty. A script makes the folder once it has an input to
  copy, so that a full disk leaves no empty study.
- **The last use of a study isn't that of its inputs.** Two studies share the date of an input that
  is one file: the date of `study.json` is the study's own.
- **A name can hold any byte.** The script encodes the names itself: Python 3.6 in the `C` locale
  can't.

Tests: `tests/test_inputs.py`, through the fake `ssh`, and `tests/sshd/` on a real one. A FIFO in
the store holds a `take` while the test moves its run folder, or the study's.
`tests/app/test_machine_views.py` has the dialog.

## 4. Working rhythm

- One step, one branch, one pull request, with its tests. Don't start step N+1 while step N's
  contract tests fail.
- Keep a short `CHANGELOG.md`. When a step finds a mistake in `ROADMAP.md`, fix the roadmap in
  the same pull request.
- Check every step against the "done when" list of §18. Steps 5, 6, 8, 9 and 10 cover points 2,
  3, 5 and 7, step 7 covers point 1, and step 11 covers the runner's side of points 4 and 6.
