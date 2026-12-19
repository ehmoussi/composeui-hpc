# In a ComposeUI app

In a [ComposeUI](https://github.com/ehmoussi/composeui) app, the app layer, `composeui_hpc.app`,
does the work of [Run and follow](runs.md) for you. It records each run, then starts it, follows
it and finds it again after Open, in ComposeUI jobs. Install it with the `ui` extra:

```bash
pip install ".[ui]"      # from a clone
pip install "composeui-hpc[ui] @ git+https://github.com/ehmoussi/composeui-hpc.git"  # from GitHub
```

The reference app, [`examples/app.py`](../../examples/app.py), does all the wiring of this
page in one file: [try it](../getting-started.md#try-the-reference-app).

These views are built: the run table, with Cancel and Retrieve…, the log of a run (see
[Show the runs and their log](#show-the-runs-and-their-log)), the confirmation before a big send,
the choice of the results and the files of a run (see
[Choose and see the results](#choose-and-see-the-results)), the Machines screen and Test
connection (see [Manage the machines](#manage-the-machines)), the choice of a machine, the
resources of a request, the preview of a request and the details of a run (see
[Choose where to run, and see a run](#choose-where-to-run-and-see-a-run)), with Retry.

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
- **`model.runs.records.get(run_id)`** returns a `RunRecord`: the run, its last attempt, and the
  attempt's states kept apart. `records.attempts(run_id)` returns a record for each attempt,
  each with its own states. `execution` is `None` until the machine was read once. `transfer` and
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

job = jobs.run(request, jobs.inputs(request))  # on Run: each call starts a run
job.failed.connect(show_error)  # the machine didn't answer, the send failed...
```

`jobs.inputs(request)` lists the files to send, as `build_file_list` does, with the request's
exclusions and external inputs. It leaves out the folder of the results (see
[Retrieve the results](#retrieve-the-results)): the results of a run never go back to the
machine with the next run. `jobs.run` leaves this folder out of a list that you build yourself
too, and records the run with this folder among its exclusions.

**The app's files.** Give `RunJobs` a function that writes them for an attempt, such as a case
file with the inputs' paths on the machine
([Write the app's files](transfers.md#write-the-apps-files)):

```python
import json

from composeui_hpc import Attempt, machine_path


def run_files(attempt: Attempt) -> dict[str, bytes]:
    mesh = machine_path(attempt, study_folder / "mesh.med")
    return {"case.json": json.dumps({"mesh": str(mesh)}).encode()}


jobs = RunJobs(main_view, model.runs.records, machines, add_to_study, run_files=run_files)
```

`RunJobs` calls it in the job's thread, before the send of each attempt: a run's first, and
each retry. So each attempt gets files with its own folder and resources. It reads files or
data that the app kept, never a view. An error in it fails the run before anything is sent,
with the error as the reason.

`jobs.run` starts a ComposeUI `Job` and returns it. Each call starts a run, also while another is
being sent: two clicks on Run start two. A dialog between the button and `jobs.run`, such as the
preview, prevents it. In its thread, the job does these steps:

1. It checks the request, then runs `true` on the machine. A machine that doesn't answer
   refuses the run: nothing is recorded.
2. It records the run, then calls `add_to_study` with its ID. `add_to_study` writes to a
   ComposeUI database, never to a view.
3. It waits for the machine's other sends, unless its inputs are under 5 MB: the run is
   `waiting_to_send`, and its reason says how many come before it. Then it sends the inputs and
   the app's files. A dropped connection sends again from the start,
   up to 3 times, with a growing wait. Before each try, it removes the folder that a drop left.
   Any other error, such as too little free space, fails the run at once. A failed send removes
   the run folder, if the machine still answers.
4. It launches the run. A run whose cores aren't free is `waiting_for_cores`. A launch that
   fails leaves the run sent, not failed. Once a check has read the launched run,
   `record.cores` gives the cores that it got, such as `8-15`.


**The run gets the inputs of the click on Run.** A send can wait, and the user can change the case
for the next run meanwhile. Hold the small files that the user edits:
`jobs.run(request, jobs.inputs(request).holding([case_file]))` sends them as they were at the call.
Another input that changes after the call and before its send, such as a mesh, fails the run with
`InputChangedError`, and the reason names the file: `jobs.retry` with a new list sends it as it is
then. See [Keep the inputs as they are at Run](transfers.md#keep-the-inputs-as-they-are-at-run).
`run_files` is called as the send starts: give it the settings of the click, as `add` does below.

`jobs.run(request)` without a list sends no input file: give it `jobs.inputs(request)`, or the
list that the user confirmed.

`job.finished` gives the run's ID, and `job.progress` the bytes sent so far. A run that the user
canceled during its send finishes too: its record says how it stands. `jobs.transfer_progress`
gives the bytes of each send with its run's ID and the total, for the run table.

**The app's own data of a run.** Several runs can be started at once. To tie your data to a run,
give `jobs.run` a function of its own, in place of `RunJobs`' `add_to_study`. It gets the run's ID
before `run_files` is called:

```python
def add(run_id: str) -> None:
    settings_of[run_id] = settings  # what run_files reads for this run
    model.study.runs.add(run_id)


jobs.run(request, jobs.inputs(request), add_to_study=add)
```

Then one checking task per machine, in `jobs.checks`, reads the states of the machine's runs
every 30 s (`every=`), in one command. It writes only the states that changed. It launches the
runs that wait for cores, in their order, once cores are free. A waiting run that can't start
for another reason, such as cores taken out of the machine, holds no other back: the read fails
with its error after the others. The task stops once none of the machine's runs goes on, and
this app sends none to the machine.

The same command reads which computer holds each run. A run that another computer took over
becomes `taken_over` at the next read, before it ends, and the app's `transfer_ended` is called.
The task no longer checks or launches the run, and it can't be canceled here. The run goes on for
the other computer.

**Start a waiting run next.** `jobs.start_next(run_id)` moves a run that waits for its cores to
the front of its machine's line:

```python
from composeui_hpc.app import can_start_next

if can_start_next(record):
    jobs.start_next(record.run.id)
    line = model.runs.records.waiting(record.run.request.machine)
    place = [waiting.run.id for waiting in line].index(record.run.id) + 1
```

- **The last run moved comes first,** then the others moved before it, then the rest in the
  order the runs were made. `records.waiting(machine)` gives the line in this order: the
  checking task launches it in this order, once cores are free.
- **A smaller run may still pass it,** when the cores free fit the smaller run only.
- **The line is this computer's.** A run of another computer, or of another app, can take the
  cores first. So can a run that this app sends just now: it tries its cores at once. A place
  is not a promise.
- **The order is recorded:** it holds after Open, and in each session of the app on this
  computer. Another process sees it at its next read.
- **Only a run that waits for its cores can start next:** `can_start_next(record)` says so.
  `jobs.start_next` refuses the others with `RequestRefusedError`, and raises `KeyError` for a
  run that isn't recorded.
- **The records say what the last check read.** A run that a check has just launched still
  waits there until the next check, up to `every` seconds later: it keeps its place in the line,
  and a move of it does nothing.

**A dropped connection changes the connection state only.** The runs show `lost`, with their
last execution state. The task's next read comes later after each failure, and a read that works
sets them `connected` again. A machine that can't be reached at all, such as one removed from
the list of machines during a run, shows the same way: its runs that go on come back once it
is back. A run that ended meanwhile has its retrieval `failed`, with the reason, until the
user retrieves it again.

**A machine that never comes back holds its runs until the user abandons them.** Such a run
can't be canceled or retrieved, and the machine can't be removed while a run holds it.
`jobs.abandon(run_id)` stops following the run: each attempt that holds the machine
(`can_abandon`) gets the transfer state `abandoned`.

- **Nothing is done on the machine.** The run and its folder stay there. The execution state
  stays the last one read, such as `running`: abandoning a run never fails it.
- **An abandoned run is left alone,** also after Open: a check that reads its machine after the
  abandon doesn't check, launch or retrieve it, and it can't be canceled. It no longer holds
  its machine.
- **`jobs.abandon` refuses a run that its `RunJobs` sends or retrieves now,** and a run that
  holds nothing, with `RequestRefusedError`. Another session of the app has its own `RunJobs`:
  its send or retrieval of the run goes on, and leaves the run abandoned.
- **`jobs.follow_again(run_id)` follows it again in a job,** once the machine answers. The job
  reads the folders of the run's abandoned attempts first. An attempt that your computer still
  holds is `sent` again, then checked to its end and retrieved. One that another computer took
  over meanwhile is `taken_over`. One whose send was cut ends as Open ends it: `failed`, and its
  folder removed. The job fails, and the run stays `abandoned`, when the machine isn't in the
  list, doesn't answer, or no longer has a folder.
- **A run of another study can hold the machine too.** Its ID shows in the refusal of the
  machine's removal; abandon it from that study.

### Try a run again

A run that ended without success, such as `out_of_memory`, can run again as the same run: its
next attempt. Give it other resources, such as more memory:

```python
import attrs

from composeui_hpc.app import can_retry

record = model.runs.records.get(run_id)
if can_retry(record):
    resources = attrs.evolve(record.attempt.request.resources, memory_mb=8192)
    job = jobs.retry(run_id, resources, jobs.inputs(record.run.request))
    if job is not None:  # None while a retry of this run is being started
        job.failed.connect(show_error)
```

- **`can_retry(record)` accepts a run whose last attempt ended without success:** `failed`,
  `canceled`, `timeout`, `out_of_memory` or `machine_stopped`. It accepts a run whose send
  failed, such as for too little free space, or was canceled: nothing of it started. It refuses
  a run that goes on, a run that completed, a run that another computer holds (`taken_over`),
  and a run whose choice of files waits (`waiting_for_choice`): choose them first.
  `jobs.retry` refuses the others with `RequestRefusedError`. To run a completed run
  again, with other resources or elsewhere, start a new run from its request ("Run again on…").
- **Only the resources change.** The attempt runs on the same machine, with the same
  environment and command. The inputs are those of the input folder now: send them again with
  `jobs.inputs`.
- **The attempt has folders of its own:** `<workspace>/<run ID>.2/` on the machine, and
  `results/<run ID>.2/` on your computer. The first attempt keeps its folders, its states and
  its results. `records.get(run_id)` gives the last attempt, `records.attempts(run_id)` each
  one.
- **`jobs.retry` starts a job and returns it,** as `jobs.run` does: it checks the request, runs
  `true` on the machine, records the attempt, then sends and launches it. The send waits for the
  machine's other sends only, also while the first attempt's results are retrieved. Once a
  send's state shows `failed` or `send_canceled`, `jobs.retry` accepts the run again, also
  while `transfer_ended` runs.
- **Another computer can try the same run again first.** Its attempt's folder is then on the
  machine: the retry is refused, and nothing of it stays recorded here. Take the other
  computer's attempt over from the Machines screen to follow it.
- **Another session or app on your computer can try the same run again at the same time.** The
  first one sends the attempt. The job of the other fails with `RequestRefusedError`: "Another
  session or app on this computer is sending the run <run ID>.2." When the first one's send
  ended a moment before, the message says that it "has just started" the run.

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
- **Opening another study doesn't stop a send that goes on,** unless its connection drops: it is
  then `failed`, without another try. A run that still waits for
  its turn is `failed`, with the reason: `jobs.retry` sends it. A run whose checks went on isn't
  recorded.
- **A run sent, whose launch the app's stop cut,** gets the execution state `unknown`. The
  checking task reads its folder, and launches it when its cores are free.
- **A run that this app still sends** is left alone, and its machine is checked: Open drops the
  start's outcome, so the checking task starts here.
- **A run that another session or app on your computer sends, launches or retrieves now** is
  left alone too. The records are shared, and that session holds the attempt's claim until the
  transfer's last state is written. A retrieval that removes the run's folder holds it until
  the folder is removed from the machine. A claim is a file in the folder
  `<records' file>-transfers`, beside the records' file. The system releases it if that app
  crashes: at once on Linux, maybe a little later on Windows. The transfer is then a cut one: a
  cut send ends at the next Open, and a cut retrieval goes on at the next Open or check.
- **`transfer_ended` is called again** for each attempt whose transfer has ended (see
  [Act once the results are back](#act-once-the-results-are-back)).

Closing the app cancels its jobs, not its runs: they go on, and the next Open finds them.

## Cancel a run

```python
job = jobs.cancel(run_id)  # None for a run being sent, and while a cancel of it goes on
if job is not None:
    job.failed.connect(show_error)
```

- **The cancel runs in a job.** It returns once the run has ended, then records the state that
  the run ended in: `canceled`, or `completed` when the run ended on its own first.
- **A run being sent is canceled by the job that sends it.** The send stops, the run folder is
  removed, and the transfer state is `send_canceled`: the run never started, and `jobs.retry` can
  send it again. If the machine doesn't answer, the folder may stay there, and the reason says
  so: remove it from the Machines screen. If the connection is lost, the send can take up to a
  minute to stop. A cancel that comes as the run is launched cancels it on the machine.
- **Only a run that hasn't ended can be canceled.** `can_cancel(record)` says so. `jobs.cancel`
  refuses the others with `RequestRefusedError`. It also refuses a run that another session of
  the app sends, and one whose send was cut: the next Open ends it.
- **Call `jobs.cancel`, not `cancel` of the job that `jobs.run` returns:** that one is for the
  app's stop. It refuses a run still checked, fails one that waits for its turn, and leaves a
  send that goes on.
- **The cancel of a run that another computer took over fails,** with `RunTakenOverError`: the run
  goes on, and its transfer state here is `taken_over`. The checking task often says so first:
  `can_cancel` is then false.
- **A cancel that the connection cuts fails.** The run's state stays as it was: cancel it again.

## Retrieve the results

`RunJobs` retrieves the results of each run that ends, in a job, with no call of yours: when the
checking task reads the end, after a cancel, and after Open.

- **The results go to `<input folder>/results/<run ID>/`,** and those of a later attempt to
  `results/<run ID>.2/`. `jobs.results_folder(record)` returns the folder of the record's
  attempt. Only the files of the run's working folder come: the inputs stay behind.
- **The folder of the results can have another name,** such as `RunJobs(..., results="out")`.
  It is one folder's name, at the root of the input folder: `RunJobs` refuses a path. A folder
  of the same name deeper in the input folder is yours: it is sent.
- **The files that this computer retrieved before are left out.** The machine's `retrieved` file
  says which they are.
- **Big results wait for the user.** Above the machine's `retrieve_choose_mb`, nothing comes.
  The transfer state is `waiting_for_choice`, and the main view shows "The run … ended: choose
  the files to retrieve." Then call `jobs.retrieve(record.attempt, files)` with the files
  chosen. The run is `waiting_to_retrieve` once the call returns: a Retry asked right after
  the choice is accepted.
- **Each attempt of a run is retrieved apart,** into its own folder. `jobs.transfer_progress`
  gives the bytes of the run's last attempt only: its row shows that attempt.
- **One big retrieval per machine at a time,** apart from the sends. The others are
  `waiting_to_retrieve`, and their reason says how many transfers come before them. A transfer
  under 5 MB doesn't wait.
- **A dropped connection tries again,** up to 3 times, with a growing wait. Then the transfer is
  `failed`, with the reason; the run's execution state stays as it was.
- **The run folder is removed once every file came here,** when the machine's
  `remove_after_retrieval` says so (the default), unless the run's request has
  `keep_on_machine=True`, such as for a later run that takes its files
  ([Take a file from an earlier run](transfers.md#take-a-file-from-an-earlier-run)). A folder
  whose `request.json` is gone is kept, and a warning is logged.
- **The transfer state is `retrieved` first, then the folder goes,** and
  `removed_from_machine(record)` becomes true. During the removal, the run is free, but
  `jobs.retrieve` refuses it with `RequestRefusedError`: every file is here. `transfer_ended`
  gets the record once the removal is noted. `removed_from_machine(record)` is true too for a
  run that the user removed, whose transfer state is `removed`. Use it to hide what your app
  shows of the run's folder, such as its files. False doesn't prove that the folder is there:
  another computer can have removed it. Nor is a removal after the retrieval noted when the app
  stops just after it.
- **The other end states say why nothing, or not everything, came:** `destination_missing` when
  the input folder is gone, `partly_retrieved` when a move into place failed, `taken_over` when
  another computer holds the run. Retrieve again, with `into=` for another folder:

```python
job = jobs.retrieve(record.attempt, files, into=other_folder)  # None while one goes on
```

`into=` serves this retrieval only: the run's record keeps its input folder.

**A study that moved.** When the user moved the study's folder after Run, give the run its new
place, then retrieve it as any run:

```python
jobs.relocate(record.run.id, new_folder)
job = jobs.retrieve(record.attempt, files)  # into <new_folder>/results/<run ID>/
```

- **Every later step uses the new folder:** the retrievals, the copies, the retrieved log, and
  the request of the next attempt. It holds for all the attempts of the run, and after Open.
- **Only the record changes.** No file moves, and nothing is retrieved by the call. The external
  inputs keep their paths: a retry doesn't find those that moved too.
- **It works during the run too,** while the run computes or waits for its cores. A run taken
  over from another computer gets its folder from [`jobs.take_over`](#the-runs-stored-on-a-machine).
- **`jobs.relocate` refuses a run that is being sent, retrieved, copied or taken over,** with
  `RequestRefusedError`: wait for the end of the transfer. Once the transfer's state shows that
  it has ended, such as `destination_missing` or a send `failed`, the call is accepted, also
  while `transfer_ended` runs. `jobs.relocate` raises `DestinationMissingError` when the new
  folder doesn't exist, and `KeyError` for a run that isn't recorded.
- **When the study opens from its new place, call `jobs.relocate` before `jobs.follow`.**
  `follow` starts the retrievals at once, also one that the app's stop cut: they then go to the
  new folder.
- **Another session of the app isn't seen.** A retrieval or a copy that goes on there puts its
  files in the old folder.

`can_retrieve(record)` says whether a run can be retrieved now: it has ended, and nothing of it
is being sent or retrieved. `jobs.retrieve` refuses the others with `RequestRefusedError`.
`jobs.transfer_progress` gives the run's ID, the bytes received so far and the total, as for a
send: at most about 10 times a second, and once at the end.
The choice always keeps the run's log, `log`, ticked. Pass `always_retrieve=("*.json",)` to
`RunJobs` to keep other files ticked too.

### Keep a log of what the app did

A run's record keeps the last error only. Give `RunJobs` the place of each attempt's `remote.log`,
for a diagnostic of a send or a retrieval that failed:

```python
def remote_log(attempt: Attempt) -> Path:
    folder = logs_folder / attempt.name
    folder.mkdir(exist_ok=True)
    return folder / "remote.log"


jobs = RunJobs(main_view, model.runs.records, machines, add_to_study, remote_log=remote_log)
```

- **The log holds the commands and the transfers of the run:** the checks of its start, its send,
  launch, cancel, retrievals and copies, with their times and outcomes. See
  [Log a run's commands](runs.md#log-a-runs-commands) for an entry.
- **It starts with the checks made before the run had its ID.** They are written once the run is
  recorded and `add_to_study` has returned. A run refused before that has no log: its job fails
  with the reason.
- **The repeated commands aren't there:** the reads of the states, and the new tries of a run that
  waits for its cores. A try that fails for another reason is there each time. Nor are
  the live log, a takeover, and a removal that the user asks for.
- **`RunJobs` calls the function in a job's thread,** at each of these steps. The function makes the
  folder: in a folder that doesn't exist, nothing is written, with a warning.
- **In the run's input folder, don't make the missing parents.** After the user moves the study,
  they would make its old folder again, and the results would go there.

### Act once the results are back

Give `RunJobs` a function that does your work once a transfer has ended, such as reading the
solver's diagnostic or updating a history:

```python
from composeui_hpc.app import RunRecord
from composeui_hpc.runner.model import TransferState


def transfer_ended(record: RunRecord) -> None:
    if record.run.id not in model.study.runs.ids():
        return  # a run of another study, or one that the study never added
    if record.transfer is TransferState.retrieved:
        read_diagnostic(jobs.results_folder(record))


jobs = RunJobs(main_view, model.runs.records, machines, add_to_study, transfer_ended=transfer_ended)
```

- **It is called for each attempt whose transfer becomes `retrieved`, `partly_retrieved`,
  `failed`, `send_canceled`, `destination_missing` or `taken_over`,** with its record. A `failed`
  send has no `execution`, nor does a `send_canceled` run: it never started. A
  failed retrieval keeps its execution state.
- **It is called again each time the attempt comes back to one of these states,** such as a
  failed retrieval retrieved again: `failed`, then `retrieved`.
- **`waiting_for_choice` gets no call:** the files come once the user chooses. Nor do `removed`
  and `abandoned`: the user asked for them, in this session or another one.
- **It runs in a job's thread,** after the state is written, as `add_to_study`
  does. Write to a ComposeUI database there, never to a view. A transfer that Open drops still
  calls it when it ends.
- **The calls of a run come one at a time, in the order of its states,** each with the record
  as it was then. The calls of two runs can run at once, in two jobs. A retrieval doesn't keep
  its run during the call: once its state shows, the user can act on it, such as "Retrieve
  into…" for a folder gone. That retrieval's call then comes after this one.
- **`follow` calls it again,** in a job, for each attempt of the study whose transfer has ended,
  such as one that ended while the app was closed. So it is called at least once, often more:
  make its work such that a second call does no harm.
- **Closing the app can cut a call,** or stop the calls of `follow`. The next Open calls it
  again.
- **The run may not be in the open study:** a run whose `add_to_study` failed, or a study that
  Open replaced during the job. Check it, as above.
- **Another session's jobs call that session's function.** A second session on the same study
  gets the call at its next Open. Use `RunRecordTable.changed` to see the change earlier.
- **An exception that it raises is logged,** and the transfer's state stays as it is.

A run that goes on can be copied: `jobs.copy(run_id, files)` copies its files as they are now
into `results/<run ID>/copies/<local time>/`. The copy isn't a retrieval: the run and its folder
are not changed. `jobs.copies(run_id)` lists the copies, and `jobs.remove_copies(run_id)` removes
them, and nothing else of `copies/`, also while the run goes on. A copy and a removal of the copies
never overlap: during a copy, `remove_copies` raises `RequestRefusedError`, and during a removal,
`copy` returns `None`.

## Follow a run's log

`jobs.log(run_id)` returns the run's `LogStream`. `stream_log` streams it in a job, until the run
ends. The `RunLog` view runs it for you (see below). In a job of your own:

```python
from composeui_hpc.app import LogConnection, LogText, stream_log

job = main_view.jobs.start(stream_log, jobs.log(run_id))
job.progress.connect(show)  # a LogText, a LogConnection, or a LogGone
```

- **The text comes as it is written,** decoded from UTF-8, in `LogText` values.
- **A stream that stops goes on from the byte it reached.** While the machine doesn't answer,
  the job reports `LogConnection(ConnectionState.reconnecting)` and tries again, every 30 s at
  most. It reports `connected` once the log comes again.
- **A run that waits for its cores has no log yet.** The stream waits for it.
- **A run folder that is gone,** such as one removed after its retrieval, holds no more log.
  The rest of the log then comes from its retrieved copy, `results/<run ID>/log`, and the stream
  ends. Without that copy, the job reports `LogGone` and ends, without an error. A run
  retrieved into another folder with `into=` has no copy that the stream finds. After
  `jobs.relocate`, the stream looks in the new folder: open the log again.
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
model.study.runs.changed.connect(show_runs)  # a run added to the study
main_view.loaded.connect(show_runs)  # the study just opened
main_view.runs.table.selection_changed.connect(show_log)
main_view.runs.cancel_clicked.connect(cancel)  # a function that calls jobs.cancel
```

The run table, with the log of the run selected, which goes on:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The run table and the log on the web](../images/runs-web.png) | ![The run table and the log on Qt](../images/runs-qt.png) | ![The run table and the log on Textual](../images/runs-textual.png) |

- **`RunTable` shows the records that you give it,** a row each, in their order, with the
  number of each run's last attempt. Give it the
  study's records again after each change. A run of the study that isn't recorded on this
  computer, such as from a study made on another computer, has no record: leave it out. Each
  state is in a column of its own: execution, transfer and connection. "Last seen" is the time
  the execution state was read.
- **The selection stays on its run** when the records change.
- **"Cancel run" is enabled only for a run that `can_cancel` accepts.** `cancel_clicked` gives the
  run's ID.
- **Retrieve… is enabled only for a run that `can_retrieve` accepts.** `retrieve_clicked` gives
  the run's ID: open the choice of its files (see below).
- **`RunTable.show_progress(run_id, done, total)` shows the bytes of a transfer** in the run's
  row, such as "Retrieving: 40.0 MB / 120.0 MB". Connect it to `jobs.transfer_progress`.
- **`RunLog.follow(stream)` shows a run's log from its start,** in place of the log shown.
  While the stream reconnects, "Connection lost, reconnecting…" shows above the log. A stream
  that fails shows "The log stopped:" and the reason. `RunLog.stop()` stops the stream and keeps
  the text.
- **A log that is nowhere says so:** the run folder is gone from the machine, and no copy of its
  log is on your computer.

| Web | Qt | Textual |
| --- | --- | --- |
| ![A log gone on the web](../images/log-gone-web.png) | ![A log gone on Qt](../images/log-gone-qt.png) | ![A log gone on Textual](../images/log-gone-textual.png) |

## Choose where to run, and see a run

Four more views come before a run, or show one run. Put them in your main view, as
`selector: MachineSelector`, `resources: ResourcesDialog`, `preview: SubmissionPreview` and
`details: RunDetails`, then connect them:

```python
import attrs

from composeui_hpc import EnvironmentChoice, MachineChoice, TransferState
from composeui_hpc.app.views import (
    MachineSelector,
    ResourcesDialog,
    RunDetails,
    SubmissionPreview,
)


waiting = []  # the request that waits for its machine


def choose_machine(request):
    waiting[:] = [request]
    choice = None  # "Run again on…": the run's machine and environment
    if request.machine:
        environment = EnvironmentChoice(request.environment)
        choice = MachineChoice(request.machine, environment=environment)
    machines = load_machines(machines_path, local)
    main_view.selector.choose(machines, tested=("18.1.*",), choice=choice)


def chosen(machine, environment):
    request = attrs.evolve(waiting.pop(), machine=machine, environment=environment)
    main_view.resources.edit(request, jobs.provider(machine))


def preview(request):
    main_view.preview.preview(request, jobs.provider(request.machine))


def show_details():
    run_id = main_view.runs.selected_run
    main_view.details.show(() if run_id is None else model.runs.records.attempts(run_id))


retrying = []  # the run whose next attempt waits for its resources


def edit_retry(run_id):
    record = model.runs.records.get(run_id)
    main_view.resources.edit(record.attempt.request, jobs.provider(record.run.request.machine))


def retry(run_id):
    retrying[:] = [run_id]
    record = model.runs.records.get(run_id)
    if record.transfer is TransferState.waiting_for_choice:
        choose(record)  # its files first: "Retrieve" then opens the resources
    else:
        edit_retry(run_id)


def resources_chosen(request):
    if retrying:
        jobs.retry(retrying.pop(), request.resources, jobs.inputs(request))
    else:
        preview(request)


def show_log(record):
    main_view.log.follow(jobs.log(record.run.id, record.attempt.number))


main_view.selector.chosen.connect(chosen)
main_view.resources.chosen.connect(resources_chosen)
main_view.resources.rejected.connect(retrying.clear)
main_view.preview.run_clicked.connect(run)  # the function that starts a run, in the next section
main_view.runs.table.selection_changed.connect(show_details)
model.runs.records.changed.connect(show_details)
main_view.details.cancel_clicked.connect(cancel)
main_view.details.run_again_clicked.connect(choose_machine)
main_view.details.retry_clicked.connect(retry)
main_view.details.retrieve_clicked.connect(choose)  # in the next section
main_view.details.attempt_selected.connect(show_log)
```

- **`MachineSelector.choose(machines, tested, choice)` opens the choice of a machine,** and
  runs `true` on each machine at once, as Run does. Each machine shows "Checking…", then
  "Reachable", or "Not reachable" with its reason. A machine that doesn't answer is grayed, and
  "Choose" refuses it: "Check again" checks all the machines again. A machine still checked can
  be chosen: Run checks it again. Closing the dialog stops the checks.
- **`ssh_failure_label(error.kind)` gives the same reason to your own dialogs,** such as "it
  didn't answer", in the app's language. `error` is the `ConnectionFailedError` that fails a run
  whose machine doesn't answer.
- **The environments of the machine selected show their version,** such as `stable — 18.1.4`,
  as Test connection read it. `tested` holds the versions that your app was tested with, as
  patterns: `*` stands for any text. A version that no pattern matches shows "Not tested with
  this app.", and can still be chosen. Without patterns, no version has a warning. A version
  that Test connection never read says so.
- **`choice` selects the study's machine and environment** as the dialog opens: the
  `MachineChoice` that the study saved, or a run's for "Run again on…". See
  [A study's choice of machine](machines.md#a-studys-choice-of-machine). The dialog finds it
  as `match_choice` does: the machine by host, then by name, and the environment by name, then
  by version. So "Choose" without a click keeps the study's choice when both are found.
- **What it selects instead:** without `choice`, or when no machine matches, the first machine
  and its first environment. When the machine matches but no environment does, the machine
  and its first environment. A machine found by name on another host is selected without a
  word: call `match_choice` first, and ask the user when its `host_differs` is true.
- **"Choose" emits `chosen`** with the names of the machine and the environment.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The choice of a machine on the web](../images/machine-selector-web.png) | ![The choice of a machine on Qt](../images/machine-selector-qt.png) | ![The choice of a machine on Textual](../images/machine-selector-textual.png) |

- **`ResourcesDialog.edit(request, provider)` shows the resources of a request,** to change
  them before it runs: its threads, its MPI ranks, its memory, such as `8 GB` or `512 MB`, and
  its time limit, such as `2 h` or `1 h 30 min`, and its allowed cores, such as `40-55`. An
  empty memory, time limit or allowed cores sets no limit. The machine checks each change: a
  run that it refuses, such as one that takes more cores than it has, or allows cores that it
  hasn't, shows why, and can't continue. "Continue" emits `chosen` with the request and
  its new resources.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The resources of a request on the web](../images/resources-dialog-web.png) | ![The resources of a request on Qt](../images/resources-dialog-qt.png) | ![The resources of a request on Textual](../images/resources-dialog-textual.png) |

- **`SubmissionPreview.preview(request, provider)` shows the script that starts the run,**
  `run.sh` on a plain machine, as the provider's `script` writes it. Nothing is sent, and
  nothing runs on the machine. The run's ID and its folder are drawn again when the run starts:
  only they differ. The user reads, searches and copies the script. "Run" emits `run_clicked`
  with the request. A request that the machine refuses, such as for an environment that it
  lacks, shows why, and can't run.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The preview of a request on the web](../images/submission-preview-web.png) | ![The preview of a request on Qt](../images/submission-preview-qt.png) | ![The preview of a request on Textual](../images/submission-preview-textual.png) |

- **`RunDetails.show(records)` shows the details of a run,** from the records of its attempts,
  in place of those shown: who started it, its machine and environment, its command, its input
  folder, its cores, its allowed cores when it has them, its memory and time limit, its attempt
  and its folder. Then each state apart: the execution state, with the native state, its
  reason, the exit code and the time it was read, the transfer state, with its reason, and the
  connection state. `show(())` shows no run.
- **From two attempts, a table lists them,** each with its resources and its states. The
  details are those of the attempt selected: the last one first, and a later one that comes
  takes its place. An earlier attempt that the user selects stays selected, and
  `attempt_selected` gives its record: show its log.
- **"Cancel run" is enabled only for a run that `can_cancel` accepts.** `cancel_clicked` gives the
  run's ID. **"Abandon run…"** is enabled while an attempt holds its machine
  (`can_abandon`): it asks the user first, then `abandon_clicked` gives the run's ID. **"Follow
  again"** is enabled for a run abandoned (`can_follow_again`): `follow_again_clicked` gives its
  ID. **"Run again on…"** emits `run_again_clicked` with the request of the run's last
  attempt: choose a machine, change its resources, then start a new run. The first run doesn't
  change.
- **"Retry…" is enabled for a run that `can_retry` accepts,** and for one whose choice of files
  waits: `retry_clicked` gives the run's ID. Open the choice of its files first if it waits,
  then the resources, then call `jobs.retry`. The preview doesn't come: it would draw another
  run's ID.
- **"Retrieve…" acts on the attempt selected,** once `can_retrieve` accepts it, such as an
  earlier attempt whose retrieval failed: `retrieve_clicked` gives its record.
- **The request state, `cancel_requested`, isn't recorded on your computer:** the details don't
  show it.

The details of a failed run tried again, with its two attempts:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The details of a run on the web](../images/run-details-web.png) | ![The details of a run on Qt](../images/run-details-qt.png) | ![The details of a run on Textual](../images/run-details-textual.png) |

## Choose and see the results

Three views ask the user before a transfer, or show a run's files. Put them in your main view,
as `send: SendDialog`, `choice: RetrieveDialog` and `files: RemoteFiles`, then connect them:

```python
from composeui_hpc.app.views import confirms_send


def run(request):
    inputs = jobs.inputs(request)
    machine = next(m for m in load_machines(machines_path, local) if m.name == request.machine)
    if confirms_send(machine, inputs):
        main_view.send.confirm(request, inputs)  # its send_clicked calls start
    else:
        start(request, inputs)


def start(request, inputs):
    jobs.run(request, inputs).failed.connect(show_error)


main_view.send.send_clicked.connect(start)


def choose(record):
    provider = jobs.provider(record.run.request.machine)
    main_view.choice.choose(record, provider, jobs.results_folder(record), jobs.always_retrieve)


def retrieve(attempt, files, into):
    jobs.retrieve(attempt, files, into)
    if retrying:  # Retry asked for the choice first: its resources come next
        edit_retry(retrying[0])


main_view.runs.retrieve_clicked.connect(lambda run_id: choose(model.runs.records.get(run_id)))
main_view.choice.retrieve_clicked.connect(retrieve)
main_view.choice.rejected.connect(retrying.clear)
main_view.files.retrieve_clicked.connect(jobs.retrieve)
main_view.files.copy_clicked.connect(jobs.copy)
main_view.files.remove_copies_clicked.connect(jobs.remove_copies)
main_view.files.remove_run_clicked.connect(lambda run: jobs.remove([run]))
```

- **`SendDialog` comes before a send above the machine's `send_confirm_mb`.** It shows the total
  and the 10 biggest files, each ticked. The user unticks the files to leave out: the total
  follows. "Send" emits `send_clicked` with the request and the files kept. When a run needs each
  of its files, call `confirm(request, inputs, choosable=False)`: the files have no box, and all
  of them go.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The confirmation before a send on the web](../images/send-dialog-web.png) | ![The confirmation before a send on Qt](../images/send-dialog-qt.png) | ![The confirmation before a send on Textual](../images/send-dialog-textual.png) |

- **`RetrieveDialog.choose(record, provider, into, always)` reads the files** that this
  computer hasn't retrieved, each ticked. The files that `always` matches stay ticked.
  "Retrieve into" holds `into`: give it `jobs.results_folder(record)`. "Retrieve" refuses
  nothing ticked, an empty folder, and a run that `can_retrieve` no longer accepts. It emits
  `retrieve_clicked` with the run's attempt, the files, and the folder, `None` for `into`.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The choice of the results on the web](../images/retrieve-dialog-web.png) | ![The choice of the results on Qt](../images/retrieve-dialog-qt.png) | ![The choice of the results on Textual](../images/retrieve-dialog-textual.png) |

- **`RemoteFiles.read(record, provider, copies)` shows the run's files on its machine,** with
  "Yes" for those that this computer retrieved. Give it `jobs.copies(run_id)`. "Fetch a copy"
  acts on a run that goes on, "Retrieve" on an ended run, both on the files ticked. The ticks stay
  when the same run is read again. "Refresh" emits `files_wanted`: read the run again. Read it
  again too once a retrieval, a copy or a removal ends: the files and the buttons follow the last
  read. A run folder that is gone shows "The run's folder is no longer on the machine." The
  machine isn't asked when `removed_from_machine(record)` is true. `clear()` shows no run.
- **`RemoteFiles` has two removals, and both ask first.** "Remove copies" deletes the copies from
  your computer, also while the run goes on. "Remove from the machine…" deletes the folder of an
  ended run from its machine, with every file, ticked or not. Its question counts the files that
  aren't retrieved: they are lost. What this computer retrieved stays.

The files of an ended run, two of them not retrieved yet:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The files of an ended run on the web](../images/remote-files-web.png) | ![The files of an ended run on Qt](../images/remote-files-qt.png) | ![The files of an ended run on Textual](../images/remote-files-textual.png) |

The files of a run that goes on, with "Fetch a copy":

| Web | Qt | Textual |
| --- | --- | --- |
| ![The files of a run that goes on on the web](../images/copies-web.png) | ![The files of a run that goes on on Qt](../images/copies-qt.png) | ![The files of a run that goes on on Textual](../images/copies-textual.png) |

## Manage the machines

`MachinesScreen` shows the machines and the runs stored on the machine selected. `TestConnection`
shows each step of Test connection as it ends. Put them in your main view:

```python
from composeui_hpc.app.views import MachinesScreen, TestConnection


@define_view
class AppView(MainView):
    machines: MachinesScreen = Factory(MachinesScreen)
    connection: TestConnection = Factory(TestConnection)
```

The views keep no machine and no record of their own. Your app holds `machines.json`, the
records and `RunJobs`, and connects the views' signals to them. Give the screen the machines,
with the runs that hold each one:

```python
def show_machines() -> None:
    machines = load_machines(machines_path, local)
    holding = {m.name: model.runs.records.holding(m.name) for m in machines}
    retrieved = {m.name: model.runs.records.retrieved(m.name) for m in machines}
    main_view.machines.show(machines, holding, retrieved)
```

`RunRecordTable.holding(name)` returns the IDs of the machine's runs that go on, wait, or
aren't completely retrieved, unless the user abandoned them or another computer took them over.
`holds_machine(record)` tells it for one record.
`RunRecordTable.retrieved(name)` returns the names of the machine's attempts whose results are
retrieved: their folders' names, `Attempt.name`, such as `<run ID>` or `<run ID>.2`.

The Machines screen, with the runs stored on the machine selected:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The Machines screen on the web](../images/machines-web.png) | ![The Machines screen on Qt](../images/machines-qt.png) | ![The Machines screen on Textual](../images/machines-textual.png) |

Then connect the signals:

```python
from composeui.core.model import RefusedError

from composeui_hpc import MachinesError, check_change, update_machines, with_versions


def save(old_name, machine):  # old_name is None for a new machine
    def change(machines):
        if old_name is None:
            return [*machines, machine]
        old = next(m for m in machines if m.name == old_name)
        check_change(old, machine, model.runs.records.holding(old_name))
        return [machine if m is old else m for m in machines]

    try:
        update_machines(machines_path, local, change)
    except MachinesError as error:
        raise RefusedError(str(error)) from error  # the dialog shows it, and stays open
    show_machines()
    if old_name is None:
        main_view.connection.start(machine, hooks)


screen = main_view.machines
screen.machine_saved.connect(save)
screen.machine_removed.connect(remove)  # check_change(old, None, ...), as in save
screen.test_clicked.connect(lambda machine: main_view.connection.start(machine, hooks))
screen.stored_runs_wanted.connect(lambda name: screen.read_stored(jobs.provider(name)))
screen.remove_runs_clicked.connect(jobs.remove)
screen.take_over_clicked.connect(take_over)  # see "The runs stored on a machine", below
main_view.connection.versions_found.connect(save_versions)  # with with_versions
main_view.connection.cores_found.connect(screen.show_cores)
```

- **"Add…", "Edit…" and "Import…" open one dialog.** "Import…" fills it with the shared
  settings of the file; the user fills in the user name, workspace and cores. "Save" checks the
  fields: a name, an address, a workspace, folders that start with `/`, a core list,
  environments with a name and a folder each. Then the screen emits `machine_saved`. After an
  add or an import, start Test connection on the new machine.
- **The dialog has a tab per topic.** Connection holds the name, the address, the folders and
  the cores, and opens first. Environments holds a table, a row per environment, whose name
  and folder the user edits in place; the setup lines of the row selected are under it.
  Transfers holds the compression, the sizes that ask first, and the removal after retrieval.
- **The dialog of a machine with runs locks its name, address and workspace,** and names the
  runs. Remove is disabled. A run can start while the dialog is open: check again with
  `check_change` in `update_machines`. A `RefusedError` from `save` keeps the dialog open, with
  its message.
- **Remove asks first.** `machine_removed` gives the machine's name. A refusal that your app
  shows with `screen.show_error` appears above the machines.
- **The runs of a removed machine stay in the run table.** A machine whose runs are all
  retrieved can be removed. Then `jobs.provider` and `jobs.log` refuse its runs with
  `RequestRefusedError`, and so do Retry and Retrieve. Catch the refusal in each slot and show
  it: an error that leaves a slot stops the slots after it.
- **"Export…"** gives a file, `<name>.json`, with `export_machine`'s text. The local machine can't
  be exported or removed. A WSL machine can't be edited in this version.
- **"Edit…" on the local machine changes its workspace, cores and environments only.** The other
  fields are locked, and the dialog says so. `machine_saved` gives the local machine edited:
  `update_machines` saves what differs from the app's (see
  [The local machine's settings](machines.md#the-local-machines-settings)). Its refusal of an
  environment that the app gives keeps the dialog open, with its message. The local machine's
  folders may start with a drive, such as `C:/`.
- **Test connection stops at the first failure.** Each command of a help shows in a field: the
  user selects it and copies it. Stop ends the test once its step has ended. A successful test
  emits `versions_found` with the machine's name and the versions found. The view shows the
  versions that changed since the last test: save them with `with_versions`. Of the local
  machine, the versions of the user's environments, own or edited, are saved. A version read for
  an environment that the app gives without one is saved too, while that environment's folder
  and setup lines stay the same. A version that the app gives wins.
- **A machine without a core list shows the cores that its account may use,** such as
  `all — 0-5`, once Test connection has read them. `cores_found` gives the machine tested and
  these cores, even when a later step fails, but not after Stop: give them to
  `screen.show_cores`. The screen
  keeps them until the app closes, not in `machines.json`: a container's cores can change at
  each start. They leave the table when the machine gets another address or a core list.

The dialog of Edit, on its Connection tab and its Environments tab, and Test connection on the
local machine:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The dialog of a machine on the web](../images/machine-dialog-web.png) | ![The dialog of a machine on Qt](../images/machine-dialog-qt.png) | ![The dialog of a machine on Textual](../images/machine-dialog-textual.png) |

| Web | Qt | Textual |
| --- | --- | --- |
| ![The environments of a machine on the web](../images/machine-environments-web.png) | ![The environments of a machine on Qt](../images/machine-environments-qt.png) | ![The environments of a machine on Textual](../images/machine-environments-textual.png) |

| Web | Qt | Textual |
| --- | --- | --- |
| ![Test connection on the web](../images/test-connection-web.png) | ![Test connection on Qt](../images/test-connection-qt.png) | ![Test connection on Textual](../images/test-connection-textual.png) |

### The runs stored on a machine

The screen asks for the runs when a machine is selected, with `stored_runs_wanted`. Give it the
machine's provider; it reads the runs in a job. Another machine selected cancels the read.

- **One table shows the run folders, sorted by name:** by label, then by date. A folder that
  can't be read, such as one from a newer version, has its reason in the "Problem" column.
- **"Remove runs"** acts on runs that this computer holds and that have ended. It asks first, then
  emits `remove_runs_clicked`. `jobs.remove(runs)` removes them in a job. A run that the machine
  refuses, such as one taken over since the read, stays; the job fails with the first refusal,
  after it removes the others. The record of each removed run gets the transfer state
  `removed`.
- **Take over** acts on one run that another computer holds. Connect `take_over_clicked` to a
  function that gives the run a folder: see "Take a run over" below.
- **Remove all retrieved** acts on the runs shown that this computer can remove and whose
  results it retrieved. It asks first, then emits `remove_runs_clicked` with them.
- Read the runs again with `screen.refresh()` once a job ends.

#### Take a run over

The run's request names the study's folder on the computer that started it. This path can be
missing on your computer, or hold another study. So `jobs.take_over` needs a folder of yours, such
as the open study's, or one that the user chooses:

```python
def take_over(run):
    job = jobs.take_over(run, study_folder)  # its results: <study_folder>/results/<run ID>/
    job.finished.connect(lambda run_id: screen.refresh())
```

The job takes the run over, records it with this folder, and calls `add_to_study`. Only then does
it read the run's state, and retrieve the run once it has ended.

- **`add_to_study=` gives the call a function of its own,** as for `jobs.run`. Write there what
  your app keeps of a run: it ends before anything is retrieved, and before `transfer_ended` is
  called.
- **When `add_to_study` raises, the job fails and nothing is retrieved.** Your computer holds the
  run then, so the screen no longer enables Take over for it: call `jobs.take_over` again with the
  same run.
- **`jobs.take_over` raises `DestinationMissingError`** when the folder doesn't exist, and
  `RequestRefusedError` while the app sends, retrieves, copies or takes over the run. The other
  computer then still holds the run.
- **A run that your computer recorded before keeps its record,** such as one that it started. The
  folder becomes the input folder of all its attempts, as with `jobs.relocate`. Its transfer state
  is `sent` again. No file moves, and the files that your computer retrieved before don't come
  again.
