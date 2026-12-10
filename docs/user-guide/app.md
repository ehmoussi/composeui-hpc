# In a ComposeUI app

In a [ComposeUI](https://github.com/ehmoussi/composeui) app, the app layer, `composeui_hpc.app`,
does the work of [Run and follow](runs.md) for you. It records each run, then starts it, follows
it and finds it again after Open, in ComposeUI jobs. Install it with the `ui` extra:

```bash
pip install ".[ui]"
```

Two views are built: the run table, with Cancel, and the log of a run (see
[Show the runs and their log](#show-the-runs-and-their-log)). The Machines screen, Test
connection and the dialogs are not built yet.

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

## Cancel a run

```python
job = jobs.cancel(run_id)  # None while a cancel of this run goes on
if job is not None:
    job.failed.connect(show_error)
```

- **The cancel runs in a job.** It returns once the run has ended, then records the state that
  the run ended in: `canceled`, or `completed` when the run ended on its own first.
- **Only a run that is sent and hasn't ended can be canceled.** `can_cancel(record)` says so.
  `jobs.cancel` refuses the others with `RequestRefusedError`: a run being sent, and an ended
  run.
- **A cancel that the connection cuts fails.** The run's state stays as it was: cancel it again.

## Follow a run's log

`jobs.log(run_id)` returns the run's `LogStream`. `stream_log` streams it in a job, until the run
ends. The `RunLog` view runs it for you (see below). In a job of your own:

```python
from composeui_hpc.app import LogConnection, LogText, stream_log

job = main_view.jobs.start(stream_log, jobs.log(run_id))
job.progress.connect(show)  # a LogText, or a LogConnection
```

- **The text comes as it is written,** decoded from UTF-8, in `LogText` values.
- **A stream that stops goes on from the byte it reached.** While the machine doesn't answer,
  the job reports `LogConnection(ConnectionState.reconnecting)` and tries again, every 30 s at
  most. It reports `connected` once the log comes again.
- **A run that waits for its cores has no log yet.** The stream waits for it.
- **A stream that fails 3 times in a row with nothing new,** while the machine answers and the
  run goes on, fails with its errors. The run goes on.

## Show the runs and their log

The views are in `composeui_hpc.app.views`. Put them in your main view:

```python
from attrs import Factory
from composeui.core.view import MainView, define_view

from composeui_hpc.app.views import RunLog, RunTable


@define_view
class AppView(MainView):
    runs: RunTable = Factory(RunTable)
    log: RunLog = Factory(RunLog)
```

Then connect them to the records and to `RunJobs`, once the main view and the model are built:

```python
def show_runs() -> None:
    records = []
    for run_id in model.study.runs.ids():
        try:
            records.append(model.runs.records.get(run_id))
        except KeyError:
            continue  # recorded on another computer
    main_view.runs.show(records)


def show_log() -> None:
    run_id = main_view.runs.selected_run
    if run_id is not None:
        main_view.log.follow(jobs.log(run_id))


model.runs.records.changed.connect(show_runs)
main_view.runs.table.selection_changed.connect(show_log)
main_view.runs.cancel_clicked.connect(cancel)  # a function that calls jobs.cancel
```

- **`RunTable` shows the records that you give it,** a row each, in their order. Give it the
  study's records again after each change. A run of the study that isn't recorded on this
  computer, such as from a study made on another computer, has no record: leave it out. Each
  state is in a column of its own: execution, transfer and connection. "Last seen" is the time
  the execution state was read.
- **The selection stays on its run** when the records change.
- **Cancel is enabled only for a run that `can_cancel` accepts.** `cancel_clicked` gives the
  run's ID.
- **`RunLog.follow(stream)` shows a run's log from its start,** in place of the log shown.
  While the stream reconnects, "Connection lost, reconnecting…" shows above the log. A stream
  that fails shows "The log stopped:" and the reason. `RunLog.stop()` stops the stream and keeps
  the text.

Not built yet: retrieving the results from the app layer. Call the provider for it, as
[Send and retrieve](transfers.md) shows.
