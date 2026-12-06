# Stored runs

A run's folder stays on the machine after the run ends, until it is removed. This page shows
how to list the run folders of a machine, also the runs that another computer started.

## List the runs of a machine

`stored_runs` lists the run folders of the machine's workspace, sorted by name, with their
states:

```python
import composeui_hpc as hpc

for run in provider.stored_runs():
    if run.problem is not None:
        print(run.ref.folder, "can't be read:", run.problem)
        continue
    state = run.state.execution.value if run.state is not None else "?"
    print(run.ref.folder.name, state, "started by", run.computer, "held by", run.holder)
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
| `problem` | Why the folder can't be read, or `None` |

`stored_runs` reads the folders in two commands, whatever their number. A workspace that
doesn't exist yet, before the first run, holds no runs.

## Folders that can't be read

`stored_runs` lists every folder of the workspace, also those it can't read. Their `attempt`
and `state` are `None`, and their `problem` says why:

| `problem` | Meaning |
| --- | --- |
| `NewerFormatError` | A newer version of ComposeUI HPC started the run. Update the app to follow it |
| `UnreadableError` | The folder has no `request.json`, or a file of it isn't valid: its creation was cut, or ComposeUI HPC didn't make it |

ComposeUI HPC leaves these folders alone. Nothing proves that it made a folder without a valid
`request.json`, so it never removes one. Look at the folder, and remove it yourself if you
don't need it.
