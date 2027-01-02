# Getting started

This page takes you from installation to a first run in about ten minutes. You run a small fake
solver on your computer, follow its log, and get its results back. Then you send the same run
to a Linux server over SSH. Last, you try the reference app: the same solver in a ComposeUI app.

## Install

ComposeUI HPC needs Python 3.9 or newer. Install it from PyPI, in a virtual environment: a recent
Debian or Ubuntu refuses `pip install` into the system's Python. The clone of the repository is
for this page only, which uses the fake solver of `examples/`: the package doesn't hold it.

```bash
git clone https://github.com/ehmoussi/composeui-hpc
cd composeui-hpc
python3 -m venv .venv
. .venv/bin/activate
pip install composeui-hpc  # the runner layer: attrs, cattrs and typing-extensions only
```

In a new terminal, activate the environment again with `. .venv/bin/activate`. In your own app,
depend on `composeui-hpc`. The API can change in any release: give the versions that you tested,
such as `composeui-hpc>=0.2.0,<0.3`.

You don't need [ComposeUI](https://github.com/ehmoussi/composeui): this page, like the whole
runner layer, works in any Python program. `pip install "composeui-hpc[web]"` adds ComposeUI, for
the app layer: see [In a ComposeUI app](user-guide/app.md).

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
`python first_run.py`.

