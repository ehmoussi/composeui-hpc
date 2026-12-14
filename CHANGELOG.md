# Changelog

The changes of each version of ComposeUI HPC that its users see. The API can change in any
release until version 1.0.

## Unreleased

### The first features

Runs on a Linux server over SSH and on your computer, detached, found again after the app closes.

#### The runner layer

- **Machines and environments** in `machines.json`, with the local machine that the app gives
  and the user's changes to it: workspace, cores and environments. Export and import of a
  machine without its personal settings: user name, workspace and cores.
- **Transports:** the system's OpenSSH as a process, and the local machine. Each `ssh` error is
  classified, with its help.
- **Test connection** checks a machine step by step, with the app's version probe and checks,
  and tells what to fix.
- **Runs on a plain machine:** a run folder with `run.sh`, detached with `setsid`, pinned to its
  cores, with caps on time and memory. States, a live log, cancel, retry with other resources.
- **Core bookings** under `flock`, shared by the apps of one account: two runs never get the
  same cores, and a run waits for its cores.
- **Sending and retrieving:** the inputs and the app's files, the results with safe unpacking,
  the sizes to decide on, and an input's path on the machine.
- **Stored runs:** the runs of a machine are listed, removed, or taken over by another
  computer.

#### The app layer, on ComposeUI

- **Run records and jobs:** start, follow, find again after Open, cancel, retry and retrieve.
- **Views:** the run table with the log and the files, a run's details and Retry, the Machines
  screen with Test connection, the choice of a machine and its resources, the preview of a
  request, and the confirmation of a big send or retrieval with the choice of its files.
- **The reference app,** `examples/app.py`, runs a fake solver through all of it.

#### Limits

- Runs on your computer need Linux. On Windows, run on a Linux machine over SSH.
- Retrieving needs a Python that unpacks safely: 3.9.17, 3.10.12, 3.11.4, 3.12 or newer.
- The memory cap needs `systemd-run --user` on the machine.
- The `ui` extra installs ComposeUI from its `main` branch: a later install
  can get another ComposeUI.
- The views' behavior is tested without a backend. Each of ComposeUI's backends, Qt, Textual
  and web, has a test that draws the reference app; it runs only with that backend installed,
  and the CI installs none.
- WSL, SLURM and the `composeui-hpc` command are planned, not built.
