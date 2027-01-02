# In a ComposeUI app

In a [ComposeUI](https://github.com/ehmoussi/composeui) app, the app layer, `composeui_hpc.app`,
does the work of [Run and follow](runs.md) for you. It records each run, then starts it, follows
it and finds it again when the study opens, in ComposeUI jobs. A *study* is the document of a
ComposeUI app, which the user saves to a file and opens again. Install the app layer with the
extra of each place where your app runs, in a virtual environment as in
[Getting started](../getting-started.md#install):

```bash
pip install "composeui-hpc[web]"
```

| Extra | Renderer installed with ComposeUI |
| --- | --- |
| `web` | The web's |
| `pyside6` | Qt's, for a desktop window |
| `tui` | Textual's, for a terminal |
| `ui` | None: for an app that takes one from ComposeUI itself, such as `composeui[web]` |

Give several in one command, such as `composeui-hpc[web,pyside6]`.

This page starts with a minimal app, then gives the tasks one by one. Two more pages complete it:

- [The views](app-views.md): the run table, the progress of a solver, the dialogs before a run,
  the files of a run, the Machines screen and Test connection.
- [Several sessions and computers](app-sessions.md): a machine that never comes back, a study
  that moved, a run taken over by another computer, two sessions on one run.

The reference app, [`examples/app.py`](../../examples/app.py), does all the wiring of these
pages in one file: [try it](../getting-started.md#try-the-reference-app).

## A minimal app

This app has a Run button, the table of the study's runs, and the log of the run selected. Run
sends the folder `~/studies/plate` to your computer's own workspace, and runs `solver.py` there
on the case file `case.json`. To try it, put two files in that folder:

- the fake solver, [`examples/solver.py`](../../examples/solver.py);
- a case file, `case.json`, such as `{"steps": 5, "step_time": 1.0}`.

The run's results come back into `~/studies/plate/results/<run ID>/`. Your computer is the
machine here. The fake solver starts as a script of Linux, as in
[Getting started](../getting-started.md): on Windows, use WSL.

```python
"""A minimal app: Run sends the case folder to the machine, and the table follows the runs."""

from __future__ import annotations

import contextlib
from pathlib import Path, PurePosixPath
from typing import Iterator, Optional

import composeui as cui
from attrs import Factory
from typing_extensions import override

import composeui_hpc as hpc
from composeui_hpc.app import RunChecks, RunJobs, RunRecords
from composeui_hpc.app.views import RunLog, RunTable

APP_FOLDER = Path.home() / ".my-app"  # the app's own files: machines.json, the run records
CASE_FOLDER = Path.home() / "studies" / "plate"  # the folder that each run sends
LOCAL = hpc.Machine(  # your computer, as the app gives it
    name="local",
    kind=hpc.Local(),
    workspace=PurePosixPath((APP_FOLDER / "workspace").as_posix()),
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="system", path=PurePosixPath("/usr")),),
)


def records_file() -> Path:
    """Return the file of the run records, in the app's folder."""
    APP_FOLDER.mkdir(parents=True, exist_ok=True)
    return APP_FOLDER / "runs.sqlite"


def machines() -> tuple[hpc.Machine, ...]:
    """Return the machines of machines.json, after your computer."""
    return hpc.load_machines(APP_FOLDER / "machines.json", LOCAL)


CHECKS = RunChecks(records_file, machines)  # the check of the runs: one for the whole app


class StudyRuns(cui.SqliteTable):
    """The IDs of the study's runs, in the order they started."""

    create = """
        CREATE TABLE study_run (
            position INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT UNIQUE NOT NULL
        );
    """

    def ids(self) -> list[str]:
        """Return the IDs of the study's runs."""
        rows = self.fetch_column("SELECT run_id FROM study_run ORDER BY position")
        return [str(run_id) for run_id in rows]

    def add(self, run_id: str) -> None:
        """Add a run to the study."""
        with self.connection() as db:
            db.execute("INSERT OR IGNORE INTO study_run (run_id) VALUES (?)", (run_id,))


class Study(cui.SqliteDatabase):
    """The study's data: the IDs of its runs."""

    runs = cui.table(StudyRuns)


class Model(cui.DatabaseModel):
    """The run records of your computer, and the runs of the study."""

    runs = cui.shared(RunRecords, location=records_file)  # every study's runs, in one file
    study = cui.per_session(Study, data_name="runs.sqlite")  # saved with the study


@cui.define_view
class Sidebar(cui.SidebarView):
    """The button that starts a run."""

    run: cui.ButtonView = cui.child(cui.ButtonView, text=cui.T("Run"))


@cui.define_view
class AppView(cui.MainView):
    """The window: Run, the table of the runs, and the log of the run selected."""

    sidebar: Sidebar = Factory(Sidebar)
    runs: RunTable = Factory(RunTable)
    log: RunLog = Factory(RunLog)

    @override
    def __attrs_post_init__(self) -> None:
        super().__attrs_post_init__()
        self.app: Optional[App] = None  # not a field: the study never saves it


class App:
    """What the app does with the views' signals."""

    def __init__(self, main_view: AppView, model: Model) -> None:
        self.main_view, self.model = main_view, model
        self.jobs = RunJobs(main_view, model.runs.records, CHECKS, model.study.runs.add)
        main_view.sidebar.run.clicked.connect(self.start)
        main_view.runs.table.selection_changed.connect(self.show_log)
        main_view.runs.cancel_clicked.connect(self.cancel)
        main_view.loaded.connect(self.opened)
        model.runs.records.changed.connect(self.show_runs)
        model.study.runs.changed.connect(self.show_runs)
        self.show_runs()

    def error(self, error: BaseException) -> None:
        """Show an error to the user."""
        self.main_view.notify(str(error), cui.LogType.ERROR)

    @contextlib.contextmanager
    def refusals_shown(self) -> Iterator[None]:
        """Show a refusal, such as of a run whose machine was removed, instead of raising it."""
        try:
            yield
        except (hpc.RequestRefusedError, hpc.MachinesError, hpc.InputsError) as error:
            self.error(error)

    def start(self) -> None:
        """Start a run of the case's folder."""
        request = hpc.RunRequest(
            machine="local",
            environment="system",
            command=hpc.Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
            input_folder=hpc.LocalPath(str(CASE_FOLDER)),
        )
        with self.refusals_shown():
            self.jobs.run(request, self.jobs.inputs(request)).failed.connect(self.error)

    def show_runs(self) -> None:
        """Show the study's runs."""
        records = []
        for run_id in self.model.study.runs.ids():
            try:
                records.append(self.model.runs.records.get(run_id))
            except KeyError:
                continue  # a run of the study, recorded on another computer
        self.main_view.runs.show(records)

    def show_log(self) -> None:
        """Follow the log of the run selected."""
        run_id = self.main_view.runs.selected_run
        if run_id is not None:
            with self.refusals_shown():
                self.main_view.log.follow(self.jobs.log(run_id))

    def cancel(self, run_id: str) -> None:
        """Cancel a run."""
        with self.refusals_shown():
            job = self.jobs.cancel(run_id)
            if job is not None:
                job.failed.connect(self.error)

    def opened(self) -> None:
        """Follow the runs of the study just opened."""
        self.jobs.follow(self.model.study.runs.ids())
        self.show_runs()


def connect(main_view: AppView, model: Model) -> None:
    """Wire a main view to its model: ``run`` calls it once per main view."""
    main_view.app = App(main_view, model)


if __name__ == "__main__":
    cui.run(AppView, build_model=Model, setup_model=connect, services=[CHECKS.service])
```

**Start it,** and open the address that it prints:

```bash
python minimal_app.py                    # the web; --backend qt or --backend textual for the others
```

The other backends need their extra: `pyside6` for `--backend qt`, and `tui` for
`--backend textual`. Without it, ComposeUI's `run` stops and names the extra. In a clone
of ComposeUI HPC, `uv sync --all-extras` installs the three renderers.

**What comes from where.**

- **ComposeUI's,** through `cui`: `run` and its `services`, `MainView`, `SidebarView`,
  `ButtonView`, the databases (`DatabaseModel`, `SqliteDatabase`, `SqliteTable`, `shared`,
  `per_session`, `table`), the views' helpers `define_view`, `child`, `T` (a text to translate)
  and `LogType`, the signals such as `clicked` and `loaded`, and `notify`.
- **Other libraries':** `Factory` of `attrs`, and `override` of `typing_extensions`.
- **ComposeUI HPC's:** `RunRecords`, `RunChecks`, `RunJobs`, `RunTable`, `RunLog`, and the names
  of `hpc`:
  `Machine`, `Local`, `Environment` describe your computer as a machine, with its *workspace*
  (the folder of the run folders), its `tmpdir` and an *environment*, the folder of the programs
  that a run uses (see [Machines and environments](machines.md)). `RunRequest`, `Command` and
  `LocalPath` say what to run (see [Make a request](runs.md#make-a-request)).
- **The app's own:** `machines`, `CHECKS`, `StudyRuns`, `Study`, `Model`, `AppView`, `App` and
  `connect`. Name them as you like.

**How it fits together.**

- **`run(AppView, build_model=Model, setup_model=connect)`** starts the app on a backend of
  ComposeUI: the web, Qt or Textual. It calls `connect` once per main view. On the web, each
  *session*, such as each tab of the browser, has a main view and a model of its own: so each has
  its own `App` and its own `RunJobs`.
- **`services=[CHECKS.service]` checks the runs once for the whole app.** `run` starts the
  service of `CHECKS` as the app starts, on a thread of its own, whatever the number of sessions.
  Every session's `RunJobs` gets the same `CHECKS`: its machines, your computer's name and its
  other settings are written once. Without the service, no run is checked, and a `ServiceError`
  that names `run(services=[...])` is in the log.
- **The run records are shared, the study isn't.** `shared(RunRecords, ...)` is one file for
  every study and every session on your computer. `per_session(Study, ...)` is saved with the
  study, and holds only the IDs of its runs.
- **`loaded` is ComposeUI's signal of Open:** the app started with its study, the user opened
  a study file, or a new study started. `opened` then follows the study's runs again.
- **The command runs in the attempt's working folder, `run/`,** and the case folder is sent to
  `inputs/` beside it: so the command names `../inputs/solver.py`. See
  [How runs work](how-runs-work.md#the-run-folder).
- **`refusals_shown()` shows a refusal instead of raising it.** A run's machine can be removed,
  and another computer can take a run over. Then `RunJobs` refuses the user's action with
  `RequestRefusedError` or `MachinesError`. An error that leaves a slot stops the slots
  connected after it: catch the refusal in each slot.

The samples below go into `App`. They write `jobs` for `self.jobs`, `model` for `self.model`,
`main_view` for `self.main_view`, and `refusals_shown()` and `error` for the methods of `App`.
Names such as `record`, `run_id`, `files`, `study_folder` or `settings` stand for your app's own
values.

## Record the runs

`RunRecords` is a ComposeUI `SqliteDatabase`. Declare it in your model as a `shared` database, in
a file of its own, as the minimal app does.

- **A run is recorded before anything is sent.** A crash never lets the app start the same run
  twice. The study holds only the IDs of its runs.
- **`model.runs.records`** is the `RunRecordTable` of the database: its `changed` signal tells
  each change of a record.
- **`model.runs.records.get(run_id)`** returns a `RunRecord`: the run, its last attempt, and the
  attempt's states kept apart. An *attempt* is one start of a run: a retry is the run's next
  attempt. `records.attempts(run_id)` returns a record for each attempt, each with its own
  states.
- **Each state is a field of its own.** `execution` is `None` until the machine was read once.
  `transfer` is the *transfer state*: where the inputs or the results are, such as `sending` or
  `retrieved`. `transfer_reason` says why the transfer is in its state, such as why it failed.
  `connection` says whether the app reaches the machine. See
  [Four states](core-concepts.md#four-states-kept-apart).
- **The run folder on the machine stays the authority.** The record is an index of it.

## Start and follow

Make one `RunChecks` for the app, at the module's level, and give its service to `run`. Then
build one `RunJobs` per main view, on the main thread, as `App.__init__` does:

<!-- not run -->
```python
CHECKS = RunChecks(  # once for the whole app
    records_file,  # the file of the run records, as the model's shared(RunRecords, ...) has it
    machines,  # a function that returns the machines, such as load_machines(...)
)

jobs = RunJobs(
    main_view,
    model.runs.records,
    CHECKS,  # the same for every session
    model.study.runs.add,  # add_to_study: your study's table, called in a job's thread
)

job = jobs.run(request, jobs.inputs(request))  # on Run: each call starts a run
job.failed.connect(error)  # the machine didn't answer, the send failed...
```

`jobs.inputs(request)` lists the files to send, as `build_file_list` does, with the request's
exclusions and external inputs. It leaves out the folder of the results (see
[Retrieve the results](#retrieve-the-results)): the results of a run never go back to the
machine with the next run. `jobs.run` leaves this folder out of a list that you build yourself
too, and records the run with this folder among its exclusions.

`jobs.run` starts a ComposeUI `Job` and returns it. Each call starts a run, also while another is
being sent: two clicks on Run start two. A dialog between the button and `jobs.run`, such as the
preview of the script ([The views](app-views.md#choose-where-to-run-and-see-a-run)), prevents
it. In its thread, the job does these steps:

1. It checks the request, then runs `true` on the machine, a command that does nothing: it shows
   that the machine answers. A machine that doesn't answer refuses the run: nothing is recorded.
2. It records the run, and reads the machine's settings again. If its name, address, workspace or
   kind changed since the job began, or it was removed, the job fails and the run isn't recorded.
   Else the job calls `add_to_study` with the run's ID. `add_to_study` writes to a ComposeUI
   database, never to a view.
3. It waits for the machine's other sends, unless its inputs are under 5 MB. The run's transfer
   state is then `waiting_to_send`, and its reason says how many sends come before it. Then the
   job sends the inputs and the app's files.
4. A dropped connection sends again from the start, up to 3 times, with a growing wait. Before each
   try, the job removes the folder that a drop left. A send that began more than a day ago, such as
   on a computer that slept, isn't tried again: the run is `failed`, and Retry sends it. Any other
   error, such as too little free space, fails the run at once. A failed send removes the run
   folder, if the machine still answers. When another computer or app took the run over during the
   send, the job fails with `RunTakenOverError`. The folder stays, and the run is `taken_over` here,
   without Retry: see [Take a run over](app-sessions.md#take-a-run-over).
5. It launches the run. A run whose cores aren't free is `waiting_for_cores`. So is any run while
   the cores are kept for the one that the user started next, until a check tries it: see [Start and
   follow](#start-and-follow). A launch that fails leaves the run sent, not failed. Once a check has
   read the launched run, `record.cores` gives the cores that it got, such as `8-15`.

`job.finished` gives the run's ID, and `job.progress` the bytes sent so far, with those
that the machine already had. A run that the user canceled during its send finishes too, unless
another computer or app, or another session of your app, took the run over: its record says how it
stands. `jobs.transfer_progress` gives the bytes of
each send with its run's ID and the total, for the run table.

**The run gets the inputs of the click on Run.** A send can wait, and the user can change the case
for the next run meanwhile. Hold the small files that the user edits, such as the case file:

<!-- not run -->
```python
case_file = Path(request.input_folder) / "case.json"
jobs.run(request, jobs.inputs(request).holding([case_file]))
```

- **`holding` sends these files as they were at the call.**
- **Another input that changes after the call and before its send,** such as a mesh, fails the
  run with `InputChangedError`, and the reason names the file. `jobs.retry` with a new list
  sends it as it is then. See
  [Keep the inputs as they are at Run](transfers.md#keep-the-inputs-as-they-are-at-run).
- **`jobs.run(request)` without a list sends no input file:** give it `jobs.inputs(request)`, or
  the list that the user confirmed.

**The app's files.** Give `RunJobs` a function that writes them for an attempt, such as a case
file with the inputs' paths on the machine
([Write the app's files](transfers.md#write-the-apps-files)):

<!-- not run -->
```python
import json


def run_files(attempt: hpc.Attempt) -> dict[str, bytes]:
    mesh = hpc.machine_path(attempt, study_folder / "mesh.med")
    if mesh is None:  # left out of the inputs: the send would lack it
        raise ValueError("The mesh isn't among the inputs.")
    return {"case.json": json.dumps({"mesh": str(mesh)}).encode()}


jobs = RunJobs(main_view, model.runs.records, CHECKS, add_to_study, run_files=run_files)
```

- **`RunJobs` calls it in the job's thread, before the send of each attempt:** a run's first, and
  each retry. So each attempt gets files with its own folder and resources.
- **It reads files or data that the app kept, never a view.** It is called as the send starts:
  give it the settings of the click, as `add` does below.
- **An error in it fails the run before anything is sent,** with the error as the reason.

**The app's own data of a run.** Several runs can be started at once. To tie your data to a run,
give `jobs.run` a function of its own, in place of `RunJobs`' `add_to_study`. It gets the run's ID
before `run_files` is called:

<!-- not run -->
```python
def add(run_id: str) -> None:
    settings_of[run_id] = settings  # what run_files reads for this run
    model.study.runs.add(run_id)


jobs.run(request, jobs.inputs(request), add_to_study=add)
```

**The checking task.** Then the service of `CHECKS` checks the run. It has one task per machine,
for every session of the app, that reads the states of the machine's runs every 30 s
(`RunChecks(every=...)`), in one command. This guide calls it the *checking task*.

- **It starts as the app starts,** for each machine that has runs going on, also before a study
  is open. It starts for another machine within 2 s of a run's launch there, by any session.
  A run that another app on your computer launches is seen within `every` seconds.
- **It writes only the states that changed.** Each session's views see them, as they see any
  change of the records.
- **It launches the runs that wait for cores,** in their order, once cores are free. A waiting run
  that can't start for another reason, such as cores taken out of the machine or a full disk,
  doesn't stop the others from being tried: the read fails with its error after them, and the log
  says why. The run stays `waiting_for_cores`, with the error of its last try in
  `record.execution.reason`: the views show "Can't start yet". The reason goes once a try starts the
  run, or finds only its cores taken. It also goes while a run ahead waits and leaves too few cores:
  this one isn't tried then. In every other case, each check tries it again. A connection that drops
  during a try leaves the reason as it was. While a try fails, the checks of the machine come less
  often, up to ten times `every` apart. A run that can't start holds no core meanwhile.
- **On a SLURM cluster, the runs wait in SLURM's queue,** in the state `pending`: SLURM chooses
  their order, and "Start next" doesn't act on them. The checks submit again only the runs that
  SLURM refused, such as past a quota.
- **It stops once none of the machine's runs goes on.**
- **It also stops when a newer version of your app updates the records,** until the user restarts
  the app in the new version: see [Two sessions on one run](app-sessions.md#two-sessions-on-one-run).
- **It reads which computer holds each run.** A run that another computer or app took over
  gets the transfer state `taken_over`: see [Take a run over](app-sessions.md#take-a-run-over).
- **It sends nothing and retrieves nothing.** Each session's `RunJobs` retrieves the runs that
  ended: see [Retrieve the results](#retrieve-the-results).

**Start a waiting run next.** The runs of a machine that wait for their cores form a *line*, in
the order the checking task launches them. `jobs.start_next(run_id)` moves a run to the front of
its machine's line:

<!-- not run -->
```python
from composeui_hpc.app import can_start_next

if can_start_next(record):
    jobs.start_next(record.run.id)
    line = model.runs.records.waiting(record.run.request.machine)
    place = [waiting.run.id for waiting in line].index(record.run.id) + 1
```

- **The last run moved comes first,** then the others moved before it, then the rest in the
  order the runs were made. `records.waiting(machine)` gives the line in this order.
- **The cores are kept for the last run moved.** While it waits, no other run of the app takes a
  core that it may use, nor does a run started since. It starts once the runs that go on have freed
  its cores. Until then, cores can stay free: beside a run of ten days, for as long.
- **To let the other runs pass again, start another run next,** such as a small one. The cores are
  no longer kept for the one before.
- **Without "Start next", a smaller run may pass a bigger one,** when the free cores fit the
  smaller run only. A big run can then wait as long as small ones come.
- **No core is kept for a run that can't start for another reason,** such as a full disk.
- **The line is your app's.** A run of another computer, or of another app, can take the cores
  first: the run started next then waits longer, and the runs behind it with it. A place is not a
  promise.
- **The order is recorded:** it holds after Open, and in each session of the app on your
  computer. Another process sees it at its next read.
- **Only a run that waits for its cores can start next:** `can_start_next(record)` says so.
  `jobs.start_next` refuses the others with `RequestRefusedError`, and raises `KeyError` for a
  run that isn't recorded.
- **The records say what the last check read.** A run that a check has just launched still
  waits there until the next check, up to `every` seconds later. It keeps its place in the line.
  Starting it next then changes nothing for it, but the cores are no longer kept for the run
  started next before it. When it was started next itself, a run started meanwhile waits for that
  check too.

**A dropped connection changes the connection state only.** The runs show `lost`, with their
last execution state. The task's next read comes later after each failure, and a read that works
sets them `connected` again. A machine that can't be reached at all, such as one removed from
the list of machines during a run, shows the same way: its runs that go on come back once it
is back. A run that ended meanwhile has its transfer state `failed`, with the reason, until the
user retrieves it again. A machine that never comes back: see
[Abandon a run](app-sessions.md#abandon-a-run-whose-machine-never-comes-back).

### Try a run again

A run that ended without success, such as `out_of_memory`, can run again as the same run: its
next attempt. Give it other resources, such as more memory:

<!-- not run -->
```python
import attrs

from composeui_hpc.app import can_retry

record = model.runs.records.get(run_id)
if can_retry(record):
    resources = attrs.evolve(record.attempt.request.resources, memory_mb=8192)
    with refusals_shown():
        job = jobs.retry(run_id, resources, jobs.inputs(record.run.request))
        if job is not None:  # None while a retry of this run is being started
            job.failed.connect(error)
```

- **`can_retry(record)` accepts a run whose last attempt ended without success:** `failed`,
  `canceled`, `timeout`, `out_of_memory` or `machine_stopped`. It accepts a run whose send failed,
  such as for too little free space, or was canceled: your computer started nothing of it.
- **It refuses the others:** a run that goes on, a run that completed, a run that another computer
  or app holds (`taken_over`), a run abandoned (`abandoned`), and a run whose choice of files waits
  (`waiting_for_choice`): choose them first. `jobs.retry` refuses them with `RequestRefusedError`.
- **To run a completed run again,** with other resources or elsewhere, start a new run from its
  request: the details' button "Run again on…" does it.
- **Only the resources change.** The attempt runs on the same machine, with the same
  environment and command. The inputs are those of the input folder now: send them again with
  `jobs.inputs`.
- **The attempt has folders of its own:** `<workspace>/<run ID>.2/` on the machine, and
  `results/<run ID>.2/` on your computer. The first attempt keeps its folders, its states and
  its results. `records.get(run_id)` gives the last attempt, `records.attempts(run_id)` each
  one.
- **`jobs.retry` starts a job and returns it,** as `jobs.run` does. It checks the request, runs
  `true` on the machine, records the attempt, then sends and launches it. It refuses a machine that
  moved during the checks, as `jobs.run` does. The send waits for the machine's other sends only,
  also while the first attempt's results are retrieved.
- **Once a send's transfer state shows `failed` or `send_canceled`,** `jobs.retry` accepts the run
  again, also while `transfer_ended` runs. It first removes the folder that the send may have left
  on the machine. The job fails when that folder can't be removed, or when its run was launched, or
  taken over and back, since: take the run over to follow it. When another computer or app holds the
  run, it fails with `RunTakenOverError`, and the run is `taken_over`: see
  [Take a run over](app-sessions.md#take-a-run-over).
- **Another computer or session can try the same run again first:** see
  [Several sessions and computers](app-sessions.md#two-sessions-on-one-run).

## Find the runs again after Open

*Open* is ComposeUI's open of a study file. Connect `follow` to the main view's `loaded` signal,
with the study's run IDs, as `App.opened` does. `loaded` comes at Open and at New: each one drops
the session's jobs. Those that act on a run, such as a cancel or a takeover, go on. `follow` starts
the look for the ended runs again.

<!-- not run -->
```python
main_view.loaded.connect(lambda: jobs.follow(model.study.runs.ids()))
```

- **The runs that go on are checked as before:** the checking task of the app's service doesn't
  stop at Open. Waiting runs keep their order, and start when their cores are free. Nothing starts
  while the app is closed.
- **A run whose send the app's stop cut** gets the transfer state `failed`, with the reason "The app
  stopped while it sent the run.", and its folder is removed from the machine. When the machine
  doesn't answer, or another app holds the run folder's lock, the run stays as it is, for the next
  Open. When another computer or app took the run over meanwhile, the run is `taken_over`, and its
  folder stays.
- **A run sent, whose launch the app's stop cut,** gets the execution state `unknown`. The
  checking task reads its folder, and launches it when its cores are free.
- **The retrievals that the app's stop cut go on,** and `transfer_ended` is called again for each
  attempt whose transfer has ended (see
  [Act once the results are back](#act-once-the-results-are-back)).
- **Opening another study doesn't stop a send that goes on,** unless its connection drops: its
  transfer state is then `failed`, or `taken_over` when another computer or app holds the run,
  without another try. A run that still waits for its turn to be sent gets `failed` too, with the
  reason: `jobs.retry` sends it. A run whose checks went on isn't recorded.
- **A run that this session still sends is left alone:** Open drops the start's outcome, and the
  checking task reads the run once it is launched.
- **Runs of other sessions:** see
  [Two sessions on one run](app-sessions.md#two-sessions-on-one-run).

Closing the app cancels its jobs, not its runs: they go on, and the next Open finds them.

## Cancel a run

<!-- not run -->
```python
with refusals_shown():
    job = jobs.cancel(run_id)  # None for a run being sent, and while a cancel of it goes on
    if job is not None:
        job.failed.connect(error)
```

- **The cancel runs in a job.** It returns once the run has ended, then records the state that
  the run ended in: `canceled`, or `completed` when the run ended on its own first.
- **A run being sent is canceled by the job that sends it.** The send stops, the run folder is
  removed, and the transfer state is `send_canceled`: the run never started, and `jobs.retry` can
  send it again. If the machine doesn't answer, the folder may stay there, and the reason says so:
  remove it from the Machines screen, or try the run again: `jobs.retry` removes it first. When
  another computer or app took the run over, its folder stays, the run is `taken_over`, and the job
  that sends it fails with `RunTakenOverError`. When another session of your app took the run over
  again meanwhile, this job fails with `RequestRefusedError`, and the run goes on: cancel it again.
  If the connection is lost, the send can take up to a minute to stop, and it isn't tried again. A
  cancel that comes as the run is launched cancels it on the machine.
- **Only a run that hasn't ended can be canceled.** `can_cancel(record)` says so. `jobs.cancel`
  refuses the others with `RequestRefusedError`. It also refuses a run that another session of
  the app sends, and one whose send was cut: the next Open ends it.
- **Call `jobs.cancel`, not `cancel` of the job that `jobs.run` returns.** That one is for the
  app's stop:
  - while the job checks the machine, it stops the start, and nothing is recorded;
  - while the run waits for its turn to be sent, it fails the run;
  - during the send, it does nothing.
- **A cancel that the connection cuts fails.** The run's state stays as it was: cancel it again.
- **The cancel of a run that another computer or app took over fails,** with `RunTakenOverError`:
  the run goes on, and its transfer state here is `taken_over`. The checking task often says so
  first: `can_cancel` is then false. See [Take a run over](app-sessions.md#take-a-run-over).

## Retrieve the results

`RunJobs` retrieves the results of each run that ends, in a job, with no call of yours: when the
checking task reads the end, after a cancel, after a takeover, and after Open. Each session looks at
the records as they change, and every 2 s: a retrieval that a closed page or window left goes on in
another one. This look reads your computer only, not the machines. A cancel, a takeover, a "Follow
again" or a retrieval goes on when the user opens a study: the session looks again as soon as it
ends. Each session retrieves the ended runs of every study, not only of its own. One session at a
time retrieves a run (see [Two sessions on one run](app-sessions.md#two-sessions-on-one-run)). While
no session is open, such as a web app with no tab, the runs are checked, and the ended ones wait for
a session.

- **The results go to `<input folder>/results/<run ID>/`,** and those of a later attempt to
  `results/<run ID>.2/`. `jobs.results_folder(record)` returns the folder of the record's
  attempt. Only the files of the run's working folder come: the inputs stay behind.
- **The folder of the results can have another name,** such as `RunJobs(..., results="out")`.
  It is one folder's name, at the root of the input folder: `RunJobs` refuses a path. A folder
  of the same name deeper in the input folder is yours: it is sent.
- **The files that your computer retrieved before are left out,** while they are in the run's
  results folder. The machine's `retrieved` file says which they are. A file that you deleted since
  comes again at the next retrieval.
- **Big results wait for the user.** Above the machine's `retrieve_choose_mb`, nothing comes. The
  transfer state is `waiting_for_choice`, and the main view of the session that retrieves the run
  shows "The run … ended: choose the files to retrieve." Then call
  `jobs.retrieve(record.attempt, files)` with the files chosen
  ([`RetrieveDialog`](app-views.md#choose-and-see-the-results) asks the user). The transfer state is
  `waiting_to_retrieve` once the call returns: a Retry asked right after the choice is accepted.
- **The choice always keeps the run's log, `log`, ticked.** Pass `always_retrieve=("*.json",)`
  to `RunJobs` to keep other files ticked too.
- **Each attempt of a run is retrieved apart,** into its own folder. `jobs.transfer_progress`
  gives the bytes of the run's last attempt only: its row shows that attempt. It gives them at
  most about 10 times a second, and once at the end.
- **One big retrieval per machine at a time,** apart from the sends. The others are
  `waiting_to_retrieve`, and their reason says how many transfers come before them. A transfer
  under 5 MB doesn't wait.
- **A dropped connection tries again,** up to 3 times, with a growing wait. So does a run folder
  that another app holds. Then the transfer state is `failed`, with the reason; the run's execution
  state stays as it was.
- **Another error isn't tried again by itself,** such as too little space for the results: the
  transfer state is `failed` at once, with the reason. Call `jobs.retrieve` to try again. When your
  computer can't write the run's record either, such as on a full disk, the state stays as it was.
  The session then tries again by itself, at most about 30 s later.
- **The run folder is removed once every file came here, and is still here,** when the machine's
  `remove_after_retrieval` says so (the default). Each file is in the run's results folder, or in
  the folder of this retrieval (`into=`), with its size on the machine: a file whose size changed
  since keeps the run's folder. So do two results that are one file on your computer, such as `Log`
  and `log` on Windows. The files are put on your disk first: a power cut just after keeps them. A
  run whose request has `keep_on_machine=True` keeps it, such as for a later run that takes its
  files ([Take a file from an earlier run](transfers.md#take-a-file-from-an-earlier-run)). A folder
  whose `request.json` is gone is kept, and a warning is logged.
- **The transfer state is `retrieved` first, then the folder goes,** and
  `removed_from_machine(record)` becomes true. `transfer_ended` gets the record once the removal
  is noted. During the removal, `jobs.retrieve` refuses the run with `RequestRefusedError`:
  every file is here.
- **`removed_from_machine(record)` is true too for a run that the user removed,** whose transfer
  state is `removed`. Use it to hide what your app shows of the run's folder, such as its files.
  False doesn't prove that the folder is there: another computer can have removed it. Nor is a
  removal after the retrieval noted when the app stops just after it.
- **The other end states say why nothing, or not everything, came:** `destination_missing` when the
  input folder, or the one of `into=`, is gone, `partly_retrieved` when a move into place failed,
  `taken_over` when another computer or app holds the run. Retrieve again, with `into=` for another
  folder:

<!-- not run -->
```python
with refusals_shown():
    # None while a retrieval or a takeover goes on
    job = jobs.retrieve(record.attempt, files, into=other_folder)
```

The files come into a folder of the run's own there, named after the attempt, as in a study:
`record.choice.into`. `into=` serves this retrieval only: the run's record keeps its input folder.
When the app stops during the retrieval, another window that is open, or the next Open, goes on with
the same files, in the same place. If `other_folder` is gone by then, the state is
`destination_missing`, or still `retrieved` for a run that was so before. A study whose folder
moved: see
[A study that moved](app-sessions.md#a-study-that-moved).

`can_retrieve(record)` says whether a run can be retrieved now. It accepts a run that has ended,
whose transfer state is `sent`, `waiting_for_choice`, `retrieved`, `partly_retrieved`, `failed`
or `destination_missing`. It refuses a run that is being sent or retrieved, a run that another
computer or app took over, a run removed or abandoned, and a run whose folder was removed after its
retrieval. `jobs.retrieve` refuses those with `RequestRefusedError`.

A run that was `retrieved` stays so when you retrieve it again and that fails, such as when its
folder is gone from the machine. Its `transfer_reason` says why, and the app shows it in a
notification. `record.choice` says where its files are.

**Copies of a run that goes on.** `jobs.copy(run_id, files)` copies its files as they are now
into `results/<run ID>/copies/<local time>/`.

- **The copy isn't a retrieval:** the run and its folder are not changed.
- **`jobs.copies(run_id)` lists the copies,** and `jobs.remove_copies(run_id)` removes them, and
  nothing else of `copies/`, also while the run goes on.
- **A copy and a removal of the copies never overlap:** during a copy, `remove_copies` raises
  `RequestRefusedError`, and during a removal, `copy` returns `None`. This is also true for a copy
  or a removal in another session of the app. Both refuse in the same way during a takeover of the
  run.

### Keep a log of what the app did

A run's record keeps the last error only. Give `RunChecks` the place of each attempt's
`remote.log`, for a diagnostic of a send or a retrieval that failed:

<!-- not run -->
```python
def remote_log(attempt: hpc.Attempt) -> Path:
    folder = logs_folder / attempt.name
    folder.mkdir(exist_ok=True)
    return folder / "remote.log"


CHECKS = RunChecks(records_file, machines, remote_log=remote_log)
```

- **The log holds the commands and the transfers of the run:** the checks of its start, its send,
  launch, cancel, retrievals and copies, with their times and outcomes. See
  [Log a run's commands](runs.md#log-a-runs-commands) for an entry.
- **It starts with the checks made before the run had its ID.** They are written once the run is
  recorded and `add_to_study` has returned. A run refused before that has no log: its job fails
  with the reason.
- **The repeated commands aren't there:** the reads of the states, and the new tries of a run that
  waits for its cores. A try that fails for another reason is there each time. Nor are the live
  log, a takeover, and a removal that the user asks for.
- **`RunJobs` and the checking task call the function in a job's thread,** at each of these steps.
  The function makes the folder: in a folder that doesn't exist, nothing is written, with a
  warning.
- **In the run's input folder, don't make the missing parents.** After the user moves the study,
  they would make its old folder again, and the results would go there.

### Act once the results are back

Give `RunJobs` a function that does your work once a transfer has ended, such as reading the
solver's diagnostic or updating a history:

<!-- not run -->
```python
from pathlib import Path

from composeui_hpc.app import RunRecord


def transfer_ended(record: RunRecord) -> None:
    if record.run.id not in model.study.runs.ids():
        return  # a run of another study, or one that the study never added
    if record.transfer is hpc.TransferState.retrieved:
        into = None if record.choice is None else record.choice.into  # another folder
        read_diagnostic(Path(into or jobs.results_folder(record)))


jobs = RunJobs(main_view, model.runs.records, CHECKS, add_to_study, transfer_ended=transfer_ended)
```

- **It is called for each attempt whose transfer state becomes `retrieved`, `partly_retrieved`,
  `failed`, `send_canceled`, `destination_missing` or `taken_over`,** with its record. A send
  that failed has no `execution`, nor does a `send_canceled` run: it never started. A failed
  retrieval keeps its execution state.
- **For a `taken_over` that the checking task finds, it is called at the next Open only:** that task
  has no session's function to call. A send, a retry, a cancel or a retrieval that finds it calls it
  at once.
- **It is called again each time the attempt comes back to one of these states,** such as a
  failed retrieval retrieved again: `failed`, then `retrieved`.
- **A `retrieved` record with a `transfer_reason`** is one of a run retrieved before, whose new
  retrieval failed. `record.choice` says where its files are: the new place when they all came.
- **`waiting_for_choice` gets no call:** the files come once the user chooses. Nor do `removed`
  and `abandoned`: the user asked for them.
- **It runs in a job's thread,** after the state is written, as `add_to_study` does. Write to a
  ComposeUI database there, never to a view.
- **`follow` calls it again,** in a job, for each attempt of the study whose transfer has ended,
  such as one that ended while the app was closed. So it is called at least once, often more:
  make its work such that a second call does no harm.
- **Closing the app can cut a call,** or stop the calls of `follow`. The next Open calls it
  again.
- **The run may not be in the open study:** a run whose `add_to_study` failed, a run of another
  study that this session retrieved, or a study that Open replaced during the job. Check it, as
  above.
- **An exception that it raises is logged,** and the transfer's state stays as it is.
- **The order of the calls, and the calls of other sessions:** see
  [The calls of `transfer_ended`](app-sessions.md#the-calls-of-transfer_ended).

## Follow a run's log

`jobs.log(run_id)` returns the run's `LogStream`. `stream_log` streams it in a job, until the run
ends. The `RunLog` view runs it for you, as `App.show_log` does. In a job of your own:

<!-- not run -->
```python
from composeui_hpc.app import stream_log

with refusals_shown():
    job = main_view.jobs.start(stream_log, jobs.log(run_id))
    job.progress.connect(show)  # a LogText, a LogReports, a LogConnection, or a LogGone
```

- **The text comes as it is written,** decoded from UTF-8, in `LogText` values.
- **What the solver reports comes apart,** in `LogReports` values: its `hpc.Progress` and its
  `hpc.Metrics`. See [Report the progress of a solver](runs.md#report-the-progress-of-a-solver).
- **A stream that stops goes on from the byte it reached.** While the machine doesn't answer,
  the job reports `LogConnection(ConnectionState.reconnecting)` and tries again, every 30 s at
  most. It reports `connected` once the machine answers again.
- **A run that waits for its cores has no log yet.** The stream waits for it.
- **A run folder that is gone,** such as one removed after its retrieval, holds no more log.
  The rest of the log then comes from its retrieved copy, `results/<run ID>/log`, and the stream
  ends. Without that copy, the job reports `LogGone` and ends, without an error. For a
  run retrieved into another folder with `into=`, the stream looks there first. After
  `jobs.relocate`, the stream looks in the new folder: open the log again.
- **A stream that fails 3 times in a row with nothing new,** while the machine answers, fails
  with its errors. A run that goes on isn't stopped. The log of an ended run is asked for again in
  the same way. Unless you cancel it, a job that ends without an error, and without a
  `LogGone`, has shown the whole log.

## Next

- [The views](app-views.md): the progress of a solver, the details of a run, its attempts
  with Retry, the choice of a machine and its resources, the preview, the confirmations of the
  transfers, the files of a run, and the Machines screen.
- [Several sessions and computers](app-sessions.md): what changes when the app runs in several
  sessions, or the study on several computers.
