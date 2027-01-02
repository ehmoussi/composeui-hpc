# The views

The views of `composeui_hpc.app.views` show the runs, ask the user before a run or a transfer,
and manage the machines. They keep no machine and no record of their own: your app gives them
what to show, and connects their signals to `RunJobs`.

**What the samples use.** The samples continue the minimal app of
[In a ComposeUI app](app.md#a-minimal-app):

- `AppView`, its main view, gets each view as a field.
- `App`, its wiring, gets the methods of each sample. `App.__init__` makes the connections.
- `self.jobs` is its `RunJobs`, `self.model` its model, `self.refusals_shown()` shows a refusal,
  and `self.error` shows an error.
- `self.jobs.provider(machine)` returns the provider of a machine: the object that starts,
  checks and cancels its runs ([Providers](providers.md)). It refuses a machine that the list
  of machines no longer has.
- `self.machines()` returns the machines, as the minimal app's lambda gives them to `RunJobs`.
  Give `RunJobs` `self.machines` in place of the lambda.

The samples add these imports to the minimal app's, and this method to `App`:

<!-- not run -->
```python
from typing import Any, Callable

from composeui_hpc.app import RunRecord
```

<!-- not run -->
```python
def machines(self) -> tuple[hpc.Machine, ...]:
    """Return the machines as machines.json has them now, after the local one."""
    return hpc.load_machines(APP_FOLDER / "machines.json", LOCAL)
```

The reference app, [`examples/app.py`](../../examples/app.py), wires every view of this page. The
images of this page show it, on the web, Qt and Textual.

## Show the runs and their log

The minimal app shows them already: `RunTable` with the study's runs, and `RunLog` with the log
of the run selected. Show the bytes of each transfer in the run's row too:

<!-- not run -->
```python
self.jobs.transfer_progress.connect(main_view.runs.show_progress)
```

The run table of the reference app, with the log of the run selected, which goes on:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The run table on the web](../images/runs-web.png) | ![The run table on Qt](../images/runs-qt.png) | ![The run table on Textual](../images/runs-textual.png) |

- **`RunTable` shows the records that you give it,** a row each, in their order, with the
  number of each run's last attempt. Give it the study's records again after each change.
- **A run of the study that isn't recorded on your computer has no record:** leave it out. Such
  a run comes from a study made on another computer.
- **Each state is in a column of its own:** execution, transfer and connection. "Last seen" is
  the time the execution state was read.
