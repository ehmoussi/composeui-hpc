# composeui-hpc

Run an app's computations on another machine, detached: on a Linux machine over SSH, or on this
computer. The app follows the run, can close, and finds the run again later. composeui-hpc is a
companion library of [ComposeUI](https://github.com/ehmoussi/composeui).

> **Status:** early. The runner layer is built and tested: machines, transports, Test
> connection, runs on a plain machine, sending and retrieving, and core bookings. The app layer
> on ComposeUI (records, jobs and views), WSL, SLURM and the `composeui-hpc` command are
> planned. The API can change in any release.

## Installation

composeui-hpc needs Python 3.9 or newer. It is not on PyPI yet: install it from a clone of the
repository.

```bash
pip install .            # the runner layer: attrs and cattrs only
pip install ".[ui]"      # with ComposeUI, for the app layer (not built yet)
```

On the machine that runs the computations, the companion installs nothing. The machine needs
Linux, `sh` and these tools: `tar`, `taskset`, `timeout`, `setsid`, `nohup`, `flock`, GNU `tail`,
`pgrep`, `pkill` and `python3`. [Test connection](docs/user-guide/test-connection.md) checks
them. To cap a run's memory, the machine also needs `systemd-run --user`.

To retrieve results, the companion needs Python 3.9.17, 3.10.12, 3.11.4 or newer on this
computer: older patch releases have no safe `tarfile` filter, and the retrieval is refused.

## Quickstart

This script runs the fake solver of [`examples/solver.py`](examples/solver.py) detached on this
computer. It follows the log, waits for the end, and retrieves the results. Run it on Linux or
macOS, from a folder that holds a `case/` folder with a copy of `solver.py`:

```python
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from composeui_hpc.runner.model import (
    Attempt,
    Command,
    Environment,
    ExecutionState,
    LocalPath,
    Machine,
    MachineKind,
    Resources,
    RunRequest,
    new_run_id,
)
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.transfers import build_file_list, list_results, retrieve
from composeui_hpc.runner.transport import LocalTransport

here = Path.cwd()
(here / "work").mkdir(exist_ok=True)
(here / "results").mkdir(exist_ok=True)

# the machine: this computer, its workspace, and one environment
machine = Machine(
    name="local",
    kind=MachineKind.local,
    workspace=PurePosixPath(here / "work"),
    tmpdir=PurePosixPath("/tmp"),
    environments=(Environment(name="system", path=PurePosixPath("/usr")),),
)
provider = PlainProvider(machine, LocalTransport())

# what to run: the command runs in the run folder's run/, the inputs are in inputs/
request = RunRequest(
    machine="local",
    environment="system",
    command=Command("python3", ("../inputs/solver.py", "--steps", "5", "--step-time", "0.2")),
    input_folder=LocalPath(str(here / "case")),
    resources=Resources(threads=2, time_limit_s=600),
)
provider.check(request)

run_id = new_run_id(datetime.now(timezone.utc))
attempt = Attempt(run_id=run_id, number=1, request=request, folder=machine.workspace / run_id)
ref = provider.start(attempt, inputs=build_file_list(here / "case"))

# follow the log until the run ends; the run goes on if this script stops
subprocess.run(provider.follow_log(ref), check=True)

while (state := provider.states([ref])[ref]).execution is ExecutionState.running:
    time.sleep(1)
print(state.execution.value, state.exit_code)  # completed 0

files = list_results(provider.transport, ref.folder, timeout=30)
retrieve(provider.transport, ref.folder, files, here / "results", run_id)
```

The script prints the solver's log, then `completed 0`. The `results/` folder then holds `log`
and `result.json`. To run on a machine over SSH, use `SshTransport("user@host")` and a machine
of kind `ssh`, with an address and a core list: see the
[examples guide](docs/examples-guide.md#run-over-ssh).

## Documentation

- [The documentation's home page](docs/index.md): what the companion does and how it works.
- [The user guide](docs/user-guide.md): machines, Test connection, runs, sending and retrieving.
- [The examples guide](docs/examples-guide.md): the fake solver, run locally and over SSH.
- [The technical guide](docs/technical-guide.md): the architecture, the tests and the checks.
- [The roadmap](ROADMAP.md): the design and the plan.

Build the documentation site with `make docs`, after `uv sync --group docs`. The site is in
`docs/_build/html`.

## License

The license is not chosen yet (see [the roadmap's open questions](ROADMAP.md#21-open-questions)).
