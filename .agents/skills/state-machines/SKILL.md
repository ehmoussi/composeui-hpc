---
name: state-machines
description: "Use before adding, changing or reviewing a state machine in ComposeUI HPC, explicit or implicit: code that holds state over time, even when nobody calls it one. Signs: a run's execution, transfer, connection or request state; a file of the run folder (state, pid, exit_code, retrieved) that another process reads; a detached process, a stream or a check that ends later than the code that started it; start, cancel, retry, take over or find again after Open; a booking under flock; a queue of runs or transfers; a partial folder moved into place; a format version; a ComposeUI job or Task that drives the runner. Also when a change needs a TLA+ spec, or touches one of specs/ or the code that it models, and when fixing a bug in such code."
---

# State Machines

The companion's work is a set of state machines that run in several places at once. A run lives
in its run folder on the machine, in the local record, in a ComposeUI job, and in the view. Each
place sees the run at another moment. A late event, a dropped connection or a second computer
then takes the path that the normal case had, unless someone decided what it does.

ROADMAP §6 keeps four states apart: execution, transfer, connection and request. The provider's
native state stays beside them. Each one is its own state machine. A bug often comes from an
event of one machine that changes another, such as a failed check that marks a run `failed`.

Use this procedure when a change adds or alters state of this kind. To decide, ask: can the
result be wrong because of when an event arrives, which one comes first, or which process sees
it? If not, stop here: a pure function, such as the parsing of a core list, does not need a
table.

**The lists below are not exhaustive.** The signs, the kinds and the answers are starting points,
from the design (ROADMAP §6, §9 to §13) and from the bugs found so far. The method is the table:
a case that no list names is the one to look for. Do not stop because every item here is checked.

## Find the state machine

Look for these signs in the code that the change touches:

- **A state enum, or fields that change together,** such as `ExecutionState`, `TransferState`,
  `ConnectionState`, the request's `cancel_requested`, and the `observed_at` of a `RunState`.
- **A file that another process writes or reads:** `state`, `pid`, `exit_code`, `retrieved`,
  `request.json`, `bookings.json`. The writer and the reader do not share a lock, unless the code
  takes one (`flock`).
- **Work that ends later than its start:** a detached `run.sh`, a `tail -F` stream, a checking job
  per machine, a transfer, a retry with a growing delay, a ComposeUI job's thread.
- **Pairs:** send and remove the remote folder, book and free cores, start and cancel, write to
  `.<run-id>.partial/` and move into place.
- **Counters and offsets:** the byte N of the log after a reconnection, an attempt's number, the
  number of retries, the bytes of a transfer.
- **A queue that more than one actor changes:** the runs `waiting_for_cores` and "Start next",
  the transfer queue per machine, the bookings of two apps.
- **Identity that can repeat:** a SLURM job ID that the cluster uses again, a `pid` after a
  reboot, a run folder that another computer took over or removed.
- **Versions:** a file written by a newer or an older companion (format versions, ROADMAP §10).
- **An app-layer path that loads state again:** Open (`loaded`), New, an app closed while its
  runs go on, an app that crashed. Each one is an event for every run that the study names.

## Write the table

Do these steps before you write the code, and keep the table in your notes or in the review.

1. **Name the states,** also those that nobody wrote down: "sent, not booked", "ended, results
   not retrieved", "cancel asked, process still alive", "taken over by another computer".
2. **List the events, also those in an unusual order:** a cancel while sending, a cancel at the
   end of the run, an `exit_code` written between two reads, a check that times out, a state older
   than the one stored, a second app that books at the same moment, a reboot, the app closed in
   the middle of a step, a second click on Run.
3. **Cross every state with every event.** Each cell needs one of four answers: do it (say what),
   ignore it, refuse it, or "cannot happen", naming what guarantees that. An empty cell is a bug
   that has not happened yet. So is a "cannot happen" that no code guarantees: on another machine,
   only a lock, an atomic rename or a file written last can guarantee an order. Inside one
   process, ask first whether a type can guarantee it (see "Make it explicit when it pays").
   Keep the table small: merge the states that answer every event alike, and the events that
   every state answers alike. Add a row back when two of them differ.
4. **List what must never be true together:** two runs on the same cores, a remote copy removed
   while a file is not retrieved, a run started twice after a crash, a dropped connection shown as
   a failed run.