- **A run that waits shows "Waiting for cores",** or "Can't start yet" when its last launch failed,
  such as on a full disk. The details of its attempt give the reason: see
  [The attempts of a run](#the-attempts-of-a-run). On a SLURM cluster, a run in the queue shows
  "Pending", and the same details give SLURM's reason.
- **A run that shows "Running while the app is open" ends with the app.** Only a run on your
  computer under Windows can: see
  [Your computer under Windows](providers.md#your-computer-under-windows).
- **The selection stays on its run** when the records change.
- **"Cancel run" is enabled only for a run that `can_cancel` accepts.** `cancel_clicked` gives the
  run's ID.
- **"Retrieve…" is enabled only for a run that `can_retrieve` accepts.** `retrieve_clicked` gives
  the run's ID: open the choice of its files (see
  [Choose and see the results](#choose-and-see-the-results)).
- **`RunTable.show_progress(run_id, done, total)` shows the bytes of a transfer** in the run's
  row, such as "Retrieving: 40.0 MB / 120.0 MB".
- **`RunLog.follow(stream)` shows a run's log from its start,** in place of the log shown.
  While the stream reconnects, "Connection lost, reconnecting…" shows above the log.
- **A stream that fails shows "The log stopped:" and the reason.** `RunLog.stop()` stops the
  stream and keeps the text, until `follow`, `choose` or another attempt.
- **A log that is nowhere says so:** "No more log: the run folder is gone from the machine, and
  no copy of its log is on this computer."

### The log of each attempt

A run tried again has a log for each attempt. `follow_attempts` shows the last one, with a list
above the log to choose another. Call it in place of `follow`, again after each change of the
records, and remove `show_log` of the minimal app. In `App`:

<!-- not run -->
```python
class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as in the minimal app, without the connection to show_log, then:
        main_view.runs.table.selection_changed.connect(self.show_attempts)
        model.runs.records.changed.connect(self.show_attempts)

    def show_attempts(self) -> None:
        """Show the log of the run selected: of its last attempt, or of the one chosen."""
        run_id = self.main_view.runs.selected_run
        records = () if run_id is None else self.model.runs.records.attempts(run_id)
        self.main_view.log.follow_attempts(records, self.jobs.log)
```

- **The list shows only for a run with several attempts.** The last one is chosen, until the user
  chooses another.
- **The user's choice stays when the records change.** A later attempt shows as it comes, such as
  after a Retry. So does the last attempt of another run selected.
- **`RunLog.choose(number)` chooses an attempt,** as the user does in the list, such as for
  "Log…" of [The attempts of a run](#the-attempts-of-a-run).
- **The log of an attempt is read once it is sent.** Before, or when its send failed or was
  canceled, the view says "No log: this attempt has not been sent." For a run abandoned before its
  state was read, it says so, until "Follow again".
- **A log that `jobs.log` refuses shows why,** such as for a machine removed from the list: you
  don't need `refusals_shown()`. `choose` tries it again, and so does a log that stopped.
- **After Open, call `show_attempts` in `opened`:** Open stops the stream, and the log is read
  again.
- **In a terminal, the list is as wide as the page.** On the web and on Qt, it is as wide as its
  text.

The first attempt of a run tried again, then a log that is gone:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The log of an attempt on the web](../images/run-log-web.png) | ![The log of an attempt on Qt](../images/run-log-qt.png) | ![The log of an attempt on Textual](../images/run-log-textual.png) |

| Web | Qt | Textual |
| --- | --- | --- |
| ![A log gone on the web](../images/log-gone-web.png) | ![A log gone on Qt](../images/log-gone-qt.png) | ![A log gone on Textual](../images/log-gone-textual.png) |

## Show the progress of a solver

`RunProgress` shows what the solver of the run selected reports: its progress, and a curve per
metric. [Report the progress of a solver](runs.md#report-the-progress-of-a-solver) says how a
solver does it. Add the view, and connect it once to the `RunLog` of the page:

<!-- not run -->
```python
from composeui_hpc.app.views import RunProgress


@cui.define_view
class AppView(cui.MainView):
    ...  # the fields of the minimal app, then:
    progress: RunProgress = Factory(RunProgress)


class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as in the minimal app, then:
        main_view.progress.follow(main_view.log)
        # residuals go down by powers of ten
        main_view.progress.chart.y = cui.Axis(cui.T("Residual"), scale=cui.Scale.LOG)
```

To try it with the fake solver, copy `src/composeui_hpc/runner/worker.py` into the case folder as
`composeui_hpc_worker.py`, and add `"report": true` to `case.json`.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The progress of a run on the web](../images/progress-web.png) | ![The progress of a run on Qt](../images/progress-qt.png) | ![The progress of a run on Textual](../images/progress-textual.png) |

- **`RunProgress.follow(log)` shows what the log read by this `RunLog` reports:** the log is read
  once for the two views, also from its retrieved copy.
- **The progress has the same list of attempts as the log.** A choice in one shows in the other, so
  that the curves of an earlier attempt are still there after a Retry. The two views can be in two
  tabs, as in the reference app.
- **"Connection lost, reconnecting…" and the other notices of the log** show above the progress too.
- **New leaves the last run shown:** call `follow_attempts((), self.jobs.log)` once no run is
  selected, as `show_attempts` above does.
- **The console of `RunLog` leaves the reports out,** and the log's file keeps them.
- **The bar shows only when the solver gives its total.** Without it, the step reached shows alone.
- **A curve keeps at most 2000 points.** Past that, one point out of two goes, over the whole curve:
  a short peak can go too. The last point always shows.
- **The first 20 metrics have a curve.**
- **The view draws at most once per second.**

### A solver that writes only text

Write a class that reads a line of your solver's log, and give it to `RunJobs` as `line_reader`,
in `App.__init__`. For the lines of the fake solver, such as `step 3/5 · residual 1.0e-03`:

<!-- not run -->
```python
import re
from typing import Optional


class LineReader:
    """Reads what the lines of one log report."""

    def __call__(self, line: str) -> Optional[hpc.Report]:
        """Return what a line of the solver's log reports, or None."""
        found = re.match(r"step (\d+)/(\d+)", line)
        return hpc.Progress(int(found[1]), int(found[2])) if found else None


class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as in the minimal app, with line_reader:
        self.jobs = RunJobs(
            main_view, model.runs.records, CHECKS, model.study.runs.add, line_reader=LineReader
        )
```

- **Give the class itself, without parentheses.** `RunJobs` refuses a function, an object, or a class
  whose `__init__` needs an argument. The log is read from its start each time that its run is
  selected, and each read makes a new object.
- **An object can keep a value from one line to the next.** For example, the iterations of a solver
  start from 1 again at each time step, and you want one curve over the whole run:

  <!-- not run -->
  ```python
  class LineReader:
      """Reads the residuals of one log, and counts them."""

      def __init__(self) -> None:
          self.count = 0

      def __call__(self, line: str) -> Optional[hpc.Report]:
          """Return the residual of a line, or None."""
          found = re.search(r"residual (\S+)", line)
          if found is None:
              return None
          self.count += 1
          return hpc.Metrics(self.count, {"residual": float(found[1])})
  ```

  Keep the value in `self`. A global variable goes on from the last read, and gives wrong steps.
- **`__call__` returns an `hpc.Progress`, an `hpc.Metrics`** such as
  `hpc.Metrics(3, {"residual": 1e-3})`, or `None` for any other line. The lines that it reads stay
  in the log shown.
- **It is called in a job's thread,** for each line that isn't a report already: never touch a view.
  A line of more than 64 K characters isn't given.
- **An exception that it raises is logged,** also in `__init__`, and the log goes on without your
  object.

## Choose where to run, and see a run

Five more views come before a run, or show one run:

- `MachineSelector`, the choice of a machine and of its environment;
- `ResourcesDialog`, the resources of the request;
- `SubmissionPreview`, the *preview*: the script that starts the run, before anything is sent;
- `RunDetails`, the details of the run selected: who started it, where, its command and its inputs;
- `RunAttempts`, the attempts of this run, each with its states and its log, and Retry.

Put them in your main view:

<!-- not run -->
```python
from composeui_hpc.app.views import (
    MachineSelector,
    ResourcesDialog,
    RunAttempts,
    RunDetails,
    SubmissionPreview,
)


@cui.define_view
class AppView(cui.MainView):
    ...  # the fields of the minimal app, then:
    selector: MachineSelector = Factory(MachineSelector)
    resources: ResourcesDialog = Factory(ResourcesDialog)
    preview: SubmissionPreview = Factory(SubmissionPreview)
    details: RunDetails = Factory(RunDetails)
    attempts: RunAttempts = Factory(RunAttempts)
```

Run now opens the choice of a machine. The app keeps two values while a dialog is open: the
request whose machine is chosen, and the run whose next attempt waits for its resources. Set
each once its dialog is open: a refusal then leaves nothing waiting. In `App`:

<!-- not run -->
```python
import attrs

TESTED = ("1.*",)  # the versions of the solver that your app was tested with


class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as in the minimal app, then:
        self.waiting: Optional[hpc.RunRequest] = None  # the request whose machine is chosen
        self.retrying: Optional[str] = None  # the run whose next attempt waits
        main_view.selector.chosen.connect(self.chosen)
        main_view.resources.chosen.connect(self.resources_chosen)
        main_view.resources.rejected.connect(self.forget_retry)
        main_view.preview.run_clicked.connect(self.send)
        main_view.runs.table.selection_changed.connect(self.show_details)
        model.runs.records.changed.connect(self.show_details)
        details = main_view.details
        details.cancel_clicked.connect(self.cancel)
        details.run_again_clicked.connect(self.choose_machine)
        main_view.attempts.retry_clicked.connect(self.retry)
        main_view.attempts.log_clicked.connect(self.choose_log)

    def start(self) -> None:
        """Choose the machine of a new run of the case's folder."""
        request = hpc.RunRequest(
            machine="",  # chosen next
            environment="",
            command=hpc.Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
            input_folder=hpc.LocalPath(str(CASE_FOLDER)),
        )
        self.choose_machine(request)

    def choose_machine(self, request: hpc.RunRequest) -> None:
        """Open the choice of a machine: a new run's, or a run's for "Run again on…"."""
        choice = None
        if request.machine:  # "Run again on…": the run's machine and environment
            environment = hpc.EnvironmentChoice(request.environment)
            choice = hpc.MachineChoice(request.machine, environment=environment)
        with self.refusals_shown():
            self.main_view.selector.choose(self.machines(), TESTED, choice)
            self.waiting = request

    def chosen(self, machine: str, environment: str) -> None:
        """Edit the resources of the request on the machine chosen."""
        if self.waiting is None:
            return  # a choice from before Open
        request = attrs.evolve(self.waiting, machine=machine, environment=environment)
        self.waiting = None
        with self.refusals_shown():
            self.main_view.resources.edit(request, self.jobs.provider(machine))

    def resources_chosen(self, request: hpc.RunRequest) -> None:
        """Show the script of a new run, or try a run again with the resources chosen."""
        run_id, self.retrying = self.retrying, None
        with self.refusals_shown():
            if run_id is None:
                self.main_view.preview.preview(request, self.jobs.provider(request.machine))
            else:
                job = self.jobs.retry(run_id, request.resources, self.inputs(request))
                if job is not None:
                    job.failed.connect(self.error)

    def inputs(self, request: hpc.RunRequest) -> hpc.FileList:
        """Return the files to send, with the case file as it is now."""
        case_file = Path(request.input_folder) / "case.json"
        return self.jobs.inputs(request).holding([case_file])

    def send(self, request: hpc.RunRequest) -> None:
        """Start the run that the preview shows."""
        with self.refusals_shown():
            self.jobs.run(request, self.inputs(request)).failed.connect(self.error)

    def retry(self, run_id: str) -> None:
        """Edit the resources of the run's next attempt."""
        record = self.model.runs.records.get(run_id)
        with self.refusals_shown():
            provider = self.jobs.provider(record.run.request.machine)
            self.main_view.resources.edit(record.attempt.request, provider)
            self.retrying = run_id  # once the dialog is open: a refusal leaves no retry waiting

    def forget_retry(self) -> None:
        self.retrying = None

    def show_details(self) -> None:
        """Show the details and the attempts of the run selected."""
        run_id = self.main_view.runs.selected_run
        records = () if run_id is None else self.model.runs.records.attempts(run_id)
        self.main_view.details.show(records)
        self.main_view.attempts.show(records)

    def choose_log(self, record: RunRecord) -> None:
        """Show the log of the attempt whose "Log…" the user clicked."""
        self.main_view.log.choose(record.attempt.number)
```

- **`inputs` holds the case file:** the user can edit it while the send waits. `holding` raises
  `InputsError` for a file that isn't among the inputs, and `refusals_shown()` shows it. See
  [Start and follow](app.md#start-and-follow).
- **In `opened`, set `self.waiting` and `self.retrying` to `None`:** a dialog of the study that
  Open replaced leaves nothing waiting.

  <!-- not run -->
  ```python
  def opened(self) -> None:
      """Follow the runs of the study just opened."""
      self.waiting = self.retrying = None
      self.jobs.follow(self.model.study.runs.ids())
      self.show_runs()
  ```

- **`retry` opens the resources at once.** A run whose choice of files waits is refused then:
  the next section opens its choice first.
- **The details' "Abandon run…" and "Follow again"** are in
  [Several sessions and computers](app-sessions.md#abandon-a-run-whose-machine-never-comes-back).

### The choice of a machine

- **`MachineSelector.choose(machines, tested, choice)` opens the choice of a machine,** and
  runs `true` on each machine at once, as Run does. Each machine shows "Checking…", then
  "Reachable", or "Not reachable" with its reason.
- **A machine that doesn't answer is grayed,** and "Choose" refuses it: "Check again" checks
  all the machines again. A machine still checked can be chosen: Run checks it again. Closing
  the dialog stops the checks.
- **`ssh_failure_label(error.kind)` gives the same reason to your own dialogs,** such as "it
  didn't answer", in the app's language. `error` is the `ConnectionFailedError` that fails a run
  whose machine doesn't answer.
- **The environments of the machine selected show their version,** such as `stable — 18.1.4`,
  as Test connection read it. A version that Test connection never read says so.
- **`tested` holds the versions that your app was tested with,** as patterns: `*` stands for any
  text. A version that no pattern matches shows "Not tested with this app.", and can still be
  chosen. Without patterns, no version has a warning.
- **`choice` selects the study's machine and environment** as the dialog opens: the
  `MachineChoice` that the study saved, or a run's for "Run again on…". See
  [A study's choice of machine](machines.md#a-studys-choice-of-machine).
- **The dialog finds it as `match_choice` does:** the machine by host, then by name, and the
  environment by name, then by version. So "Choose" without a click keeps the study's choice
  when both are found.
- **What it selects instead:** without `choice`, or when no machine matches, the first machine
  and its first environment. When the machine matches but no environment does, the machine
  and its first environment.
- **A machine found by name on another host is selected without a word.** Call `match_choice`
  first, and ask the user when its `host_differs` is true.
- **"Choose" emits `chosen`** with the names of the machine and the environment.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The choice of a machine on the web](../images/machine-selector-web.png) | ![The choice of a machine on Qt](../images/machine-selector-qt.png) | ![The choice of a machine on Textual](../images/machine-selector-textual.png) |

### The resources

- **`ResourcesDialog.edit(request, provider)` shows the resources of a request,** to change
  them before it runs:
  - its threads and its MPI ranks;
  - its memory, such as `8 GB` or `512 MB`;
  - its time limit, such as `2 h` or `1 h 30 min`;
  - its allowed cores, such as `40-55`.
- **An empty memory, time limit or allowed cores sets no limit.**
- **The machine checks each change.** A request that it refuses, such as one that takes more
  cores than it has, or allows cores that it hasn't, shows why, and can't continue.
- **"Continue" emits `chosen`** with the request and its new resources.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The resources of a request on the web](../images/resources-dialog-web.png) | ![The resources of a request on Qt](../images/resources-dialog-qt.png) | ![The resources of a request on Textual](../images/resources-dialog-textual.png) |

### The preview

- **`SubmissionPreview.preview(request, provider)` shows the script that starts the run:** `run.sh`
  on a Linux machine or a cluster, `start.json` on your computer under Windows, as the provider's
  `script` writes it. Nothing is sent, and nothing runs on the machine.
- **Only the run's ID and its folder differ:** they are drawn again when the run starts.
- **The user reads, searches and copies the script.** "Run" emits `run_clicked` with the
  request.
- **A request that the machine refuses,** such as for an environment that it lacks, shows why,
  and can't run.
- **The script is 400 pixels high,** 25 rows in a terminal. **Enlarge** makes it fill the page, or
  its dialog on Qt.
- **Set `qt`, `textual` or `web` of a dialog to change the size at which it opens,** such as
  `main_view.preview.qt = cui.QtDialog(size=(1200, 700))`, or `cui.TextualDialog(width=150)`. On Qt,
  a dialog is as high as its content, such as its files, unless you set a height. The user can still
  resize it there. `MachineSelector`, `RetrieveDialog` and `MachinesScreen.kept_inputs` stop at 600
  pixels high: set their `max_height` to change it.
- **The preview stops a double click on Run:** each call of `jobs.run` starts a run.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The preview of a request on the web](../images/submission-preview-web.png) | ![The preview of a request on Qt](../images/submission-preview-qt.png) | ![The preview of a request on Textual](../images/submission-preview-textual.png) |

### The details of a run

- **`RunDetails.show(records)` shows the details of a run,** from the records of its attempts,
  in place of those shown. `show(())` shows no run. The details are who started it, its machine and
  environment, its command, its input folder and what was sent with it. They are the same for every
  attempt.
- **"Cancel run" is enabled only for a run that `can_cancel` accepts.** `cancel_clicked` gives the
  run's ID.
- **"Abandon run…" is enabled while an attempt holds its machine** (`can_abandon`). It asks the
  user first, then `abandon_clicked` gives the run's ID.
- **"Follow again" is enabled for a run abandoned** (`can_follow_again`):
  `follow_again_clicked` gives its ID.
- **"Run again on…" emits `run_again_clicked`** with the request of the run's last attempt:
  choose a machine, change its resources, then start a new run. The first run doesn't change.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The details of a run on the web](../images/run-details-web.png) | ![The details of a run on Qt](../images/run-details-qt.png) | ![The details of a run on Textual](../images/run-details-textual.png) |

### The attempts of a run

- **`RunAttempts.show(records)` lists the attempts of a run,** from the same records, also when it
  has only one. Each row shows the attempt's cores, memory and time limit, its execution state and
  its transfer state.
- **A click on a row opens it on the details of the attempt,** under it, or closes it. In a
  terminal, the details show under the table. They are:
  - its folder, its allowed cores when it has them, and how its memory was capped;
  - the native state, its reason, the exit code and the time the state was read;
  - the reason of the transfer state, and the connection state.
- **The last attempt opens by itself,** and so does a later one that comes. The others stay as the
  user left them.
- **"Log…" gives the record of its attempt** with `log_clicked`: call `RunLog.choose`, and
  show the log's tab if it has one. It is disabled
  while the attempt is being sent, and when its send failed or was canceled: it has no log then. It
  is disabled too for a run abandoned before its state was read, until **Follow again**.
- **"Retrieve…" acts on its attempt too,** once `can_retrieve` accepts it, such as an earlier
  attempt whose retrieval failed: `retrieve_clicked` gives its record.
- **"Retry…" is enabled for a run that `can_retry` accepts,** and for one whose choice of files
  waits: `retry_clicked` gives the run's ID. Open the choice of its files first if it waits,
  then the resources, then call `jobs.retry`. The preview doesn't come: it would draw another
  run's ID.
- **The request state, `cancel_requested`, isn't recorded on your computer:** the attempts don't
  show it.

A failed run tried again, with its two attempts:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The attempts of a run on the web](../images/run-attempts-web.png) | ![The attempts of a run on Qt](../images/run-attempts-qt.png) | ![The attempts of a run on Textual](../images/run-attempts-textual.png) |

## Choose and see the results

Three more views ask the user before a transfer, or show a run's files:

- `SendDialog`, the confirmation before a big send;
- `RetrieveDialog`, the choice of the files to retrieve;
- `RemoteFiles`, the files of the run selected, on its machine.

Put them in your main view:

<!-- not run -->
```python
from composeui_hpc.app.views import RemoteFiles, RetrieveDialog, SendDialog, confirms_send


@cui.define_view
class AppView(cui.MainView):
    ...  # the fields above, then:
    send: SendDialog = Factory(SendDialog)
    choice: RetrieveDialog = Factory(RetrieveDialog)
    files: RemoteFiles = Factory(RemoteFiles)
```

Then extend `App`. `send` now asks before a big send, and `retry` opens the choice of the files
first when it waits:

<!-- not run -->
```python
class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as above, then:
        main_view.send.send_clicked.connect(self.run_inputs)
        main_view.runs.retrieve_clicked.connect(self.choose_run)
        main_view.attempts.retrieve_clicked.connect(self.choose)
        main_view.choice.retrieve_clicked.connect(self.retrieve)
        main_view.choice.rejected.connect(self.forget_retry)
        files = main_view.files
        main_view.runs.table.selection_changed.connect(self.read_selected)
        files.files_wanted.connect(self.read_files)
        files.retrieve_clicked.connect(self.retrieve_files)
        files.copy_clicked.connect(self.copy)
        files.remove_copies_clicked.connect(self.remove_copies)
        files.remove_run_clicked.connect(self.remove_run)

    def send(self, request: hpc.RunRequest) -> None:
        """Start the run that the preview shows: above the machine's limit, ask first."""
        with self.refusals_shown():
            inputs = self.inputs(request)
            machine = next((m for m in self.machines() if m.name == request.machine), None)
            if machine is not None and confirms_send(machine, inputs):
                self.main_view.send.confirm(request, inputs)
            else:
                self.run_inputs(request, inputs)

    def run_inputs(self, request: hpc.RunRequest, inputs: hpc.FileList) -> None:
        """Start a run with the files confirmed."""
        self.jobs.run(request, inputs).failed.connect(self.error)

    def retry(self, run_id: str) -> None:
        """Try a run again: its files first if their choice waits, then its resources."""
        record = self.model.runs.records.get(run_id)
        with self.refusals_shown():
            if record.transfer is hpc.TransferState.waiting_for_choice:
                self.open_choice(record)
            else:
                provider = self.jobs.provider(record.run.request.machine)
                self.main_view.resources.edit(record.attempt.request, provider)
            self.retrying = run_id

    def choose_run(self, run_id: str) -> None:
        self.choose(self.model.runs.records.get(run_id))

    def choose(self, record: RunRecord) -> None:
        """Open the choice of the files to retrieve of an ended run."""
        with self.refusals_shown():
            self.open_choice(record)

    def open_choice(self, record: RunRecord) -> None:
        provider = self.jobs.provider(record.run.request.machine)
        into = self.jobs.results_folder(record)
        self.main_view.choice.choose(record, provider, into, self.jobs.always_retrieve)

    def retrieve(
        self, attempt: hpc.Attempt, files: tuple[hpc.RemoteFile, ...], into: Optional[Path]
    ) -> None:
        """Retrieve the files chosen; a retry that waited for them edits its resources next."""
        with self.refusals_shown():
            self.then_read(attempt.run_id, self.jobs.retrieve(attempt, files, into))
        run_id, self.retrying = self.retrying, None
        if run_id is not None:
            self.retry(run_id)  # sets self.retrying again once the resources are open

    def read_selected(self) -> None:
        run_id = self.main_view.runs.selected_run
        if run_id is None:
            self.main_view.files.clear()
        else:
            self.read_files(run_id)

    def read_files(self, run_id: str) -> None:
        """Read the files of the run on its machine."""
        record = self.model.runs.records.get(run_id)
        with self.refusals_shown():
            provider = self.jobs.provider(record.run.request.machine)
            folder = self.jobs.results_folder(record)
            self.main_view.files.read(record, provider, self.jobs.copies(run_id), folder=folder)

    def retrieve_files(self, attempt: hpc.Attempt, files: tuple[hpc.RemoteFile, ...]) -> None:
        with self.refusals_shown():
            self.then_read(attempt.run_id, self.jobs.retrieve(attempt, files))

    def copy(self, run_id: str, files: tuple[hpc.RemoteFile, ...]) -> None:
        with self.refusals_shown():
            self.then_read(run_id, self.jobs.copy(run_id, files))

    def remove_copies(self, run_id: str) -> None:
        with self.refusals_shown():
            self.then_read(run_id, self.jobs.remove_copies(run_id))

    def remove_run(self, run: hpc.StoredRun) -> None:
        with self.refusals_shown():
            self.then_read(run.attempt.run_id, self.jobs.remove([run]))

    def then_read(self, run_id: str, job: Optional[cui.Job[Any, Any]]) -> None:
        """Read the run's files again once the job ends, if they still show."""
        if job is None:
            return  # a transfer of this run goes on
        job.failed.connect(self.error)
        job.finished.connect(lambda _result: self.read_again(run_id))

    def read_again(self, run_id: str) -> None:
        if self.main_view.runs.selected_run == run_id:
            self.read_files(run_id)
```

### The confirmation before a send

- **`SendDialog` comes before a send above the machine's `send_confirm_mb`.** `confirms_send`
  says whether it must. The dialog shows the total and the 10 biggest files, each ticked.
- **The user unticks the files to leave out:** the total follows. "Send" emits `send_clicked`
  with the request and the files kept.
- **When a run needs each of its files, call `confirm(request, inputs, choosable=False)`.** The
  files then have no box, and all of them go.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The confirmation before a send on the web](../images/send-dialog-web.png) | ![The confirmation before a send on Qt](../images/send-dialog-qt.png) | ![The confirmation before a send on Textual](../images/send-dialog-textual.png) |

### The choice of the results

- **`RetrieveDialog.choose(record, provider, into, always)` reads the files** that your computer
  hasn't retrieved, or that are no longer in `into`, each ticked. The files that `always` matches
  stay ticked.
- **"Retrieve into" holds `into`:** give it `jobs.results_folder(record)`.
- **"Retrieve" refuses nothing ticked, an empty folder, and a run that `can_retrieve` no longer
  accepts.** It emits `retrieve_clicked` with the run's attempt, the files, and the folder:
  `None` when the user kept `into`. In another folder, the run gets a folder of its own.

| Web | Qt | Textual |
| --- | --- | --- |
| ![The choice of the results on the web](../images/retrieve-dialog-web.png) | ![The choice of the results on Qt](../images/retrieve-dialog-qt.png) | ![The choice of the results on Textual](../images/retrieve-dialog-textual.png) |

### The files of a run

- **`RemoteFiles.read(record, provider, copies, folder=...)` shows the run's files on its machine,**
  with "Yes" for those that your computer retrieved. Give it `jobs.copies(run_id)`, and
  `jobs.results_folder(record)` as `folder`: a file that is no longer whole there, nor in the folder
  that the user chose for the last retrieval, no longer shows "Yes". Tick it and click "Retrieve" to
  replace it. Without `folder`, it still shows "Yes". `clear()` shows no run.
- **"Fetch a copy" acts on a run that goes on, "Retrieve" on an ended run,** both on the files
  ticked. The ticks stay when the same run is read again.
- **"Refresh" emits `files_wanted` with the run's ID:** read the run again.
- **Read it again too once a retrieval, a copy or a removal ends:** the files and the buttons
  follow the last read. `then_read` above does it.
- **A run folder that is gone shows "The run's folder is no longer on the machine."** The
  machine isn't asked when `removed_from_machine(record)` is true.
- **`RemoteFiles` has two removals, and both ask first.** "Remove copies" deletes the copies from
  your computer, also while the run goes on.
- **"Remove from the machine…" deletes the folder of an ended run from its machine,** with every
  file, ticked or not. Its question counts the files that aren't whole where they were retrieved:
  they are lost, unless you have them elsewhere. What your computer retrieved stays.

The files of an ended run, two of them not retrieved yet:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The files of an ended run on the web](../images/remote-files-web.png) | ![The files of an ended run on Qt](../images/remote-files-qt.png) | ![The files of an ended run on Textual](../images/remote-files-textual.png) |

