# Stored runs

A run's folder stays on the machine after the run ends, until it is removed. This page shows
how to list the run folders of a machine, and how to take over a run that another computer
started, to retrieve it on yours, then remove its remote copy.

## List the runs of a machine

`stored_runs` lists the run folders of the machine's workspace, with their states. It returns
a `StoredRuns`: the runs it can read in `runs`, and the folders it can't read in `unreadable`.
Each list is sorted by name.

```python
stored = provider.stored_runs()
for run in stored.runs:
    state = run.state.execution.value if run.state is not None else "?"
    print(run.ref.folder.name, state, "started by", run.computer, "held by", run.holder)
for folder in stored.unreadable:
    print(folder.ref.folder, "can't be read:", folder.problem)
```

Each `StoredRun` holds:

| Field | What it is |
| --- | --- |
| `ref` | The run's `RunRef`: its machine and its folder |
| `attempt` | The attempt, read from `request.json`: the run ID and the request |
| `computer` | The computer that started the run |
| `holder` | The computer that holds the run now |
| `state` | The run's execution state, as `states()` reads it, or `None` |
| `retrieved` | Each retrieval of the results: its `computer`, its `retrieved_at` time, its `files` |
| `problem` | Why the `retrieved` file can't be read, or `None`. The run is still listed with its state |

`stored_runs` reads the folders in two commands, whatever their number. A workspace that
doesn't exist yet, before the first run, holds no runs.

## Read the sizes

`stored_sizes` reads the disk space that the workspace uses, and that of each of its folders, in
bytes:

```python
sizes = provider.stored_sizes()
print("in all:", sizes.total)
for folder in sorted(sizes.folders, key=lambda folder: folder.size, reverse=True):
    print(folder.ref.folder.name, folder.size)
```

- **`total` counts all that the workspace holds**, also the folders that `stored_runs` can't
  read.
- **`complete` is `False` when a part can't be read.** `total` is then a minimum, and `folders`
  leaves out each folder that wasn't read whole.
- **It can be slow.** The machine reads the size of every file. Call it apart from
  `stored_runs`, which stays fast. It has a timeout of its own, longer than the provider's: 5
  minutes by default. Past it, it raises `CommandTimeoutError`. Set another one with
  `stored_sizes(timeout=900)`.

The Machines screen shows the sizes once the runs show. Above the machine's `workspace_warn_gb`,
it warns that the workspace is large. It removes nothing by itself. When the sizes can't be
read, it says why, and the runs stay usable.

## Folders that can't be read

`stored_runs` lists every folder of the workspace, also those whose `request.json` it can't
read. These are in `unreadable`, as `UnreadableFolder`s: their `ref`, `holder`, `retrieved`, and
their `problem`, which says why. Their state isn't read.

| `problem` | Meaning |
| --- | --- |
| `NewerFormatError` | A newer version of ComposeUI HPC started the run. Update the app to follow it |
| `UnreadableError` | The folder has no `request.json`, or it isn't valid: its creation was cut, or ComposeUI HPC didn't make it |

ComposeUI HPC leaves these folders alone. Nothing proves that it made a folder without a valid
`request.json`, so it never removes one. Look at the folder, and remove it yourself if you
don't need it.

## Take a run over

One computer holds each run: the one that started it, at first. Only the computer that holds a run
retrieves it, cancels it or removes it. To retrieve on your desktop a run that your laptop
started, take it over from the desktop:

```python
from pathlib import Path

import composeui_hpc as hpc

desktop = hpc.PlainProvider(server, hpc.transport_for(server), computer="desktop")
run = next(run for run in desktop.stored_runs().runs if run.holder == "laptop")
attempt = desktop.take_over(run.ref)  # the desktop holds the run now
state = desktop.wait(run.ref)
files = hpc.list_results(desktop.transport, run.ref.folder, timeout=30)
desktop.retrieve(run.ref, files, Path("/home/user/studies/plate"))
```

`take_over` returns the run's attempt, read from its `request.json`: record it, as for a run
that you started. Taking over a run that your computer holds changes nothing.

- **Any computer still follows the run.** `states`, `wait` and `follow_log` don't depend on the
  holder. `observe` reads the holder with the state.
- **The computer that held the run sees its cancel and its retrieval refused.** The laptop's
  `cancel` and `retrieve` raise `RunTakenOverError`, with `holder == "desktop"`. The run goes on,
  and nothing is written. It isn't a failed transfer: its transfer state is `taken_over`. To cancel
  or retrieve the run on the laptop, take it over again.
- **The last takeover holds the run.** When two computers take a run over, the second one
  holds it. The other one finds it out at its next `observe`, cancel or retrieval.

### One action at a time

A takeover and a retrieval run under the run folder's lock, with `flock`. A retrieval holds the
lock for the whole of its transfer, so no other computer takes the run over, or retrieves it,
meanwhile.

- **The lock waits for `timeout`.** When another app holds it longer, such as during a long
  retrieval, the action raises `RunBusyError` and changes nothing. Try again once the other
  action has ended.
- **A dropped connection frees the lock.** The processes on the machine that held it end with
  the connection. Nothing is retrieved, `holder` names one computer, whole, and a new try
  starts from the start.

| Error | Meaning |
| --- | --- |
| `RunTakenOverError` | Another computer holds the run, named in its `holder` |
| `RunBusyError` | Another app retrieves the run, or takes it over, now |
| `RemoteCopyGoneError` | The run folder no longer exists, perhaps retrieved from another computer. Another app may remove it while the action starts: the error is the same |
| `NewerFormatError` | A newer version started the run: `take_over` leaves it alone |
| `UnreadableError` | The folder's `request.json` is missing or damaged: `take_over` leaves it alone |

## Remove a run

`remove` removes the run folder from the machine, once you have retrieved what you need:

```python
desktop.remove(run.ref)
```

- **Only the computer that holds the run removes it.** On another computer, `remove` raises
  `RunTakenOverError`. Take the run over first.
- **A run that goes on is kept.** `remove` raises `ProviderError`: cancel the run first.
- **A folder that ComposeUI HPC can't prove it made is kept.** Without `request.json`, or with
  one of another format, `remove` raises `UnreadableError`.
- **The run's cgroup goes too,** if the run was capped in the machine's `memory_cgroup` and its
  `run.sh` couldn't remove it.
- **A folder gone already stays so**, without an error. This is also true when another app
  removes it while `remove` starts.
- **A run canceled before its start is removed at once.** Its `run.sh`, if it starts later,
  finds the folder gone and starts nothing.

On the computer that held the run before, `states` then gives the run `unknown`, with the reason
"The remote copy no longer exists (perhaps retrieved from another computer)." It is no failure:
the other computer retrieved the run.
