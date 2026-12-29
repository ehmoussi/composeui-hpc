# Machines and environments

A machine is where runs go: your computer, a Linux machine over SSH, or a SLURM cluster. An
environment is an installation of the solver on a machine. This page shows how to describe a
machine, save it in `machines.json`, share it with colleagues, and find a study's machine again on
another computer. New to these words, or to the workspace, the provider and the transport? Read
[Core concepts](core-concepts.md) first.

`import composeui_hpc as hpc` gives the classes and functions of this page. The examples
continue each other: run them in order, as one script.

## Describe a machine

A machine needs a name, a way to reach it, a workspace and a temporary folder. This one is a
Linux server reached with `ssh`, with the solver installed in `/opt/solver/1.0`:

```python
from pathlib import PurePosixPath

import composeui_hpc as hpc

server = hpc.Machine(
    name="server",
    kind=hpc.SSH(address="user@server.example.org", cores=hpc.ALL_CORES),
    workspace=PurePosixPath("/scratch/user/my-app"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="stable", path=PurePosixPath("/opt/solver/1.0")),),
)
```

- **`kind`** says how to reach the machine: here `ssh`, with its address and the cores that your
  runs may use there (see [Cores](#cores)).
- **`workspace`** is a folder on the machine. Each run gets a folder of its own in it, its run
  folder.
- **`tmpdir`** is the run's `TMPDIR`, for the solver's temporary files.
- **`environments`** are the solver's installations on the machine.

The fields of a machine:

| Field | Meaning | Default |
| --- | --- | --- |
| `name` | The machine's name, unique among the machines. A request finds its machine by it | required |
| `kind` | How the app reaches the machine: `hpc.Local`, `hpc.SSH`, `hpc.Slurm` or `hpc.WSL`, with the fields of that kind (see below) | required |
| `workspace` | The folder of the run folders on the machine | required |
| `tmpdir` | The run's `TMPDIR` | required |
| `compress` | Turn on `ssh -C` | `True` |
| `send_confirm_mb` | Above this size, the app asks before it sends the inputs | `2048` |
| `retrieve_choose_mb` | Above this size, the user chooses the results to retrieve | `2048` |
| `remove_after_retrieval` | The app layer removes the run folder once everything is retrieved and is still on your computer, unless the request has `keep_on_machine` | `True` |
| `workspace_warn_gb` | Above this size, the Machines screen warns that the workspace is large | `100` |
| `keep_inputs_gb` | An SSH machine or a cluster keeps the big inputs of your runs up to this size, so that the next runs don't send them again. `0` keeps none. See [Send a big input once](transfers.md#send-a-big-input-once) | `10` |
| `environments` | The solver installations of the machine | `()` |
| `memory_cgroup` | A cgroup v2 folder that the machine's administrator gave the account, such as `/sys/fs/cgroup/runs`. Each run with a memory limit is capped in a cgroup of its own there. Without it, `systemd-run --user` caps the memory, where it works: it needs cgroup v2. See [Caps](how-runs-work.md#caps) | `None` |

`workspace`, `tmpdir` and `memory_cgroup` are full paths, from `/`. On Windows, the local
machine's folders start with a drive instead. A machine with a relative one raises
`MachinesError` when it is saved or loaded.

The other size settings are for the app's dialogs: the runner layer stores them, and the app applies
them. The runner layer applies `keep_inputs_gb` itself.

Each kind has only its own fields, so a remote machine without an address can't be written:

| Kind | Fields |
| --- | --- |
| `hpc.Local(cores=hpc.ALL_CORES)` | `cores`: the cores that runs may use (see [Cores](#cores)). By default, all the cores of your computer |
| `hpc.SSH(address, cores)` | `address`: anything `ssh` accepts, such as `user@host` or a `Host` alias of `~/.ssh/config` with its `ProxyJump`, port and key. `cores`: the cores that runs may use, required (see [Cores](#cores)) |
| `hpc.Slurm(address, partition, account, qos, constraint, options)` | `address`: the cluster's login node, as for `SSH`. The others are optional: see [A SLURM cluster](providers.md#a-slurm-cluster). SLURM chooses the cores of each run, so there are none here |
| `hpc.WSL(address, cores)` | `address`: the WSL distribution. `cores`: as for `SSH`. Not reachable in this version |

In `machines.json`, the fields of the kind sit beside the other fields:
`"kind": "ssh", "address": "user@server.example.org", "cores": "all"`. A local machine without
`"cores"` uses all the cores of your computer.

### Add environments

A machine can hold several installations of the solver, such as a stable one and a development
one. `attrs.evolve` gives a copy of the machine with other fields:

```python
import attrs

dev = hpc.Environment(
    name="dev",
    path=PurePosixPath("/home/user/venvs/solver-dev"),
    setup=("module load openmpi/4.1",),
)
server = attrs.evolve(server, environments=(*server.environments, dev))
```

An `Environment` has:

- **`name`**, unique on its machine. Two environments can have the same version.
- **`path`**, the installation's folder. Its `bin` goes first on `PATH` when a run starts.
- **`setup`**, lines that run in the run's shell before the command, such as `module load …` or
  `source …`. They are trusted: they run as given. The environment's `bin` then goes first on
  `PATH`, also over a `PATH` that a `module load` changed.
- **`version`**, as the app's version probe read it.

### Cores

The cores of a machine are the cores that your runs may use there. Each run books its share of
them, and two of your runs never share a core (see [Wait for cores](runs.md#wait-for-cores)).
The cores are one of two values:

- **A core list,** such as `tuple(range(16))`, when your runs may use only a part of the
  machine, for example because colleagues use the rest.
- **`hpc.ALL_CORES`,** when your runs may use all the cores. The booking reads them on the
  machine each time: the cores that your account's processes may use there. When the machine
  gets more cores, your runs use them without a change to the machine.

```python
shared_server = hpc.SSH(address="user@server.example.org", cores=tuple(range(16)))
```

Any other value raises `TypeError` when the kind is made, such as a list, or the class
`AllCores` in place of its value `hpc.ALL_CORES`.

To read the cores of a machine, check for a cluster, then for `hpc.ALL_CORES`:

```python
kind = server.kind
if isinstance(kind, hpc.Slurm):
    print("SLURM chooses the cores")
elif kind.cores is hpc.ALL_CORES:
    print("all the cores")
else:
    print(f"{len(kind.cores)} cores")
```

`machines.json` writes `all`, or a core list in `taskset` syntax, such as `0-15` or `0-7,32-39`.
The kind of a `Machine` holds a core list as a tuple of numbers. `parse_cores` and
`format_cores` convert between the two:

```python
hpc.parse_cores("0-3,8")  # (0, 1, 2, 3, 8)
hpc.format_cores([0, 1, 2, 8])  # "0-2,8"
```

`parse_cores` raises `CoreListError` for:

- an empty list;
- an item that isn't a core or a range of cores, such as `a` or `0-`;
- a reversed range, such as `7-0`;
- a core listed twice;
- a core above 65535.

The error says what to fix: its `message`
says what is wrong, and its `help` how to write a core list. `help` is empty when the message is
enough. Both can be translated, as
[the texts of Test connection](test-connection.md#translate-the-texts) are.

### Reach the machine

`hpc.transport_for(server)` makes the transport from the kind: `LocalTransport()` for a local
machine, and `SSHTransport(address, compress=server.compress)` for an `ssh` one or a cluster. A WSL
machine raises `MachinesError`: this version can't reach it yet. `hpc.provider_for(server)` makes
the transport and the provider in one call. To read a field of the kind, such as the address, check
the kind first:

```python
kind = server.kind
if isinstance(kind, hpc.SSH):
    print(kind.address)
```

The paths of a machine are `PurePosixPath`, whatever system your computer runs.

**The local machine's folders on Windows** keep their drive, with `/` between folders. Write a
`Path` of your computer as `PurePosixPath(folder.as_posix())`, which gives
`PurePosixPath("C:/Users/me/my-app/workspace")`, and read it back with
`Path(str(workspace))`. `machines.json` keeps this form. Keep the workspace out of `AppData`: a
Python of the Microsoft Store writes there into a copy of its own, which other apps don't see.

**Runs on your computer under Windows** need neither `sh` nor a transport. Make the machine's
provider with `hpc.provider_for(machine)`: see
[Your computer under Windows](providers.md#your-computer-under-windows). There:

- **The `setup` lines are lines of `cmd.exe`,** such as `call "C:\solver\env.bat"`. A line that
  runs a batch file starts with `call`: without it, the batch file ends the setup, and the run fails.
- **`path` is the environment's folder.** Its `bin` folder, then the folder itself, come first on
  `PATH`.
- **`transport_for` refuses the local machine** with `MachinesError`, and a `PlainProvider` of it
  refuses each request with `RequestRefusedError`.
- **Test connection checks it** without a transport: see
  [Test connection](test-connection.md#the-steps).

## Load and save `machines.json`

The app names the file, for example in the user's configuration folder. The app gives the local
machine to each call, and it comes first in the result. The file keeps only what the user
changed of it (see [The local machine's settings](#the-local-machines-settings)).

```python
from pathlib import Path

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
    return [*(machine for machine in current if machine.name != server.name), server]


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

### The rules of the file

**What is refused, with `MachinesError`.** `update_machines` and `save_machines` refuse:

- **Two machines with one name,** or two environments of one machine with one name.
- **Cores that can't be written as a core list,** such as none, or a core above 65535.
- **A relative workspace, temporary folder or memory cgroup.**
- **Two local machines,** or a remote machine named like the local machine.

`load_machines` refuses the same, and a machine of kind `local` saved in `"machines"`.

**Errors when reading.** `UnreadableError` says what is wrong in the file, and where. A remote
machine without an address, an `ssh` or `wsl` machine without `"cores"`, a cluster with `"cores"`,
or a local machine with an address, is such an error. `NewerFormatError` says that a newer version
of ComposeUI HPC wrote the file: the file is left alone, and the app asks the user to update.

**The format of the file.** A file holds the format of what it keeps:

- **Format 1:** remote machines alone.
- **Format 2:** with settings of the local machine.
- **Format 3:** with versions read of the app's local environments.
- **Format 4:** with a machine's `memory_cgroup`, whatever the local settings.
- **Format 5:** with a SLURM cluster, whatever the rest but the next line.
- **Format 6:** with a machine whose `keep_inputs_gb` isn't the default.

An older version of ComposeUI HPC leaves a file in a format newer than its own alone.

### Edit a machine while runs go on

`diff_machine(old, new)` returns the set of the names of the fields that differ. The fields of
the kind are named as fields of the machine, such as `address` and `cores`. `kind` is in the
result only when the machine changes kind:

```python
moved = attrs.evolve(server, kind=hpc.SSH(address="user@other.example.org", cores=(0, 1)))
print(sorted(hpc.diff_machine(server, moved)))  # ['address', 'cores']
```

`check_change(old, new, runs)` applies the rule of these edits. `runs` are the IDs of the
machine's runs that go on, wait, or aren't completely retrieved. While there are such runs, it
refuses with `MachinesError`:

- **A change of the name, address, workspace or kind** of the machine.
- **The removal of the machine,** with `None` as `new`.

The message lists the runs. Call it inside `update_machines`, on the machine as the file has it
now:

```python
runs = ("20261219-142501-3f9a2c7e",)  # from the app's records: the runs of "server" that go on


def rename(current: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
    old = next(m for m in current if m.name == "server")
    new = attrs.evolve(old, name="cluster")
    hpc.check_change(old, new, runs)
    return [new if m is old else m for m in current]


try:
    machines = hpc.update_machines(path, local, rename)
except hpc.MachinesError as error:
    # the run goes on: the file keeps "server"
    print(error)
```

In a ComposeUI app, `RunRecordTable.holding(name)` gives these runs (see
[Manage the machines](app-views.md#manage-the-machines)).

### The local machine's settings

This part is for apps that let the user change the local machine. Skip it on a first read.

The app builds the local machine at each start, with the environments that it finds, such as
the solvers installed in its own folder. The user can change three of its settings, and the
file keeps them:

- **Its workspace,** such as a folder on a data disk, where the local runs copy their inputs.
- **Its cores,** such as `0-7`.
- **Its environments:** the user's own, such as a solver built in the home folder, and those of
  the app that the user edited. An environment of the user wins over the app's environment of
  the same name.

Edit the local machine as the others, in `update_machines`:

```python
def add_dev(current: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
    dev = hpc.Environment(name="dev", path=PurePosixPath("/home/user/dev/install"))
    return [
        attrs.evolve(m, environments=(*(e for e in m.environments if e.name != "dev"), dev))
        if m.name == local.name
        else m
        for m in current
    ]


machines = hpc.update_machines(path, local, add_dev)
```

The file then holds `"local": {"environments": [{"name": "dev", ...}]}`, beside the remote
machines.

- **Only what differs from the app's local machine is saved.** A setting changed back to the
  app's value is removed from the file. The rest follows the local machine that the app gives at
  this start: a solver that the app finds later shows, and so does a new path of an environment
  that the user didn't edit.
- **A version alone isn't a change.** The versions that Test connection reads are saved with
  the user's environments, own or edited. For an environment that the app gives without a
  version, the version read is kept apart, under `"versions"`, with the environment's path and
  setup. It comes back while the app gives the environment with the same path and setup.
- **A version that the app gives wins.** The next save of the local machine then forgets the
  version read. Another app that saves the local machine in the same file forgets it too: its
  local machine doesn't give the environment.
- **`MachinesError` refuses any other change** of the local machine, such as of its name or
  its temporary folder. It also refuses the removal of an environment that the app gives: the
  app would give it again at its next start. Edit it instead. Removing an environment that the
  user edited removes the edit: the app's environment comes back.
- **A setting equal to the app's value at this start is removed at the next save,** even if the
  app gave another value when the user chose it.
- **`save_machines` without the local machine keeps its settings,** unless the file can't be
  read: a save repairs it, and its settings are lost. With the local machine, they are
  replaced.
- **The workspace is written as the app writes its paths:** a `PurePosixPath`, such as
  `C:/data/workspace` on Windows. The Machines screen accepts a drive for the local machine's
  folders only.

## Share a machine with colleagues

An export holds the settings that colleagues can share. It leaves out the personal settings:
the user name, the workspace, the cores, and the account of a cluster.

```python
text = hpc.export_machine(server)  # JSON, with "server.example.org" as the address

shared = hpc.import_machine(text)
mine = shared.to_machine(
    workspace=PurePosixPath("/scratch/colleague/my-app"),
    cores=tuple(range(8)),
    user="colleague",
)
```

- **`export_machine` refuses the local machine,** which every app has.
- **`import_machine` refuses a local machine** and a machine without an address.
- **`to_machine` puts `user` into the address of an `ssh` machine or of a cluster,** in place of
  any user name there.
- **For a cluster, give `to_machine` the `account` too, if it needs one.** `cores` is still
  required, and is left out of the machine: give `hpc.ALL_CORES`.
- **An export is in format 1,** in format 2 with a `memory_cgroup`, in format 3 for a SLURM
  cluster, or in format 4 with a `keep_inputs_gb` that isn't the default. An older version
  refuses a format newer than its own.

After an import, the user fills in the personal settings, then runs
[Test connection](test-connection.md).

## A study's choice of machine

A study saves its machine and environment so that a colleague who opens it finds them again:

```python
choice = hpc.choose_machine(server, server.environments[0])
# MachineChoice(machine='server', host='server.example.org',
#               environment=EnvironmentChoice(name='stable', version=None))

match = hpc.match_choice(choice, machines)
if match is None:
    ...  # no machine matches: say so, and select the local machine
elif match.host_differs:
    ...  # found by name on another host: ask before running there
```

- **The host is saved without the user name,** so it reads the same on a colleague's computer.
- **`match_choice` finds the machine by host, then by name.** Among machines with the same host,
  the one with the same name comes first.
- **It finds the environment by name, then by version.** When none matches,
  `match.environment` is `None`.
- **The environment's version is in `choice.environment`,** with its name: a choice has no
  version without an environment.
- **`host_differs` is true when the machine was found by name only,** on another host. That may
  be another cluster: the app asks before it runs there.

`MachineChoice` is an `attrs` class. Save it with the study, for example with `hpc.to_json`, and
read it back with `hpc.from_json`.