The files of a run that goes on, with "Fetch a copy":

| Web | Qt | Textual |
| --- | --- | --- |
| ![The files of a run that goes on on the web](../images/copies-web.png) | ![The files of a run that goes on on Qt](../images/copies-qt.png) | ![The files of a run that goes on on Textual](../images/copies-textual.png) |

## Manage the machines

`MachinesScreen` shows the machines. Under them, two tabs are about the machine selected: the runs
stored on it, and Test connection, which shows each step as it ends. Put the screen in your main
view:

<!-- not run -->
```python
from composeui_hpc.app.views import MachinesScreen


@cui.define_view
class AppView(cui.MainView):
    ...  # the fields above, then:
    machines: MachinesScreen = Factory(MachinesScreen)
```

On Qt, a window opens too small to show the tabs whole. Set a larger size in your main view, such as
`qt = cui.QtWindow(size=(1200, 800))`: the user can still make the window smaller.

`screen.connection` is its `TestConnection`.

Your app holds `machines.json`, the records and `RunJobs`, and connects the views' signals to
them. Give the screen the machines, with the runs that hold each one:

<!-- not run -->
```python
def show_machines(self) -> None:
    """Show the machines, with the runs that hold each one."""
    try:
        machines = self.machines()
    except hpc.MachinesError as error:
        self.main_view.machines.show_error(str(error))
        return
    records = self.model.runs.records
    holding = {m.name: records.holding(m.name) for m in machines}
    retrieved = {m.name: records.retrieved(m.name) for m in machines}
    cannot_start_yet = {m.name: records.cannot_start_yet(m.name) for m in machines}
    followed = {m.name: records.followed(m.name) for m in machines}
    self.main_view.machines.show(
        machines, holding, retrieved, cannot_start_yet=cannot_start_yet, followed=followed
    )
```

