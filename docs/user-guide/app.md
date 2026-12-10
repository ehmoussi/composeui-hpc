# In a ComposeUI app

In a [ComposeUI](https://github.com/ehmoussi/composeui) app, the app layer, `composeui_hpc.app`,
does the work of [Run and follow](runs.md) for you. It records each run, then starts it, follows
it and finds it again after Open, in ComposeUI jobs. Install it with the `ui` extra:

```bash
pip install ".[ui]"
```

The views (the run table, the log, the Machines screen) are not built yet. Until then, show the
records with ComposeUI's own views.

## Record the runs

`RunRecords` is a ComposeUI `SqliteDatabase`. Declare it in your model as a `shared` database, in
a file of its own, and choose the file, as you do for `machines.json`:

```python
from composeui.core.sqlitemodel import DatabaseModel, per_session, shared

from composeui_hpc.app import RunRecords


class Model(DatabaseModel):
    runs = shared(RunRecords, location=lambda: app_folder() / "runs.sqlite")
    study = per_session(Study)  # your study's data, with the IDs of its runs
```

- **A run is recorded before anything is sent.** A crash never lets the app start the same run
  twice. The study holds only the IDs of its runs.
- **`model.runs.records.get(run_id)`** returns a `RunRecord`: the run, its last attempt, and its
  states kept apart. `execution` is `None` until the machine was read once. `transfer` and
  `transfer_reason` say where the inputs are, and why a send failed. `connection` says whether
  the app reaches the machine.
- **The run folder on the machine stays the authority.** The record is an index of it.

## Start and follow

Build one `RunJobs` per main view, on the main thread, once the main view is built:

```python
from composeui_hpc import load_machines
from composeui_hpc.app import RunJobs

jobs = RunJobs(
    main_view,
    model.runs.records,
    machines=lambda: load_machines(machines_path, local),
    add_to_study=model.study.runs.add,  # your study's table: called in a job's thread
)

jobs.run(request, inputs)  # on Run: returns False while another start goes on
jobs.starting.failed.connect(show_error)  # the machine didn't answer, the send failed...
```

`jobs.run` starts the `jobs.starting` task, a ComposeUI `Task`: a second click does nothing. In
the job's thread, the task does these steps:

1. It checks the request, then runs `true` on the machine. A machine that doesn't answer
   refuses the run: nothing is recorded.
2. It records the run, then calls `add_to_study` with its ID. `add_to_study` writes to a
   ComposeUI database, never to a view.
3. It sends the inputs. A dropped connection sends again from the start, up to 3 times, with a
   growing wait. Before each try, it removes the folder that a drop left. Any other error, such
   as too little free space, fails the run at once. A failed send removes the run folder, if the
   machine still answers.
4. It launches the run. A run whose cores aren't free is `waiting_for_cores`. A launch that
   fails leaves the run sent, not failed.

`jobs.starting.progress_reported` gives the bytes sent so far. `jobs.starting.finished` gives the
run's ID.

Then one checking task per machine, in `jobs.checks`, reads the states of the machine's runs
every 30 s (`every=`), in one command. It writes only the states that changed. It launches the
runs that wait for cores, in their order, once cores are free. A waiting run that can't start
for another reason, such as cores taken out of the machine, holds no other back: the read fails
with its error after the others. The task stops once none of the machine's runs goes on, and
this app sends none to the machine.

**A dropped connection changes the connection state only.** The runs show `lost`, with their
last execution state. The task's next read comes later after each failure, and a read that works
sets them `connected` again.

## Find the runs again after Open

Connect `follow` to the main view's `loaded` signal, with the study's run IDs:

```python
main_view.loaded.connect(lambda: jobs.follow(model.study.runs.ids()))
```

- **The runs that go on are checked again**, each machine's in one task. Waiting runs come back
  in their order, and start when their cores are free. Nothing starts while the app is closed.
- **A run whose send the app's stop cut** is `failed`, with the reason "The app stopped while it
  sent the run.", and its folder is removed from the machine. When the machine doesn't answer,
  the run stays as it is, for the next Open.
- **A run sent, whose launch the app's stop cut,** gets the execution state `unknown`. The
  checking task reads its folder, and launches it when its cores are free.
- **A run that this app still sends** is left alone, and its machine is checked: Open drops the
  start's outcome, so the checking task starts here.

Closing the app cancels its jobs, not its runs: they go on, and the next Open finds them.

Not built yet: the log streams, Cancel and retrieving the results from the app layer. Call the
provider for them, as [Run and follow](runs.md) and [Send and retrieve](transfers.md) show.
