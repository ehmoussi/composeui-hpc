# Several sessions and computers

A study can live longer than one session of the app, and on more than one computer:

- **A machine stops answering for good,** such as a server shut down: its runs hold it.
- **The user moves the study's folder,** and the results must come to the new place.
- **The user opens the study on another computer,** and takes a run over from there.
- **Two sessions of the app follow the same run,** such as two tabs of the web app, or a web
  app and a Qt app on one computer.

This page says what the app layer does in each case, and what your app wires.

**What the samples use.** The samples continue the app of [The views](app-views.md): methods
of its `App`, which connects them in `__init__`. `self.jobs` is its `RunJobs`, and
`self.refusals_shown()` shows a refusal. *A session* is one main view with its model: the web
app has one per tab of the browser, and a Qt or Textual app has one. Each session has its own
`RunJobs`, and every session on your computer shares the run records.

## Abandon a run whose machine never comes back

A run holds its machine until it is retrieved. Such a run can't be canceled or retrieved while
its machine doesn't answer, and the machine can't be removed while a run holds it. The details
of a run have "Abandon run…" and "Follow again" for this case
([The details of a run](app-views.md#the-details-of-a-run)):

<!-- not run -->
```python
class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as in The views, then:
        main_view.details.abandon_clicked.connect(self.abandon)
        main_view.details.follow_again_clicked.connect(self.follow_again)

    def abandon(self, run_id: str) -> None:
        """Stop following a run, such as one whose machine no longer answers."""
        with self.refusals_shown():
            self.jobs.abandon(run_id)

    def follow_again(self, run_id: str) -> None:
        """Follow an abandoned run again, once its machine answers."""
        with self.refusals_shown():
            self.jobs.follow_again(run_id).failed.connect(self.error)
```

`jobs.abandon(run_id)` stops following the run: each attempt that holds the machine
(`can_abandon`) gets the transfer state `abandoned`.

- **Nothing is done on the machine.** The run and its folder stay there. The execution state
  stays the last one read, such as `running`: abandoning a run never fails it.
- **An abandoned run is left alone,** also after Open. A check that reads its machine after the
  abandon doesn't check, launch or retrieve it, and it can't be canceled. It no longer holds
  its machine.
- **`jobs.abandon` refuses a run that its `RunJobs` sends or retrieves now,** and a run that
  holds nothing, with `RequestRefusedError`.
- **Another session has its own `RunJobs`:** its send or retrieval of the run goes on, and
  leaves the run abandoned.
- **A run of another study can hold the machine too.** Its ID shows in the refusal of the
  machine's removal: abandon it from that study.

`jobs.follow_again(run_id)` follows the run again in a job, once the machine answers. The job
reads the folders of the run's abandoned attempts first:

- **An attempt that your computer still holds is `sent` again,** then checked to its end and
  retrieved.
- **One that another computer or app took over meanwhile is `taken_over`.**
- **One whose send was cut, and that your computer holds, ends as Open ends it:** `failed`, and its
  folder removed. If all its inputs were sent, or the run was launched or taken over, before the
  app stopped, it is `sent` again instead. It starts if all its inputs were sent. Otherwise, cancel
  it, then remove it.
- **The job fails, and the run stays `abandoned`,** when the machine isn't in the list, doesn't
  answer, or no longer has the folder of a run whose state was read. It fails too while another
  session or app of your computer still sends the run. For a run whose state was never read, it
  also fails while another app locks the run folder, such as for a retrieval. Follow the run again
  once that has ended.
- **It fails too when the machine moves meanwhile:** its name, address, workspace or kind changes,
  or it is removed. The attempts that the job would follow stay `abandoned`. Follow the run again
  once the machine has its old settings back.

## A study that moved

When the user moved the study's folder after Run, give the run its new place, then retrieve it
as any run:

<!-- not run -->
```python
self.jobs.relocate(record.run.id, new_folder)
job = self.jobs.retrieve(record.attempt, files)  # into <new_folder>/results/<run ID>/
```

- **Every later step uses the new folder:** the retrievals, the copies, the retrieved log, and
  the request of the next attempt. It holds for all the attempts of the run, and after Open.
- **Only the record changes.** No file moves, and nothing is retrieved by the call.
- **The external inputs keep their paths:** a retry doesn't find those that moved too.
- **It works during the run too,** while the run computes or waits for its cores. A run taken
  over from another computer gets its folder from `jobs.take_over` (see
  [Take a run over](#take-a-run-over)).
- **`jobs.relocate` refuses a run that is being sent, retrieved, copied or taken over,** with
  `RequestRefusedError`: wait for the end of the transfer. This is also true when another session
  of the app retrieves, copies or takes over the run: its files would go to the old folder.
- **Once the transfer state shows that the transfer has ended,** such as `destination_missing` or
  `failed`, the call is accepted, also while `transfer_ended` runs. One exception: when another
  session of the app retrieved the run, the call is refused until that session has also removed the
  run's folder from the machine.
- **`jobs.relocate` raises `DestinationMissingError`** when the new folder doesn't exist, and
  `KeyError` for a run that isn't recorded.
- **When the study opens from its new place, call `jobs.relocate` before `jobs.follow`.**
  `follow` starts the retrievals at once, also one that the app's stop cut: they then go to the
  new folder. A cut retrieval into another folder, chosen with `into=`, still goes on there.

## Take a run over

A run belongs to the computer that holds it: only that computer checks, cancels and retrieves
it. A user who opens the study on another computer, such as their laptop after their
workstation, *takes the run over* from the Machines screen: "Take over" in
[The runs stored on a machine](app-views.md#the-runs-stored-on-a-machine).

The run's request names the study's folder on the computer that started it. This path can be
missing on your computer, or hold another study. So `jobs.take_over` needs a folder of yours,
such as the open study's, or one that the user chooses:

<!-- not run -->
```python
class App:
    def __init__(self, main_view: AppView, model: Model) -> None:
        ...  # as in The views, then:
        main_view.machines.take_over_clicked.connect(self.take_over)

    def take_over(self, run: hpc.StoredRun) -> None:
        """Take over a run of the Machines screen, and add it to the study."""
        with self.refusals_shown():
            try:
                # the results come back into <CASE_FOLDER>/results/<run ID>/
                job = self.jobs.take_over(run, CASE_FOLDER)
            except hpc.DestinationMissingError as error:  # the folder isn't on this computer
                self.error(error)
                return
            self.then_refresh(job)
```

The job takes the run over, records it with this folder, and calls `add_to_study`. Only then
does it read the run's state. A session retrieves the run once it has ended. A run that has already
ended is retrieved as soon as the job ends, also when the user opens a study meanwhile.

- **`add_to_study=` gives the call a function of its own,** as for `jobs.run`. Write there what
  your app keeps of a run: it ends before anything is retrieved, and before `transfer_ended` is
  called.
- **When `add_to_study` raises, the job fails and nothing is retrieved.** Your computer holds the
  run then. Take it over again. "Take over" stays enabled for it when the screen has the records'
  `followed`, as in [Manage the machines](app-views.md#manage-the-machines). When the
  records still follow the run, such as before a check read the other computer's takeover, the
  button is disabled: call `jobs.take_over` again with the same run.
- **`jobs.take_over` raises `DestinationMissingError`** when the folder doesn't exist. It raises
  `RequestRefusedError` while the app sends, retrieves, copies or takes over the run, and while
  another session of the app retrieves, copies or takes it over. The other computer then still holds
  the run.
- **The job fails with `RequestRefusedError` when the machine moves meanwhile:** its name, address,
  workspace or kind changes, or it is removed. The records are as before, but your computer holds
  the run. Take it over again once the machine has its old settings back.
- **A run that your computer recorded before keeps its record,** such as one that it started.
  The folder becomes the input folder of all its attempts, as with `jobs.relocate`. Its transfer
  state is `sent` again.
- **No file moves.** The files that your computer retrieved before into another folder come again,
  into the new one. The run's folder stays on the machine until every file is there.

**Two different apps on one computer.** Each app has its own records. When they share a workspace,
one can take over a run of the other, from the Machines screen. The run is then its own: the other
app shows it as `taken_over`, and can't retrieve, cancel or remove it, until it takes the run over
again. An app is known by the path of its records' file: when this file moves, the runs that the app
had taken over show as `taken_over`, and the user takes them over again. Version 0.1.0 doesn't know
this rule: update ComposeUI HPC in both apps.

**On the computer that lost the run.** Its checking task reads which computer holds each run. At its
next read, a run that another computer or app took over gets the transfer state `taken_over`, before
it ends. The app's `transfer_ended` is called for it at the next Open: the checking task runs in the
app's service, outside any session. A send, a retry, a cancel or a retrieval can find it first:
`transfer_ended` is then called at once.

- **The checking task no longer checks or launches the run.** The run goes on for the other
  computer.
- **The run can't be canceled here.** A cancel that comes before the checking task's read fails
  with `RunTakenOverError`.
- **It can't be tried again here, nor retrieved:** `can_retry` and `can_retrieve` refuse it.
- **It no longer holds its machine,** so the machine can be removed.
- **A send that fails can't always tell.** When the machine doesn't answer after it either, the run
  is `failed` here. Retry asks the machine first. When another computer holds the run, no attempt
  starts: the job of `jobs.retry` fails with `RunTakenOverError`, and the run is `taken_over`.
- **A run that the other computer has removed isn't sent again,** canceled or retrieved. The machine
  refuses the send's next try, and the run is `failed` here, with the reason. Retry makes a new
  attempt, which computes the run again: nothing here says how the first one ended.

## Two sessions on one run

The sessions of the app on your computer share the run records. Each session has its own
`RunJobs`. The checking tasks are the app's, in its service: one per machine, whatever the number
of sessions. Two windows of the desktop app share the records too, and count as one app. Each has
its own checking tasks.

**A claim keeps one transfer to one session.** A session that sends, launches or retrieves an
attempt holds the attempt's *claim* until the transfer's last state is written.

- **A retrieval that removes the run's folder holds the claim** until the folder is removed from
  the machine.
- **A takeover holds the claim too,** until the run is recorded with its new folder. When its
  session closes meanwhile, such as a web page, the takeover goes on. Another session of the web app
  then retrieves a run that has ended as soon as the takeover ends. Another window of the desktop
  app does so about 2 s later.
- **A copy, or a removal of the copies, holds another claim:** a run can end, and be retrieved,
  during its copy.
- **A claim is a file in the folder `<records' file>-transfers`,** beside the records' file.
- **The system releases the claim if that app crashes:** at once on Linux, maybe a little later
  on Windows. The transfer is then a cut one. A cut send ends at the next Open. A cut retrieval
  goes on in another session or window that is open, about 2 s later, or at the next Open.

**What the other sessions do meanwhile.**

- **Open leaves the attempt alone** while another session or window of the app sends,
  launches or retrieves it.
- **`jobs.cancel` refuses a run that another session sends.**
- **Another session or window of the app can try the same run again at the same time.** The
  first one sends the attempt. The job of the other fails with `RequestRefusedError`: "Another
  session or app on this computer is sending the run <run ID>.2." When the first one's send
  ended a moment before, the message says that it "has just started" the run.
- **Another computer can try the same run again first.** Its attempt's folder is then on the
  machine: the retry is refused, and nothing of it stays recorded here. Take the other
  computer's attempt over from the Machines screen to follow it. When it goes on with an earlier
  attempt, or has made a later one, the machine refuses this one: the job fails, and the attempt
  stays recorded as `failed`, with the reason.
- **An abandon or a removal in another session** gets no call of `transfer_ended` here: the user
  asked for it.

**When a newer version of your app updates the records.** A window of the old version can still be
open. It then no longer reads or writes the records, and its checking tasks stop. ComposeUI asks the
user to restart the app.

- **The runs go on,** on their machines. The new version checks them.
- **A send or a retrieval of the old window is then a cut one,** once its job has stopped. A cut
  send ends at the next Open of the new version. A cut retrieval goes on there.
- **For a web app, restart the server:** its sessions share one process.
- **Version 0.1.0 doesn't know this rule:** close its windows before you update your app.

## The calls of `transfer_ended`

[Act once the results are back](app.md#act-once-the-results-are-back) gives `RunJobs` the
function `transfer_ended`. These rules say when it is called, and in which order.

- **The calls of a run come one at a time, in the order of its states,** each with the record
  as it was then. The calls of two runs can run at once, in two jobs.
- **A retrieval doesn't keep its run during the call.** Once its state shows, the user can act
  on the run, such as "Retrieve into…" for a folder gone. That retrieval's call then comes after
  this one.
- **A transfer that Open drops still calls it when it ends.**
- **The checking task calls no session's function:** a run that it finds `taken_over` gets its
  call at the next Open.
- **Another session's jobs call that session's function.** A second session on the same study
  gets the call at its next Open. Use `model.runs.records.changed`, the signal of the
  `RunRecordTable`, to see the change earlier.
