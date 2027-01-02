---
name: composeui-hpc
description: "Use when writing or changing Python code that runs long computations on another machine with ComposeUI HPC: when the code imports composeui_hpc, starts, follows, cancels or retrieves a run over SSH, on a SLURM cluster or detached on the user's computer, describes machines in machines.json, or puts RunJobs, RunTable or another view of composeui_hpc.app in a ComposeUI app; also when judging whether ComposeUI HPC supports a need. Holds the rules that keep runs and results safe, a whole script, and where the documentation is."
---

# ComposeUI HPC

ComposeUI HPC runs a long computation on another machine, detached from the program that starts it.
The program can close, and find the run again later. It has two layers:

- **The runner layer,** `import composeui_hpc as hpc`, for any Python program.
- **The app layer,** `composeui_hpc.app` and `composeui_hpc.app.views`, for an app made with
  ComposeUI. It records the runs, and starts, follows and retrieves them in jobs. Use it in a
  ComposeUI app: don't write its work again on the runner layer.

Documentation: https://ehmoussi.github.io/composeui-hpc/ for the `main` branch, and
https://ehmoussi.github.io/composeui-hpc/stable/ for the latest release. An index for models is at
https://ehmoussi.github.io/composeui-hpc/llms.txt.

## Check the version first

The library is pre-alpha: the API can change in any release. This file describes `main`, and is a
copy of https://ehmoussi.github.io/composeui-hpc/skills/composeui-hpc/SKILL.md.

- `python -c "from importlib.metadata import version; print(version('composeui-hpc'))"` gives the
  installed version, and `python -c "import composeui_hpc as hpc; print(hpc.__all__)"` its names.
- **A name of this file that isn't installed** is not released yet, or was renamed since this copy.
  Read the pages of the latest release, then the changelog:
  https://github.com/ehmoussi/composeui-hpc/blob/main/CHANGELOG.md. Never guess a name.
- **When the documentation and this file disagree,** trust the documentation of the installed
  version.
- **In the project's dependencies,** give the versions that were tested, such as
  `composeui-hpc>=0.2.0,<0.3`.

## A script, from start to end

```python
import contextlib
import subprocess
import time
from pathlib import Path, PurePosixPath

import composeui_hpc as hpc

server = hpc.Machine(
    name="server",
    kind=hpc.SSH(address="user@server.example.org", cores=hpc.ALL_CORES),
    workspace=PurePosixPath("/scratch/user/my-app"),  # each run gets its own folder there
    tmpdir=PurePosixPath("/tmp"),
    environments=(hpc.Environment(name="stable", path=PurePosixPath("/opt/solver/1.0")),),
)
provider = hpc.provider_for(server)

study = Path("/home/user/studies/plate")
request = hpc.RunRequest(
    machine="server",
    environment="stable",
    command=hpc.Command("python3", ("../inputs/solver.py", "../inputs/case.json")),
    input_folder=hpc.LocalPath(str(study)),
    resources=hpc.Resources(threads=1, time_limit_s=3600),
    exclusions=("results/*",),
)
provider.check(request)

attempt = provider.new_attempt(request)
ref = hpc.RunRef(machine=server.name, folder=attempt.folder)
destination = study / "results" / attempt.name
destination.mkdir(parents=True)
# kept before the start: an error of start can come once the run goes on
kept = destination.with_name(f"{attempt.name}.attempt.json")
kept.write_text(hpc.to_json(attempt), encoding="utf-8")

inputs = hpc.build_file_list(study, request.exclusions)
with contextlib.suppress(hpc.WaitingForCoresError):  # sent, but its cores aren't free
    provider.start(attempt, inputs=inputs)

while True:
    try:
        state = provider.states([ref]).get(ref)
        if state is not None:
            if state.execution.ended or state.execution is hpc.ExecutionState.unknown:
                break
            if state.execution is hpc.ExecutionState.waiting_for_cores:
                provider.launch(attempt)  # nothing else launches it
            if state.execution is hpc.ExecutionState.running:
                subprocess.run(provider.follow_log(ref), check=False)
    except (hpc.WaitingForCoresError, hpc.TransportError, hpc.ProviderError) as error:
        print(error)  # the run goes on, or still waits: read its state again
    time.sleep(5)

print(state.execution.value, state.exit_code)  # completed 0
if not state.execution.ended:  # unknown: the run may go on
    raise SystemExit(state.reason)
provider.retrieve(ref, provider.results(ref).files, destination)
```

**Don't run this script again after an error: it would start another run.** Read the kept attempt
with `hpc.from_json(kept.read_text(encoding="utf-8"), hpc.Attempt)`, make its `hpc.RunRef`, and
go on from the `while` loop. When its state stays `submitting`, the send was cut, and the loop would
wait for ever: cancel the run, then start `provider.next_attempt` with the inputs.

