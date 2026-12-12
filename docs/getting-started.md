# Getting started

This page takes you from installation to a first run in about ten minutes. You run a small fake
solver on your computer, follow its log, and get its results back. Then you send the same run
to a Linux server over SSH.

## Install

ComposeUI HPC needs Python 3.9 or newer. It is not on PyPI yet: install it from a clone of the
repository.

```bash
git clone https://github.com/ehmoussi/composeui-hpc
cd composeui-hpc
pip install .            # the runner layer: attrs and cattrs only
```

You don't need [ComposeUI](https://github.com/ehmoussi/composeui): this page, like the whole runner layer, works in any
Python program.
`pip install ".[ui]"` adds ComposeUI, for the app layer: see [In a ComposeUI app](user-guide/app.md).

To retrieve results, the Python on your computer must be recent enough to unpack files safely
(`tarfile.data_filter`):

| Your Python | Version needed |
| --- | --- |
| 3.9 | 3.9.17 or a later 3.9 |
| 3.10 | 3.10.12 or a later 3.10 |
| 3.11 | 3.11.4 or a later 3.11 |
| 3.12 and newer | any |

With an older one, such as 3.10.6, runs still work, but ComposeUI HPC refuses to retrieve
their results.

## Your first run, on your computer

Make a folder for the tutorial, with a `case/` folder that holds a copy of the fake solver:

```bash
mkdir -p tutorial/case
cp examples/solver.py tutorial/case/
cd tutorial
```

