# Machines and environments

A machine is where runs go: your computer, or a Linux machine over SSH. An environment is an
installation of the solver on a machine. This page shows how to describe a machine, save it in
`machines.json`, share it with colleagues, and find a study's machine again on another
computer. The functions are in `composeui_hpc.runner.machines`.

## Describe a machine

```python
from pathlib import PurePosixPath

import composeui_hpc as hpc

ssh = hpc.SSH(address="user@server.example.org", cores=tuple(range(16)))
server = hpc.Machine(
    name="server",
    kind=ssh,
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(
        hpc.Environment(name="stable", path=PurePosixPath("/opt/solver/1.0")),
        hpc.Environment(
            name="dev",
            path=PurePosixPath("/home/user/venvs/solver-dev"),
            setup=("module load openmpi/4.1",),
        ),
    ),
)
```

| Field | Meaning | Default |
| --- | --- | --- |
| `name` | The machine's name, unique among the machines. A request finds its machine by it | required |
| `kind` | How the app reaches the machine: `hpc.Local`, `hpc.SSH` or `hpc.WSL`, with the fields of that kind (see below) | required |
| `workspace` | The folder of the run folders on the machine | required |
| `tmpdir` | The run's `TMPDIR` | required |
| `compress` | Turn on `ssh -C` | `True` |
| `send_confirm_mb` | Above this size, the app asks before it sends the inputs | `2048` |
| `retrieve_choose_mb` | Above this size, the user chooses the results to retrieve | `2048` |
| `remove_after_retrieval` | Remove the remote copy once everything is retrieved | `True` |
| `workspace_warn_gb` | Above this size, the Machines screen warns that the workspace is large | `100` |
| `environments` | The solver installations of the machine | `()` |
| `memory_cgroup` | A cgroup v2 folder that the machine's administrator gave the account, such as `/sys/fs/cgroup/runs`. Each run with a memory limit is capped in a cgroup of its own there. Without it, `systemd-run --user` caps the memory, where it works. See [Caps](how-runs-work.md#caps) | `None` |

`workspace`, `tmpdir` and `memory_cgroup` are full paths, from `/`. On Windows, the local
machine's folders start with a drive instead. A machine with a relative one raises
`MachinesError` when it is saved or loaded.

The size settings are for the app's dialogs: the runner layer stores them, and the app applies
them.

Each kind has only its own fields, so a remote machine without an address can't be written:

