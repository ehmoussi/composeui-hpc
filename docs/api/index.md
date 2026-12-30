# API reference

This reference is built from the docstrings of the code. It documents the runner layer,
`composeui_hpc.runner`, which needs only `attrs`, `cattrs` and `typing-extensions`, then the
testing module and the app layer. The
[architecture](../technical-guide/architecture.md) explains how the modules fit together.

## One namespace: `hpc`

Import the package as `hpc`. Every name that the guides use is there:

```python
from pathlib import PurePosixPath

import composeui_hpc as hpc

machine = hpc.Machine(
    name="local",
    kind=hpc.Local(),
    workspace=PurePosixPath("/tmp/runs"),
    tmpdir=PurePosixPath("/tmp"),
)
provider = hpc.PlainProvider(machine, hpc.LocalTransport())
```

| Topic | Names | Documented in |
| --- | --- | --- |
| Machines | `Machine`, `Local`, `SSH`, `Slurm`, `WSL`, `ALL_CORES`, `MachineKind`, `Environment`, `load_machines`, `update_machines`, `save_machines`, `export_machine`, `import_machine`, `SharedMachine`, `diff_machine`, `check_change`, `with_versions`, `transport_for` | [machines](machines.md), [model](model.md) |
| A study's choice | `choose_machine`, `match_choice`, `MachineChoice`, `EnvironmentChoice`, `ChoiceMatch` | [machines](machines.md) |
| Core lists | `parse_cores`, `format_cores` | [cores](cores.md) |
| Core counts | `CoreCount`, `Provider.cores`, `Provider.free_cores` | [bookings](bookings.md), [providers](providers.md) |
| Runs and states | `RunRequest`, `Command`, `Resources`, `LocalPath`, `Run`, `Attempt`, `RunRef`, `new_run_id`, `RunState`, `ExecutionState`, `TransferState`, `ConnectionState`, `Provider`, `provider_for`, `PlainProvider`, `SlurmProvider` | [model](model.md), [providers](providers.md) |
| Logging in with a password | `open_connection`, `close_connection`, `LoginQuestion`, `install_key` | [login](login.md), [keys](keys.md) |
| Transports | `SSHTransport`, `LocalTransport`, `LoggingTransport`, `Transport` | [transport](transport.md) |
| Transfers | `build_file_list`, `FileList`, `list_results`, `machine_path`, `RemoteFile` | [transfers](transfers.md) |
| Inputs from an earlier run | `EarlierInput`, `earlier_path`, `Provider.check_earlier` | [model](model.md), [runfolder](runfolder.md), [providers](providers.md) |
| The app's queues | `next_transfers`, `QueuedTransfer` | [transfers](transfers.md) |
| Test connection | `check_machine`, `CheckResult`, `CheckSucceeded`, `CheckWarning`, `CheckFailed`, `CheckStep`, `found_versions`, `CheckHooks`, `ExtraCheck`, `HelpLine`, `Message` | [check](check.md), [hooks](hooks.md) |
| What a solver reports | `Progress`, `Metrics`, `Report`; `report_progress` and `report_metrics`, of `composeui_hpc.runner.worker` | [reports](reports.md) |
| Saving | `to_json`, `from_json` | [serialization](serialization.md) |

Every error is in `hpc` too, and all of them together in `hpc.errors`, such as
`hpc.errors.WaitingForCoresError`. Each name is imported on its first use, so
`import composeui_hpc` stays fast. A type checker knows each name and its type, and refuses a
name that `hpc` doesn't have, such as `hpc.Machin`. The modules below hold the rest, which the
guides don't need.

```{toctree}
:caption: The domain

model
serialization
cores
machines
```

```{toctree}
:caption: Runs on a machine

transport
login
keys
providers
runfolder
transfers
inputs
bookings
locks
reports
```

```{toctree}
:caption: Test connection

check
hooks
```

## An app's tests: `composeui_hpc.testing`

`fake_ssh`, `fake_slurm` and their `FakeSSH` and `FakeSlurm` aren't in `hpc`: import them from
`composeui_hpc.testing`.
[Test your app over SSH](../user-guide/testing.md) shows their use.

```{toctree}
:caption: An app's tests

testing
```

## The app layer: `composeui_hpc.app`

The app layer needs ComposeUI, which the extras `web`, `pyside6`, `tui` and `ui` install. Import
its names from `composeui_hpc.app`: `hpc` holds the runner's names only.

```{toctree}
:caption: The app layer

records
checks
jobs
views
```
