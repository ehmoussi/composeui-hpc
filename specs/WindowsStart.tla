---------------------------- MODULE WindowsStart ----------------------------
(***************************************************************************)
(* The start of the runs of this computer on Windows, their core bookings  *)
(* and the removal of their folders: runner/windows/. Bookings.tla and     *)
(* RunFolder.tla have Linux's.                                             *)
(*                                                                         *)
(* The computer has one core, and each run takes it. An app starts a       *)
(* watcher, a detached process, which runs the command in a job of         *)
(* Windows. The watcher itself books the core, under the bookings' lock,   *)
(* and writes the run's `pid` before it lets the lock go (`PidUnderLock`). *)
(* So the app that started it can end at any moment, and no booking waits  *)
(* for a start: Linux's 5 minutes and its `launched` file go. With         *)
(* `PidUnderLock` FALSE, the lock goes between the two: a command can then *)
(* start twice.                                                            *)
(*                                                                         *)
(* A process is known by its `pid` and its creation time: a watcher that   *)
(* died is never taken for another one ("dead").                           *)
(*                                                                         *)
(* A watcher can be killed at any step, and Windows then ends its job, a   *)
(* moment later (`JobEnds`): the command still computes in between. So a   *)
(* run goes on while its watcher or its command does (`SeesCommand`). With *)
(* `SeesCommand` FALSE, two runs share the core in this moment. A disk     *)
(* that refuses the booking or the `pid` ends the watcher too: it is taken *)
(* as killed.                                                              *)
(*                                                                         *)
(* The user's cancel marks the run, then looks for its `pid`: without one, *)
(* it answers that the run is canceled. The watcher reads the mark once    *)
(* its `pid` is written: the command never starts after this answer.       *)
(*                                                                         *)
(* A removal, and the write of `pid`, are one step each: they run under    *)
(* the folder's lock, whose file is outside the folder, since Windows      *)
(* doesn't rename a folder that holds an open file. A removal that a       *)
(* reader's open file refuses changes nothing.                             *)
(*                                                                         *)
(* A removal can come before `pid`, without a cancel, as for a run that    *)
(* waits: the watcher finds the folder gone and ends. Linux refuses it     *)
(* once `launched` exists.                                                 *)
(*                                                                         *)
(* The command starts suspended, and runs only once it is in the job and   *)
(* its process is written: `ReadCancel` is one step for whoever looks.     *)
(*                                                                         *)
(* The spec assumes that a watcher doesn't hang before its `pid`: one that *)
(* a user suspends there holds the bookings' lock, and no other run starts *)
(* until it is killed.                                                     *)
(*                                                                         *)
(* Left out: how a run ends, which WindowsEnd.tla has; the core lists; the *)
(* two apps that take a run over; the send of the folder; a set-up that    *)
(* fails; an app whose own job takes its watcher down; and a process that  *)
(* the command left, which `SeesCommand` can't see once the watcher died:  *)
(* it ends with the job.                                                   *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Runs,
    Watchers,      \* the watchers that can live at once, started by any app
    PidUnderLock,  \* `pid` is written under the lock of the booking
    SeesCommand    \* a run goes on while its command does, also without its watcher

None == "none"
Dead == "dead"

VARIABLES
    step,      \* each watcher
    run,       \* the run that it was started for, or None
    lock,      \* the watcher that holds the bookings' lock, or None
    booking,   \* the watcher that each run's booking names, None, or Dead
    \* the files of each run's folder, and whether it is there
    there,
    pid,       \* the same as `booking`
    asked,     \* `cancel_requested`
    exited,    \* `exit_code`
    computes,  \* whether a process of the run computes
    \* ghost variables, for the properties only
    told,      \* a cancel answered that the run never starts
    starts     \* how many times each command was started

folders == <<there, pid, asked, exited>>
ghosts == <<told, starts>>
vars == <<step, run, lock, booking, folders, computes, ghosts>>

\* "starts": it has done nothing. "booked": its booking is written. "ready": its `pid` is.
\* "runs": the command. "left": the command has ended, and may have left processes
Steps == {"none", "starts", "booked", "ready", "runs", "left"}

TypeOK ==
    /\ step \in [Watchers -> Steps]
    /\ run \in [Watchers -> Runs \cup {None}]
    /\ lock \in Watchers \cup {None}
    /\ {booking, pid} \subseteq [Runs -> Watchers \cup {None, Dead}]
    /\ {there, asked, exited, computes, told} \subseteq [Runs -> BOOLEAN]
    /\ starts \in [Runs -> 0..2]

Init ==
    /\ step = [w \in Watchers |-> "none"] /\ run = [w \in Watchers |-> None]
    /\ lock = None /\ booking = [r \in Runs |-> None]
    /\ there = [r \in Runs |-> TRUE] /\ pid = [r \in Runs |-> None]
    /\ asked = [r \in Runs |-> FALSE] /\ exited = [r \in Runs |-> FALSE]
    /\ computes = [r \in Runs |-> FALSE]
    /\ told = [r \in Runs |-> FALSE] /\ starts = [r \in Runs |-> 0]

\* whether the run of a process known as `who` goes on, as the code can see it
GoesOn(r, who) == who \in Watchers \/ (SeesCommand /\ who = Dead /\ computes[r])

Stale(r) == ~there[r] \/ exited[r] \/ ~GoesOn(r, booking[r])

\* the watcher ends, by itself or killed: the system frees its lock, and its `pid` is nobody's
Ends(w, bookings, pids) ==
    /\ step' = [step EXCEPT ![w] = "none"] /\ run' = [run EXCEPT ![w] = None]
    /\ lock' = IF lock = w THEN None ELSE lock
    /\ booking' = [r \in Runs |-> IF bookings[r] = w THEN Dead ELSE bookings[r]]
    /\ pid' = [r \in Runs |-> IF pids[r] = w THEN Dead ELSE pids[r]]

-----------------------------------------------------------------------------

\* an app starts a watcher for a run that waits, as far as it knows
Launch(w, r) ==
    /\ step[w] = "none" /\ there[r] /\ pid[r] = None /\ ~asked[r] /\ ~exited[r]
    /\ step' = [step EXCEPT ![w] = "starts"] /\ run' = [run EXCEPT ![w] = r]
    /\ UNCHANGED <<lock, booking, folders, computes, ghosts>>

\* the watcher reads the bookings and writes its own, or ends: the run started already, was
\* removed, or waits for the core
Book(w) ==
    LET r == run[w]
        kept == [o \in Runs |-> IF Stale(o) THEN None ELSE booking[o]]
        free == \A o \in Runs \ {r} : kept[o] = None
    IN  /\ step[w] = "starts" /\ lock = None
        /\ IF there[r] /\ pid[r] = None /\ free
           THEN /\ booking' = [kept EXCEPT ![r] = w]
                /\ step' = [step EXCEPT ![w] = "booked"]
                /\ lock' = IF PidUnderLock THEN w ELSE None
                /\ UNCHANGED <<run, pid>>
           ELSE Ends(w, kept, pid)
        /\ UNCHANGED <<there, asked, exited, computes, ghosts>>

\* a removal can have come since the booking
WritePid(w) ==
    /\ step[w] = "booked"
    /\ IF there[run[w]]
       THEN /\ pid' = [pid EXCEPT ![run[w]] = w]
            /\ step' = [step EXCEPT ![w] = "ready"]
            /\ lock' = IF lock = w THEN None ELSE lock
            /\ UNCHANGED <<run, booking>>
       ELSE Ends(w, booking, pid)
    /\ UNCHANGED <<there, asked, exited, computes, ghosts>>

ReadCancel(w) ==
    LET r == run[w]
    IN  /\ step[w] = "ready"
        /\ IF asked[r]
           THEN step' = [step EXCEPT ![w] = "left"] /\ UNCHANGED <<computes, starts>>
           ELSE /\ step' = [step EXCEPT ![w] = "runs"]
                /\ computes' = [computes EXCEPT ![r] = TRUE]
                /\ starts' = [starts EXCEPT ![r] = @ + 1]
        /\ UNCHANGED <<run, lock, booking, folders, told>>

\* by itself, or by the watcher: it can leave processes that compute
CommandEnds(w) ==
    /\ step[w] = "runs"
    /\ step' = [step EXCEPT ![w] = "left"]
    /\ \E leaves \in BOOLEAN : computes' = [computes EXCEPT ![run[w]] = leaves]
    /\ UNCHANGED <<run, lock, booking, folders, ghosts>>

\* the watcher ends its job
EndLeft(w) ==
    /\ step[w] = "left" /\ computes[run[w]]
    /\ computes' = [computes EXCEPT ![run[w]] = FALSE]
    /\ UNCHANGED <<step, run, lock, booking, folders, ghosts>>

WriteExitCode(w) ==
    /\ step[w] = "left" /\ ~computes[run[w]]
    /\ exited' = [exited EXCEPT ![run[w]] = TRUE]
    /\ Ends(w, booking, pid)
    /\ UNCHANGED <<there, asked, computes, ghosts>>

Killed(w) ==
    /\ step[w] # "none"
    /\ Ends(w, booking, pid)
    /\ UNCHANGED <<there, asked, exited, computes, ghosts>>

\* Windows ends the job of a watcher that died
JobEnds(r) ==
    /\ computes[r] /\ \A w \in Watchers : run[w] = r => step[w] \notin {"runs", "left"}
    /\ computes' = [computes EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<step, run, lock, booking, folders, ghosts>>

Restart ==
    /\ step' = [w \in Watchers |-> "none"] /\ run' = [w \in Watchers |-> None]
    /\ lock' = None
    /\ booking' = [r \in Runs |-> IF booking[r] = None THEN None ELSE Dead]
    /\ pid' = [r \in Runs |-> IF pid[r] = None THEN None ELSE Dead]
    /\ computes' = [r \in Runs |-> FALSE]
    /\ UNCHANGED <<there, asked, exited, ghosts>>

Cancel(r) ==
    /\ there[r] /\ ~asked[r] /\ ~exited[r]
    /\ asked' = [asked EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<step, run, lock, booking, there, pid, exited, computes, ghosts>>

\* the cancel looks for `pid` once the mark is written
Answer(r) ==
    /\ there[r] /\ asked[r] /\ pid[r] = None /\ ~told[r]
    /\ told' = [told EXCEPT ![r] = TRUE]
    /\ UNCHANGED <<step, run, lock, booking, folders, computes, starts>>

\* refused for a run that goes on
Remove(r) ==
    /\ there[r] /\ (exited[r] \/ ~GoesOn(r, pid[r]))
    /\ there' = [there EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<step, run, lock, booking, pid, asked, exited, computes, ghosts>>

Next ==
    \/ \E w \in Watchers :
        \/ \E r \in Runs : Launch(w, r)
        \/ Book(w) \/ WritePid(w) \/ ReadCancel(w) \/ CommandEnds(w) \/ EndLeft(w)
        \/ WriteExitCode(w) \/ Killed(w)
    \/ \E r \in Runs : JobEnds(r) \/ Cancel(r) \/ Answer(r) \/ Remove(r)
    \/ Restart

\* a watcher goes on, a command ends, and Windows ends the job of a dead watcher
Fairness ==
    /\ \A w \in Watchers :
        /\ SF_vars(Book(w)) /\ WF_vars(WritePid(w)) /\ WF_vars(ReadCancel(w))
        /\ WF_vars(CommandEnds(w)) /\ WF_vars(EndLeft(w)) /\ WF_vars(WriteExitCode(w))
    /\ \A r \in Runs : WF_vars(JobEnds(r))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* two runs never compute on the core at once
NoSharedCore == \A one, other \in Runs : computes[one] /\ computes[other] => one = other

\* a run that computes holds its core for the next bookings
RunningIsBooked == \A r \in Runs : computes[r] => ~Stale(r)

\* the command of a run never runs twice
StartedOnce == \A r \in Runs : starts[r] <= 1

\* a run that computes keeps its folder
RunKeepsItsFolder == \A r \in Runs : computes[r] => there[r]

\* a run that a cancel said would never start doesn't
CanceledNeverComputes == \A r \in Runs : told[r] => starts[r] = 0

\* `exit_code` says that nothing of the run computes
EndsAreEnds == \A r \in Runs : exited[r] => ~computes[r]

\* no run holds the core for ever, no watcher the bookings, and a watcher ends
CoreComesBack == \A r \in Runs : []<>Stale(r)
LockComesBack == []<>(lock = None)
WatcherEnds == \A w \in Watchers : step[w] = "starts" ~> step[w] = "none"
=============================================================================