| Kind | Fields |
| --- | --- |
| `hpc.Local(cores=hpc.ALL_CORES)` | `cores`: the cores that runs may use (see [Cores](#cores)). By default, all the cores of your computer |
| `hpc.SSH(address, cores)` | `address`: anything `ssh` accepts, such as `user@host` or a `Host` alias of `~/.ssh/config` with its `ProxyJump`, port and key. `cores`: the cores that runs may use, required (see [Cores](#cores)) |
| `hpc.WSL(address, cores)` | `address`: the WSL distribution. `cores`: as for `SSH` |

`hpc.transport_for(server)` makes the transport from the kind: `LocalTransport()` for a local
machine, and `SSHTransport(address, compress=server.compress)` for an `ssh` one. A WSL machine
raises `MachinesError`: this version can't reach it yet. To read a field of the kind, such as the
address, check the kind first:

```python
kind = server.kind
if isinstance(kind, hpc.SSH):
    print(kind.address)
```

In `machines.json`, the fields of the kind sit beside the other fields:
`"kind": "ssh", "address": "user@server.example.org", "cores": "0-15"`. A local machine without
`"cores"` uses all the cores of your computer.

An `Environment` has:

- **`name`**, unique on its machine. Two environments can have the same version.
- **`path`**, the installation's folder. Its `bin` goes first on `PATH` when a run starts.
- **`setup`**, lines that run before anything else in the environment, such as
  `module load …` or `source …`. They are trusted: they run as given.
- **`version`**, as the app's version probe read it.

The paths of a machine are `PurePosixPath`, whatever system your computer runs.

**The local machine's folders on Windows** keep their drive, with `/` between folders. Write a
`Path` of your computer as `PurePosixPath(folder.as_posix())`, which gives
`PurePosixPath("C:/Users/me/AppData/Local/my-app/workspace")`, and read it back with
`Path(str(workspace))`. `machines.json` keeps this form.

**Runs on your computer need Linux.** The local machine runs its commands with `sh`, `setsid`,
`flock` and `taskset`, as a server does. On Windows, `transport_for` refuses the local machine
with `MachinesError`, as it refuses a WSL machine: run on a Linux machine over SSH instead. The
local machine still shows in the lists, with its environments. The machine selector shows it
not reachable, with the reason, and the Machines screen shows the reason for Test connection
and the stored runs. A `PlainProvider` built on a `LocalTransport()` of its own refuses each
request with `RequestRefusedError`, and Test connection stops at its `system` step.

## Load and save `machines.json`

The app names the file, for example in the user's configuration folder. The app gives the local
machine to each call, and it comes first in the result. The file keeps only what the user
changed of it (see [The local machine's settings](#the-local-machines-settings)).

```python
from pathlib import Path, PurePosixPath

import attrs

import composeui_hpc as hpc

path = Path.home() / ".config" / "my-app" / "machines.json"
local = hpc.Machine(
    name="local",
    kind=hpc.Local(),
    workspace=PurePosixPath("/home/user/my-app/runs"),
    tmpdir=PurePosixPath("/tmp"),
)

machines = hpc.load_machines(path, local)  # (local,) while the file doesn't exist


# change one machine, and keep another app's changes to the others
def add_server(current: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
    return [*current, server]


machines = hpc.update_machines(path, local, add_server)
```

- **`load_machines`** reads the file. A missing file gives the local machine alone.
- **`update_machines`** applies a change to the machines as they are in the file now, and
  saves the result. Two apps that change the file at once each apply their change to the other's
  result: neither erases the other's edit.
- **`save_machines`** replaces the file's machines with a list. Use it to repair a file that
  can't be read. To change some machines, use `update_machines`.

The three functions hold a lock on `machines.json.lock`, beside the file. A file that the app
can't write beside, such as an administrator's file for a web app, is read without the lock.
The file is written beside, then moved over the old one: a reader or a crash never sees half a
file.

### The local machine's settings

The app builds the local machine at each start, with the environments that it finds, such as
the solvers installed in its own folder. The user can change three of its settings, and the
file keeps them:

- **its workspace,** such as a folder on a data disk, where the local runs copy their inputs;
- **its cores,** such as `0-7`;
- **its environments:** the user's own, such as a solver built in the home folder, and those of
  the app that the user edited. One of the user's wins over the app's of the same name.

Edit the local machine as the others, in `update_machines`:

```python
def add_dev(current: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
    dev = hpc.Environment(name="dev", path=PurePosixPath("/home/user/dev/install"))
    return [
        attrs.evolve(m, environments=(*m.environments, dev)) if m.name == local.name else m
        for m in current
    ]


machines = hpc.update_machines(path, local, add_dev)
```

The file then holds `"local": {"environments": [{"name": "dev", ...}]}`, beside the remote
machines.

- **Only what differs from the app's local machine is saved.** A setting changed back to the
  app's is removed from the file. The rest follows the app's local machine of the day: a solver
  that the app finds later shows, and so does a new path of one that the user didn't edit.
- **A version alone isn't a change.** The versions that Test connection reads are saved with
  the user's environments, own or edited. For an environment that the app gives without a
  version, the version read is kept beside, under `"versions"`, with the environment's path
  and setup. It comes back while the app gives the environment with the same path and setup.
  A version that the app gives wins, and the next save of the local machine forgets the
  version read. Another app that saves the local machine in the same file forgets it too: its
  local machine doesn't give the environment.
- **`MachinesError` refuses any other change** of the local machine, such as of its name or
  its temporary folder, and the removal of an environment that the app gives: the app would
  give it again at its next start. Edit it instead. Removing one that the user edited removes
  the edit: the app's comes back.
- **A setting equal to the app's of the day is removed at the next save,** even if the app
  gave another value when the user chose it.
- **`save_machines` without the local machine keeps its settings,** unless the file can't be
  read: a save repairs it, and its settings are lost. With the local machine, they are
  replaced.
- **The workspace is written as the app writes its paths:** a `PurePosixPath`, such as
  `C:/data/workspace` on Windows. The Machines screen accepts a drive for the local machine's
  folders only.
- **A file with these settings is in format 2,** or in format 3 with versions read; one without
  them stays in format 1. An older version of ComposeUI HPC leaves a file in a format newer
  than its own alone.

**The rules of the file.** `check_machines` refuses, with `MachinesError`:

- two machines with the same name, or two environments of one machine with the same name;
- cores that can't be written as a core list, such as none;
- a machine of kind `local` in `"machines"`, or a remote machine named like the local machine.

**Errors when reading.** `UnreadableError` says what is wrong in the file, and where. A
remote machine without an address or without `"cores"`, or a local machine with an address,
is such an error.
`NewerFormatError` says that a newer version of ComposeUI HPC wrote the file: the file is left
alone, and the app asks the user to update.

**Edits while runs go on.** `diff_machine(old, new)` returns the names of the fields that
differ. The fields of the kind are named as fields of the machine, such as `address` and
`cores`. `kind` is in the result only when the machine changes kind.

`check_change(old, new, runs)` applies the rule of these edits. `runs` are the IDs of the
machine's runs that go on, wait, or aren't completely retrieved. While there are such runs, it
refuses with `MachinesError`:

- a change of the name, address, workspace or kind (`RUN_FIELDS`);
- the removal of the machine, with `None` as `new`.

The message lists the runs. Call it inside `update_machines`, on the machine as the file has it
now:

```python
def rename(current: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
    old = next(m for m in current if m.name == "server")
    new = attrs.evolve(old, name="cluster")
    hpc.check_change(old, new, runs)  # runs: from the app's records
    return [new if m is old else m for m in current]
```

In a ComposeUI app, `RunRecordTable.holding(name)` gives these runs (see
[In a ComposeUI app](app.md#manage-the-machines)).

## Share a machine with colleagues

An export holds the settings that colleagues can share. It leaves out the personal settings:
the user name, the workspace and the cores.

```python
from pathlib import PurePosixPath

import composeui_hpc as hpc

text = hpc.export_machine(server)  # JSON, with "server.example.org" as the address

shared = hpc.import_machine(text)
mine = shared.to_machine(
    workspace=PurePosixPath("/scratch/colleague/my-app"),
    cores=tuple(range(8)),
    user="colleague",
)
```

- `export_machine` refuses the local machine, which every app has.
- `import_machine` refuses a local machine and a machine without an address.
- `to_machine` puts `user` into an `ssh` address only, in place of any user name there.

After an import, the user fills in the personal settings, then runs
[Test connection](test-connection.md).

## A study's choice of machine

A study saves its machine and environment so that a colleague who opens it finds them again:

```python
import composeui_hpc as hpc

choice = hpc.choose_machine(server, server.environments[0])
# MachineChoice(machine="server", host="server.example.org",
#               environment=EnvironmentChoice(name="stable", version=None))

match = hpc.match_choice(choice, machines)
if match is None:
    ...  # no machine matches: say so, and select the local machine
elif match.host_differs:
    ...  # found by name on another host: ask before running there
```

- The host is saved without the user name, so it reads the same on a colleague's computer.
- `match_choice` finds the machine by host, then by name. Among machines with the same host, the
  one with the same name comes first.
- It finds the environment by name, then by version. When none matches, `match.environment` is
  `None`.
- The environment's version is in `choice.environment`, with its name: a choice has no version
  without an environment.
- `host_differs` is true when the machine was found by name only, on another host. That may be
  another cluster: the app asks before it runs there.

`MachineChoice` is an `attrs` class. Save it with the study, for example with
`composeui_hpc.runner.serialization.to_json`, and read it back with `from_json`.

## Cores

The cores of a machine are the cores that your runs may use there. Each run books its share of
them, and two of your runs never share a core (see [Wait for cores](runs.md#wait-for-cores)).
The cores are one of two values:

- **A core list,** such as `tuple(range(16))`, when your runs may use only a part of the
  machine, for example because colleagues use the rest.
- **`hpc.ALL_CORES`,** when your runs may use all the cores. The booking reads them on the
  machine each time: the cores that your account's processes may use there. When the machine
  gets more cores, your runs use them without a change to the machine.

```python
import composeui_hpc as hpc

hpc.SSH(address="user@server.example.org", cores=hpc.ALL_CORES)
```

Any other value raises `TypeError` when the kind is made, such as a list, or the class
`AllCores` in place of its value `hpc.ALL_CORES`.

To read the cores of a machine, check for `hpc.ALL_CORES` first:

```python
cores = server.kind.cores
if cores is hpc.ALL_CORES:
    print("all the cores")
else:
    print(f"{len(cores)} cores")
```

`machines.json` writes `all`, or a core list in `taskset` syntax, such as `0-15` or `0-7,32-39`.
The kind of a `Machine` holds a core list as a tuple of numbers. `composeui_hpc.runner.cores` converts between
the two:

```python
import composeui_hpc as hpc

hpc.parse_cores("0-3,8")  # (0, 1, 2, 3, 8)
hpc.format_cores([0, 1, 2, 8])  # "0-2,8"
```

`parse_cores` raises `CoreListError` for an empty list, a reversed range such as `7-0`, a core
listed twice, or a core above `MAX_CORE` (65535). The error says what to fix: its `message` says
what is wrong, and its `help` how to write a core list. `help` is empty when the message is enough.
Both can be translated, as [the texts of Test connection](test-connection.md#translate-the-texts)
are.
