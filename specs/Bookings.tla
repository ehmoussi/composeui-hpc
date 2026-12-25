------------------------------ MODULE Bookings ------------------------------
(***************************************************************************)
(* The core bookings of a plain machine, the start of its runs, and how    *)
(* their end frees the core, in src/composeui_hpc/runner: bookings.py,     *)
(* bookings_remote.py, `chpc_finish` of run.sh in runfolder.py, and        *)
(* `launch`, `cancel` and `remove` in providers/plain.py. See ROADMAP.md,  *)
(* section 9.                                                              *)
(*                                                                         *)
(* The machine has one core, and each run takes it. Several computers      *)
(* launch the runs, each with one command at a time. A command books the   *)
(* core, creates the run's `launched` file, starts run.sh, and waits for   *)
(* its `pid`, all under the bookings' lock (`OneCommand`). The booking     *)
(* script is one atomic step: its process holds the lock until its end,    *)
(* also when the command that runs it is killed. Before, a second command  *)
(* started run.sh, without the lock: with `OneCommand` FALSE, two runs     *)
(* share the core.                                                         *)
(*                                                                         *)
(* A command can end at any step (`Cut`): stopped on the machine, or, with *)
(* `OneCommand` FALSE, by a computer that lost its connection.             *)
(*                                                                         *)
(* A booking without `pid` is stale 5 minutes after its run was last       *)
(* booked: a run booked again starts them again. The spec takes no time    *)
(* but this one: `FiveMinutes` can come at any moment, such as while a     *)
(* computer sleeps. A run.sh can be slower, with no command that waits for *)
(* it any more: it holds a lock on `launched` until its `pid` is written,  *)
(* and its booking stays (`SeesStarts`). Before, only the time counted:    *)
(* with `SeesStarts` FALSE, two runs share the core.                       *)
(*                                                                         *)
(* One case is left out: a run.sh slower than the 5 minutes whose lock the *)
(* booking doesn't see. Version 0.1.0 launched it or makes the booking, or *)
(* it is on another node of a cluster, which doesn't show its locks.       *)
(*                                                                         *)
(* A run.sh can fail to write its `pid`, such as on a full disk. It then   *)
(* removes `launched` and ends, without starting its command: the run can  *)
(* be launched again (`PidFirst`). Before, it started its command all the  *)
(* same: with `PidFirst` FALSE, the run computes without a `pid`, its      *)
(* booking turns stale, and two runs share the core.                       *)
(*                                                                         *)
(* A run.sh can also end before its `pid`, such as without setsid. The     *)
(* command that waits for the `pid` then removes `launched`. In both       *)
(* cases, this command frees the cores at once (`FailedStart`). A run.sh   *)
(* of version 0.1.0 is left out: its `launched` stays.                     *)
(*                                                                         *)
(* `exit_code` frees the core. The command can end and leave processes     *)
(* that compute: run.sh ends them before it writes `exit_code`             *)
(* (`EndsLeft`). Before, it wrote it at once: with `EndsLeft` FALSE, two   *)
(* runs share the core.                                                    *)
(*                                                                         *)
(* run.sh can be killed alone, and what it started goes on: the run keeps  *)
(* its core until its last process ends. All of it can be killed too, by a *)
(* cancel after its grace, or by the machine, which can also restart at    *)
(* any step. A cancel that ends the command with TERM is an end as         *)
(* another, and one that comes before the command a very short run. A run  *)
(* that nothing computes any more can be removed at any step.              *)
(*                                                                         *)
(* No run holds the core for ever, nor for nothing: it is free again in    *)
(* the end, and so is the bookings' lock. The spec assumes that each       *)
(* command ends, and what it leaves when run.sh was killed, alone or by a  *)
(* cancel; that the 5 minutes pass; and that a launch and a run.sh that    *)
(* starts don't stay for ever at one step.                                 *)
(*                                                                         *)
(* Left out: the core lists; a process that left the run's session, which  *)
(* no rule of the code sees; and one that KILL doesn't end within 5 s,     *)
(* such as on a file system that doesn't answer.                           *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Runs,
    Computers,
    OneCommand,  \* one command books and starts, under the lock
    PidFirst,    \* run.sh starts its command only once its `pid` is written
    SeesStarts,  \* the booking of a run.sh that is starting stays, however slow it is
    EndsLeft     \* run.sh ends what the command left before it writes `exit_code`

NoRun == "none"
Free == "free"

VARIABLES
    phase,    \* each run, as its folder's files say it
    booking,  \* each run's booking: "none", "fresh", or "old" after 5 minutes
    command,  \* the run that each computer's command launches, or NoRun
    lock,     \* the computer whose command holds the bookings' lock, or Free
    computes, \* whether a process of each run computes
    \* ghost variable, for the properties only
    starts    \* how many times each run's command was started

vars == <<phase, booking, command, lock, computes, starts>>

\* "sent": no `launched` file. "launched": run.sh is starting. "lost": launched, and run.sh
\* died before its `pid`: the kernel freed its lock on `launched`. "running": `pid` is written.
\* "hidden": the command goes on without `pid`. "left": the command has ended, and run.sh ends
\* what it left. "orphan": run.sh was killed, and a process of its session goes on. "stopped":
\* `pid` is written, no process is left, and `exit_code` isn't written. "ended": it is written.
\* "removed": the run's folder is gone
Phases == {"sent", "launched", "lost", "running", "hidden", "left", "orphan", "stopped", "ended",
           "removed"}

TypeOK ==
    /\ phase \in [Runs -> Phases]
    /\ booking \in [Runs -> {"none", "fresh", "old"}]
    /\ command \in [Computers -> Runs \cup {NoRun}]
    /\ lock \in Computers \cup {Free}
    /\ computes \in [Runs -> BOOLEAN]
    /\ starts \in [Runs -> 0..2]

Init ==
    /\ phase = [r \in Runs |-> "sent"]
    /\ booking = [r \in Runs |-> "none"]
    /\ command = [c \in Computers |-> NoRun]
    /\ lock = Free
    /\ computes = [r \in Runs |-> FALSE]
    /\ starts = [r \in Runs |-> 0]

\* `is_stale` of bookings_remote.py
Stale(r) ==
    \/ phase[r] \in {"stopped", "ended", "removed"}
    \/ /\ booking[r] = "old" /\ phase[r] \in {"sent", "launched", "lost", "hidden"}
       /\ ~(SeesStarts /\ phase[r] = "launched")

\* the bookings, once the script has freed the stale ones
Kept == [r \in Runs |-> IF Stale(r) THEN "none" ELSE booking[r]]

\* the command of `c` ends, and gives the lock back if it holds it
Release(c) ==
    /\ command' = [command EXCEPT ![c] = NoRun]
    /\ lock' = IF lock = c THEN Free ELSE lock

\* the booking script: a run that has a booking keeps it, fresh, as an old one is
\* stale here; one that finds no free core waits. A lost run is first made as one never launched:
\* its `launched` and its cores go
Book(c, r) ==
    LET before == IF phase[r] = "lost" THEN [Kept EXCEPT ![r] = "none"] ELSE Kept
    IN  /\ lock = Free /\ command[c] = NoRun /\ phase[r] \in {"sent", "lost"}
        /\ phase' = [phase EXCEPT ![r] = "sent"]
        /\ IF before[r] # "none" \/ \A other \in Runs : before[other] = "none"
           THEN /\ booking' = IF before[r] # "none" THEN before ELSE [before EXCEPT ![r] = "fresh"]
                /\ command' = [command EXCEPT ![c] = r]
                /\ lock' = IF OneCommand THEN c ELSE Free
           ELSE booking' = before /\ UNCHANGED <<command, lock>>
        /\ UNCHANGED <<computes, starts>>

\* `launched` is created if it doesn't exist, then run.sh is started: once, unless `pid` is refused
Start(c) ==
    /\ command[c] # NoRun
    /\ phase[command[c]] = "sent"
    /\ phase' = [phase EXCEPT ![command[c]] = "launched"]
    /\ UNCHANGED <<booking, command, lock, computes, starts>>

\* run.sh writes `pid`, whether a command waits for it or not
WritePid(r) ==
    /\ phase[r] = "launched"
    /\ phase' = [phase EXCEPT ![r] = "running"]
    /\ computes' = [computes EXCEPT ![r] = TRUE]
    /\ starts' = [starts EXCEPT ![r] = @ + 1]
    /\ UNCHANGED <<booking, command, lock>>

\* the command that waits for the `pid` of `r`, if one does, sees that it never comes: it frees
\* the cores and ends. The code removes the run's `cores` file: its booking no longer counts
FailedStart(r) ==
    /\ command' = [c \in Computers |-> IF command[c] = r THEN NoRun ELSE command[c]]
    /\ lock' = IF lock # Free /\ command[lock] = r THEN Free ELSE lock
    /\ booking' = IF \E c \in Computers : command[c] = r
                  THEN [booking EXCEPT ![r] = "none"]
                  ELSE booking

\* the disk refuses `pid`. The command that waits for it ends, as it finds `launched` gone: in one
\* step here, since with `OneCommand` it holds the lock until then and does nothing else
PidRefused(r) ==
    /\ phase[r] = "launched"
    /\ IF PidFirst
       THEN /\ phase' = [phase EXCEPT ![r] = "sent"]
            /\ FailedStart(r)
            /\ UNCHANGED <<computes, starts>>
       ELSE /\ phase' = [phase EXCEPT ![r] = "hidden"]
            /\ computes' = [computes EXCEPT ![r] = TRUE]
            /\ starts' = [starts EXCEPT ![r] = @ + 1]
            /\ UNCHANGED <<booking, command, lock>>

\* run.sh ends before its `pid`, such as without setsid. The command that waits for it sees that
\* its process has ended, removes `launched` and ends: in one step, as above. When no command
\* waits any more, such as when the machine restarts, the run is lost: the next booking sees it
NeverStarts(r) ==
    /\ phase[r] = "launched"
    /\ IF \E c \in Computers : command[c] = r
       THEN phase' = [phase EXCEPT ![r] = "sent"]
       ELSE phase' = [phase EXCEPT ![r] = "lost"]
    /\ FailedStart(r)
    /\ UNCHANGED <<computes, starts>>

\* the command has seen `pid`, or has waited too long for it, or found the run launched, or is
\* stopped at any step before
Cut(c) ==
    /\ command[c] # NoRun
    /\ Release(c)
    /\ UNCHANGED <<phase, booking, computes, starts>>

FiveMinutes(r) ==
    /\ booking[r] = "fresh"
    /\ booking' = [booking EXCEPT ![r] = "old"]
    /\ UNCHANGED <<phase, command, lock, computes, starts>>

\* what the steps of the end of a run leave as it is
UnchangedByEnds == UNCHANGED <<booking, command, lock, starts>>

\* the command ends by itself, at its time limit or by a cancel's TERM. It can leave processes
\* that compute
CommandEnds(r) ==
    /\ phase[r] \in {"running", "hidden"}
    /\ phase' = [phase EXCEPT ![r] = IF EndsLeft THEN "left" ELSE "ended"]
    /\ \E leaves \in BOOLEAN : computes' = [computes EXCEPT ![r] = leaves]
    /\ UnchangedByEnds

\* the last process that the command left ends, by itself or by run.sh
LeftEnds(r) ==
    /\ phase[r] \in {"left", "orphan", "ended"} /\ computes[r]
    /\ computes' = [computes EXCEPT ![r] = FALSE]
    /\ phase' = [phase EXCEPT ![r] = IF @ = "orphan" THEN "stopped" ELSE @]
    /\ UnchangedByEnds

WriteExitCode(r) ==
    /\ phase[r] = "left" /\ ~computes[r]
    /\ phase' = [phase EXCEPT ![r] = "ended"]
    /\ UNCHANGED computes
    /\ UnchangedByEnds

\* run.sh alone is killed: what it started goes on
RunShKilled(r) ==
    /\ phase[r] \in {"running", "left"}
    /\ phase' = [phase EXCEPT ![r] = IF computes[r] THEN "orphan" ELSE "stopped"]
    /\ UNCHANGED computes
    /\ UnchangedByEnds

\* all the processes of the run are killed, by a cancel after its grace or by the machine
AllKilled(r) ==
    /\ phase[r] \in {"running", "left", "orphan"}
    /\ phase' = [phase EXCEPT ![r] = "stopped"]
    /\ computes' = [computes EXCEPT ![r] = FALSE]
    /\ UnchangedByEnds

\* the cancel that killed the run writes `exit_code`, as run.sh can't
CancelWrites(r) ==
    /\ phase[r] = "stopped"
    /\ phase' = [phase EXCEPT ![r] = "ended"]
    /\ UNCHANGED computes
    /\ UnchangedByEnds

\* `remove` refuses a run that goes on. Once it is canceled, it takes one whose run.sh is starting,
\* which finds the folder gone and ends
Remove(r) ==
    /\ phase[r] \in {"sent", "launched", "lost", "stopped", "ended"}
    /\ phase' = [phase EXCEPT ![r] = "removed"]
    /\ UNCHANGED computes
    /\ UnchangedByEnds

\* the machine restarts: its processes end, those of the launches too, and its files stay
Restart ==
    /\ phase' = [r \in Runs |->
                    IF phase[r] \in {"launched", "hidden"} THEN "lost"
                    ELSE IF phase[r] \in {"running", "left", "orphan"} THEN "stopped"
                    ELSE phase[r]]
    /\ computes' = [r \in Runs |-> FALSE]
    /\ command' = [c \in Computers |-> NoRun]
    /\ lock' = Free
    /\ UNCHANGED <<booking, starts>>

Next ==
    \/ \E c \in Computers, r \in Runs : Book(c, r)
    \/ \E c \in Computers : Start(c) \/ Cut(c)
    \/ \E r \in Runs :
        \/ WritePid(r) \/ PidRefused(r) \/ NeverStarts(r) \/ FiveMinutes(r)
        \/ CommandEnds(r) \/ LeftEnds(r) \/ WriteExitCode(r)
        \/ RunShKilled(r) \/ AllKilled(r) \/ CancelWrites(r) \/ Remove(r)
    \/ Restart

\* what the spec assumes to go on: each step here is taken in the end, unless another one is
Fairness ==
    /\ \A c \in Computers : WF_vars(Cut(c))
    /\ \A r \in Runs :
        /\ WF_vars(WritePid(r)) /\ WF_vars(FiveMinutes(r))
        /\ WF_vars(CommandEnds(r)) /\ WF_vars(LeftEnds(r)) /\ WF_vars(WriteExitCode(r))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* two runs never compute on the core at once
NoSharedCore ==
    \A one, other \in Runs :
        computes[one] /\ computes[other] => one = other

\* a run that computes holds its core for the next bookings
RunningIsBooked == \A r \in Runs : computes[r] => booking[r] # "none" /\ ~Stale(r)

\* the command of a run never runs twice
StartedOnce == \A r \in Runs : starts[r] <= 1

\* no run holds the core for ever
CoreComesBack == \A r \in Runs : []<>(booking[r] = "none" \/ Stale(r))

\* no command holds the bookings for ever
LockComesBack == []<>(lock = Free)
=============================================================================