Your computer is the machine here, so it needs what a run needs on its machine: Linux, `sh`, and
these tools: `tar`, `taskset`, `timeout`, `setsid`, `nohup`, `flock`, `tail`, `pgrep`, `pkill`
and `python3` (3.6 or newer). macOS lacks `taskset`. The tutorial's paths and commands are those of
Linux: on Windows, run it in WSL, or skip to
[Run it on a server over SSH](#run-it-on-a-server-over-ssh). The
[reference app](#try-the-reference-app) and your own runs start on Windows itself: see
[Your computer under Windows](user-guide/providers.md#your-computer-under-windows).

![first_run.py describes the machine, the provider and the request (steps 1 to 3). Step 4 sends the case folder's files to the run folder on the machine and starts run.sh there. Step 5 brings back the log and the run's state. Step 6 retrieves the results into the case folder.](images/first-run.svg)

### 1. Describe the machine

Every name of the library is in one namespace, imported as `hpc`, as NumPy is imported as
`np`.

A `Machine` says where runs go. Here it is your computer (`hpc.Local()`): its runs book their
cores among all the cores of your computer, so that two runs never share one. Its workspace is
the folder where each run gets its own run folder: the first run makes it. Its `tmpdir` is the
folder that a run gets as `TMPDIR`, for its temporary files.

An `Environment` is an installation of the solver. Its `path` is the folder of that
installation: its `bin` comes first on the run's `PATH`. Here it is `/usr`, the system's Python.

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
what the machine needs, and its settings.
[The methods of a provider](user-guide/providers.md#the-methods-of-a-provider) lists what it does.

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
later, even after a restart. This script doesn't keep it: in an app, the run records keep it
([Record the runs](user-guide/app.md#record-the-runs)). Without them, the machine's
[stored runs](user-guide/stored-runs.md#list-the-runs-of-a-machine) list it.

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

`provider.results` lists the files that the command wrote, and `provider.retrieve` copies them into
a local folder: here, the study's own folder, `case/`. `retrieve` checks every file before it
writes anything.

The destination must exist. If it is gone, `retrieve` raises `DestinationMissingError` rather
than make it: in an app, the study was moved or deleted, and the user chooses where the
results go.

```python
files = provider.results(ref).files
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
files = provider.results(ref).files
provider.retrieve(ref, files, here / "case")
```

Run the script. It prints the solver's log, then `completed 0`:

```text
fake solver · 2 threads · 5 steps · cores 0,1
step 1/5 · residual 1.0e-01
...
step 5/5 · residual 1.0e-05
done, exit code 0
completed 0
```

The run books 2 cores, one per thread: their numbers can differ on your computer. The `case/`
folder now holds `log` and `result.json`. The run folder in `work/` holds what the
run left on the machine: see [How runs work](user-guide/how-runs-work.md).

**If the script fails,** read its error first: `check` names what the request lacks, and `start`
names the folder or the command that failed. Test connection then checks your computer step by
step, and says what to do at each failure:

```python
for result in hpc.check_machine(machine):
    print(result.step.value, result.message)
```

See [Test connection](user-guide/test-connection.md).

## Run it on a server over SSH

To run on a Linux server, you need an account on it that you reach with `ssh`, with a key and
no password prompt. If you don't have one yet, make a key and install it on the server once:

```bash
ssh-keygen -t ed25519                     # press Enter to keep the default file
ssh-copy-id user@server.example.org       # asks for your password on the server, once
ssh user@server.example.org true          # must print nothing and ask nothing
```

If you gave the key a passphrase, unlock it once per session with `ssh-add`: the commands of
ComposeUI HPC never ask for it.

On Linux and macOS, an app can make the key and install it for its user, with
[`install_key`](user-guide/test-connection.md#install-your-key-and-type-the-password-once), or with
the buttons of
[Test connection](user-guide/app-views.md#log-in-and-install-a-key-from-test-connection).

A server that takes no key alone, but asks for a password or a code, needs
[a login from the app](user-guide/test-connection.md#log-in-with-a-password-or-a-code).

Then change only the machine and the provider. The rest of the script stays the same, with
`machine="server"` in the request.

```python
from pathlib import PurePosixPath

import composeui_hpc as hpc

ssh = hpc.SSH(address="user@server.example.org", cores=(0, 1, 2, 3))
machine = hpc.Machine(
    name="server",
    kind=ssh,
    workspace=PurePosixPath("/home/user/runs"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="system", path=PurePosixPath("/usr")),),
)
provider = hpc.provider_for(machine)
```

- **`hpc.SSH`** is the kind of a machine reached with `ssh`. It holds the fields that only this
  kind has: the address and the cores.
- **`address`** is anything that `ssh` accepts: `user@host`, or a `Host` alias of your
  `~/.ssh/config`, with its port, key and `ProxyJump`. ComposeUI HPC uses your system's `ssh`.
- **The login must work without a prompt,** as the last command above checks, or through a
  connection that `open_connection` opened.
- **`cores`** lists the cores that your runs may use, or is `hpc.ALL_CORES` for all the cores
  of the server. Each run is pinned to its share of them, and two of your runs never share a
  core. When none are free, `start` raises
  `WaitingForCoresError`: see [Wait for cores](user-guide/runs.md#wait-for-cores).
- **`hpc.provider_for(machine)`** makes the provider and its transport from the machine's kind: here
  a `PlainProvider` through an `SSHTransport`, with the machine's `compress`.

The server needs Linux, `sh`, and these tools: `tar`, `taskset`, `timeout`, `setsid`, `nohup`,
`flock`, `tail`, `pgrep`, `pkill` and `python3` (3.6 or newer). To cap a run's memory, it also needs
a cgroup that the administrator gives your account (the machine's `memory_cgroup`), or
`systemd-run --user` on a server in cgroup v2. ComposeUI HPC installs nothing there.

If the run doesn't start, run [Test connection](user-guide/test-connection.md). It checks the
server step by step, and says what to do at each failure.

## Try the reference app

The reference app, [`examples/app.py`](../examples/app.py), runs the same fake solver from a
ComposeUI app. It shows every view of the app layer: the run table, the log, the progress and
the details of a run, its attempts, its files, and the Machines page. Its code is the wiring that
[In a ComposeUI app](user-guide/app.md) describes, in one file: start from it for your own app.

The images below show the app on the web. Qt and Textual show the same views. On Linux and
macOS, their Test connection also has the buttons that log in to a server and install your key. The
web has none: its connection would serve every user.

### 1. Start the app

The app needs [uv](https://docs.astral.sh/uv/). From the clone of the repository, install
ComposeUI with its three renderers, the web, Qt and Textual, then start the app:

```bash
uv sync --all-extras
uv run python examples/app.py
```

`uv sync` makes its own `.venv` in the clone, in place of the one of [Install](#install). Run
`deactivate` first if that one is active.

Open the address that the app prints. `--backend qt` shows the app in a window, and
`--backend textual` in the terminal.

The app has two pages, **Runs** and **Machines**. The sidebar holds the case. The machine
`local` is your computer. The app installs the fake solver there as it starts: the environment
`dev`.

### 2. Describe the case

1. Make an empty folder for the case, such as `tutorial/app-case`.
2. In **Case folder**, choose this folder. The app sends it to the machine at each run.
3. Set **Steps** to 8 and **Time per step** to 0.5 s. Keep **Exit code** and **Memory used**
   at 0.

### 3. Start a run

1. Click **Run…**. The app writes the settings into `case.json`, in the case folder.
2. Select the machine `local` and its environment `dev`, then click **Choose**. A machine that
   can't be reached is grayed out. An environment shows the version of the solver that Test
   connection read, and a note when this app wasn't tested with it. On a first start, no test
   has run yet: `dev` shows "dev — version unknown", and you can choose it all the same. The
   image shows `local` with more environments, and a second machine, after a test.

   ![The choice of a machine and of its environment](images/machine-selector-web.png)

3. Set the resources: threads, MPI ranks, a memory limit and a time limit. An empty limit means
   no limit. **Allowed cores** limits the cores that the run may book; keep it empty for all of
   them. Click **Continue**.

   ![The resources of the run](images/resources-dialog-web.png)

4. Read `run.sh`, the script that starts the run on the machine. On your computer under Windows, it
   is `start.json`. Click **Run**.

   ![The script that starts the run](images/submission-preview-web.png)

### 4. Follow the run

The run shows on the **Runs** page. Select it: the **Log** tab shows its log as it comes. The
table shows the run's states apart: its **Execution**, the **Transfer** of its files, and the
**Connection** to its machine. The app reads the states of a machine's runs every 5 s.

![The run table, and the log of the run selected](images/runs-web.png)

The **Progress** tab shows how far the solver is, and its residual at each step, as the solver
[reports them](user-guide/runs.md#report-the-progress-of-a-solver):

![The progress of the run selected, and the curve of its residual](images/progress-web.png)

While the run goes on, the **Files** tab lists its files on the machine. Tick the files to
copy, then click **Fetch a copy**. The app copies them into `results/<run ID>/copies/`, in a
folder named after the time. A file that the run still writes can come incomplete. **Remove
copies** deletes these copies from your computer.

![The files of a run that goes on](images/copies-web.png)

### 5. Get the results

When the run ends, the app retrieves its results into `results/<run ID>/` of the case folder:
`log` and `result.json`. A second attempt comes back into `results/<run ID>.2/`.

Results bigger than the machine's `retrieve_choose_mb` (2048 MB by default) wait for your
choice of their files: their **Transfer** shows "Choose the files". Click **Retrieve…**, untick
the files to leave on the machine, then click **Retrieve**. The log and `result.json` always
come back.

![The choice of the files to retrieve](images/retrieve-dialog-web.png)

### 6. Close the app while a run goes on

1. Set **Steps** to 60, then start a run as in step 3.
2. Save the study: **Save** on the web, **File > Save** on Qt. The study (`.hpcexample`) holds
   the views' state and the IDs of its runs.
3. Close the app while the run goes on: on the web, stop the command with Ctrl+C. The run
   goes on without the app.
4. Start the app again, then open the study.

The app finds the run as it starts, also before you open the study: still running, or ended. It
then retrieves its results.

### 7. Make a run fail, then try it again

The solver's settings play the cases that an app must handle:

- **An exit code other than 0** makes the run `failed`.
- **A time limit shorter than the steps**, in the resources, makes the run `timeout`.
- **More memory used than the memory limit** makes the machine kill the run. In a cgroup of the
  machine's `memory_cgroup`, the run is then `out_of_memory`. Under `systemd-run --user`, it is
  `failed`. Without either, the run isn't capped, and the **Attempts** tab says so.

Set **Exit code** to 3, then start a run. Once it has failed, select it. The **Attempts** tab
shows each attempt, and why it ended.

![The attempts of a run that failed twice](images/run-attempts-web.png)

Click **Retry…**. Change its resources, such as the time limit, then click **Continue**. The
run's next attempt starts on the same machine, with the case folder as it is now. The **Log** and
**Progress** tabs then have a list of the attempts, to see an earlier one again.

In the **Details** tab, **Run again on…** starts a new run from the same request, on the machine
that you choose.

### 8. Add a server

On the **Machines** page, the table lists your machines. Below it, **Runs on** lists the run
folders stored on the machine selected, with the disk space that each one uses.

![The Machines page](images/machines-web.png)

1. Click **Add…**. In the **Connection** tab, leave **Kind** on SSH, and fill in the server's name,
   its address, such as `user@server.example.org`, its workspace and its temporary folder. The
   address is anything that `ssh` accepts, such as a `Host` of your `~/.ssh/config`. **Cores** is a
   core list, such as `0-7`, or `all` for all the cores that your account may use.

   ![The connection of a machine](images/machine-dialog-web.png)

2. In the **Environments** tab, add an environment, such as `fake` in `/home/user/fake`, a folder
   of your account on the server. Its setup lines run before the solver, such as
   `module load openmpi`.

   ![The environments of a machine](images/machine-environments-web.png)

3. Click **Save**, then **Test connection**.

The images of these two tabs show another server, `cluster`, with its own values.

On a new server, the environment's folder doesn't exist yet. Test connection stops at the
environment, and its help gives the command that makes it, such as `mkdir -p /home/user/fake`.
Run it on the server, then click **Test connection** again.

The fake solver isn't on the server yet, so Test connection stops at the check
`fake-solver in <environment>`. Its help gives the commands that install the solver from your
computer, such as:

```bash
ssh user@server.example.org 'mkdir -p /home/user/fake/bin'
scp examples/solver.py user@server.example.org:/home/user/fake/bin/fake-solver
scp src/composeui_hpc/runner/worker.py user@server.example.org:/home/user/fake/bin/composeui_hpc_worker.py
ssh user@server.example.org 'chmod +x /home/user/fake/bin/fake-solver'
```

Copy them into a terminal, then click **Test connection** again. The test reads the solver's
version, `fake solver 1.0`, and the app saves it with the machine.

The image shows the same test on the machine `local`, under Linux, with each step passed. On
Windows, the last check warns that the memory isn't capped:

![Test connection of the machine local, each step passed](images/test-connection-web.png)

The **Transfers** tab of a machine sets, among others, when the app asks you:

- **Confirm a send above:** above this size, in MB, the app asks before it sends the case folder.
- **Choose the files to retrieve above:** above this size, in MB, the results wait for your
  choice.

Set both to 0 on the server to see these dialogs with the small files of the fake solver.

![The confirmation before a send](images/send-dialog-web.png)

The app keeps its machines, its run records and the local workspace in a folder of its own:
see [the reference app's files](examples-guide.md#its-files).

## Next steps

- [Add your machines](user-guide/machines.md) and save them in `machines.json`.
- [Run and follow](user-guide/runs.md): caps on time and memory, cancel, errors.
- [Send and retrieve](user-guide/transfers.md): exclusions, large inputs, safe retrieval.
- Make the fake solver [fail, last or hang](examples-guide.md#make-a-run-fail-last-or-hang), to
  see what your app must handle.
- Make [your own app](user-guide/app.md) on ComposeUI, from the reference app's wiring.
