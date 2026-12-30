<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/ehmoussi/composeui-hpc/main/docs/_static/composeui-hpc-logo-dark.svg">
    <img alt="ComposeUI HPC" src="https://raw.githubusercontent.com/ehmoussi/composeui-hpc/main/docs/_static/composeui-hpc-logo-light.svg" width="448" height="64">
  </picture>
</h1>

**Run your long computations on a server. Close your app. Get the results back later.**

A finite element solve, a CFD run or a model training can take hours. ComposeUI HPC starts it on
another machine, detached from your app. Your app follows the log while it is open. When you
open your study again, the app finds the run, whether it is still running or has ended.

![The reference app: the table of the runs, and the log of the run that goes on](https://raw.githubusercontent.com/ehmoussi/composeui-hpc/main/docs/images/runs-web.png)

*The [reference app][examples], on the web. The same app also runs on the desktop (Qt)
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
  Python framework for apps on the web, the desktop and the terminal. In a ComposeUI app, you get
  the table of the runs, their log, the progress of the solver, the machines and Test connection.
  In a script or any other Python app, a few calls are enough.

## Installation

ComposeUI HPC is on [PyPI][pypi]:

```bash
pip install composeui-hpc         # or: uv add composeui-hpc
```

In a ComposeUI app, add the extra of each place where your app runs. It installs ComposeUI and
gives the views:

```bash
pip install "composeui-hpc[web]"   # or: uv add "composeui-hpc[web]"
```

| Extra | Your app runs |
| --- | --- |
| `web` | On a web page |
| `pyside6` | In a desktop window, with Qt |
| `tui` | In a terminal, with Textual |

These are the names of ComposeUI's own extras. [In a ComposeUI app][app] shows a first app.

## Try it in five minutes

On Linux, these commands install ComposeUI HPC in a virtual environment. They also copy the fake
solver of the repository, a small script that prints its steps and writes a result, into a case
folder:

```bash
git clone https://github.com/ehmoussi/composeui-hpc
cd composeui-hpc
python3 -m venv .venv && . .venv/bin/activate
pip install composeui-hpc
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
files = provider.results(ref).files
provider.retrieve(ref, files, here / "case")
```

To send the same run to a server, only the machine and its transport change:
[Getting started][server] shows the lines. It also explains each step, and opens the reference app.

## What you need

- **On your computer:** Python 3.9 or newer. To get results back,
  [3.9.17, 3.10.12, 3.11.4 or newer][install], which unpack files
  safely. To run on your computer, Linux or Windows.
- **On the server:** Linux, with `python3` and its usual tools, and an SSH login: with a key that
  needs no prompt or, from Linux or macOS, with [a password or a code][login] that your app asks
  for. Test connection checks the rest, and says what to do when something is missing.

> **Status:** pre-alpha. Runs on a Linux server over SSH, on a SLURM cluster and on your computer
> work, with or without ComposeUI.
> WSL and the `composeui-hpc` command are planned. The API can
> change in any release: see [the changelog][changelog].

## Documentation

The documentation site is at <https://ehmoussi.github.io/composeui-hpc/>. It describes the `main`
branch. The pages of the latest release are under
<https://ehmoussi.github.io/composeui-hpc/stable/>. The pages are also in the repository:

- [Getting started][start]: install, and a first run.
- [The user guide][guide]: machines, runs, transfers, the app layer, Test
  connection.
- [Using a coding agent][agent]: a skill that gives your agent the rules of the library.
- [The examples guide][examples]: the reference app, the fake solver, and how to
  make it fail.
- [The API reference][api]: each public class and function.
- [The technical guide][technical]: the architecture, the tests and the checks.
- [The roadmap][roadmap]: the design and the plan.

## License

ComposeUI HPC is under the MIT license, as ComposeUI is. See [LICENSE][license].

<!-- whole addresses: PyPI shows this page too, where a path of the repository leads nowhere -->

[pypi]: https://pypi.org/project/composeui-hpc/
[examples]: https://ehmoussi.github.io/composeui-hpc/examples-guide.html
[server]: https://ehmoussi.github.io/composeui-hpc/getting-started.html#run-it-on-a-server-over-ssh
[login]: https://ehmoussi.github.io/composeui-hpc/user-guide/test-connection.html#log-in-with-a-password-or-a-code
[install]: https://ehmoussi.github.io/composeui-hpc/getting-started.html#install
[start]: https://ehmoussi.github.io/composeui-hpc/getting-started.html
[guide]: https://ehmoussi.github.io/composeui-hpc/user-guide.html
[app]: https://ehmoussi.github.io/composeui-hpc/user-guide/app.html
[agent]: https://ehmoussi.github.io/composeui-hpc/user-guide/coding-agents.html
[api]: https://ehmoussi.github.io/composeui-hpc/api/index.html
[technical]: https://ehmoussi.github.io/composeui-hpc/technical-guide.html
[roadmap]: https://github.com/ehmoussi/composeui-hpc/blob/main/ROADMAP.md
[changelog]: https://github.com/ehmoussi/composeui-hpc/blob/main/CHANGELOG.md
[license]: https://github.com/ehmoussi/composeui-hpc/blob/main/LICENSE