- **`RunRecordTable.holding(name)` returns the IDs of the machine's runs that hold it:** those
  that go on, wait, or aren't completely retrieved. A run that the user abandoned or removed, or
  that another computer or app took over, doesn't hold it. `holds_machine(record)` tells it for one
  record.
- **`RunRecordTable.retrieved(name)` returns the names of the machine's attempts whose results
  are retrieved:** their folders' names, `Attempt.name`, such as `<run ID>` or `<run ID>.2`.
- **`RunRecordTable.cannot_start_yet(name)` returns why the machine's waiting attempts can't start
  yet,** by their names: `None` for one that only waits for its cores. The screen shows it
  for these runs, and the reason that the run folder keeps for those of another computer.
- **`RunRecordTable.followed(name)` returns the names of the machine's attempts that your computer
  follows.** Some runs that your computer holds aren't among them, and "Take over" is enabled for
  these runs too:
  - A run whose takeover stopped halfway: the app stopped just after the machine made your computer
    the holder, before it recorded the run.
  - A run whose send the app's stop cut. Only Open ends such a send, and a study that you never
    saved is never opened again.
  - A run whose send failed or was canceled, when the machine didn't answer and its folder stayed.
  - A run of another app on your computer.

  Without `followed`, it is enabled only for the runs that another computer holds, and for those
  that another app on your computer took over.