For another place, the calls stay the same. Change the machine: its `kind`, and its `workspace`,
`tmpdir` and environments, which are folders of that place.

- **`hpc.Local()` is the user's computer.** On Windows, its folders have a drive, such as
  `PurePosixPath("C:/Users/me/my-app/workspace")`, and the command is a program of Windows.
- **`hpc.Slurm(address="user@login.example.org", partition="long")` is a SLURM cluster.** The
  workspace is on a file system that its compute nodes share. A run waits in the queue as
  `pending`, and `follow_log` ends at once until it starts.
- **When SLURM refuses a run,** `start` raises `hpc.ProviderError`, and the run is
  `waiting_for_cores`. Its `reason` says why. For a cause that passes, such as a quota, launch the
  same attempt again. For a wrong option or resource, cancel the run, correct the machine or the
  resources, and start a next attempt. The same error can mean that SLURM gave no answer: read the
  state first.

## Rules for every program

- **Each call of a provider blocks.** In an app with a UI, call it from a worker thread, never from
  the main thread.
- **A lost connection is not a failed run.** `hpc.TransportError`, such as
  `hpc.ConnectionFailedError`, says nothing about the run: it goes on. Keep the last state, and read
  it again later. An `hpc.ProviderError` of `states` or `wait` says the same. Never start the run a
  second time because a read failed.
- **Keep the attempt before you start it,** as `hpc.to_json(attempt)` in a file or a database.
  `hpc.from_json(text, hpc.Attempt)` reads it back, and the `hpc.RunRef` of its folder finds its
  run, also after a restart. `launch` and `next_attempt` need the attempt.
- **An error of `start` or `launch` doesn't prove that nothing started,** such as a lost connection.
  Never make a new attempt before you know: the computation would run twice. Read
  `provider.states([ref]).get(ref)` first:
  - `None`: read it again later.
  - `waiting_for_cores`: launch the same attempt again.
  - `pending`, `running` or an ended state: the run started. Follow it.
  - `submitting`, and it stays so: cancel the run.
  - `unknown`: read `reason`. When the remote copy no longer exists, the send failed and removed it:
    correct the cause, and `start` the same attempt again. Else, do what `reason` says.
- **`unknown` is not an end.** `provider.wait` returns it when nothing says how the run stands. Read
  `state.reason`. Only `state.execution.ended` says that the run has ended.
- **Nothing launches by itself a run that waits for its cores:** `provider.wait` doesn't, and goes
  on for ever without its `timeout`. Launch the run again, as the script does. In a ComposeUI app,
  the app layer does it.
- **The command is a program and a list of arguments,** never one shell string. It starts in the
  run's folder `run/`: the inputs are in `../inputs/`, and what it writes in `run/` are the results.
- **Paths on the machine are `PurePosixPath`,** also when the program runs on Windows. The input
  folder is an `hpc.LocalPath`.
- **Build the list of the inputs from the request's own fields:** `exclusions`, `external_inputs`
  and `input_paths`. `start` sends the list, and doesn't read these fields. Exclude the folder of
  the results.
- **For a file that names the paths of the inputs on the machine,** ask `hpc.machine_path`, and give
  the file to `start` with `files=`.
- **Retrieve each run into a folder of its own,** which must exist. Never unpack the results
  yourself: `retrieve` checks each file.
- **To try a failed run again,** make the next attempt with `provider.next_attempt`, once the
  earlier one has ended. Only its resources change.
- **Stop a run with `provider.cancel`.** Killing the local `ssh` stops nothing on the machine.
- **`retrieve` leaves the run folder on the machine.** `provider.remove` deletes it, with the
  results that aren't retrieved.
- **When a run can't start,** read each result of `hpc.check_machine(machine)`, such as with
  `for result in hpc.check_machine(machine): print(result)`. Each step runs as its result is read,
  and a failure says what to do.
- **Don't put a password in the code or in `machines.json`.** The library uses the user's own `ssh`,
  their `~/.ssh/config` and their keys. For a machine that asks for a password or a code,
  `hpc.open_connection` asks the user, keeps the connection open for the next commands, and stores
  no answer. When the machine accepts a key, `hpc.install_key` asks once and installs the user's
  key, on Linux and macOS. In a ComposeUI app, `can_log_in` of `TestConnection` shows the buttons for
  both: leave it out of a web app.
- **Ask the user before you start, cancel or remove a run on a real machine.** It can use their
  hours on a cluster, or delete results.

## Rules for a ComposeUI app

Install the extra of the app's backend, such as `composeui-hpc[web]`. Start from the minimal app,
https://ehmoussi.github.io/composeui-hpc/user-guide/app.html#a-minimal-app, a whole file to copy:

