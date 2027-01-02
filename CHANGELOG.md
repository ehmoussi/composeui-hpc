# Changelog

The changes of each version of ComposeUI HPC that its users see. The API can change in any
release until version 1.0.

## [Unreleased]

### Added

- **Runs on a SLURM cluster.** Give a machine the kind `hpc.Slurm`, with the address of its login
  node and, if the cluster needs them, a partition, an account, a QOS, a constraint or other options
  of `sbatch`. `provider_for` gives it the new `SlurmProvider`: a run waits in SLURM's queue as
  `pending`, with SLURM's reason, and has the same states, log, cancel and results as elsewhere.
  Test connection tries the machine's options in the new step `CheckStep.scheduler`, and the
  Machines screen adds and edits clusters. The cluster needs SLURM 17.11.1 or newer. Give
  `SharedMachine.to_machine` the new argument `account` when you import a cluster: an export leaves
  it out. An older version leaves alone a `machines.json` that has a cluster, and the runs of a
  cluster.
- **Log in to a server or a cluster that asks for a password or a code.** The new
  `hpc.open_connection` gives your app each question of `ssh`, an `hpc.LoginQuestion`, and keeps the
  connection open for the commands that follow, also when the app closes, until 8 hours pass without
  use. No answer is kept. Once a person had to answer, no command of a run tries to log in by
  itself: without the connection, it fails with the new `SSHErrorKind.login_needed`, which Test
  connection and the machine selector explain. `hpc.close_connection` closes it. In your app's
  tests, `FakeSSH.require_login` makes the fake `ssh` ask. On Windows, whose `ssh` can't keep a
  connection open, a key is still needed.
- **Install your key on a machine from the app.** The new `hpc.install_key` asks for the password or
  the code once, adds your key to the account of the machine, and returns `True` when the key alone
  logs in. Without a key, it makes one without a passphrase. It never changes a key that exists. On
  Windows, install the key with the command that Test connection shows.
- **Log in and install your key from Test connection.** With `can_log_in` of `TestConnection`, the
  buttons "Log in…", "Install my key…" and "Disconnect" show when they can help. Each question of
  `ssh` opens a window: a hidden field for a password or a code, and the fingerprint of a machine
  never seen before. The result names the button to click when a login is all it takes. After a
  login that works, the test starts again. By default, no button shows:
  in a web app, the connection would serve every user. On Windows, none shows either.
- **An input file that the machine already has isn't sent again.** An SSH machine or a SLURM cluster
  keeps the inputs of 1 MB or more in the hidden folder `.inputs` of its workspace, and gives each
  run a copy of its own. The new setting `keep_inputs_gb` of `Machine`, also in the Machines screen,
  limits them to 10 GB by default. Set it to 0 to keep none: the next send removes those already
  there. The Machines screen shows the space that they take. Its new button "Remove kept inputs…"
  lists the studies, by their input folder, and removes the inputs of those that you tick; a search
  finds one among many. A script calls the new `Provider.kept_inputs`, which returns a `KeptStudy`
  for each, and `Provider.remove_kept_inputs`. The new `StoredSizes.kept_inputs` gives the space that
  they take. An older version leaves alone a `machines.json` with another limit than the default.
- **A solver reports its progress and its metrics,** which the new view `RunProgress` shows live: a
  bar, and a curve per metric. The solver calls `report_progress` and `report_metrics` of
  `composeui_hpc.runner.worker`, a file to copy beside it, which uses the standard library only,
  or prints the same lines in any language. They go through the run's log, on every kind of
  machine. Connect the view once to your `RunLog`, with `RunProgress.follow`. The log shown leaves
  these lines out, and its new signal `RunLog.reported` gives them to a view of your own.
- **The log and the progress of each attempt of a run.** Call the new `RunLog.follow_attempts` with
  the attempts of the run selected, at each change of the records. A list above the log chooses the
  attempt to show, and `RunProgress` has the same one. The last attempt shows first, and a later one
  as it comes. `RunLog.follow` still shows one log alone.
- **The log has a button "Enlarge",** which makes it fill the page.
- **`RunJobs` takes `line_reader`,** for a solver that writes only text: a class whose objects are
  called with each line that isn't a report already, and return an `hpc.Progress`, an `hpc.Metrics`
  or `None`. Each read of a log makes a new object, which can keep a value between the lines.
- **`composeui_hpc.testing.fake_slurm` plays a SLURM cluster in your app's tests,** beside
  `fake_ssh`.
- **The documentation site has the pages of the latest release** beside those of `main`: choose the
  version in the menu "Documentation version". The pages of `main` describe changes that no release
  has yet. A coding agent finds the right page with the site's index,
  <https://ehmoussi.github.io/composeui-hpc/llms.txt>.
