# How runs work

This page shows what happens on the machine during a run: the run folder, `run.sh`, the caps,
the core bookings, how the state is read, and what the transports do. You don't need it to
start runs. Read it to understand a run's files, or to find out why a run behaves as it does.

A few words of Linux come back on this page:

- **A session** is a group of processes. A new session has no terminal, so the end of the
  connection that started it doesn't stop it. `run.sh` leads the session of its run, and the
  processes of the command join it.
- **`setsid`** starts a program as the leader of a new session, and **`nohup`** makes it ignore
  the hang-up signal of a closed terminal.
- **`flock`** holds a lock on a file: of two programs that take it, the second waits for the
  first to let it go.
- **A cgroup** is a Linux group of processes that the kernel holds to a memory limit.

## The run folder

On a plain machine, each attempt has a run folder in the machine's workspace. The run folder is
the authority on the run, not a record in the app. So another computer can take a run over,
and a newer app can follow an older app's runs.

```text
<workspace>/<run-id>/
  inputs/           the copy of the input folder
  external/         inputs from outside the input folder, if any; external.2/ for a second
                    input of the same name
  earlier/          the copies of the inputs from earlier runs, if any
  run/              the command's working folder, and its log run/log
  run.sh            the wrapper that runs the command under its caps
  watch.py          the script that runs the command, holds its time limit, and passes a cancel on
  holder            the computer that holds the run
  cannot_start      why the last launch failed, for every computer; blanks when it didn't
  request.json      the attempt, the computer that started it, a format version
  cores             the run's booked cores
  memory_cap        cgroup, systemd or uncapped: how the memory was capped, with a memory limit
  cgroup            the path of the run's cgroup, when run.sh made one
  launched          created by the launch, just before it starts run.sh: a command never starts
                    twice. Locked by run.sh until its pid is written. Removed once
                    run.sh has ended without its pid
  boot_id           the machine's boot when run.sh started, written before pid
  pid               run.sh's process, the leader of the run's session
  watch_pid         watch.py's process, which gets a cancel's TERM
  term_sending      a TERM is about to be sent to what goes on in the run: made just before it, and
                    removed with term_sent
  term_sent         what goes on in the run got its TERM: made just after it. Removed once the
                    command has ended, then written again after the TERM to what it left
  cancel_requested  written by a cancel, or by run.sh when it gets TERM, INT or HUP
                    once its pid is written
  canceled          the cancel reached the run before its command ended
  time_limit_reached  the time limit ended the command
  out_of_memory     the kernel killed the run for its memory limit, in its cgroup
  command_ended     the command's exit code, or 124 after the time limit, written before
                    run.sh ends what the command left
  exit_code         written by run.sh when it ends, or by a cancel that had to kill run.sh
  state             sent by the provider once the inputs are sent; running, then ended, by
                    run.sh, or ended by a cancel that had to kill it
  taken_over        <computer>/<app>, the last that took the run over; empty for an app without
                    a name
  retrieved         each retrieval: the computer, its time, its files; a format version
  lock              the lock of a takeover, a retrieval, a removal or run.sh's pid, with flock
  send_id           which try of the send made the folder, when the machine may have kept an input
                    of the run
```

- **Each attempt of a run has its folder.** A run tried again runs in `<workspace>/<run-id>.2/`,
  then `.3`. The folder of the first attempt keeps its name, `<run-id>`.
- **The folder is private.** It is made with `umask 077`: only the account can read it.
- **Each file is written beside, then moved,** except five. `cancel_requested` is created empty, and
  stays so. So are `term_sending` and `term_sent`. `cannot_start` is written in place. `launched`
  gets its name with a hard link, once it is filled. On a file system without hard links, it is
  created empty, then filled. A reader never finds an empty `pid` or `exit_code`.
- **Format versions.** `request.json` and `retrieved` carry a format version. `request.json` is
  written in the oldest format that holds the fields that the request uses. A newer version of
  ComposeUI HPC reads the folders of an older one. An older version refuses a folder in a newer
  format with `NewerFormatError`, and leaves the folder alone. So it still reads a newer
  version's run that uses no new field.

**On a SLURM cluster,** the folder has no `pid`, `boot_id` or `cores`. It also holds:

- `slurm`, the name of the run's SLURM job;
- `claim`, who decides whether the command starts;
- `slurm_end`, SLURM's word for the end of the job;
- `slurm.log`, what SLURM prints about the job.

