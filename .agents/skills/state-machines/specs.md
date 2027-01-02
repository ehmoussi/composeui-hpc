# The TLA+ specs

`specs/` holds TLA+ specs, which everystate checks in every state that they can reach (`make
specs`). "The TLA+ specs" in the [technical
guide](../../../docs/technical-guide/development.md#the-tla-specs) explains how. This page says how
to write one, how to keep it true, and which code each one models. The [skill](SKILL.md) says when a
change needs one.

## Write a spec

- **Extend the spec that models this state,** if there is one (see [What each spec
  models](#what-each-spec-models)). Else write a new one, with its `.cfg`. For a bug, first make the
  checker find it in the spec.
- **Turn off each rule that the design relies on,** with a constant such as `OneCommand` of
  `specs/Bookings.cfg`: the check must then fail. Else the rule isn't needed, or the spec doesn't
  check it.
- **Check a draft alone,** with `specs/vendor/everystate-*/everystate -config specs/Name.cfg
  specs/Name.tla`. `make specs` downloads everystate. It also compares the specs with the code, so
  it can fail until the code follows the new design.
- **Commit the draft with the code,** once the plan is approved. The plan says in plain words what
  the spec checks, which wrong orders the checker found, how the design avoids them, and what the
  spec leaves out. For a new spec, it also names the recorder to add to `RECORDERS` of
  `specs/check_specs.py`, and the documents that describe the specs: this page and the technical
  guide.
- **Refine the spec while you write the code.** When the code needs a step, a state or a failure
  that the spec doesn't have, change the spec and check it again, then write the code.

## Keep a spec true to the code

- **Run `make specs` when you change the code that a spec models.** When the steps or their order
  change, change the spec in the same commit.
- **Change the line of its `.cfg` with it:** the `.cfg` records what checking the spec finds
  (`\* checked: N distinct states, depth D`). A checker that misses states passes a broken spec.
- **Fix the spec or the code, not the trace.** The `specs/*_traces.py` record runs of the real code,
  and everystate checks that the spec allows each. When it refuses one, the spec no longer describes
  the code.

## What each spec models

- **`Bookings.tla`** models the core bookings and the start of a run: `runner/bookings.py`,
  `runner/bookings_remote.py`, and `launch` in `runner/providers/plain.py`. It models how a run's
  end frees its cores too: `chpc_finish` of `run.sh` in `runner/runfolder.py`, and `cancel` and
  `remove` in `runner/providers/plain.py`.
- **`RunFolder.tla`** models a run folder from its send to its removal: `run.sh` in
  `runner/runfolder.py`, and `send`, `launch`, `cancel`, `take_over` and `remove` in
  `runner/providers/plain.py`.
- **`Inputs.tla`** models the inputs that a machine keeps: `runner/inputs.py`,
  `runner/inputs_remote.py`, `send` and `remove_kept_inputs` in `runner/providers/plain.py`, and the
  `send_id` of `create_run_folder` in `runner/runfolder.py`.
- **`Records.tla`** models what the apps of two computers record of a run: the send, Open, the
  check, the takeover and the clicks of `app/jobs.py`, `app/checks.py`, and the rules of
  `app/records.py`. It models the attempts that the machine refuses too: `_CREATE` in
  `runner/runfolder.py`, and the `NEVER_SENT` file that `remove` leaves in
  `runner/providers/plain.py`.
- **`Retries.tla`** takes the steps of `Records.tla` with a second attempt.
- **`Retrieval.tla`** models the files of an ended run, from its machine to the studies: the
  retrieval, the takeover, `relocate`, the copies and their claims in `app/jobs.py`, `note_before`
  in `app/records.py`, and `retrieve`, `take_over` and `remove` in `runner/providers/plain.py` and
  in `runner/windows/provider.py`, and `refresh_results` in `runner/slurm_remote.py`.
- **`TwoApps.tla`** takes the steps of `Retrieval.tla` with a second app on the computer. The
  recorders of these two specs run on both providers.
- **`Queue.tla`** models the line of the runs that wait for their cores: `read_states` and
  `_launch_line` in `app/checks.py`, `_launch` in `app/jobs.py`, and `move_ahead` and `started_next`
  in `app/records.py`.
- **`MachineEdit.tla`** models the edit of a machine while a job makes a run hold it:
  `refuse_changed` in `app/checks.py`, its callers there and in `app/jobs.py`, `withdraw` and
  `put_back` in `app/records.py`, and `check_change`, `load_machines` and `update_machines` in
  `runner/machines.py`.
- **`Login.tla`** models the connection that a person opens to a machine that asks for a password,
  and that every app of the computer uses: `runner/login.py`, `runner/keys.py`, and `login_mark`,
  `SSHTransport.options` and `key_is_enough` in `runner/transport/ssh.py`.
- **`LoginScreen.tla`** models the questions of this login in Test connection, from the job's thread
  to the user's answer: `use_connection` and `AskedQuestion` in `app/login.py`, and the task, the
  dialogs and the buttons of `TestConnection` in `app/views/connection.py`. The machine selected is
  that of `MachinesScreen` in `app/views/machines.py`.
- **`AttemptLog.tla`** models the log of a run tried again, as the views read it: `can_read_log` and
  `_retry` in `app/jobs.py`, `RunAttempts` in `app/views/attempts.py`, and `RunLog` in
  `app/views/runs.py`.
- **`RunEnd.tla`** models the end of a run and the state that shows it: `run.sh` in
  `runner/runfolder.py`, `runner/watch_remote.py`, `cancel` and `_STATES` in
  `runner/providers/plain.py`, and `folder_state` in `runner/providers/shared.py`.
- **`SlurmStart.tla`** models the submission of a run to a SLURM cluster, its cancel and its
  removal: `launch`, `cancel`, `settle` and `over` in `runner/slurm_remote.py`, and `_CLAIM` in
  `runner/runfolder.py`.
- **`SlurmEnd.tla`** models the end of a run on a SLURM cluster and the state that shows it:
  `slurm_script` in `runner/runfolder.py`, `runner/watch_remote.py`, `states`, `note_end`,
  `use_noted_end`, `end_doubt` and `end_jobs` in `runner/slurm_remote.py`, and `_state` in
  `runner/providers/slurm.py`. The recorders of `SlurmStart.tla` and `SlurmEnd.tla` run on the fake
  SLURM of `composeui_hpc.testing`.
- **`WindowsStart.tla`** models the start of the runs of this computer under Windows, their bookings
  and their removal: `_begin` in `runner/windows/watcher.py`, `runner/windows/bookings.py`, and
  `cancel` and `_remove` in `runner/windows/provider.py`.
- **`WindowsEnd.tla`** models the end of a run of this computer under Windows: `_Run` in
  `runner/windows/watcher.py`, and `cancel`, `_end_instead` and `_observe` in
  `runner/windows/provider.py`. The recorders of `WindowsStart.tla` and `WindowsEnd.tla` run on the
  fake Windows of `tests/windows/fake.py`.
