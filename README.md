# ComposeUI HPC

**Run your long computations on a server. Close your app. Get the results back later.**

A finite element solve, a CFD run or a model training can take hours. ComposeUI HPC starts it on
another machine, detached from your app. Your app follows the log while it is open. When you
open your study again, the app finds the run, whether it is still running or has ended.

![The reference app: the table of the runs, and the log of the run that goes on](https://raw.githubusercontent.com/ehmoussi/composeui-hpc/main/docs/images/runs-web.png)

*The [reference app](docs/examples-guide.md), on the web. The same app also runs on the desktop (Qt)
and in a terminal (Textual).*

## Why ComposeUI HPC

- **Your runs outlive your app.** Close the app: the run goes on. Open your study again, and
  the app finds the run, still running or ended.
- **Nothing of ComposeUI HPC on the server.** SSH access is enough, with the tools that a Linux
  server already has. ComposeUI HPC uses your own `ssh`, your `~/.ssh/config` and your keys: no
  service to install, no port to open.
- **Results come back safely.** Each file is checked before it is written, and a failed
  retrieval leaves no half-written folder. For big results, you choose the files.
- **Ready-made views, or none at all.** [ComposeUI](https://github.com/ehmoussi/composeui) is a
  Python framework for apps on the web, the desktop and the terminal. In a ComposeUI app,
  `pip install ".[ui]"` gives you the table of the runs, their log, the machines and Test
  connection. In a script or any other Python app, a few calls are enough.

## Try it in five minutes

On Linux, install ComposeUI HPC from a clone of the repository. Then copy its fake solver, a
small script that prints its steps and writes a result, into a case folder:

```bash
git clone https://github.com/ehmoussi/composeui-hpc
cd composeui-hpc
python3 -m venv .venv && . .venv/bin/activate
pip install .
mkdir -p tutorial/case && cp examples/solver.py tutorial/case/ && cd tutorial
```

Then save this script as `first_run.py`, and run it with `python first_run.py`. It runs the
solver detached on your computer, prints its log, and gets the results back into `case/`:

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

To send the same run to a server, only the machine and its transport change:
[Getting started](docs/getting-started.md#run-it-on-a-server-over-ssh) shows the lines. It also
explains each step, and opens the reference app.

## What you need

- **On your computer:** Python 3.9 or newer. To get results back,
  [3.9.17, 3.10.12, 3.11.4 or newer](docs/getting-started.md#install), which unpack files
  safely. To run on your computer, Linux; on Windows, run on a Linux server over SSH.
- **On the server:** Linux, with `python3` and its usual tools, and an SSH login with a key that
  needs no prompt. Test connection checks the rest, and says what to do when something is
  missing.

> **Status:** early, not on PyPI yet. Runs on a Linux server over SSH and on your computer work,
> with or without ComposeUI. WSL, SLURM and the `composeui-hpc` command are planned. The API can
> change in any release: see [the changelog](CHANGELOG.md).

## Documentation

The documentation site is at <https://ehmoussi.github.io/composeui-hpc/>. Its pages are also in
the repository:

- [Getting started](docs/getting-started.md): install, and a first run.
- [The user guide](docs/user-guide.md): machines, runs, transfers, the app layer, Test
  connection.
- [The examples guide](docs/examples-guide.md): the reference app, the fake solver, and how to
  make it fail.
- [The API reference](docs/api/index.md): each public class and function.
- [The technical guide](docs/technical-guide.md): the architecture, the tests and the checks.
- [The roadmap](ROADMAP.md): the design and the plan.

## License

ComposeUI HPC is under the MIT license, as ComposeUI is. See [LICENSE](LICENSE).
