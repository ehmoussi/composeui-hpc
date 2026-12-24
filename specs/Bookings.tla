------------------------------ MODULE Bookings ------------------------------
(***************************************************************************)
(* The core bookings of a plain machine, and the start of its runs, in     *)
(* src/composeui_hpc/runner: bookings.py, bookings_remote.py, and `launch` *)
(* in providers/plain.py. See ROADMAP.md, section 9.                       *)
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
(* The core lists, the cancels, the removals, a run killed without         *)
(* `exit_code` and a machine that restarts during a command are left out.  *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Runs,
    Computers,
    OneCommand,  \* one command books and starts, under the lock
    PidFirst,    \* run.sh starts its command only once its `pid` is written
    SeesStarts   \* the booking of a run.sh that is starting stays, however slow it is

NoRun == "none"
Free == "free"

VARIABLES
    phase,    \* each run, as its folder's files say it
    booking,  \* each run's booking: "none", "fresh", or "old" after 5 minutes
    command,  \* the run that each computer's command launches, or NoRun
    lock,     \* the computer whose command holds the bookings' lock, or Free
    \* ghost variable, for the properties only
    starts    \* how many times each run's command was started

vars == <<phase, booking, command, lock, starts>>

\* "sent": no `launched` file. "launched": run.sh is starting. "lost": launched, and run.sh
\* died before its `pid`: the kernel freed its lock on `launched`. "running": `pid` is written.
\* "hidden": the command goes on without `pid`. "ended": `exit_code` is written
Phases == {"sent", "launched", "lost", "running", "hidden", "ended"}

\* the phases of a run whose command goes on, with a `pid` or not
Computing == {"running", "hidden"}

TypeOK ==
    /\ phase \in [Runs -> Phases]
    /\ booking \in [Runs -> {"none", "fresh", "old"}]
    /\ command \in [Computers -> Runs \cup {NoRun}]
    /\ lock \in Computers \cup {Free}
    /\ starts \in [Runs -> 0..2]

Init ==
    /\ phase = [r \in Runs |-> "sent"]
    /\ booking = [r \in Runs |-> "none"]
    /\ command = [c \in Computers |-> NoRun]
    /\ lock = Free
    /\ starts = [r \in Runs |-> 0]

\* `is_stale` of bookings_remote.py
Stale(r) ==
    \/ phase[r] = "ended"
    \/ /\ booking[r] = "old" /\ phase[r] # "running"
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
        /\ UNCHANGED starts

\* `launched` is created if it doesn't exist, then run.sh is started: once, unless `pid` is refused
Start(c) ==
    /\ command[c] # NoRun
    /\ phase[command[c]] = "sent"
    /\ phase' = [phase EXCEPT ![command[c]] = "launched"]
    /\ UNCHANGED <<booking, command, lock, starts>>

\* run.sh writes `pid`, whether a command waits for it or not
WritePid(r) ==
    /\ phase[r] = "launched"
    /\ phase' = [phase EXCEPT ![r] = "running"]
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
            /\ UNCHANGED starts
       ELSE /\ phase' = [phase EXCEPT ![r] = "hidden"]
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
    /\ UNCHANGED starts

\* the command has seen `pid`, or has waited too long for it, or found the run launched, or is
\* stopped at any step before
Cut(c) ==
    /\ command[c] # NoRun
    /\ Release(c)
    /\ UNCHANGED <<phase, booking, starts>>

FiveMinutes(r) ==
    /\ booking[r] = "fresh"
    /\ booking' = [booking EXCEPT ![r] = "old"]
    /\ UNCHANGED <<phase, command, lock, starts>>

End(r) ==
    /\ phase[r] \in Computing
    /\ phase' = [phase EXCEPT ![r] = "ended"]
    /\ UNCHANGED <<booking, command, lock, starts>>

Next ==
    \/ \E c \in Computers, r \in Runs : Book(c, r)
    \/ \E c \in Computers : Start(c) \/ Cut(c)
    \/ \E r \in Runs :
        WritePid(r) \/ PidRefused(r) \/ NeverStarts(r) \/ FiveMinutes(r) \/ End(r)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------

\* two runs never compute on the core at once
NoSharedCore ==
    \A one, other \in Runs :
        phase[one] \in Computing /\ phase[other] \in Computing => one = other

\* a run that goes on holds its core for the next bookings
RunningIsBooked == \A r \in Runs : phase[r] \in Computing => booking[r] # "none"

\* the command of a run never runs twice
StartedOnce == \A r \in Runs : starts[r] <= 1
=============================================================================