5. **Decide whether the change needs a TLA+ spec,** as [the next
   section](#decide-whether-it-needs-a-tla-spec) says. If it does, write the spec from this table
   now, before the plan and the code.

For example, a run on a plain machine, in part (ROADMAP §9, §11, §13):

| State | Cancel | `exit_code` appears | Process gone, no `exit_code` | Check fails |
| --- | --- | --- | --- | --- |
| Sending | Stop, remove the remote folder: `send_canceled`. If another computer or app took the run over, keep the folder: `taken_over` | Cannot happen: `run.sh` has not started | Cannot happen: no `pid` yet | Retry the send, up to 3 times |
| `waiting_for_cores` | `canceled`, leave the queue; its folder goes as an ended run's | Cannot happen: `run.sh` has not started | Cannot happen: no `pid` yet | Connection state only |
| `running` | `TERM` to `run.sh`, which passes it on; `KILL` to the session a grace after `term_sent` | Ended: the exit code decides the state | `machine_stopped` | Connection state only |
| `running`, cancel asked | Signal `run.sh`, or `watch.py` without it: the command gets no second `TERM`. Without both, none once `term_sent` exists; without it, the command may have got one: give a grace, then send it. `KILL` a grace after `term_sent` | The exit code wins over the cancel | `canceled` | Connection state only |
| Ended | Ignore | Cannot happen: written once, never deleted | Ignore | Connection state only |

The transfer state of an ended run is a table of its own: `waiting_to_retrieve`, `retrieving`,
`retrieved`, `partly_retrieved`, `failed`, `destination_missing`, against a retry, a drop, the
destination moved, and another computer that retrieves the same run. Write the table of the code
in front of you.

## Decide whether it needs a TLA+ spec

Check the need in the code before you propose a plan. The request alone, or the size of the change,
does not show it:

1. **Name the actors.** Search for each reader and each writer of the state that the change touches:
   its files, its fields and its functions. Count a crash, a dropped connection, and the cleanup or
   the retry that follows. Count each job, and the person too: they click twice, cancel, open
   another study or change the machine while a job runs.
2. **Look for a wrong order.** Write the order of their steps that would have the worst effect, as
   if no lock or rename prevented it. Then read the code that prevents it. A lock or an atomic
   rename does not remove the need for a spec: the spec checks that it is enough. A single thread
   that no interruption leaves half done removes it.
3. **Look for a spec that models this code,** in [specs.md](specs.md#what-each-spec-models). If the
   change alters the steps or their order, the answer is yes: that spec changes first. A spec
   answers for its own actors only. When the change adds one, such as a screen that calls code
   already modeled, do steps 1 and 2 for what the new actor exchanges with the others.
4. **Give the result in the plan.** Without a spec, give the actors, the worst order that you found,
   and the code that makes it harmless. With one,
   [specs.md](specs.md#write-a-spec) says what the plan says.

Then decide:

- **A change needs a spec** when several actors read or change the same state, and a wrong order of
  their steps can lose results, start a run twice, show a wrong state, send a secret to the wrong
  place, or leave a file, a process, a connection or a booking behind. The actors can be two apps,
  two computers, two jobs of an app, a person and a job, or a run and its cancel. They can also be
  one process that a crash or a dropped connection interrupts, and the cleanup or the retry that
  comes after it. For example, a cleanup removes a file that a run is about to read.
- **It needs none** for a pure function, a text, a view that only shows a state, or a state that a
  single thread reads and changes and that no interruption leaves half done. Nor does a change to
  code that a spec models, when the actors, the steps and their order stay the same.
- **When you hesitate, look at the table:** the change needs a spec when a "cannot happen" or an
  "ignore" relies on an order between actors, and a wrong answer there has one of the effects above.

Read [specs.md](specs.md) before you write or change a spec, or code that a spec models. It says how
to write one, how to keep it true to the code, and which code each spec models.

## Answers that often apply

These are common answers, grouped by kind. Your table can need another one.

### The four states

- **A dropped connection is a connection state, never a failed run.** A check that fails or times
  out changes `ConnectionState`. It leaves the execution state as it was (ROADMAP §6, §13).
- **Not knowing is a state.** A run that no source can answer for is `unknown`, never `completed`
  or `failed`: an `sbatch` without an answer, a job gone from `squeue` that `sacct` does not know.
- **An observation older than the stored one is dropped.** Compare `observed_at` before you write.
  A check that started before a cancel can answer after it.
- **Write only what changed,** and keep the native state, its reason and the exit code beside the
  normalized state.

### Processes on the machine

- **The run folder is the authority** (ROADMAP §10). The local record is an index of it. Read the
  folder again before an action that the record alone would decide, such as a removal.
- **Written last means done.** `exit_code` exists only when the command has ended, and `run.sh`
  has ended what it left: it frees the cores. Write it to a temporary file, then rename it, so
  that a reader never sees half of it. A reader that finds `exit_code` reads it before it
  decides; it never deletes it on read.
- **"Cancel asked" is not "has stopped".** `cancel_requested` is a request state. The run ends when
  `exit_code` appears or the process is gone. Until then, a check can still see it `running`.
- **The end of a run and a cancel can cross.** The exit code wins over the cancel (ROADMAP §13).
- **A `pid` or a job ID is not an identity alone.** A reboot reuses `pid`s; a cluster reuses job
  IDs. Find a SLURM job by its name, which holds the run ID, and match a process with its run
  folder.
- **Detached means detached from everything local.** A run that must survive the app starts with
  `setsid nohup`, and nothing in it waits for the `ssh` that started it.

### Bookings and queues

- **One decision under one lock.** Read the bookings, free the stale ones, write the new one and
  start the run in one command under `flock` (ROADMAP §9). A read, then a later write, lets two
  apps book the same cores. A start in a later command can come after its booking is stale.
- **Stale means proven gone:** the process is gone, or `exit_code` is written. A booking that the
  app cannot check, such as during a lost connection, stays.
- **A queue keeps its order across a restart.** Waiting runs come back after Open in their order,
  already sent. Nothing starts while the app is closed.

### Transfers and files

- **Write beside, then move.** Retrieved files go to `.<run-id>.partial/`, then into place. A
  failure or a cancel leaves no half-filled folder, and reports no success.
- **Each remote copy has one owner at each moment.** The app removes it by itself only when every
  file is retrieved and still on this computer. Only the computer and the app that hold the run can
  remove it. Another computer may have taken the run over or retrieved it: a remote copy that is
  gone is a state, not an error.
- **A retry starts from a known point.** A send restarts from the start; a log stream restarts
  from byte N, counted in bytes. A retry has a bound and a growing delay.
- **A file from a newer version is left alone.** Read the format version first; "Started by a newer
  version" is a state, not a parse error.

### The app layer and ComposeUI

- **A blocking call runs in a ComposeUI job, never on the main thread.** The job hands its result to
  the main thread. Check, on the main thread, that the run and the session it reports to still
  exist.
- **Closing the app cancels its jobs, not its runs.** A canceled checking job leaves every run in
  its last state. The checking jobs run in the app's service: Open and New don't stop them, and
  the app's next start starts them again. A session's look for the ended runs stops at Open:
  `follow` starts it again. Its other jobs, such as a cancel or a takeover, can go on after Open,
  but the session no longer hears of their end: `follow` waits for it.
- **A service has no session.** What it writes, every session sees through `changed`. What it
  finds, such as a run `taken_over`, calls no session's function: a session hears of it at its
  next Open, or by reading the records.
- **A `Task` makes a second click do nothing,** but a second app, or a second computer, can still
  act on the same run. The run folder must refuse what the app cannot.
- **Record before you send.** The local record is written before anything leaves the computer, so
  that a crash never lets the app start the same run twice (ROADMAP §12).

## Prove it

Follow the `test-audit` skill: each test must fail without the fix, for the intended reason.

- **Drive each order through the fake `ssh`, `wsl.exe` and solver.** A fake that
  fails in a given way, at a given byte, makes a drop or a timeout happen at the exact step.
- **Hold a run in a state with a gate,** such as a fake solver that blocks until a file appears.
  Check that the state was reached, make the other event happen, then release the gate in
  `finally`. A fixed sleep does not prove the order (see "Waiting for work in another process" in
  the `test-audit` skill).
- **Hold a race with the real lock.** Hold `flock` from the test, check that the second booking
  waits, then release it.
- **A fake that several threads or processes call decides by its own input,** not by the order of
  the calls. Give each call what its own run folder says. Compare what they record without its
  order (`sorted(...)`), unless the test holds that order.
- **Close and reopen the app in each phase:** sending, waiting, running, ended and not retrieved,
  retrieving. Kill the process without `exit_code`. These are the cases of ROADMAP §16.
- **Test an event against each state that it can reach,** not only the normal order.
- **Check the order between several actors with a TLA+ spec** (step 5 of "Write the table"), such as
  `specs/Bookings.tla`. The checker tries every order, also those that no table names. Say in
  the spec what it leaves out and what it assumes. [specs.md](specs.md) says how the specs are kept
  true to the code.
- **Use a `RuleBasedStateMachine` when states combine,** such as bookings on a fake clock, or a
  run's execution and transfer states. See "Property-based tests (Hypothesis)" in the
  `test-audit` skill.
- **A cell answered "ignore" or "refuse" needs a test too.** It must fail if the guard goes away.

## Make it explicit when it pays

When the table has more than a few real states, or a bug came from a missing cell, say so in the
review, and propose making the states explicit. This is a separate change, unless the fix needs
it: a commit of its own. Such a change can:

- Put the transition in one place, such as one function that takes the stored state and an
  observation and returns the next state.
- Replace flags that must agree with one field that holds the state, an `enum.Enum` with the
  string values that the files store.
- Make the invalid state impossible to write, so that mypy refuses it, not a test (`AGENTS.md`,
  "Code style"). Name each value of the enum in a decision, then call `assert_never`. Make a
  class per kind, such as `StoredRun` and `UnreadableFolder`, instead of `Optional` fields that
  must agree. Then remove the test that checked the invariant: the type holds it.
- Add a state-machine test, which fails whether or not someone read this skill.

## Report

In a review or a pull request, say which state machine the change touches, which of the four
states it is, and which cells it adds or changes. Say which orders of events you checked, and
which you did not.

Before you change what an existing path does, such as a check or a retrieval, find all its
callers and check the change for each one. A behavior that looks wrong for one caller can be what
another needs.