```python
from composeui_hpc.app import RunChecks, RunJobs, RunRecords
from composeui_hpc.app.views import MachinesScreen, RunAttempts, RunDetails, RunLog, RunTable
```

- **One `RunChecks` for the whole app,** at the module's level. Give its service to ComposeUI:
  `cui.run(..., services=[CHECKS.service])`. Without it, no run is checked.
- **One `RunJobs` per main view,** made in the function that `run` gets as `setup_model`. On the
  web, each tab has its own.
- **`RunRecords` is a `cui.shared` database, in a file of its own.** The study, a `per_session`
  database, holds only the IDs of its runs.
- **Connect the main view's `loaded` signal to `jobs.follow(run_ids)`.** It finds the runs of the
  study again after Open.
- **Start with `jobs.run(request, jobs.inputs(request))`,** and connect the job's `failed` signal to
  a function that shows the error. `.holding([case_file])` on the inputs keeps a file as it is at
  the click on Run.
- **`RunJobs` refuses an action by an exception,** such as `hpc.RequestRefusedError`,
  `hpc.MachinesError` or `hpc.InputsError`. Catch it in each slot, and show it.
- **Each call of `jobs.run` starts a run:** two clicks start two. Put a dialog between the button
  and the call, such as `SubmissionPreview`.
- **`jobs.cancel`, `jobs.retry` and `jobs.retrieve` return a job, or `None`** when there is nothing
  to start, such as for a cancel during the send. Test it before you connect `failed`.
- **The results come back by themselves,** into `<input folder>/results/<run ID>/`, up to the
  machine's `retrieve_choose_mb`, 2048 MB by default. Above it, the run is `waiting_for_choice`:
  show `RetrieveDialog`, then call `jobs.retrieve(record.attempt, files)`.
- **Cancel with `jobs.cancel(run_id)`,** not with `cancel` of the job that `jobs.run` returned.
- **`add_to_study` and `transfer_ended` run in a job's thread.** They write to a database, never to
  a view. `transfer_ended` can be called several times for one attempt.
- **Look for a view before you draw one:** the run table, the log, the progress of a solver, the
  details of a run, its attempts with Retry and their log, the choice of a machine, the resources,
  the files to retrieve and the Machines screen exist. See https://ehmoussi.github.io/composeui-hpc/user-guide/app-views.html.

For the rest of the app, use the skill of ComposeUI:
https://ehmoussi.github.io/composeui/skills/composeui/SKILL.md.

## What it doesn't do

- **WSL as a machine** and a `composeui-hpc` command are planned, not built.
- **macOS can't be the machine of a run,** as it lacks `taskset`. It can start runs elsewhere.
- **On the user's computer under Windows, the memory isn't capped.**
- **There, a run can end with the program that started it,** when Windows doesn't let it detach. The
  `reason` of its state `running` says so: keep the program open.
- **On a SLURM cluster, it doesn't submit an `sbatch` script of the user's.** Give the command, and
  the options of `sbatch` to `hpc.Slurm`.

## Test the program

`fake_ssh` and `fake_slurm` of `composeui_hpc.testing` play a server and a cluster in a folder, on
Linux. Use them rather than a mock of the provider, and wait for a run with `provider.wait`, never
with a sleep: see https://ehmoussi.github.io/composeui-hpc/user-guide/testing.html.

## Where to read more

The pages of `main`. Those of the latest release have the same names under `stable/`, except what no
release has yet.

| For | Read |
| --- | --- |
| Machines, environments, `machines.json` | https://ehmoussi.github.io/composeui-hpc/user-guide/machines.html |
| Requests, states, logs, retries, cancels, errors | https://ehmoussi.github.io/composeui-hpc/user-guide/runs.html |
| Inputs, results, files of an earlier run | https://ehmoussi.github.io/composeui-hpc/user-guide/transfers.html |
| Runs left on a machine, takeover from another computer | https://ehmoussi.github.io/composeui-hpc/user-guide/stored-runs.html |
| SLURM, the user's computer under Windows, packaged apps | https://ehmoussi.github.io/composeui-hpc/user-guide/providers.html |
| The progress and the metrics of a solver | https://ehmoussi.github.io/composeui-hpc/user-guide/runs.html#report-the-progress-of-a-solver |
| A ComposeUI app | https://ehmoussi.github.io/composeui-hpc/user-guide/app.html, https://ehmoussi.github.io/composeui-hpc/user-guide/app-views.html, https://ehmoussi.github.io/composeui-hpc/user-guide/app-sessions.html |
| Each class and function | https://ehmoussi.github.io/composeui-hpc/api/index.html |