The Machines screen, with the runs stored on the machine selected:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The Machines screen on the web](../images/machines-web.png) | ![The Machines screen on Qt](../images/machines-qt.png) | ![The Machines screen on Textual](../images/machines-textual.png) |

Then connect the signals. `self.hooks` is your app's part of Test connection: its version probe
and its extra checks, such as the reference app's `Hooks()`. See
[The three hooks of an app](core-concepts.md#the-three-hooks-of-an-app). "Take over" is wired
in [Take a run over](app-sessions.md#take-a-run-over).

<!-- not run -->
```python
class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as above, then:
        self.hooks: Optional[hpc.CheckHooks] = None  # your app's, such as the reference app's
        screen = main_view.machines
        screen.machine_saved.connect(self.save_machine)
        screen.machine_removed.connect(self.remove_machine)
        screen.test_clicked.connect(self.test)
        screen.stored_runs_wanted.connect(self.read_stored)
        screen.remove_runs_clicked.connect(self.remove_runs)
        screen.remove_retrieved_clicked.connect(self.remove_retrieved)
        screen.connection.versions_found.connect(self.save_versions)
        screen.connection.cores_found.connect(screen.show_cores)
        model.runs.records.changed.connect(self.show_machines)
        self.show_machines()

    def update(self, change: Callable[[tuple[hpc.Machine, ...]], list[hpc.Machine]]) -> None:
        hpc.update_machines(APP_FOLDER / "machines.json", LOCAL, change)
        self.show_machines()

    def save_machine(self, old: Optional[str], machine: hpc.Machine) -> None:
        """Save a machine added, imported or edited: old is None for a new machine."""

        def change(machines: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
            if old is None:
                return [*machines, machine]
            current = next(m for m in machines if m.name == old)
            hpc.check_change(current, machine, self.model.runs.records.holding(old))
            return [machine if m.name == old else m for m in machines]

        try:
            self.update(change)
        except hpc.MachinesError as error:
            raise cui.RefusedError(str(error)) from error  # the dialog shows it, and stays open
        if old is None:
            self.test(machine)

    def remove_machine(self, name: str) -> None:
        """Remove a machine that no run holds."""

        def change(machines: tuple[hpc.Machine, ...]) -> list[hpc.Machine]:
            current = next(m for m in machines if m.name == name)
            hpc.check_change(current, None, self.model.runs.records.holding(name))
            return [m for m in machines if m.name != name]

        try:
            self.update(change)
        except hpc.MachinesError as error:
            self.main_view.machines.show_error(str(error))

    def test(self, machine: hpc.Machine) -> None:
        self.main_view.machines.connection.start(machine, self.hooks)

    def save_versions(self, name: str, versions: dict[str, str]) -> None:
        """Save the versions that Test connection found."""
        self.update(
            lambda ms: [hpc.with_versions(m, versions) if m.name == name else m for m in ms]
        )

    def read_stored(self, name: str) -> None:
        """Read the runs stored on a machine."""
        try:
            provider = self.jobs.provider(name)
        except (hpc.RequestRefusedError, hpc.MachinesError) as error:
            self.main_view.machines.show_error(str(error))
            return
        self.main_view.machines.read_stored(provider)

    def remove_runs(self, runs: tuple[hpc.StoredRun, ...]) -> None:
        self.then_refresh(self.jobs.remove(runs))

    def remove_retrieved(self, runs: tuple[hpc.StoredRun, ...]) -> None:
        self.then_refresh(self.jobs.remove_retrieved(runs))

    def then_refresh(self, job: cui.Job[Any, Any]) -> None:
        """Read the runs of the machine again once the job ends."""
        job.finished.connect(lambda _result: self.main_view.machines.refresh())
        job.failed.connect(self.refresh_failed)

    def refresh_failed(self, error: Exception) -> None:
        self.main_view.machines.show_error(str(error))
        self.main_view.machines.refresh()
```

### The dialog of a machine

- **"Add…", "Edit…" and "Import…" open one dialog.** "Import…" fills it with the shared
  settings of the file; the user fills in the user name, workspace and cores, or the account of a
  SLURM cluster.
- **"Save" checks the fields:** a name, an address, a workspace, folders that start with `/`, a
  core list, environments with a name and a folder each. Then the screen emits
  `machine_saved`. After an add or an import, start Test connection on the new machine, as
  `save_machine` does.
- **The dialog has a tab per topic.** It opens on Connection.
  - **Connection** holds the name, the kind (SSH or SLURM), the address, the workspace and the
    temporary folder. An SSH machine then has its cores and its memory cgroup. A SLURM cluster has
    its partition, account, QOS, constraint and other options of `sbatch`.
  - **Environments** holds a table, a row per environment, whose name and folder the user edits
    in place. The setup lines of the row selected are under it.
  - **Transfers** holds the compression, the sizes above which a send or a retrieval asks first,
    the removal after retrieval, "Warn when the workspace passes", in GB, and "Keep big inputs for
    the next runs, up to", in GB.
- **The dialog of a machine with runs locks its name, kind, address and workspace,** and names the
  runs. Remove is disabled.
- **A run can start while the dialog is open:** check again with `check_change` in
  `update_machines`, as `save_machine` does. A `RefusedError` from `save_machine` keeps the
  dialog open, with its message.
- **A machine can change while a run starts on it:** the job of `jobs.run` then fails with
  `RequestRefusedError`, and nothing is sent. So do those of `jobs.retry`, `jobs.take_over` and
  `jobs.follow_again`. This covers the name, address, workspace and kind, and the removal of the
  machine. For a run or a retry, the user tries again. For a takeover or "Follow again", the user
  first gives the machine its old settings back: the run is there.
- **"Remove" asks first.** `machine_removed` gives the machine's name. A refusal that your app
  shows with `screen.show_error` appears above the machines.
- **The runs of a removed machine stay in the run table.** A machine whose runs are all
  retrieved can be removed. Then `jobs.provider` and `jobs.log` refuse its runs with
  `RequestRefusedError`, and so do Retry and Retrieve: `refusals_shown()` shows the refusal.
- **"Export…" gives a file, `<name>.json`,** with `export_machine`'s text. The local machine
  can't be exported or removed. A WSL machine can't be edited in this version.
- **"Edit…" on the local machine changes its workspace, cores and environments only.** The other
  fields are locked, and the dialog says so.
- **`machine_saved` gives the local machine edited:** `update_machines` saves what differs from
  the app's (see [The local machine's settings](machines.md#the-local-machines-settings)). Its
  refusal of an environment that the app gives keeps the dialog open, with its message. The
  local machine's folders may start with a drive, such as `C:/`.

The dialog of Edit, on its Connection tab and its Environments tab:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The dialog of a machine on the web](../images/machine-dialog-web.png) | ![The dialog of a machine on Qt](../images/machine-dialog-qt.png) | ![The dialog of a machine on Textual](../images/machine-dialog-textual.png) |

| Web | Qt | Textual |
| --- | --- | --- |
| ![The environments of a machine on the web](../images/machine-environments-web.png) | ![The environments of a machine on Qt](../images/machine-environments-qt.png) | ![The environments of a machine on Textual](../images/machine-environments-textual.png) |

### Test connection

- **A test opens the tab "Test connection", and selects its machine** when it isn't, such as one
  just added.
- **The result goes when the user selects another machine, or edits this one.** A test that goes on
  stops. The tab stays open, for the test of the next machine. A connection opened by "Log in…"
  stays open too: test the machine again to see "Disconnect". A study keeps neither the result nor the machine selected.
- **Test connection stops at the first failure.** Each command of a help shows in a field: the
  user selects it and copies it. Stop ends the test once its step has ended.
- **A successful test emits `versions_found`** with the machine's name and the versions found.
  The view shows the versions that changed since the last test: save them with `with_versions`.
- **Of the local machine, the versions of the user's environments, own or edited, are saved.**
  A version read for an environment that the app gives without one is saved too, while that
  environment's folder and setup lines stay the same. A version that the app gives wins.
- **A machine without a core list shows the cores that its account may use,** such as
  `all — 0-5`, once Test connection has read them.
- **`cores_found` gives the machine tested and these cores,** even when a later step fails, but
  not after Stop: give them to `screen.show_cores`.
- **The screen keeps the cores until the app closes,** not in `machines.json`: a container's
  cores can change at each start. They leave the table when the machine gets another address
  or a core list.

Test connection on the local machine:

| Web | Qt | Textual |
| --- | --- | --- |
| ![Test connection on the web](../images/test-connection-web.png) | ![Test connection on Qt](../images/test-connection-qt.png) | ![Test connection on Textual](../images/test-connection-textual.png) |

### Log in and install a key from Test connection

An app that runs on its user's computer can let them log in from Test connection, on Linux and
macOS:

<!-- not run -->
```python
class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as above, then:
        on_the_web = cui.current_backend() is cui.RendererType.WEB
        main_view.machines.connection.can_log_in = not on_the_web
```

Buttons then show under the result of a test, when they can help:

- **"Log in…"** opens a connection that stays open, as `open_connection` does. It shows when the
  machine refuses the login, asks for a person, or is unknown, when the key is locked, and when a
  gateway closes the connection.
- **"Install my key…"** calls `install_key`. It shows in the same cases, except for a locked key. It
  also shows while a connection that a person opened is in use.
- **"Disconnect"** calls `close_connection`. It shows while a connection that a person opened is in
  use. A command or a transfer that uses it fails. Then "Log in…" and "Install my key…" show.

When the user has only to log in, the result is a warning that names the button, such as "This
computer has never connected to server. Click “Log in…” to check its fingerprint and log in." The
command for a terminal shows only without the buttons.

Each question of `ssh` opens a window, such as the password, then the code:

| Web | Qt | Textual |
| --- | --- | --- |
| ![The question of a password on the web](../images/login-dialog-web.png) | ![The question of a password on Qt](../images/login-dialog-qt.png) | ![The question of a password on Textual](../images/login-dialog-textual.png) |

- **The answer is hidden, unless the user clicks the button that shows it.** It leaves the field as
  soon as the user sends it. The study never holds it.
- **For a machine never seen before, the window shows the fingerprint of its key.** The user
  compares it with the one that the machine's administrator gives, then clicks "Trust this
  machine". "Cancel" is the default button.
- **After a login that works, the test starts again.** Once the key alone is enough, no button
  shows.
- **"Cancel" ends the login at once.** "Stop", between two questions, ends it at the next question,
  or when the `ssh` that runs ends: 120 s at most for each step. When the login works before that,
  the connection stays open and the test starts again: "Disconnect" closes it.
- **Another machine selected, New and Open close the question,** and end the login.
- **Leave `can_log_in` at `False` in a web app:** the connection is the server's, and every user of
  the app would use it. `App.__init__`, above, asks for the app's backend. In a class body,
  `cui.current_backend()` is still `None`, and the web would get the buttons.
- **On Windows, no button shows:** its `ssh` can't keep a connection open. Test connection shows the
  command that installs the key.
- **These buttons are in Test connection only.** When the connection that a person opened drops, the
  runs of the machine show "Connection lost", without the reason. The machine selector says "it
  needs you to log in". Tell the user to run Test connection, which then shows "Log in…".

See [Limits of the login](test-connection.md#limits-of-the-login).

### The runs stored on a machine

The screen asks for the runs when a machine is selected, with `stored_runs_wanted`. Give it the
machine's provider, as `read_stored` does: it reads the runs in a job. Another machine selected
cancels the read.

- **A machine that only needs a login says so in a warning:** "Log in to server to see its runs:
  click “Test connection”." It is no error: each new machine starts there. Other failures of `ssh`
  show their reason in red, such as "it didn't answer". The app's log gets a line for each, without
  a traceback. The screen asks for the runs again once the test logs in.
- **The screen asks for the runs again by itself** when one of its runs starts, is retrieved or
  leaves the machine: call `show` at each change of the records, as `App.__init__` does above.
  Between two reads, the state shown can be late: the run table follows a run live. When the machine
  doesn't answer, the screen waits for "Refresh".
- **An empty list says why:** "No run folder on server now. A run leaves the machine once its
  results are on your computer." The run table still has the run. Without `remove_after_retrieval`,
  it says "No run on this machine."
- **One table shows the run folders, sorted by name:** by label, then by date. A folder that can't
  be read, such as one from a newer version, has its reason in the "Problem" column. So does a run
  that can't start yet, such as on a full disk: it shows "Can't start yet". The run folder keeps the
  reason, so a run launched from another computer shows it too.
- **The screen reads the sizes of the folders too,** and shows the workspace's total under the
  table, such as "Your workspace on server holds 12.0 GB." Above the machine's "Warn when the
  workspace passes", it says so as a warning, and asks the user to remove what they no longer
  need. The text also gives the part of the inputs that the machine keeps, if any.
- **"Remove kept inputs…" lists the studies whose inputs the machine keeps,** the last used first:
  the input folder of their runs, their size, their last use, and the computer of the folder. The
  user ticks those to remove, and sees the space that this frees. An input that a study not ticked
  shares stays, so it frees nothing. See
  [Remove the inputs of a study](transfers.md#remove-the-inputs-of-a-study).
- **The user finds a study among many** with a search, by its folder or its computer, or with a
  click on the header of a column, which sorts them. A study stays ticked while the search hides it,
  and the removal takes it too: the text above the list says how many are hidden, such as "Studies
  ticked: 2, 1 hidden by the search". The box of the header ticks only the studies shown. "Enlarge"
  shows the list in the whole window. In a terminal, ComposeUI 0.7.0 updates this text at the next
  tick, not during the search.
- **The screen removes these inputs itself** in a job, and reads the sizes again: your app has
  nothing to connect. The button is disabled when the machine keeps none, while the sizes are first
  read, during a removal, and always for your computer. When the sizes can't be read, it is enabled.
- **"Remove runs" acts on runs that your computer holds and that have ended,** and that no other app
  on your computer took over. It asks first,
  then emits `remove_runs_clicked`. `jobs.remove(runs)` removes them in a job.
- **A run that the machine refuses stays,** such as one taken over since the read. The job fails
  with the first refusal, after it removes the others. The record of each removed run gets the
  transfer state `removed`.
- **"Take over" acts on one run that another computer holds,** or that yours holds without following
  it (`followed`). Connect `take_over_clicked` to a function that gives the run a folder: see
  [Take a run over](app-sessions.md#take-a-run-over). A run of another app on your computer, whose
  workspace is the same, is in the second case: that app loses the run. A run that another app took
  over says so in its "Problem", and can only be taken over again.
- **"Remove all retrieved" acts on the runs shown that your computer can remove and whose
  results it retrieved.** It asks first, then emits `remove_retrieved_clicked` with them.
- **`jobs.remove_retrieved(runs)` looks for the results on your computer first.** A run stays on its
  machine when a file retrieved from it is whole neither in the run's results folder, nor in the
  folder that the user chose for its last retrieval. So does a run that a session retrieves, or
  whose `retrieved` file can't be read. The job removes the others, then fails with
  `RequestRefusedError`, which names each run that stays, with the reason. "Remove runs" still
  removes them.
- **Read the runs again with `screen.refresh()` once a job ends,** as `then_refresh` does.
