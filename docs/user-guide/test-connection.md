# Test connection

Test connection checks a machine step by step, and stops at the first failure. Each failure
comes with what to do, such as the command that installs your key. Run it when a run can't
start, or after you import a machine. Its functions are `hpc.check_machine` and
`hpc.run_check_command`.

**Your connection fails?** See [SSH failures and their help](#ssh-failures-and-their-help).

The examples of this page use `server`, a `Machine` that you describe as
[Machines and environments](machines.md) shows, and `SolverHooks`, the app's hooks of
[The app's hooks](#the-apps-hooks) below.

## Run the checks

`check_machine` gives each step's result as the step ends, so that a view shows the steps one at
a time:

```python
import composeui_hpc as hpc

for result in hpc.check_machine(server, hooks=SolverHooks()):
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

- **`CheckSucceeded`**: the step passed. Its **`found`** is what the step found: the version that
  the probe read, in the `environment` step, and the cores that the account may use, such as
  `0-5`, in the `cores` step of a machine without a core list.
- **`CheckWarning`**: the step passed, with a problem to fix. A warning doesn't stop the checks.
- **`CheckFailed`**: the step failed, and the checks stop.

They all have:

- **`step`**, a `CheckStep`.
- **`message`**, which names the machine, the environment or the check. It is a `Message`, a `str`
  that a view can translate (see [Translate the texts](#translate-the-texts)).
- **`subject`**, the environment or the app's check of the step.

A warning and a failure also have:

- **`help`**, a tuple of `HelpLine`. A line with `is_command` is a command to copy.
- **`output`**, the output of the command that failed or gave the warning, for a reader who wants
  the details. It keeps the last 4000 characters.

`check_machine` makes the transport itself, as `transport_for` does. It raises `MachinesError` for
a machine that this version can't reach, such as a WSL one. Give a transport of your own as the
second argument, such as an `hpc.LoggingTransport`. Your computer under Windows uses none: the one
that you give is ignored.

`timeout` bounds each command (60 s by default). `windows` says whether your computer runs Windows:
it chooses the help, and how the local machine is checked. By default, it is the system that runs
the app.

## The steps

The steps run in this order:

| Step | What it checks |
| --- | --- |
| `ssh_client` | The `ssh` command exists on your computer. `ssh` machines and clusters only |
| `login` | The login works, with no prompt. `ssh` machines and clusters only |
| `system` | The machine runs Linux, with the tools that runs need. Your computer under Windows needs none |
| `scheduler` | On a SLURM cluster only: SLURM's commands answer, its version is 17.11.1 or newer, and `sbatch --test-only` takes a run with the machine's options. It submits nothing. A cluster without accounting is a warning |
| `cores` | The machine's cores exist. With `hpc.ALL_CORES`, the cores that the account may use. On a SLURM cluster, the most cores that a node has |
| `workspace` | The workspace exists or can be made, can be written to, and its free space. A workspace that other accounts can open is a warning |
| `tmpdir` | The same for `tmpdir`, without the warning. Skipped on a SLURM cluster: the folder is on the compute nodes |
| `environment` | Each environment, after its setup lines: its folder, then the app's version probe. The app's checks of the environment come with it (see below) |
| `extra` | Each of the app's own checks |
| `memory_cap` | Whether a run's memory can be capped. If not, a warning. Skipped for hooks whose `caps_memory` is `False`, and on a SLURM cluster |
| `ready` | The summary: the cores, except on a SLURM cluster, and each environment with its version |

- **The tools of the `system` step** are `tar`, `taskset`, `timeout`, `setsid`, `nohup`,
  `flock`, `tail`, `pgrep`, `pkill` and `python3`.
  `tail` needs `-F` and `--pid`: GNU's and uutils' have them.
  `python3` must be 3.6 or newer: it books the cores, and runs `watch.py`, which holds the time
  limit. Machines that run a Python solver have it anyway.
- **Your computer under Windows** is checked without a transport, as its runs start. The setup
  lines, the version probe and your checks run as a run's command does: lines of `cmd.exe`, then the
  program, found on `PATH` with its `.exe`, `.bat` or `.cmd`. The `memory_cap` step warns, unless
  your hooks skip it: the memory isn't capped there yet. The `workspace` step doesn't say whether
  other accounts can open the workspace. A shell command such as `command -v solver` doesn't exist
  there: give `where solver` for this machine.
- **The cores.** The `cores` step reads `/sys/devices/system/cpu/online`. With `hpc.ALL_CORES`,
  it counts the cores that the account may use (`taskset -cp`), as the booking counts them. A
  container started with `--cpuset-cpus` allows fewer cores than are online. The result's
  `found` gives these cores, such as `0-5`.
- **A SLURM cluster.** Every step runs on the login node, which needs only `tar`, `setsid`, `flock`,
  `tail`, `pkill`, `timeout` and `python3`, beside SLURM's commands. An environment that only the
  compute nodes have fails there. When SLURM refuses the machine's options, the step shows its words
  and the cluster's partitions. When no node can take the run now, such as during a maintenance, it
  is a warning.
- **The memory cap.** A *cgroup* is a Linux group of processes that the kernel holds to a memory
  limit. With the machine's `memory_cgroup`, the step checks that a cgroup can be made there and
  a process moved into it. If not, its warning says whether `systemd-run --user` caps the runs
  instead. Without `memory_cgroup`, the step checks that
  `systemd-run --user --scope` works with the properties of a run's cap, and that the memory
  limit is set there.

When an environment's folder doesn't exist, the help shows the command that makes it on the
machine, `mkdir -p <folder>`, or `mkdir "<folder>"` on Windows. Test connection doesn't make it:
the folder is the solver's, and a mistyped path must show as one.

The `memory_cap` warning says what the machine's administrator can do:

- **With a `memory_cgroup` that doesn't work,** it says how to give the account this cgroup.
- **Without `memory_cgroup`, when `systemd-run --user` doesn't work,** it shows the command that
  fixes it on most machines: `loginctl enable-linger`.
- **Without `memory_cgroup`, when `systemd-run --user` works but sets no limit,** the machine is in
  cgroup v1, or the account doesn't get the memory controller. For cgroup v1, it shows the kernel
  parameter that turns cgroup v2 on: `systemd.unified_cgroup_hierarchy=1`.

## The app's hooks

The app gives its part of Test connection with an object of the `hpc.CheckHooks` protocol. It
has two methods and an attribute:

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
  environment's step, before the next environment. When the version probe fails, the
  environment's checks run before the step fails, and the first check that fails is the one
  shown. So a solver that isn't installed fails the check, with your help, such as the command
  that installs it. A missing environment folder still fails the `environment` step first.

Without hooks, the `environment` step checks the environments' folders and setup lines only.

The app keeps the versions that Test connection found in its machines.
`found_versions(results)` gives them by environment name, and `with_versions(machine, versions)`
returns the machine with them. `path` is the app's `machines.json`, and `local` the local
machine that the app gives, as for
`hpc.load_machines(path, local)`:

```python
results = list(hpc.check_machine(server, hooks=SolverHooks()))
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

machines = hpc.load_machines(path, local)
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
| 2 | The test couldn't start: no machine has this name, or this version can't reach it, such as a WSL one. The reason is on the error output |

- **The texts are in English.** They don't follow the app's language.
- **The output of a command that failed is shown as it is.** If a setup line or a check of yours
  prints a secret, the terminal shows it: read the text before you send it to someone.
- **The versions found aren't saved.** To save them, use `check_machine` and `found_versions`.

## Translate the texts

In a ComposeUI app, `TestConnection`, the view of `composeui_hpc.app.views` (see
[Test connection](app-views.md#test-connection)), shows the messages and the help in the app's
language. The text of a catalog can't hold a machine's name or a version, so a `Message`
remembers its template and its values:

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

Four words of SSH come back in this section:

- **A key** is a pair of files in `~/.ssh/`, such as `id_ed25519` and `id_ed25519.pub`. The
  machine lets you in when it holds the public half, `.pub`, in its `~/.ssh/authorized_keys`.
- **A passphrase** locks the private half of a key. `ssh` can't use a locked key alone.
- **The agent**, `ssh-agent`, holds your keys unlocked for the session: you type the passphrase
  once, with `ssh-add`.
- **The host key** proves the machine's identity. `ssh` keeps the keys of the machines you
  accepted in `~/.ssh/known_hosts`.

ComposeUI HPC runs `ssh` with `BatchMode=yes`: it never asks for a password or a passphrase, except
when your app calls `open_connection` or `install_key` (see [Log in with a password or a
code](#log-in-with-a-password-or-a-code)). It never accepts an unknown host key either, unless your
`~/.ssh/config` says so, such as with `StrictHostKeyChecking accept-new`. When the login fails,
ComposeUI HPC reads `ssh`'s error output and gives an `hpc.SSHErrorKind`. Test connection shows the
message and the help of each kind:

| Kind | Message | Help shown |
| --- | --- | --- |
| `login_refused` | "{machine} refused the login: it accepts none of your keys." | `ssh-keygen -t ed25519` if you have no key, then `ssh-copy-id <target>` (on Windows, the command that appends the key to `authorized_keys`), then test again |
| `login_needed` | "{machine} needs you to log in: no connection to it is open." | Log in again from the app: see [Log in with a password or a code](#log-in-with-a-password-or-a-code) |
| `key_locked` | "The key is locked by a passphrase, and no agent holds it unlocked." | `ssh-add`. On Windows, first start the "OpenSSH Authentication Agent" service |
| `key_permissions` | "ssh ignores the key: other users can read its file." | `chmod 600 <key>`. On Windows, the `icacls` command that removes the other users |
| `host_unknown` | "This computer has never connected to {machine}." | `ssh <target>` in a terminal: check the key with the administrator, and accept it |
| `host_changed` | "The host key of {machine} has changed. This can be an attack." | Ask the administrator before `ssh-keygen -R <host>` |
| `name_not_found` | "The name of {machine} wasn't found: {target}." | Check the machine's address, the network or VPN, and `~/.ssh/config` |
| `timeout` | "{machine} didn't answer." | The same |
| `refused` | "{machine} refused the connection: no SSH server answers on its port." | The same |
| `connection_lost` | "The connection to {machine} was lost." | The same |
| `unknown` | "ssh couldn't reach {machine}." | `ssh <target>` in a terminal, to see more |

When your app shows the login's buttons, `login_refused`, `login_needed` and `host_unknown` give a
warning that names the button to click, without this help. See
[the login's buttons](app-views.md#log-in-and-install-a-key-from-test-connection).

Some actions of the help are yours to do by hand:

- **`ssh-copy-id` asks for the account's password once,** to install your key. After that, the
  key logs you in.
- **To accept a host key,** `ssh <target>` prints its fingerprint. Compare it with the one that
  the machine's administrator gives you, then answer `yes`.
- **`ssh-add` needs an agent.** When it says "Could not open a connection to your authentication
  agent", start one first, in the same terminal: `eval "$(ssh-agent)"`. The app reaches the agent
  through `SSH_AUTH_SOCK`: start the app from that terminal.

Three more points:

- **A locked key looks like a refused login.** With `BatchMode=yes`, `ssh` prints
  "Permission denied (publickey)" for both. After a refused login, Test connection runs
  `ssh -v` again: when the server accepts the key and the login still fails, the kind is
  `key_locked`.
- **Two timeouts.** `ssh` gives up a connection after 15 s (`ConnectTimeout=15`): the kind is
  `timeout`, "{machine} didn't answer.". A command that runs longer than Test connection's
  `timeout`, 60 s by default, ends the test with "{machine} didn't answer within 60 s.", with
  the same help.
- **Windows' OpenSSH** writes its lines with CRLF, and translates the system's reasons into
  the console's language. The kinds are read from OpenSSH's own words, which stay in English.

## Log in with a password or a code

Some servers and clusters take no key alone: they ask for a password, a one-time code, or both. In a
ComposeUI app, the view `TestConnection` has the buttons for it: see [Log in and install a key from
Test connection](app-views.md#log-in-and-install-a-key-from-test-connection). Elsewhere, call
`open_connection` when the user asks to log in, such as with a button. It gives your function each
question of `ssh`, and keeps the connection open for the commands that follow:

<!-- not run -->
```python
import getpass

import composeui_hpc as hpc


def ask(question: hpc.LoginQuestion) -> str:
    if question.is_host_key:
        print(question.text)  # with the fingerprint of a machine never seen before
        return input("yes or no: ")
    return getpass.getpass(question.text + " ")


hpc.open_connection(server, ask)
```

- **Before the first login, such a machine shows as `login_refused`:** `ssh` can't tell it from a
  machine that lacks your key. Offer the login for this kind too, and for `login_needed`. Behind a
  gateway that asks, the kind is `unknown`: `ssh` hides the gateway's answer.
- **The function returns the answer, or `None` to give up:** `open_connection` then returns `False`.
  It returns `True` once the connection is open. After a wrong answer, `ssh` asks again, three times
  by default for each way to log in. The machine can stop it sooner. `open_connection` then raises
  `ConnectionFailedError`.
- **Hide every answer but the one about the host key.** ComposeUI HPC keeps no answer: it gives it
  to `ssh`, and writes it in no file and no log.
- **It blocks while the user types.** In a ComposeUI app, call it in a job. The user has all their
  time. `ssh` stops waiting for a machine that doesn't answer, such as after 15 s for the
  connection: this raises `ConnectionFailedError`. After `timeout`, 120 s by default without a
  question, `CommandTimeoutError` ends the login in every case.
- **The connection stays open when the app closes,** and ends after 8 hours without use. Each
  command counts as a use, such as the checks of the runs. A restart of your computer ends it too. A
  sleep or a lost network can end it.
- **Once you had to type a password or a code, a command without the connection fails with
  `login_needed`.** It never tries to log in by itself: many refused logins can make a machine block
  your address. The runs on the machine go on. Log in again to follow them.
- **Once a key is enough,** such as after `ssh-add`, run Test connection: it tries the key alone,
  and the commands log in by themselves again. So does an `open_connection` that asks nothing.
- **A gateway can ask too.** With a `ProxyJump` in your `~/.ssh/config`, the questions of the
  gateway come first, then those of the machine.
- **`hpc.close_connection(server)` closes it.** A command or a transfer that uses it fails.

### Install your key, and type the password once

A machine that takes a key needs the password only once. Call `install_key` with the same function:

<!-- not run -->
```python
hpc.install_key(server, ask)
```

- **It returns `True` once the key alone logs in:** the commands then need no person, also after a
  restart. When the key does already, nothing is asked or changed. It returns `False` when your
  function gives up.
- **It installs the key that your `ssh` uses:** the first one without a passphrase, or a key of your
  agent. It follows your `~/.ssh/config`, such as `IdentityAgent` and `IdentitiesOnly`. It adds the
  public half to `~/.ssh/authorized_keys` on the machine, as `ssh-copy-id` does.
- **Without a key, it makes one, after the login:** `~/.ssh/id_ed25519`, or the file that your
  `IdentityFile` names. It never changes a key that exists. The new key has no passphrase: whoever
  can read this file can log in to the machine. To choose a passphrase, make the key yourself with
  `ssh-keygen`, and unlock it with `ssh-add`.
- **A key with a passphrase, that no agent holds, raises `ConnectionFailedError`** with the kind
  `key_locked`, before the user types a password. Unlock it with `ssh-add`, then call `install_key`
  again.
- **A key that other users can read raises it** with the kind `key_permissions`. Close the file with
  `chmod 600 <key>`.
- **When it can't make or install the key, it raises `MachinesError`** with the reason, such as a
  full disk on the machine. When no key can be made where `ssh` looks for one, such as beside a
  `.pub` file without its private half, it raises before the user types a password.
- **When your `~/.ssh/config` turns keys off for the machine, it raises `MachinesError`** before the
  user types a password. `PubkeyAuthentication no` does so, and a `PreferredAuthentications` without
  `publickey`.
- **A machine that also wants a code raises `ConnectionFailedError`** with the kind `login_needed`:
  the key is installed, but doesn't replace the person. The connection stays open. A gateway that
  asks gives the same error: install the key on the gateway too, as a machine of its own.
- **A machine that takes your Kerberos ticket, but no key, raises `MachinesError`:** the commands go
  on with the ticket.
- **A machine can refuse a key that is installed,** with the same error: on the machine, only the
  account must be able to write in its home and in `~/.ssh`.
- **On Windows, it raises `MachinesError`.** Use the command that Test connection shows.

### Limits of the login

Know these limits before you offer it:

- **On Windows, `open_connection` raises `MachinesError`:** its `ssh` can't keep a connection open.
  Install a key instead, with the command that Test connection shows.
- **While the connection is open, any program of your account can use it** without a password.
- **In a web app, the connection is the server's:** every user of the app would use it. Offer it in
  an app that runs on its user's computer.
- **Use the same address for a machine in all your apps.** Each address, such as an alias of
  `~/.ssh/config`, is noted apart: with another one, the commands still try to log in by themselves.
- **A security key that waits for a touch** only blinks: `open_connection` doesn't tell the app.
  Real security keys are not tested.
- **Some clusters forbid shared or long connections.** Ask the cluster's administrator. A machine
  also limits the commands at once on a connection, often to 10, such as followed logs: one more
  fails, with "Session open refused by peer".