- **An image of the documentation site changes its size** once a click opened it, with the wheel,
  the + and - keys or the buttons. A drag moves it.
- **A skill for coding agents** gives your agent a whole script and the rules of the library:
  [Using a coding agent](https://ehmoussi.github.io/composeui-hpc/user-guide/coding-agents.html)
  says how to install it.

### Changed

- **`Provider.free_cores` can return `None`,** on a cluster, where SLURM books the cores. Check for
  it before you read `free` or `total`, or a type checker refuses it.
- **`SSHErrorKind` has a new value, `login_needed`:** add it where your app handles each kind.
- **The attempts of a run have a view of their own, `RunAttempts`.** `RunDetails` mixed the run and
  its attempts: it now shows only who started the run, where, its command and its inputs. Add
  `RunAttempts` to your main view, such as in a tab, and call its `show` with the same records. Each
  attempt is a row that opens on its details and its resources, with "Log…" and "Retrieve…". Connect
  `retry_clicked` and `retrieve_clicked` of `RunAttempts` in place of those of `RunDetails`, which
  are gone with `attempts`, `selected` and `attempt_selected`. In place of `attempt_selected`,
  connect the new `log_clicked`, which gives the record of the attempt, to a
  method that calls `RunLog.choose(record.attempt.number)`.
- **The dialogs that show a script, a table or a path are wider,** on Qt, in a terminal and on the
  web: `SubmissionPreview`, `MachineSelector`, `SendDialog`, `RetrieveDialog`, `MachineDialog` and the
  choice of the kept inputs to remove. Set `qt`, `textual` or `web` of a dialog for another size,
  such as `main_view.preview.qt = cui.QtDialog(size=(1200, 700))`. On Qt, each is as high as its
  content: a list of files that comes after the dialog opens makes it higher. The lists of
  machines, of files to retrieve and of kept inputs scroll once their dialog is 600 pixels high. The
  script is 400 pixels high: in a terminal of 48 rows, its buttons no longer go below the screen. On
  Qt and the web, its new button "Enlarge" gives it more room. On Qt, the dialog that asks for a
  password is wider too.
- **A notice above a log is no longer saved in the study,** such as "Connection lost,
  reconnecting…": a dropped connection doesn't make your app ask to save.
- **`MachinesScreen` holds Test connection, in a tab beside the runs stored on the machine.** Remove
  your own `TestConnection` from your main view, and use the new `MachinesScreen.connection` in its
  place. A test opens its tab. Its result goes when you select another machine or edit this one,
  where it stayed before. A study no longer keeps the machine selected: Open showed one machine with
  the runs of another. Runs that can't be read say why in plain words, and are read again once Test
  connection logs in. A machine that only needs a login shows a warning that asks to log in, not an
  error, and your app's log gets a line instead of a traceback.
- **The runs stored on a machine are read again by themselves** when one of your runs starts there, is
  retrieved or leaves it, once your app calls `MachinesScreen.show` at each change of the records. An
  empty list says that a run leaves the machine once its results are on your computer.
- **`TestConnection.task.result` is no longer the tuple of the steps,** as the task also logs in.
  Read the steps in `connection.steps.items`.
- **A machine's `kind` can be `hpc.Slurm`, which has no `cores`.** Check the kind before you read
  them.
- **A log stream can report a `LogReports`,** the new kind of `LogEvent`: add it where your app
  handles each kind.
- **`RunRef` no longer has `job_id` and `submitted_at`,** which nothing set.

## [0.2.0] - 2026-12-28

### Added

- **`MachinesScreen.show` takes from your computer's records why a run can't start yet.** Give it
  the new argument `cannot_start_yet`, from the new `RunRecordTable.cannot_start_yet`: the records
  know first when a reason is over, and have it when the run folder couldn't keep it.
- **`RemoteFiles.read` takes the run's results folder.** Give it the new argument `folder`, from
  `RunJobs.results_folder`: a file deleted from your computer, or cut there, no longer shows as
  retrieved, and "Remove from the machine…" counts it among the files that would be lost.
- **`RunRecord.choice` is what the user chose at the run's last retrieval,** a `RetrievalChoice`:
  the files, and the run's folder in the one of "Retrieve into…". It is `None` when every file came
  by itself. A retrieval that leaves the run `retrieved` without its files gives the choice before
  it back. `RunRecord.received` holds each file that came whole.
- **`PlainProvider` takes the name of its app.** With the new argument `app`, a run that it takes
  over is refused to your computer's other apps that have a name. `RunChecks` gives it by itself.
  `RunTakenOverError`, `ObservedRun`, `StoredRun` and `RunResults` say `other_app`.
- **Runs on your computer under Windows,** without WSL and with nothing to install. Make the
  provider with `provider_for(machine)`: the runs go on when your app closes, share the cores, and
  have the same states and results as on Linux. A cancel sends Ctrl+Break. The app layer follows
  them as the other runs. When Windows ties a run to the app, the run shows "Running while the app
  is open". An app packaged with PyInstaller (`.exe`) needs nothing more; with Nuitka, it needs two
  options. This provider isn't a `PlainProvider`: it has no `transport`. The memory isn't capped.
- **`check_machine(machine)` makes the transport itself,** and checks your computer under Windows,
  which has none. An app that calls `transport_for` first gets `MachinesError` there: leave this
  call out.
- **`provider_for(machine)` makes the provider of a machine,** with the transport that reaches it,
  if it needs one. The `Provider` protocol now declares `machine`, `computer`, `reach`, `cores`,
  `free_cores`, `next_attempt`, `check_earlier` and `remove_failed_send`: a provider of your own
  needs them.
- **"Take over" is enabled for a run that your computer holds but doesn't follow,** such as after an
  app that stopped during a takeover. Give `MachinesScreen.show` the new argument `followed`, from
  the new `RunRecordTable.followed`.

### Changed

- **"Retrieve into…" gives each run a folder of its own there,** named after it, as in a study. The
  files of two runs in one folder no longer replace each other's, which could lose the last copy.
  An app that reads the files of `retrieve(..., into=folder)` finds them in `record.choice.into`.
  The app reads the run's log there too, once its folder has left the machine.
- **"Remove all retrieved" keeps the runs whose results are no longer on your computer,** and names
  them. `MachinesScreen` now emits the new `remove_retrieved_clicked` for it, no longer
  `remove_runs_clicked`: connect it to the new `RunJobs.remove_retrieved`, or the button does
  nothing.
- **At its time limit, only the first process of a run's command gets `TERM`.** The same is true
  when you cancel a run that has a time limit. The processes that the first one started got it too.
  They now get theirs once the first one has ended. A shell script that traps `TERM` must pass it on
  to its solver, or the solver can be killed before it saves its results.
- **`RunJobs.provider`, `RunChecks.provider` and `LogStream.provider` give a `Provider`,** no
  longer typed `PlainProvider`. The object is the same. To read its `transport` or its `app`, check
  first that it is a `PlainProvider`, or a type checker refuses it.
- The records move to version 10 as they open. An app with an older ComposeUI HPC then no longer
  starts on them.
- **ComposeUI 0.7 is now needed.** Its breaking changes can reach your app's code, such as
  `Job.run_process`, now `Job.run_program`. Before you upgrade, read
  [its changelog](https://github.com/ehmoussi/composeui/blob/main/CHANGELOG.md).

### Fixed

- **"Start next" keeps the cores for the run: smaller runs no longer pass it.** The run came first
  in the line, and small runs still took each core that freed up: a big run could wait as long as
  small ones came. It now starts once the runs that go on have freed its cores. Until then, cores
  can stay free. Start another run next to stop keeping them. A run of another app or computer can
  still take them.
- **Two runs no longer share cores when a computer sleeps during a launch.** A computer that
  slept for more than 5 minutes between the booking of a run and its start could start it on
  cores that another run had booked since. The booking and the start are now one command on the
  machine. Update ComposeUI HPC on each of your computers: the problem remains for the runs
  that version 0.1.0 starts.
- **A send that fails no longer removes a run that another computer took over.** A computer that
  slept just before it heard that its run was sent took its send for a failed one, and removed the
  run folder. When another computer had taken the run over meanwhile, its results were lost. In a
  ComposeUI app, the first computer now shows the run as taken over, without Retry. If the machine
  didn't answer to say so, the run shows as failed, and Retry asks the machine first: it starts
  nothing beside the other computer's run. Update ComposeUI HPC on each computer that starts runs.
- **The app no longer removes the last copy of your results by itself.** It removes a run's folder
  from the machine only when every file is in place on your computer. Before, it trusted the
  machine's list of the files retrieved: when you had deleted the files, or had retrieved them into
  another folder, the results were lost. A run taken over into another folder now brings all its
  files there, and "Retrieve…" lists again the files that you deleted. The files are also put on
  your disk before they count as retrieved, so that a power cut keeps them. A file here whose size
  isn't the machine's keeps the run's folder too. The question of "Remove runs" now says that
  results no longer whole on your computer are lost for good.
- **A choice of files that the app's stop cut goes on as it was made.** The files of "Retrieve
  into…" came into the study's folder instead, with those that the user had left out. Big results
  asked for the choice again.
- **A run keeps its folder while another session of the app retrieves or copies it.** A takeover, or
  a new input folder (`relocate`), left its results in the old folder. It is now refused, with the
  reason, until the transfer has ended.
- **The results of a run that has ended come sooner in more cases.** They could wait for up to 30 s
  when you took over a run that had already ended. So they could when you opened a study
  during a takeover, a cancel or "Follow again", when the connection dropped during a retrieval just
  after you opened a study, and when you canceled a run as it started. They could also wait when you
  closed the page or the window that took the run over or retrieved it, while another one was open.
  They now come at once, or about 2 s later, whatever the `every` of `RunChecks`.
- **A retrieval that stops on an unknown error now shows as `failed`, with the reason.** The app
  started it again every 30 s. Retrieve the run again yourself. A run whose files were already
  retrieved stays `retrieved`, and a notification gives the reason.
- **A page of the web app no longer freezes as a run's state changes.** As a retrieval ended,
  the page could block until the app restarted: when you clicked on "Retrieve…", and also without a
  click, when the app looked for other ended runs at that moment. So could a click on "Take over" as
  a cancel found that another computer held the run, and opening a study as a send failed.
  With every toolkit, an app that called `RunJobs` from the `changed` signal of its records could
  freeze during `relocate` or `abandon`.
- **A window left open during an update of the app no longer writes in the updated records.** It
  could also fail to read them. It now stops its checks, removes no run from its machine, and asks
  you to restart the app. The windows of version 0.1.0 don't: close them before you update.
- **Two apps on your computer no longer retrieve the same run.** When one took over a run of the
  other, both still followed it, and its results could go to the first one alone. The first app now
  shows the run as taken over, and the second one gets the files. Update ComposeUI HPC in both apps.
- **A run that another computer holds no longer shows as failed when its retrieval here fails.** It
  stays shown as taken over, and its machine can be changed.
- **A run canceled or removed on another computer no longer starts again.** A computer that slept
  between two tries of its send sent the run again, and computed it. The machine now refuses the
  send of a run removed there, and the run shows as failed, with the reason. The app also stops
  trying a send that began more than a day ago: use Retry. Update ComposeUI HPC on each of your
  computers.
- **A run that computes no longer reads as `machine_stopped` through another path.** When two
  computers name the same workspace by two paths, such as `/scratch/me` and a link to it, the second
  one took the run for a dead one: it could remove its folder, or try it again beside the first.
  Update ComposeUI HPC on each of your computers.
- **Two attempts of a run no longer compute at once.** Two computers could each try the same run
  again. The machine now refuses an attempt while an earlier one goes on, or once a later one is
  there. Update ComposeUI HPC on each of your computers.
- **A run taken over again in another session no longer shows as failed, nor disappears.** When its
  first send failed later, or was canceled, this end was written over the run that the other session
  follows. A Retry that waited for its turn could also forget the attempt that it follows. Nor
  does the run stay shown as taken over when a check had read the other computer as its holder just
  before.
- **"Follow again" no longer lets the app remove a run that waits.** When another session still sent
  the run, the next Open took it for a send that had stopped. "Follow again" now asks you to wait
  until the send has ended. A run that was sent or launched just before the app stopped is followed
  again, and no longer shows as failed. At Open, a send that the app's stop cut no longer shows as
  failed while another app locks its folder: the next Open ends it.
- **A run no longer gets lost when its machine is edited as it starts.** When you changed
  the address of a machine during the few seconds of a run's checks, the run went to the old
  address. The app then looked for it at the new one, and refused to change the address back. The
  run is now refused, and nothing is sent. So it is when you change the machine's name, workspace or
  kind, or remove it. Retry, "Take over" and "Follow again" are refused in the same way.
- **A retrieved run stays retrieved when you retrieve its files again and that fails.** After a
  change of its machine's address, the run showed as failed, and the app refused to change the
  address back. A notification now says why the retrieval failed. `transfer_ended` then gets a
  `retrieved` record with a `transfer_reason`.
- **A removed run no longer shows as going on.** When you removed a run before the app read that it
  had ended, the app checked it for ever, and its machine couldn't be removed.
- **A run no longer computes when the machine's disk is full as it starts.** `run.sh` started the
  command even when it couldn't write its `pid`. The app said that the run didn't start, or that the
  machine stopped, and another run could take its cores. The command now never starts, and the run
  waits: the app launches it again once the disk has space. Until then, it holds no core. A run that
  version 0.1.0 has sent keeps its old `run.sh`.
- **A waiting run says why it can't start.** When a launch fails, such as on a full disk, the run
  table shows "Can't start yet", and the run's details give the reason. Before, the run showed
  "Waiting for cores", and only the app's log said why. The run folder keeps the reason, so the
  Machines screen of another computer shows it too.
- **A run whose `run.sh` can't start no longer shows "Starting" for ever.** Without `setsid` on the
  machine, for example, the run was never launched again, and nothing said why. It now waits and
  says why, as on a full disk, and starts once the tool is there. A run whose machine restarts just
  as it starts, or whose launch is killed just then, waits too, then starts again. The runs that
  version 0.1.0 has sent keep their old `run.sh`, and still show "Starting".
- **A run ends the processes that its command left, before it frees its cores.** Such a process went
  on beside the next run, on the same cores. The run's log says how many it ended: a command whose
  background work matters must wait for it. A process that the command starts with `setsid` isn't
  seen. Update ComposeUI HPC on each of your computers: the problem remains for the runs that
  version 0.1.0 sends.
- **A setup line such as `set -e` or `IFS=:` no longer changes how a run ends.** With `set -e`, a
  command that failed left its run without an exit code: it ended `machine_stopped`. A setup line
  that ends the script itself, such as with `exit`, now ends the run `failed`, with the reason in
  its log.
- **A run keeps its cores where nothing removes an ended process, such as in a container without an
  init.** When `run.sh` was killed there, another run could take the cores while the command went
  on. The log's stream now ends with the run there too. The problem remains when version 0.1.0
  starts another run.
- **The command of `follow_log` no longer fails when the log comes late.** On a slow disk, it could
  start before the run made its log. It showed the whole log, then exited with 1, so that
  `subprocess.run(..., check=True)` raised. It now waits for the log. It also exits with 0, not 1,
  for a run whose `pid` a full disk refused: in a ComposeUI app, the log of such a run stopped with
  an error.
- **The log of an ended run no longer stops early without a word.** When the connection dropped
  twice in a row at the end of the run, or as you opened the log of an ended run, a ComposeUI app
  showed a part of the log as if it were whole. A log that couldn't be read showed as empty. The app
  now asks for the rest again. When the machine answers but 3 tries in a row fail with nothing new,
  it shows the error. Three drops hours apart no longer stop the log of a run that waits, or that
  writes nothing meanwhile. "No more log" stays shown when the run folder is gone after a
  reconnection.
- **A run slow to start keeps its cores, also when it is launched again.** 5 minutes after its first
  launch, such as on an overloaded machine, another run could take them, and the two ran on the same
  cores. Update ComposeUI HPC on each of your computers: the problem remains for the runs that
  version 0.1.0 starts, and when it starts another run.
- **A run no longer starts on a part of an earlier run's files.** When the earlier run was removed
  during the copy, `cp` could miss it. The run now fails, with the exit code `91` and the reason in
  its log. The problem remains for the runs that version 0.1.0 sends.
- **A second cancel no longer breaks the results that the solver saves.** A cancel stops the solver,
  which can take a few seconds to save its results. A second cancel meanwhile, such as from another
  computer that took the run over, cut this save. A cancel also no longer kills the solver without
  asking it to stop first, when `run.sh` is killed on the machine just as the cancel comes. A run
  that version 0.1.0 sent keeps the problem.
- **A run stopped by its time limit shows "Time limit reached", also when a cancel comes after it.**
  It could show as canceled, when a cancel came just after the limit on a busy machine. It showed as
  failed, with the exit code `137`, when the solver had to be killed 30 s after the limit: the code
  is now `124`. A run that version 0.1.0 sent keeps the problem.
- **A solver that ends with the exit code `124` shows as failed.** It showed "Time limit reached",
  also without a time limit. A run that version 0.1.0 sent keeps the problem.
- **A run whose `run.sh` is killed on the machine keeps its result.** It showed as stopped with the
  machine, even when its solver went on and ended well. A run that version 0.1.0 sent keeps the
  problem.
- **A solver's script that sends a signal to its own process group (`kill 0`) no longer cancels the
  run.** It did in a run without a time limit. A run that version 0.1.0 sent keeps the problem.
- **A cancel just as the solver starts is no longer lost.** On Debian and Ubuntu, the solver could
  go on for 30 s before the cancel killed it. A run that version 0.1.0 sent keeps the problem.
- **Test connection accepts a machine whose `timeout` has no `--kill-after` option.** Runs no longer
  use this option. The machine still needs `timeout`.
- **Test connection refuses a machine whose `python3` is older than 3.6.** It passed, then each run
  failed at its start.
- **A damaged `bookings.json` on a machine says what to do.** The error of a launch, or of a count
  of the free cores, was a Python traceback. It now names the file, and says when to remove it.
- **A run no longer shows as capped where nothing limits its memory,** such as on a machine in
  cgroup v1. `systemd-run --user` succeeds there without setting the limit. `RunState.memory_cap` is
  now `uncapped`, and Test connection warns, with what the machine's administrator can do.
  A run that version 0.1.0 sent keeps the problem.
- **A solver with a memory limit gets its arguments unchanged on a machine with systemd 258 or
  later,** such as Ubuntu 26.04. `systemd-run` replaced `$$` and variables such as `${x}` in them.
  A run that version 0.1.0 sent keeps the problem.

## [0.1.0] - 2026-12-23

The first version on PyPI. The first lines are the changes for the apps that installed ComposeUI
HPC from GitHub. "The first features", at the end, lists what it does.

- **A run starts on a machine whose `taskset` speaks another language.** `start` reads the
  cores that the account may use from the text of `taskset -cp`. In some languages, such as
  Chinese or Korean, this text has no `": "` before the list, so `start` failed with "The
  workspace … couldn't be made" and no reason. `start` now runs `taskset` in English
  (`LC_ALL=C`).
- **Test connection counts the cores that the account may use.** For a machine without a core
  list, the `cores` step counted the cores online. A container with 6 cores on a computer of 16
  showed "ready: 16 cores", and its runs booked among 6. The step now counts the cores of the
  account's affinity, as the booking does, and its result's `found` gives them. The "Cores"
  column of `MachinesScreen` shows them after `all`, such as `all — 0-5`, once the machine is
  tested: connect `TestConnection.cores_found` to `MachinesScreen.show_cores`.
- **The cores that each run may use:** `Resources.allowed_cores`, such as the cores that a user
  of a shared machine may use. The booking chooses the run's cores among them, and the run waits
  when too few of them are free. `check` and `start` refuse an allowed core that the machine
  hasn't. A request with them is written in `request.json`'s format 4, which an older version
  refuses. `ResourcesDialog` has a field for them, and `RunDetails` shows them. The free cores of
  a booking are now the cores themselves: `WaitingForCoresError.free`, `Booked.free` and
  `NoFreeCores.free` are tuples of cores, not a count.
- **A click on a run that a retrieval has just ended is no longer lost.** Its job showed the
  run's state, such as `destination_missing`, then called `transfer_ended`, then let the run go.
  "Retrieve into…" in between did nothing, and `take_over`, `relocate` and `abandon` refused.
  They now work as soon as a retrieval's state shows. The calls of `transfer_ended` for a run
  come one at a time, in the order of its states. While the folder of a run all retrieved is
  removed from its machine, `retrieve` refuses with a reason.
- **A click on a run whose send has just failed is no longer lost.** Retry did nothing, and
  `relocate` refused, until `transfer_ended` returned. Both now work as soon as the run shows
  `failed` or `send_canceled`. When two sessions or apps on your computer retry the run at the
  same time, the first one sends the attempt, and the job of the other fails with
  `RequestRefusedError`, also when the first one's send has just ended.
- **A run that another session or app on your computer sends or retrieves is left alone.** Open
  in a second session retrieved again a run that the first one was retrieving, and could end a
  send that the first one was still doing. The session that sends, launches or retrieves a run
  now holds a claim on it until the transfer's last state is written. A retrieval that removes
  the run's folder holds it until the folder is removed. The claim is a file in the folder
  `<records' file>-transfers`, which the system releases if that app crashes. A transfer cut by
  a crash ends at the next Open for a send. A cut retrieval goes on in another session that is
  open, or at the next Open.
- **An extra per renderer of ComposeUI:** `web`, `pyside6` and `tui` install the app layer with the
  renderer that ComposeUI's extra of the same name installs. `pip install "composeui-hpc[web]"` is
  enough for a web app. The `ui` extra still installs ComposeUI without a renderer.
- **ComposeUI comes from PyPI:** each of these extras installs ComposeUI 0.6.0 or later, below 0.7.
  Before, the `ui` extra installed ComposeUI from its `main` branch on GitHub, and a later install
  could get another ComposeUI. ComposeUI 0.6 has breaking changes: before you upgrade an app, read
  [its changelog](https://github.com/ehmoussi/composeui/blob/main/CHANGELOG.md). With it, a button
  that a task disables while it runs, such as Refresh of `RemoteFiles`, no longer counts as an
  unsaved change of the study. The fields of the views, such as those of `ResourcesDialog`, are now
  ComposeUI's `Form...View`, such as `FormIntInputView`, in place of its `LabelRow...View`.
- **Take a run over into a folder of yours:** `RunJobs.take_over(run, folder)` now needs the run's
  input folder on this computer. Before, the results went to the folder of the computer that
  started the run, or nowhere when it didn't exist here. Pass a function of yours to
  `take_over_clicked`, in place of `jobs.take_over`. `add_to_study=` gives the call a function of
  its own, as for `run`, called before anything is retrieved.
- **One check of the runs for the whole app:** `RunChecks(records, machines, every=...)`, in
  `composeui_hpc.app`, checks the runs of every session, one task per machine. Pass
  `checks.service` to `run(services=[...])`. `RunJobs(main_view, records, checks, add_to_study)`
  takes it in place of `machines`. Its `every`, `computer`, `clock` and `remote_log` move to
  `RunChecks`, and `RunJobs.checks` is gone.
  - **The checks start as the app starts,** for each machine with runs that go on, also the runs
    of a study that isn't open. Open and New no longer stop them.
  - **Each session retrieves the ended runs of every study,** as the records change and every
    `every` seconds. So `transfer_ended` and "choose the files" can come in a session whose study
    doesn't hold the run.
  - **A run that the check finds taken over** gets its `transfer_ended` call at the next Open.
  - **The app's stop waits for a check that goes on,** for up to a few seconds, before it closes
    the records. After that, the log warns that the check still runs.
- **`RemoteFiles` has a box for each file,** and one that ticks them all. "Fetch a copy" and
  "Retrieve" act on the files ticked, which `selected_files` gives. Its `files` is now a
  `RecordTableView`, without `selected_ids`. A `RemoteFileRow` has a `chosen` field, its `size` is
  in bytes, and its `retrieved` is a `bool`.
- **The runs' table and the files of a run keep what follows them in view:** `RunTable.table`
  is at most 300 pixels high, and `RemoteFiles.files` 400 pixels, on every backend. That is
  about 7 and 10 rows on the web, 11 and 15 on Qt, and 18 and 24 on Textual. Past that, the
  table scrolls its rows under its headers. Before, a run of 300 files put the buttons of the
  Files tab below the window on Textual, and at the end of a long page on the web and Qt.
- **Remove a run from its machine in `RemoteFiles`:** "Remove from the machine…" deletes the folder
  of an ended run, once the user confirms. Connect `remove_run_clicked` to `RunJobs.remove`.
- **Know whether a run's folder is removed from its machine:** `removed_from_machine(record)`, in
  `composeui_hpc.app`, is true once the folder is removed after the retrieval of every file, or
  by the user. The transfer state stays `retrieved` in the first case, as before.
  `can_retrieve` refuses both. A folder removed after its retrieval by an older version isn't
  noted.
- The records move to version 8 as they open. An app with an older ComposeUI HPC then refuses them.
- `RemoteFiles` no longer logs an error for a run whose folder is gone from its machine. It says so
  in the view.
- **"Remove copies" works while the run goes on.** `RunJobs.remove_copies` raises
  `RequestRefusedError` while the run's files are copied.
- The sizes of a machine's **Transfers** tab show their unit, MB or GB, in the field instead of
  in its label. An app's catalogs can translate the units.
- **The views of the transfers follow the app's language:** the texts that `SendDialog`,
  `RetrieveDialog` and `RemoteFiles` write as they open, and the units of the sizes: `bytes`, `KB`,
  `MB`, `GB` and `TB`. `size_text` returns a `TranslatedText`, which is a `str`.
- **The other views follow the app's language too:** the runs, their details and their log, the
  machines and their dialog, the choice of a machine, the preview and the resources. The text
  that they write once open, and their tables, are translated.
- **Test connection follows the app's language:** its messages and its help are texts with their
  values apart, `hpc.Message`, which is a `str`. An app gives the name and the help of an
  `ExtraCheck` in the same way. A `CheckSucceeded`, `CheckWarning` or `CheckFailed` that your code
  or your tests build takes a `Message`.
- **A fake `ssh` for an app's tests:** `composeui_hpc.testing.fake_ssh` plays an SSH machine in a
  folder, without a server, and fails as OpenSSH does when a test asks for it.
- **The type checkers refuse a typo after `hpc.`:** they took a name such as `hpc.Machin` for an
  `Any`, and the app failed only when it ran.
- **Follow a study that moved:** `RunJobs.relocate(run_id, folder)` changes the input folder of a
  recorded run. Its next retrievals, its copies, its log and its retries then use the new folder.
- **Confirm a send without boxes:** `SendDialog.confirm(request, files, choosable=False)` shows the
  total and the biggest files, for a run that needs each of its files.
- **The cores that a run got:** `RunRecord.cores` and `RunState.cores`, in `taskset` syntax, such as
  `8-15`, and `None` until the run is launched. A run that ended before this version has none.
- **A `remote.log` for each run:** `RunChecks(remote_log=...)` gets the path of an attempt's log
  from the app. The app layer writes there what it did for the run on its machine: the checks of
  its start, its send, launch, cancel and retrieval. A `LoggingTransport` that can't write its
  file no longer fails the command.
- **Test a machine from a terminal:** `run_check_command(machines, name, hooks)` runs Test
  connection for the command line of your app. It prints each step as it ends, and returns the exit
  code.
- **The dialog of a machine says in the app's language why it refuses a core list.**
  `CoreListError` keeps its text in two parts, `message` and `help`, for an app's catalogs. Its
  `str` still gives both.
- The dialog of a machine no longer opens with the errors of the machine shown before, which kept
  Save disabled. It also refuses an empty workspace.
- The errors of the workspace, the temporary folder and the cores, in the dialog of a machine,
  follow a change of the app's language. They stayed in the previous language until the user typed
  again.
- `ssh_failure_label`, in `composeui_hpc.app.views`, says in a few words why `ssh` failed, in the
  app's language.
- A big retrieval or copy no longer slows the window down: its bytes are reported a few times a
  second, not for each block.
- A run that ends just as it is canceled, by itself or at its time limit, keeps its own exit
  code. It could get `143`, and a completed run then showed as failed.

### The first features

Runs on a Linux server over SSH and on your computer, detached, found again after the app closes.

#### The runner layer

- **Machines and environments** in `machines.json`, with the local machine that the app gives
  and the user's changes to it: workspace, cores and environments. Export and import of a
  machine without its personal settings: user name, workspace and cores. A machine's workspace,
  temporary folder and memory cgroup are full paths: a relative one is refused.
- **Transports:** the system's OpenSSH as a process, and the local machine. Each `ssh` error is
  classified, with its help.
- **Test connection** checks a machine step by step, with the app's version probe and checks,
  and tells what to fix. An app whose runs never cap their memory skips the `memory_cap` step
  (`CheckHooks.caps_memory`).
- **External inputs of one name,** such as the databases of two earlier runs, are each sent:
  the second goes to `external.2/<name>`.
- **Named inputs:** a request can name the files and folders of its input folder to send,
  instead of the whole folder. The rest of the folder isn't read.
- **A label starts a run's ID,** such as the study's name: `plate-20261213-142501-3f9a2c7e`.
- **Inputs from an earlier run:** a run can take files that an earlier run wrote on the same
  machine, copied there at its start, without the network. A request can keep its run folder
  on the machine once retrieved, for the runs that continue it.
- **Runs on a plain machine:** a run folder with `run.sh`, detached with `setsid`, pinned to its
  cores, with caps on time and memory. States, a live log, cancel, retry with other resources.
- **The memory cap of a run** is a cgroup of its own, under the machine's `memory_cgroup`, or
  else `systemd-run --user`. A run killed for its memory in a cgroup is `out_of_memory`. Where
  neither works, the run goes on without a cap, and `RunState.memory_cap` says so.
- **Core bookings** under `flock`, shared by the apps of one account: two runs never get the
  same cores, and a run waits for its cores.
- **Sending and retrieving:** the inputs and the app's files, the results with safe unpacking,
  the sizes to decide on, and an input's path on the machine.
- **Stored runs:** the runs of a machine are listed with their sizes on disk (`stored_sizes`),
  removed, or taken over by another computer. Only the computer that holds a run cancels,
  retrieves or removes it: the others get `RunTakenOverError`, and their app lets the run go.

#### The app layer, on ComposeUI

- **Run records and jobs:** start, follow, find again after Open, cancel, retry and retrieve.
  A run can start while another is being sent, and be canceled during its send.
  It is sent with the inputs of the click on Run: the app holds its small files
  (`FileList.holding`), and an input changed since fails the send, instead of going in silence.
  `transfer_ended` calls the app once an attempt's transfer has ended, such as to read its
  results, and again at each Open. "Start next" moves a run waiting for its cores to the
  front of its machine's line.
  Abandon a run whose machine never comes back, and follow it again if the machine does.
- **Views:** the run table with the log and the files, a run's details and Retry, the Machines
  screen with Test connection, the choice of a machine and its resources, the preview of a
  request, and the confirmation of a big send or retrieval with the choice of its files.
- **The reference app,** `examples/app.py`, runs a fake solver through all of it.

#### Limits

- Runs on your computer need Linux. On Windows, the local machine keeps its drive in its
  folders, and the views show it not reachable: it refuses each run. Run on a Linux machine
  over SSH.
- Retrieving needs a Python that unpacks safely: 3.9.17, 3.10.12, 3.11.4, 3.12 or newer.
- The memory cap needs a cgroup that the machine's administrator gives the account
  (`memory_cgroup`), or `systemd-run --user`.
- WSL, SLURM and the `composeui-hpc` command are planned, not built.

[Unreleased]: https://github.com/ehmoussi/composeui-hpc/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/ehmoussi/composeui-hpc/releases/tag/v0.2.0
[0.1.0]: https://github.com/ehmoussi/composeui-hpc/releases/tag/v0.1.0