`exit_code` holds the code, then what ended the command: `cancel`, `limit`, `slurm`, or `-`.
`command_ended` holds the same line, before `watch.py` ends what the command left. The rest of this
page describes a plain machine: see [A SLURM cluster](providers.md#a-slurm-cluster).

## A run's life on the machine

The files of the run folder come in this order, each written by one part of ComposeUI HPC:

1. **The send makes the run folder.** The provider makes the workspace if it is missing. Then, in
   one command, it makes the folder with `lock`, `holder`, `cannot_start`, `request.json`, `run.sh`,
   `watch.py`, and the app's files in `run/`. The hidden folder `.inputs`, beside the run folders,
   holds the big inputs of earlier sends: the machine copies into the run folder those that the run
   needs. The provider sends the others into `inputs/` and `external/`, lets the machine keep the
   big ones in `.inputs`, then writes `sent` to `state`.
2. **The booking chooses the cores.** Under `flock`, the booking script writes the run's
   `cores`. When too few cores are free, the run waits, `sent` without `launched`.
3. **The launch starts `run.sh`,** in the same command as the booking, under the same lock. It
   creates `launched` if it doesn't exist, locks it, then starts `run.sh` with `setsid nohup`, and
   waits for its `pid`. When `run.sh` ends without one, such as without `setsid`, it removes
   `launched` and `cores`: the run waits, and holds no core.
4. **`run.sh` runs the command.** It writes `boot_id`, `pid`, `running` to `state`, and, with a
   memory limit, `memory_cap`. Once the command ends, `watch.py` writes `out_of_memory`, `canceled`
   or `time_limit_reached` if they apply, then `command_ended`. Once the processes that the command
   left have ended too, `run.sh` writes `exit_code`, then `ended` to `state`.
   [What `run.sh` does](#what-runsh-does) gives each step.
5. **A cancel of a run that hasn't ended** writes `cancel_requested`. When `run.sh` and `watch.py`
   were killed, it sends `TERM` itself to what is left of the run, between `term_sending` and
   `term_sent`. It sends none when `term_sent` exists already. With `term_sending` alone, or after
   an earlier cancel, the command may have got its `TERM`: the cancel then waits for the grace
   before it sends one. If it has to kill `run.sh`, it writes `canceled`, `exit_code` `137` and
   `ended` itself. When the command had ended first, it writes the code of `command_ended` instead,
   without `canceled`.
6. **A retrieval** writes `retrieved`, with the computer, its time and its files.
7. **A takeover** writes `taken_over`, with the computer and its app, then `holder`. A send that
   fails later leaves this folder to the session that took the run over.
8. **A removal** moves the folder to a hidden `.removing-<folder>` beside it, then deletes it. For a
   run that never started, or that was taken over, it first leaves a `.never-sent-<folder>` file
   there: this attempt is never sent again. A send that fails removes its folder without this file,
   unless the run was canceled, so that its next try works. The files older than 30 days are deleted
   as a new one is left.

## What `run.sh` does

`run.sh` is the wrapper of the run, written for each attempt. The provider writes it. In order, it:

1. Sets `umask 077`, and traps `TERM`, `INT` and `HUP`. Before `pid` is written, the trap ends
   `run.sh` without a mark: the run waits again. After that, it writes `cancel_requested`. Until the
   command starts, it keeps the command from starting. While the command runs, it passes `TERM` on
   to `watch.py`, which ends the command.
2. Takes the run folder's `lock`, and writes `boot_id`, then `pid`. If a removal took the folder
   away meanwhile, it ends there, with the exit code `90`, and starts nothing. If it can't write one
   of the two files, such as on a full disk, it removes `launched` and ends with the exit code `1`:
   the command never starts, and the run waits to be launched again. Once both files are written, it
   puts `pid` on the disk, for a power cut, and frees its locks.
3. Enters `run/`, and sends its output to `run/log`. If `run/` is missing, it writes the exit
   code `90` (`EXIT_NO_RUN_FOLDER`).
4. Writes `running` to `state`.
5. Copies the inputs from earlier runs into `earlier/`, one at a time, each in the background
   so that a cancel ends it. A copy that fails ends the run with the exit code `91`
   (`EXIT_EARLIER_INPUT`), its reason in the log, as does an earlier run removed during its copy;
   a cancel ends it with `143`. The cores are booked during the copies, and the time limit doesn't
   count them.
6. Runs the environment's setup lines, as given. Their `set -e` and their `IFS` end with them. A
   line that calls `exit`, or that fails under its own `set -e`, ends the run with the exit code
   `92` (`EXIT_SETUP`), its reason in the log: the command never starts. A line that sets an `EXIT`
   trap of its own before, or that calls `exec`, ends the run `machine_stopped` instead.
7. Sets `OMP_NUM_THREADS` to the threads, `TMPDIR` to the machine's `tmpdir`, and the
   environment's `bin` first on `PATH`. It turns off the MPI libraries' own binding.
8. With a memory limit, chooses the memory cap. With the machine's `memory_cgroup`, it makes a
   cgroup there and writes `cgroup` to `memory_cap` if that works. Otherwise, it tries
   `systemd-run --user` with the run's properties, for 10 s at most, and writes `systemd` if the
   memory limit is set there. Otherwise, it writes `uncapped`. A line in the log says each way that
   doesn't work.
9. Ends with the exit code `143` if a cancel came before this point: the command never starts.
10. Starts `watch.py` with the machine's `python3`, and waits for it. `watch.py` starts the command
    under its caps. The first of a cancel and the time limit sends `TERM` to the command, and
    decides how the run ends. `watch.py` makes `term_sending` just before, and `term_sent` just
    after. The command gets no second `TERM`. 30 s after the time limit, it gets `KILL`.
11. Once the command has ended, `watch.py` removes `term_sending` and `term_sent`, which said
    nothing of what the command left. It writes `out_of_memory` if the `memory.events` of the run's
    cgroup counts a kill for memory. It writes `canceled` if the cancel reached the run before the
    command ended, or `time_limit_reached` when the time limit ended it. Then it writes the
    command's exit code to `command_ended`, or `124` after the time limit.
12. Ends the processes that the command, or a setup line, left in the background: another run can
    take the cores next. They have 1 s to end alone, then get `TERM`, between the same two files,
    and `KILL` 5 s after the command's end. After a time limit or a cancel, they get `KILL` 30 s
    after it instead: a solver under a shell, which ends at once, can still save its results. A line
    in the log gives their number. One that `KILL` can't end, such as on a file system that doesn't
    answer, is left 5 s later: the run ends without it. When `watch.py` was killed, the command
    itself can go on here. If `term_sent` says that it got its `TERM`, it gets only `KILL`, 30 s
    later. With `term_sending` alone, it has 30 s before a `TERM`, then 30 s before `KILL`.
13. Removes the run's cgroup, then writes `exit_code`, then `ended` to `state`.

`run.sh` starts in a session of its own, with `setsid nohup`. So it outlives the connection and the
app. A run starts once: the launch creates the `launched` file only if it doesn't exist, and a
second launch, from your computer or another, is refused. A run whose `run.sh` ended without its
`pid`, such as when the machine restarts just then, can be launched again, as its command never
started.

## Caps

The command runs under these caps, when the request sets them:

```text
systemd-run --user --scope --quiet --unit=chpc-<run-id>-<attempt> \
  -p MemoryMax=<memory>M -p MemorySwapMax=0 -- \
  taskset -c "$(cat "$chpc_dir/cores")" \
  <command>
```

`$chpc_dir` is the run folder, in `run.sh`'s own variables.

- **`watch.py` holds the time limit.** The time that the machine is suspended doesn't count. It goes
  on when `run.sh` is killed alone: it still ends the command at the limit or by a cancel, and
  writes how it ended.
- **`watch.py` needs Python 3.6 or newer.** It runs on the `python3` of the machine's account, not
  on the one that a setup line puts on `PATH`. The setup lines' `LD_LIBRARY_PATH`, `LD_PRELOAD` and
  `PYTHONHOME` reach the command, not `watch.py`.
- **A machine's `memory_cgroup` comes first,** if it holds `cgroup.procs`, as a cgroup does. The
  command runs in `<memory_cgroup>/chpc-<run-id>-<attempt>`, in place of `systemd-run`. That cgroup
  has the run's `memory.max`, a `memory.swap.max` of `0`, and `memory.oom.group`: the whole run ends
  on its limit. The administrator puts the memory controller in `memory_cgroup`'s own
  `cgroup.subtree_control`.
- **The run's cgroup goes once the command has ended.** `run.sh` tries for 3 s at most: the
  kernel frees the processes of a run killed for memory, or canceled, a moment later. Where
  `run.sh` was killed first, the removal of the run folder removes the cgroup. A process that
  `run.sh` didn't end, such as one with a session of its own, keeps the cgroup until a later removal
  or the machine's reboot.
- **For the administrator: the account's sessions must start in a cgroup under
  `memory_cgroup`,** not in it: a cgroup that gives its controllers to its children holds no
  process. A process moves only between two
  cgroups of the account's. In a container, the entrypoint, as root, makes the cgroup, gives it
  to the account, and puts `sshd` in a cgroup under it. Docker mounts the cgroups read-only:
  the entrypoint needs `--cap-add SYS_ADMIN` to mount them again writable.
- **A cap that doesn't work is left out.** The run goes on without a memory cap, rather than
  fail. `memory_cap` says which cap applies, and the details of the attempt show it.
- **The command gets its arguments as they are.** From systemd 258, `systemd-run` replaces `$$` and
  variables such as `${x}` in them: where it knows `--expand-environment=no`, `run.sh` adds it.
- **`systemd-run --user` needs cgroup v2,** with the memory controller given to the account. In
  cgroup v1, it succeeds and limits nothing, except for root: `run.sh` reads the limit, and writes
  `uncapped` without one.
- **`MemorySwapMax=0` is needed.** With swap, a run past `MemoryMax` would go on in the swap,
  never killed. Cgroup v1 ignores it: root's run there is held to its memory, but can go on in the
  swap.
- **The ranks stay on the run's cores.** `run.sh` turns off the MPI libraries' own binding
  (`OMPI_MCA_hwloc_base_binding_policy=none`, `PRTE_MCA_hwloc_default_binding_policy=none` for
  Open MPI 5, `HYDRA_BIND=none`).

[Caps on time, memory and cores](runs.md#caps-on-time-memory-and-cores) says what each cap
does to a run.

## Core bookings

- **The bookings are on the machine**, per account, in
  `~/.local/state/composeui-hpc/bookings.json`. Every app that uses ComposeUI HPC shares the
  file.
- **A damaged file stops the starts.** When the file can't be read, no run starts on the machine,
  and the error names the file. Remove it once none of your runs is running there: without it,
  ComposeUI HPC no longer knows which cores your runs use.
- **An app's tests share the file too.** A test that runs on your computer books cores in your
  own bookings, and a real run can hold them back. Give such tests their own `HOME`, such as
  `monkeypatch.setenv("HOME", str(tmp_path))` with pytest.
- **One command books the cores and starts the run, under `flock`.** It reads the bookings, frees
  the stale ones, takes the lowest free cores among those that the run may use, and writes the run's
  `cores` file and its booking. Then it starts `run.sh` and waits for its `pid`. Two apps can't book
  the same cores, even when your computer sleeps during a launch. A `run.sh` slow to start holds
  back the other bookings, and `free_cores`, for the provider's `timeout` at most, 30 s by default.
  One that ends without its `pid` frees them at once. The booking script runs on the machine's
  `python3`, which can be as old as 3.6.
- **A booking ends with its run.** It is stale, and its cores are free again, when:
  - its run folder is gone;
  - its `exit_code` is written;
  - its `pid` is from another boot;
  - its `pid` file holds no number;
  - the process `pid` is another program than its `run.sh`;
  - the process `pid` is gone, and no process is left in its session;
  - the run has no `pid` and no `cores` file: its start failed, and the launch removed the file;
  - the run has no `pid` 5 minutes after it was last booked, and its `run.sh` isn't seen starting.
- **A `run.sh` slow to start keeps its cores,** also after these 5 minutes: it holds a lock on the
  run's `launched` file until it writes its `pid`. The booking doesn't see this lock when
  a computer with version 0.1.0 launched the run, or makes the booking, nor, on some clusters, from
  another node. Another run can then take the cores after 5 minutes.
- **A process with a session of its own isn't seen,** such as one that the command starts with
  `setsid`: it can go on beside the next run.
- **A run booked again keeps its cores**, as its `run.sh` may already read them. Its 5 minutes start
  again.
- **A run that waits for its cores** is `sent`, without a `launched` file, or with that of a start
  that died: its `run.sh` ended without a `pid`, such as when the machine restarted.
- **With `hpc.ALL_CORES`,** the booking script reads the cores that the account's processes may
  use, on the machine, at each booking. It refuses a run that takes more cores than that.

[Wait for cores](runs.md#wait-for-cores) shows how an app handles a run that waits.

## How the state is read

`PlainProvider.states` reads the execution state from the run folder's files. The first row that
matches gives the state. Once `run.sh`'s session is gone, `command_ended` counts as `exit_code`:

| The folder holds | Execution state |
| --- | --- |
| `exit_code` `0` | `completed` |
| `exit_code`, with `out_of_memory` | `out_of_memory`, "The run went past its memory limit." |
| `exit_code`, with `canceled` | `canceled` |
| `exit_code` `124`, with `time_limit_reached` | `timeout`, "The run reached its time limit.", also when the command needed `KILL`. A folder of version 0.1.0, without `watch.py`, needs no `time_limit_reached` |
| `exit_code` `90` | `failed`, "The run's working folder run/ was missing at the start." |
| `exit_code` `91` | `failed`, "An input from an earlier run couldn't be copied: see the log." |
| `exit_code` `92` | `failed`, "The environment's setup lines ended the run: see the log." |
| `exit_code` `137` | `failed`, "The command was killed (signal KILL)." Under `systemd-run`, the memory cap, among others |
| another `exit_code` | `failed`, "The command ended with exit code N." |
| `pid`, and `run.sh`'s session goes on | `running` |
| no `pid`, with `cancel_requested` | `canceled` |
| no `pid`, `sent` without `launched`, or with the `launched` of a start that died | `waiting_for_cores` |
| no `pid`, otherwise | `submitting` |
| `pid`, the session gone, with `cancel_requested` | `canceled` |
| `pid`, the session gone, no `exit_code` | `machine_stopped`, "The machine stopped during the run: its process is gone, with no exit code." Usually a reboot: `boot_id` differs |
| no folder | `unknown`, "The remote copy no longer exists (perhaps retrieved from another computer)." |

**A `pid` alone is not the run.** The process `pid` must be the folder's `run.sh`, on the same
boot. Without it, the run's session must still hold a process.

## Transports

A transport runs commands on a machine and moves files to and from it. It doesn't schedule.
Beside `hpc.SSHTransport` and `hpc.LocalTransport`, `hpc.LoggingTransport(inner, path)` runs
the `inner` transport and logs each command
(see [Log a run's commands](runs.md#log-a-runs-commands)).

```python
import composeui_hpc as hpc

transport = hpc.SSHTransport("user@server.example.org", compress=True)
completed = transport.run(["uname", "-r"], timeout=30)
print(completed.returncode, completed.stdout.decode())
```

- **`run(command, timeout=, stdin=)`** runs a command, given as a list, and waits for it. It
  returns a `Completed`: the exit code, the output, the error output and the duration. A
  command that fails returns its exit code. Past `timeout`, `run` raises `CommandTimeoutError`.
  When `ssh` itself can't connect, `SSHTransport.run` raises `ConnectionFailedError`. Without
  `stdin`, the command gets an empty standard input, never the app's.
- **`stream(command)`** returns the argv that runs the command, for the caller to run and read
  as it goes, such as with ComposeUI's `Job.run_program`.
- **`send_tar` and `receive_tar`** move files in one tar stream. `receive_tar` never unpacks the
  stream: [`retrieve`](transfers.md#retrieve-the-results) checks each member first.

**What `SSHTransport` gives `ssh`.** Each command runs with `BatchMode=yes`,
`ConnectTimeout=15`, and `ServerAliveInterval=15` with `ServerAliveCountMax=4`. `-C` is added
when `compress` is on. The command is one line, each argument quoted with `shlex.quote`, after
`--` and the target. So a target that starts with `-` is never read as an option.

**Shared connections.** On Linux and macOS, the commands of a machine share one connection
(`ControlMaster=auto`, `ControlPersist=60`). The sockets are in `$XDG_RUNTIME_DIR/chpc`, or in
`/tmp/chpc-<uid>` when that path is too long for a socket, or when `$XDG_RUNTIME_DIR` doesn't
exist. The folder must belong to the account and have mode 700: otherwise `SSHTransport` raises
`TransportError` and runs nothing, as another account could use the open connections. Windows'
OpenSSH has no `ControlMaster`: there each command opens its own connection, slower but working.

**A machine that needs a person to log in.** `open_connection` opens the shared connection without
`BatchMode`, and with `ControlPersist` at 8 hours. `ssh` asks its questions through a small program
(`SSH_ASKPASS`), which passes them to the app. Before the first secret answer goes to `ssh`, an
empty file notes the machine, in `~/.local/state/composeui-hpc/logins`, or under `$XDG_STATE_HOME`.
While this file exists, each command uses the open connection or fails: a `ProxyCommand` that only
fails takes the place of a new connection. Test connection removes the file when the key alone logs
in, and so do `install_key` and a login that asks nothing. See [Log in with a password or a
code](test-connection.md#log-in-with-a-password-or-a-code).
