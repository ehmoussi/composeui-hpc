# Test connection

Test connection checks a machine step by step, and stops at the first failure. Each failure
comes with what to do, such as the command that installs your key. Run it when a run
can't start, or after you import a machine. It is in
`composeui_hpc.runner.check`.

## Run the checks

`check_machine` gives each step's result as the step ends, so that a view shows the steps one at
a time:

```python
import composeui_hpc as hpc

transport = hpc.transport_for(server)
for result in hpc.check_machine(server, transport, hooks=SolverHooks()):
    print(type(result).__name__, result.message)
    if not isinstance(result, hpc.CheckSucceeded):
        for line in result.help:
            print("  $" if line.is_command else " ", line.text)
```

A machine that is ready gives, for example:

```text
CheckSucceeded The ssh command is installed.
CheckSucceeded Logged in to server.
CheckSucceeded server runs Linux, with the tools it needs.
CheckSucceeded The cores 0-15 exist on server.
CheckSucceeded The workspace /scratch/user/my-app can be written to, 812.4 GB free.
CheckSucceeded The tmpdir /tmp can be written to, 41.0 GB free.
CheckSucceeded The environment stable is ready, version fake solver 1.0.
CheckSucceeded The check solver passed.
CheckSucceeded Memory can be capped.
CheckSucceeded ready: 16 cores, stable — fake solver 1.0
```

A `CheckResult` is one of three classes, one for each outcome of a step:

- **`CheckSucceeded`**: the step passed. Its **`found`** is the version that the probe read, in
  the `environment` step.
- **`CheckWarning`**: the step passed, with a problem to fix. A warning doesn't stop the checks.
- **`CheckFailed`**: the step failed, and the checks stop.

They all have:

