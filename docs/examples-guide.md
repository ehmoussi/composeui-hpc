# Examples guide

The examples are not in the package: run them from a clone of the repository. Today the
examples hold one script, the fake solver. It is the reference workload of the documentation
and of the tests. The example app on ComposeUI comes with the app layer.

## The fake solver

[`examples/solver.py`](../examples/solver.py) plays a solver. It uses the standard library
only, as a solver on a machine has nothing else. It:

- writes a first log line with its threads (`OMP_NUM_THREADS`) and the cores it may run on;
- writes a log line per step, with a residual;
- writes `result.json` in its working folder;
- exits with the code that it is given.

| Option | Effect | Default |
| --- | --- | --- |
| `case` | A JSON file of settings: `{"steps": 10}` | none |
| `--steps N` | The number of steps | `3` |
| `--step-time S` | The seconds per step | `0` |
| `--exit-code N` | The code to exit with | `0` |
| `--wait-for FILE` | Wait until this file exists, then end: a run held running | none |
| `--ignore-term` | Ignore `TERM`, as a hung run does | off |
| `--version` | Print `fake solver 1.0`, for a version probe | |

Its log, for `--steps 3` and two threads:

```text
fake solver · 2 threads · 3 steps · cores 4,5
step 1/3 · residual 1.0e-01
step 2/3 · residual 1.0e-02
step 3/3 · residual 1.0e-03
done, exit code 0
```

## Run on this computer

The [Quickstart](../README.md#quickstart) of the README runs the fake solver detached on this
computer, with `LocalTransport` and a machine of kind `local`. The solver is sent as an input,
so the command is `python3 ../inputs/solver.py`.

## Run over SSH

To run the same solver on a Linux machine over SSH, change the machine and the transport. A
remote machine needs an address and a core list:

```python
from pathlib import PurePosixPath

from composeui_hpc.runner.check import CheckStatus, check_machine
from composeui_hpc.runner.model import Environment, Machine, MachineKind
from composeui_hpc.runner.providers import PlainProvider
from composeui_hpc.runner.transport import SshTransport

machine = Machine(
    name="server",
    kind=MachineKind.ssh,
    address="user@server.example.org",
    workspace=PurePosixPath("/home/user/runs"),
    tmpdir=PurePosixPath("/tmp"),
    cores=(0, 1, 2, 3),
    environments=(Environment(name="system", path=PurePosixPath("/usr")),),
)
transport = SshTransport(machine.address, compress=machine.compress)

# Test connection first: it also makes the workspace
for result in check_machine(machine, transport):
    print(result.status.value, result.message)
    if result.status is CheckStatus.failed:
        raise SystemExit(1)

provider = PlainProvider(machine, transport)
```

Then make the request with `machine="server"`, and start it as in the Quickstart. The
differences from a local run:

- **The login must work without a prompt:** a key, unlocked in an agent if it has a passphrase.
  Test connection says what to do otherwise.
- **The run is pinned to its cores.** The solver's first log line shows the booked cores.
- **The run can wait for its cores.** `start` raises `WaitingForCoresError` when another run of
  yours holds them: call `provider.launch(attempt)` again later. See
  [Core bookings](user-guide/runs.md#core-bookings).

## Make a run fail, last, or hang

The solver's options play the cases that an app must handle:

| Case | Command | What the provider reads |
| --- | --- | --- |
| A run that fails | `--exit-code 3` | `failed`, "The command ended with exit code 3." |
| A run that lasts | `--steps 100 --step-time 1` | `running`, then `completed` |
| A run past its time limit | `--steps 100 --step-time 1`, with `Resources(time_limit_s=5)` | `timeout` |
| A run held running | `--wait-for release` | `running` until `run/release` exists |
| A hung run that a cancel kills | `--wait-for release --ignore-term` | `canceled`, after `cancel_grace` |
