# Stored runs

A run's folder stays on the machine after the run ends, until it is removed. This page shows
how to list the run folders of a machine, and how to take over a run that another computer
started, to retrieve it on yours, then remove its run folder.

To follow the runs that your app started, keep their `RunRef`s: [Start a run](runs.md#start-a-run)
says how. This page is for the runs that you have no record of, such as those of another computer.
A ComposeUI app finds its own runs again after Open: see
[Find the runs again after Open](app.md#find-the-runs-again-after-open).

The examples use `hpc`, `server` and `provider`, as
[Reach the machine](runs.md#reach-the-machine) makes them.

**One computer holds each run:** the one that started it, at first. Its name is in the run
folder's `holder` file. Only the computer that holds a run retrieves it, cancels it or removes
it: see [Take a run over](#take-a-run-over). Two apps of one computer can also be told apart, with
the `app` setting. The provider names your computer with its
`computer` setting, your computer's host name by default:
`hpc.PlainProvider(server, transport, computer="desktop")`.

## List the runs of a machine

`stored_runs` lists the run folders of the machine's workspace, with their states. It returns
a `StoredRuns`: the runs it can read in `runs`, and the folders it can't read in `unreadable`.
Each list is sorted by name. When the workspace can't be listed, it raises `ProviderError`.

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
| `other_app` | Whether another app on your computer took the run over: this one can only take it over again |
| `state` | The run's `RunState`, as `states()` reads it, with its execution state, or `None` |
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
  read, and the inputs that the machine keeps.
- **`kept_inputs` is the part of `total` that these inputs take.** To free it, see
  [Remove the inputs of a study](transfers.md#remove-the-inputs-of-a-study).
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
read. It leaves out the hidden folders, whose name starts with `.`, and the links. The folders
that it can't read are in `unreadable`, as `UnreadableFolder`s: their `ref`, `holder`,
`retrieved`, and their `problem`, which says why. Their state isn't read.

| `problem` | Meaning |
| --- | --- |
| `NewerFormatError` | A newer version of ComposeUI HPC started the run. Update the app to follow it |
| `UnreadableError` | The folder has no `request.json`, or it isn't valid: its creation was cut, or ComposeUI HPC didn't make it |

ComposeUI HPC leaves these folders alone. Nothing proves that it made a folder without a valid
`request.json`, so it never removes one. Look at the folder, and remove it yourself if you
don't need it.

## Take a run over

To retrieve on your desktop a run that your laptop started, take it over from the desktop. Each
computer names itself with the provider's `computer` setting, as in
[the start of this page](#stored-runs):

```python
from pathlib import Path

desktop = hpc.PlainProvider(server, hpc.transport_for(server), computer="desktop")
run = next(run for run in desktop.stored_runs().runs if run.holder == "laptop")
attempt = desktop.take_over(run.ref)  # the desktop holds the run now
state = desktop.wait(run.ref)
files = hpc.list_results(desktop.transport, run.ref.folder, timeout=30)
destination = Path("/home/user/studies/plate/results") / run.ref.folder.name
destination.mkdir(parents=True, exist_ok=True)
desktop.retrieve(run.ref, files, destination)
```

`take_over` returns the run's attempt, read from its `request.json`: record it, as for a run that
you started. Taking over a run that your computer holds keeps its holder.

- **Any computer still follows the run.** `states`, `wait` and `follow_log` don't depend on the
  holder. `observe` reads the holder with the state.
- **The computer that held the run sees its cancel and its retrieval refused.** The laptop's
  `cancel` and `retrieve` raise `RunTakenOverError`, with `holder == "desktop"`. The run goes
  on, and nothing is written. It isn't a failed transfer: in a ComposeUI app, the run's transfer
  state is `taken_over`. To cancel or retrieve the run on the laptop, take it over again.
- **Two apps on one computer can be told apart.** Give each one's provider a name,
  `hpc.PlainProvider(server, transport, app="plates")`. A run that an app takes over is then its
  own: the providers of your computer with another `app` get `RunTakenOverError`, with `other_app`
  true. A provider without `app` acts for the whole computer. `RunChecks` names a ComposeUI app by
  itself.
- **A run can be taken over during its send.** The laptop can sleep before it hears that its run is
  sent. Its send then fails, but it doesn't remove a run that the desktop holds. In a ComposeUI app,
  the run's transfer state on the laptop is `taken_over`. Take the run over to follow it there.
- **Don't launch a run taken over before all its inputs are sent.** It stays `submitting` when the
  laptop's send fails, and `launch` doesn't check its inputs. A ComposeUI app never launches it.
  Cancel it, then remove it.
- **A run canceled or removed on the desktop isn't sent again.** When the laptop sleeps between two
  tries of its send, the next try is refused with `RunFolderError`. Once the run is removed, the
  machine remembers it in a hidden file of the workspace, `.never-sent-<run folder's name>`.
  The next removal that leaves such a file deletes those older than 30 days. `RunJobs` stops trying
  a send after a day, and a `send` that sleeps for longer makes no folder. With the runner layer
  alone, never send again an attempt that you first sent more than 30 days ago: make a new one.
- **The last takeover holds the run.** When two computers take a run over, the second one
  holds it. The other one finds it out at its next `observe`, cancel or retrieval.

### One action at a time

A takeover, a retrieval, a copy and a removal run under the run folder's lock, with `flock`. A
retrieval holds the lock for the whole of its transfer, so no other computer takes the run over,
retrieves it or removes it meanwhile.

- **The lock waits for the provider's `timeout`,** 30 s by default. When another app holds it
  longer, such as during a long retrieval, the action raises `RunBusyError` and changes nothing.
  Try again once the other action has ended.
- **A dropped connection frees the lock.** The processes on the machine that held it end with
  the connection. Nothing is retrieved, `holder` names one computer, whole, and a new try
  starts from the start.

| Error | Meaning |
| --- | --- |
| `RunTakenOverError` | Another computer holds the run, named in its `holder`, or another app on your computer took it over (`other_app`) |
| `RunBusyError` | Another app retrieves the run, copies it, takes it over or removes it now |
| `RemoteCopyGoneError` | The run folder no longer exists, perhaps retrieved from another computer. Another app may remove it while the action starts: the error is the same |
| `NewerFormatError` | A newer version started the run: `take_over` leaves it alone |
| `UnreadableError` | The folder's `request.json` is missing or damaged: `take_over` leaves it alone |

## Remove a run

`remove` removes the run folder from the machine, once you have retrieved what you need:

```python
desktop.remove(run.ref)
```

- **Only the computer that holds the run removes it.** On another computer, or in another app of
  that computer when an app took the run over, `remove` raises `RunTakenOverError`. Take the run
  over first.
- **A run that goes on is kept.** `remove` raises `ProviderError`: cancel the run first.
- **A run that another app retrieves is kept too.** `remove` waits for the run folder's lock,
  then raises `RunBusyError`: try again once the retrieval has ended.
- **A folder that ComposeUI HPC can't prove it made is kept.** Without `request.json`, or with
  one of another format, `remove` raises `UnreadableError`.
- **The run's cgroup goes too,** if the run was capped in the machine's `memory_cgroup` and its
  `run.sh` couldn't remove it.
- **A folder gone already stays so**, without an error. This is also true when another app
  removes it while `remove` starts.
- **A run canceled before its start, or waiting for its cores, is removed at once.** Its
  `run.sh`, if it starts later, finds the folder gone and starts nothing. This attempt can't be sent
  again: make a new one.

On the computer that held the run before, `states` then gives the run `unknown`, with the reason
"The remote copy no longer exists (perhaps retrieved from another computer)." It is no failure:
the other computer retrieved the run.