- **`step`**, a `CheckStep`.
- **`message`**, which names the machine, the environment or the check. It is a `Message`, a `str`
  that a view can translate (see [Translate the texts](#translate-the-texts)).
- **`subject`**, the environment or the app's check of the step.

A warning and a failure also have:

- **`help`**, a tuple of `HelpLine`. A line with `is_command` is a command to copy.
- **`output`**, the output of the command that failed, for a reader who wants the details.

`timeout` bounds each command (60 s by default). `windows` chooses the help for your computer's
system, and fails the local machine at its `system` step: runs on your computer need Linux. By
default, it is the system that runs the app.

## The steps

The steps run in this order:

| Step | What it checks |
| --- | --- |
| `ssh_client` | The `ssh` command exists on your computer. `ssh` machines only |
| `login` | The login works, with no prompt. `ssh` machines only |
| `system` | The machine runs Linux, and has the tools of `TOOLS`. On Windows, `check_machine` fails the local machine here, before any command: runs on your computer need Linux. An app that reaches it through `transport_for` gets `MachinesError` instead, and the test doesn't start. The tools: `tar`, `taskset`, `timeout`, `setsid`, `nohup`, `flock`, `tail`, `pgrep`, `pkill`, `python3`. `tail` needs `-F` and `--pid`, `timeout` needs `--kill-after`: GNU's and uutils' have them |
| `cores` | The machine's cores exist (`/sys/devices/system/cpu/online`). With `hpc.ALL_CORES`, the count of the cores that the account may use (`taskset -cp`), as the booking counts them: a container started with `--cpuset-cpus` allows fewer cores than are online. The result's `found` gives these cores, such as `0-5` |
| `workspace` | The workspace exists or can be made, can be written to, and its free space. A workspace that other accounts can open is a warning |
| `tmpdir` | The same for `tmpdir` |
| `environment` | Each environment, after its setup lines: its folder, then the app's version probe. The app's checks of the environment come with it (see below) |
| `extra` | Each of the app's own checks |
| `memory_cap` | Whether `systemd-run --user --scope` works, with the properties of a run's cap. If not, a warning: memory is not capped on this machine. With the machine's `memory_cgroup`, whether a cgroup can be made there and a process moved into it, in place of `systemd-run`. If not, a warning that says whether `systemd-run --user` caps the runs instead. Skipped for hooks whose `caps_memory` is `False` |
| `ready` | The summary: the cores, and each environment with its version |

The `system` step needs `python3` for the core bookings. Machines that run a Python solver have
it anyway.

When an environment's folder doesn't exist, the help shows the command that makes it on the
machine, `mkdir -p <folder>`. Test connection doesn't make it: the folder is the solver's, and a
mistyped path must show as one.

The `memory_cap` warning shows the command that fixes it on most machines:
`loginctl enable-linger`, which the machine's administrator runs.

## The app's hooks

The app gives its part of Test connection with an object of the `CheckHooks` protocol, from
`composeui_hpc.runner.hooks`. It has two methods and an attribute:

```python
from __future__ import annotations

from collections.abc import Sequence
from typing import Optional

import composeui_hpc as hpc


class SolverHooks:
    """The fake solver's part of Test connection."""

    caps_memory = True  # the runs can give a memory limit

    def version_probe(self, environment: hpc.Environment) -> Optional[hpc.Command]:
        # the solver is installed in the environment's bin folder
        return hpc.Command("solver", ("--version",))

    def extra_checks(self, machine: hpc.Machine) -> Sequence[hpc.ExtraCheck]:
        return [
            hpc.ExtraCheck(
                name="solver",
                command=hpc.Command("sh", ("-c", "command -v solver")),
                environment="stable",
                help=(hpc.HelpLine("Install the solver in the environment's bin folder."),),
            )
        ]
```

- **`version_probe`** returns the command that prints the solver's version in an environment,
  or `None`. It runs after the environment's setup lines, with the environment's `bin` first on
  `PATH`. Its output, stripped, is the version. A probe that writes nothing fails the step.
- **`extra_checks`** returns the app's own checks of a machine. An `ExtraCheck` passes when its
  command exits with 0. `help` is shown when it fails.
- **`caps_memory`** says whether the app's runs can ask for a memory cap
  (`Resources.memory_mb`). With `False`, Test connection skips the `memory_cap` step: an app that
  never caps memory gets no warning about it.
- **A check with `environment` runs in that environment, and with it.** It runs after the
  environment's step, before the next environment. When the version probe fails, the check runs
  first: a solver that isn't installed fails the check, with your help, such as the command
  that installs it. A missing environment folder still fails the `environment` step first.

Without hooks, the `environment` step checks the environments' folders and setup lines only.

The app keeps the versions that Test connection found in its machines.
`found_versions(results)` gives them by environment name, and `with_versions(machine, versions)`
returns the machine with them:

```python
results = list(hpc.check_machine(server, transport, hooks=SolverHooks()))
versions = hpc.found_versions(results)  # {"stable": "fake solver 1.0"}


def change(machines):
    return [hpc.with_versions(m, versions) if m.name == server.name else m for m in machines]


hpc.update_machines(path, local, change)
```

A study saves the version with its choice. Of the local machine, `machines.json` keeps the
versions of the user's environments, own or edited. It also keeps a version read for an
environment that the app gives without one, while that environment's folder and setup lines stay
the same. A version that the app gives wins.

## Test a machine from a terminal

`run_check_command` runs Test connection without a window, such as for an administrator or on a
computer without a display. Call it from the command line of your app, with your machines and your
hooks:

```python
import sys

sys.exit(hpc.run_check_command(machines, "server", SolverHooks()))
```

It prints each step as it ends, with the help and the output of a problem. A line that starts with
`$` is a command to copy. Here the solver is missing from the environment `stable`: its version
probe fails, so the check `solver` runs and fails with its help:

```text
ok       The ssh command is installed.
ok       Logged in to server.
ok       server runs Linux, with the tools it needs.
ok       The cores 0-15 exist on server.
warning  Other accounts can open the workspace /scratch/user/my-app (mode 755), 812.4 GB free. The run folders stay private, but their names can be read.
         Make the workspace private:
         $ chmod 700 /scratch/user/my-app
ok       The tmpdir /tmp can be written to, 41.0 GB free.
FAILED   The check solver failed on server.
         Install the solver in the environment's bin folder.
```

It returns the exit code of the command, for a script:

| Code | Meaning |
| --- | --- |
| 0 | The machine is ready, with warnings or not |
| 1 | A step failed |
| 2 | The test couldn't start: no machine has this name, or this version can't reach it. The reason is on the error output |

- **The texts are in English.** They don't follow the app's language.
- **The output of a command that failed is shown as it is.** If a setup line or a check of yours
  prints a secret, the terminal shows it: read the text before you send it to someone.
- **The versions found aren't saved.** To save them, use `check_machine` and `found_versions`.

## Translate the texts

`TestConnection` shows the messages and the help in the app's language. The text of a catalog
can't hold a machine's name or a version, so a `Message` remembers its template and its values:

```python
message = hpc.Message("The check {name} passed.", name="solver")
print(message)  # The check solver passed.
print(message.template)  # The check {name} passed.
```

Put the templates in your app's catalogs, such as `fr.json`:

```json
{
  "The check {name} passed.": "La vérification {name} a réussi."
}
```

- **Give the texts of your own checks in the same way.** A name or a help line with values is a
  `Message`: `hpc.HelpLine(hpc.Message("No solver in {folder}.", folder=folder))`. A text without
  values can stay a plain `str`. An f-string can't be translated: its values are already in it.
- **A value that is a `Message` is translated too.** Other values stay as they are.
- **A command of the help is never translated,** nor is the `output` of a command.

## SSH failures and their help

`ssh` runs with `BatchMode=yes`: it never asks for a password or a passphrase, and never accepts
a host key for the user. When the login fails, `classify_ssh_error` reads `ssh`'s error output
and gives an `SSHErrorKind`. Test connection shows the help of each kind:

| Kind | Message | Help shown |
| --- | --- | --- |
| `login_refused` | The machine accepts none of your keys | `ssh-keygen -t ed25519`, then `ssh-copy-id <target>` (on Windows, the command that appends the key to `authorized_keys`), then test again |
| `key_locked` | The key is locked by a passphrase, and no agent holds it unlocked | `ssh-add`. On Windows, first start the "OpenSSH Authentication Agent" service |
| `key_permissions` | `ssh` ignores the key: other users can read its file | `chmod 600 <key>`. On Windows, the `icacls` command that removes the other users |
| `host_unknown` | The host key is unknown | `ssh <target>` in a terminal: check the key with the administrator, and accept it |
| `host_changed` | The host key has changed. This can be an attack | Ask the administrator before `ssh-keygen -R <host>` |
| `name_not_found`, `timeout`, `refused`, `connection_lost` | The machine is out of reach | Check the machine's address, the network or VPN, and `~/.ssh/config` |
| `unknown` | `ssh` couldn't reach the machine | `ssh <target>` in a terminal, to see more |

- **A locked key looks like a refused login.** With `BatchMode=yes`, `ssh` prints
  "Permission denied (publickey)" for both. After a refused login, Test connection runs
  `ssh -v` again: when the server accepts the key and the login still fails, the kind is
  `key_locked`.
- **Windows' OpenSSH** writes its lines with CRLF, and translates the system's reasons into
  the console's language. The kinds are read from OpenSSH's own words, which stay in English.