The six steps below build one script, step by step. [The whole script](#the-whole-script) puts
them together: copy it into `first_run.py`, and run it from the `tutorial` folder with
`python first_run.py`. It works on Linux, with the tools that a run needs on its machine:
`taskset`, `timeout`, `setsid`, `nohup`, `flock`, `pgrep`, `pkill` and `python3`.

![first_run.py describes the machine, the provider and the request (steps 1 to 3). Step 4 sends the case folder's files to the run folder on the machine and starts run.sh there. Step 5 brings back the log and the run's state. Step 6 retrieves the results into the case folder.](images/first-run.svg)

### 1. Describe the machine

Every name of the library is in one namespace, imported as `hpc`, as NumPy is as `np`.

A `Machine` says where runs go. Here it is your computer (`hpc.Local()`): its runs book their
cores among all the cores of your computer, so that two runs never share one. Its workspace is
the folder where each run gets its own run folder: the first run makes it. An `Environment` is
an installation of the solver: here, the system's Python.

```python
import subprocess
from pathlib import Path, PurePosixPath

import composeui_hpc as hpc

here = Path.cwd()

machine = hpc.Machine(
    name="local",
    kind=hpc.Local(),
    workspace=PurePosixPath(here / "work"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="system", path=PurePosixPath("/usr")),),
)
```

**More:** [Describe a machine](user-guide/machines.md#describe-a-machine) gives every field of
a `Machine` and an `Environment`, and
[Load and save `machines.json`](user-guide/machines.md#load-and-save-machinesjson) keeps them.

### 2. Connect to it

Two objects reach a machine. The *transport* runs commands and moves files: `LocalTransport`
for your computer, `SSHTransport` for a server. The *provider* starts, follows and cancels runs
through the transport. `PlainProvider` needs nothing installed on the machine.

```python
provider = hpc.PlainProvider(machine, hpc.LocalTransport())
```

**More:** [The plain provider](user-guide/providers.md#the-plain-provider): how it runs a command,
what the machine needs, its methods and its settings.

### 3. Say what to run

A `RunRequest` holds everything about one computation: the machine, the environment, the
command, the input folder, and the resources. The command runs in the run folder's `run/`, and
the inputs are copied to `inputs/` beside it: so the solver is at `../inputs/solver.py`.

`provider.check` refuses a request that the machine can't run, before anything happens on it.

```python
request = hpc.RunRequest(
    machine="local",
    environment="system",
    command=hpc.Command("python3", ("../inputs/solver.py", "--steps", "5", "--step-time", "0.2")),
    input_folder=hpc.LocalPath(str(here / "case")),
    resources=hpc.Resources(threads=2, time_limit_s=600),
)
provider.check(request)
```

**More:** [Make a request](user-guide/runs.md#make-a-request): every field, the resources, and
what `check` refuses.

### 4. Start the run

Each start of a run is an `Attempt`: `new_attempt` gives the first one, with a new run ID and a
folder in the workspace. `start` sends the inputs, then starts the run detached: if your script
stops now, the run goes on. Keep the `RunRef` that it returns. With it, you find the run again
later, even after a restart.

```python
attempt = provider.new_attempt(request)
ref = provider.start(attempt, inputs=hpc.build_file_list(here / "case"))
```

**More:** [Start a run](user-guide/runs.md#start-a-run), and
[List the inputs](user-guide/transfers.md#list-the-inputs) for `build_file_list` and its
exclusions. On a server, a run can [wait for its cores](user-guide/runs.md#wait-for-cores).

### 5. Follow it

`follow_log` gives a command that streams the run's log until the run ends. Then `wait` reads
the run's state from its folder until the run has ended, and returns it.

```python
subprocess.run(provider.follow_log(ref), check=True)

state = provider.wait(ref)
print(state.execution.value, state.exit_code)  # completed 0
```

**More:** [Follow the log](user-guide/runs.md#follow-the-log), and
[Read the state](user-guide/runs.md#read-the-state): every state, `wait` and its timeout.

### 6. Get the results back

`list_results` lists the files that the command wrote, and `provider.retrieve` copies them into
a local folder: here, the study's own folder, `case/`. `retrieve` checks every file before it
writes anything.

The destination must exist. If it is gone, `retrieve` raises `DestinationMissingError` rather
than make it: in an app, the study was moved or deleted, and the user chooses where the
results go.

```python
files = hpc.list_results(provider.transport, ref.folder, timeout=30)
provider.retrieve(ref, files, here / "case")
```

**More:** [List the results](user-guide/transfers.md#list-the-results) and
[Retrieve the results](user-guide/transfers.md#retrieve-the-results): the checks and the errors.

### The whole script

The six steps together, in `first_run.py`:

```python
import subprocess
from pathlib import Path, PurePosixPath

import composeui_hpc as hpc

# 1. Describe the machine
here = Path.cwd()

machine = hpc.Machine(
    name="local",
    kind=hpc.Local(),
    workspace=PurePosixPath(here / "work"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="system", path=PurePosixPath("/usr")),),
)

# 2. Connect to it
provider = hpc.PlainProvider(machine, hpc.LocalTransport())

# 3. Say what to run
request = hpc.RunRequest(
    machine="local",
    environment="system",
    command=hpc.Command("python3", ("../inputs/solver.py", "--steps", "5", "--step-time", "0.2")),
    input_folder=hpc.LocalPath(str(here / "case")),
    resources=hpc.Resources(threads=2, time_limit_s=600),
)
provider.check(request)

# 4. Start the run
attempt = provider.new_attempt(request)
ref = provider.start(attempt, inputs=hpc.build_file_list(here / "case"))

# 5. Follow it
subprocess.run(provider.follow_log(ref), check=True)

state = provider.wait(ref)
print(state.execution.value, state.exit_code)  # completed 0

# 6. Get the results back
files = hpc.list_results(provider.transport, ref.folder, timeout=30)
provider.retrieve(ref, files, here / "case")
```

Run the script. It prints the solver's log, then `completed 0`:

```text
fake solver · 2 threads · 5 steps · cores 0,1,2,3
step 1/5 · residual 1.0e-01
...
step 5/5 · residual 1.0e-05
done, exit code 0
completed 0
```

The `case/` folder now holds `log` and `result.json`. The run folder in `work/` holds what the
run left on the machine: see [How runs work](user-guide/how-runs-work.md).

## Run it on a server over SSH

To run on a Linux server, change only the machine and the transport. The rest of the script
stays the same, with `machine="server"` in the request.

```python
import composeui_hpc as hpc

ssh = hpc.SSH(address="user@server.example.org", cores=(0, 1, 2, 3))
machine = hpc.Machine(
    name="server",
    kind=ssh,
    workspace=PurePosixPath("/home/user/runs"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="system", path=PurePosixPath("/usr")),),
)
provider = hpc.PlainProvider(machine, hpc.transport_for(machine))
```

- **`hpc.SSH`** is the kind of a machine reached with `ssh`. It holds the fields that only this
  kind has: the address and the cores.
- **`address`** is anything that `ssh` accepts: `user@host`, or a `Host` alias of your
  `~/.ssh/config`, with its port, key and `ProxyJump`. ComposeUI HPC uses your system's `ssh`.
- **The login must work without a prompt:** use a key, unlocked in an agent if it has a
  passphrase.
- **`cores`** lists the cores that your runs may use, or is `hpc.ALL_CORES` for all the cores
  of the server. Each run is pinned to its share of them, and two of your runs never share a
  core. When none are free, `start` raises
  `WaitingForCoresError`: see [Wait for cores](user-guide/runs.md#wait-for-cores).
- **`hpc.transport_for(machine)`** makes the transport from the machine's kind: here an
  `SSHTransport`, with the machine's `compress`.

The server needs Linux, `sh`, and these tools: `tar`, `taskset`, `timeout`, `setsid`, `nohup`,
`flock`, `tail`, `pgrep`, `pkill` and `python3`. To cap a run's memory, it also needs
`systemd-run --user`. ComposeUI HPC installs nothing there.

If the run doesn't start, run [Test connection](user-guide/test-connection.md). It checks the
server step by step, and says what to do at each failure.

## Next steps

- [Add your machines](user-guide/machines.md) and save them in `machines.json`.
- [Run and follow](user-guide/runs.md): caps on time and memory, cancel, errors.
- [Send and retrieve](user-guide/transfers.md): exclusions, large inputs, safe retrieval.
- Make the fake solver [fail, last or hang](examples-guide.md#make-a-run-fail-last-or-hang), to
  see what your app must handle.
- Try [the reference app](examples-guide.md#the-reference-app): the same solver in a ComposeUI
  app, with the run table, the log and the Machines screen.
