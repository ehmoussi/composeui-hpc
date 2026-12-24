------------------------------- MODULE Records -------------------------------
(***************************************************************************)
(* What the apps of two computers record of one run, and what they decide  *)
(* from it, in src/composeui_hpc/app: jobs.py, checks.py and records.py.   *)
(* See ROADMAP.md, sections 6, 11 and 13.                                  *)
(*                                                                         *)
(* `Starter` starts the run. Each computer can take it over, cancel it,    *)
(* retrieve it, remove it, abandon it, follow it again and try it again.   *)
(* Retry makes the next attempt, in a folder of its own.                   *)
(*                                                                         *)
(* The run folder is simpler than in RunFolder.tla, which checks it: each  *)
(* command on the machine is one step. A record is written in a later step *)
(* when something can come between the two.                                *)
(*                                                                         *)
(* A job holds the claim of its attempt. A click can come from another     *)
(* session of the same computer: only the claim and the record stop it. A  *)
(* job can end at any step without a word (`Stop`), as when its app        *)
(* closes. A command can fail without an answer from the machine: the      *)
(* actions with `reached` FALSE.                                           *)
(*                                                                         *)
(* A check of the runs reads and records in one step. The code drops what  *)
(* it read when a takeover of its own app or a newer state came between,   *)
(* and reads the holder again after it writes that another computer took   *)
(* the run over, for a takeover of another window of the app.              *)
(*                                                                         *)
(* An attempt canceled before its start, or taken over and removed, leaves *)
(* a mark on the machine: it is "barred", and no send makes it again. One  *)
(* that another session removes before its start does too, which is left   *)
(* out: the record then stops the send. The machine also refuses an        *)
(* attempt while an earlier one goes on, and once a later one is there:    *)
(* with `MachineRefuses` FALSE, it does neither.                           *)
(*                                                                         *)
(* Left out: the cores, the queue and the reason of a wait; the files of a *)
(* retrieval, their choice and their folder, which Retrieval.tla has, with *)
(* the copies and two apps on one computer; a launched run whose run.sh    *)
(* never wrote its `pid`; a removal that the machine refuses for the state *)
(* of its files; and the 30 days after which it forgets a "barred"         *)
(* attempt, whose send is over since long.                                 *)
(***************************************************************************)
EXTENDS Integers, FiniteSets

CONSTANTS
    Computers,
    Starter,
    Last,           \* the number of the last attempt that Retry can make
    MachineRefuses, \* a canceled attempt isn't made again, nor two attempts at once
    CleanUpChecks,  \* a failed send reads who holds the run, and whether it was launched or
                    \* taken over
    RetryChecks     \* Retry first removes the folder of a send that failed

Attempts == 1..Last
Nobody == "nobody"

VARIABLES
    run,      \* each attempt's folder and process on the machine
    holder,   \* `name`: who holds each attempt. `taken`: whether a computer took it over
    record,   \* each computer's record of each attempt
    job,      \* the job that holds the claim of each attempt, on each computer
    taking,   \* the attempt that each computer has just taken over and not recorded, or 0
    lost      \* ghost: a failed send removed results, or a run that someone follows

vars == <<run, holder, record, job, taking, lost>>

\* "partial": the inputs are being sent. "canceled": before its launch, so without results
\* "barred": the folder is gone, and the attempt never comes back
Runs == {"none", "barred", "partial", "waiting", "running", "completed", "failed", "canceled"}
Gone == {"none", "barred"}
Results == {"completed", "failed"}
Over == Results \cup {"canceled"}
NeverLaunched == {"partial", "waiting", "canceled"}

\* "cleared": retrieved, then removed from the machine: `removed_after_retrieval`
Transfers == {"none", "sending", "sent", "send_canceled", "failed", "retrieving", "retrieved",
              "cleared", "taken_over", "removed", "abandoned"}
\* "on": the run goes on, also in a state that isn't known. The ended states but `completed` are
\* "failed": Retry takes them alike
Executions == {"none", "waiting", "on", "completed", "failed"}
Ended == {"completed", "failed"}

\* the send: "making" and "remaking" its folder, "sending", "answering" once the machine marked
\* the run sent, "launching". "cut" and "canceling": it failed, and its folder is to remove
Sends == {"making", "remaking", "sending", "answering"}
JobSteps == Sends \cup {"none", "launching", "cut", "canceling", "retrieving", "removing"}

NoRecord == [transfer |-> "none", execution |-> "none"]

TypeOK ==
    /\ run \in [Attempts -> Runs]
    /\ holder \in [Attempts -> [name : Computers \cup {Nobody}, taken : BOOLEAN]]
    /\ record \in [Computers -> [Attempts ->
            [transfer : Transfers, execution : Executions]]]
    /\ job \in [Computers -> [Attempts -> JobSteps]]
    /\ taking \in [Computers -> 0..Last]
    /\ lost \in BOOLEAN

Init ==
    /\ run = [a \in Attempts |-> "none"]
    /\ holder = [a \in Attempts |-> [name |-> Nobody, taken |-> FALSE]]
    /\ record = [c \in Computers |-> [a \in Attempts |-> NoRecord]]
    /\ job = [c \in Computers |-> [a \in Attempts |-> "none"]]
    /\ taking = [c \in Computers |-> 0]
    /\ lost = FALSE

-----------------------------------------------------------------------------
\* the rules of the records

T(c, a) == record[c][a].transfer
E(c, a) == record[c][a].execution

LetGo(t) == t \in {"abandoned", "taken_over", "removed"}
GoesOn(e) == e \notin Ended \cup {"none"}
Unfinished(c, a) == GoesOn(E(c, a)) /\ ~LetGo(T(c, a))

IsLast(c, a) == T(c, a) # "none" /\ \A b \in Attempts : b > a => T(c, b) = "none"

CanCancel(c, a) == Unfinished(c, a) \/ (E(c, a) = "none" /\ T(c, a) = "sent")

CanRetrieve(c, a) ==
    /\ E(c, a) \in Ended
    /\ T(c, a) \in {"sent", "retrieved", "failed"}

RetrievedAlone(c, a) == E(c, a) \in Ended /\ T(c, a) \in {"sent", "retrieving"}

CanRetry(c, a) ==
    IF E(c, a) = "none" THEN T(c, a) \in {"failed", "send_canceled"}
    ELSE /\ E(c, a) = "failed"
         /\ T(c, a) \in {"sent", "retrieving", "retrieved", "cleared", "failed", "removed"}

HoldsMachine(c, a) ==
    /\ ~LetGo(T(c, a))
    /\ \/ GoesOn(E(c, a))
       \/ T(c, a) \in {"sending", "sent", "retrieving"}
       \/ T(c, a) = "failed" /\ E(c, a) # "none"

\* `followed`: the user can act on the run from here, or the app does
Followed(c, a) ==
    /\ T(c, a) \notin {"none", "taken_over", "removed", "cleared"}
    /\ T(c, a) \in {"sent", "failed", "send_canceled"} => E(c, a) # "none"
    /\ T(c, a) = "sending" => job[c][a] # "none"

\* what a folder's files say of its run: nothing once it is gone
Says(r) ==
    CASE r = "waiting" -> "waiting"
      [] r = "completed" -> "completed"
      [] r \in {"failed", "canceled"} -> "failed"
      [] OTHER -> "on"

\* `observe`: an ended state is final
Observed(rec, e) == IF rec.execution \in Ended THEN rec ELSE [rec EXCEPT !.execution = e]

Write(c, a, rec) == record' = [record EXCEPT ![c][a] = rec]
WriteT(c, a, t) == Write(c, a, [record[c][a] EXCEPT !.transfer = t])
WriteUnless(c, a, t, unless) ==
    IF T(c, a) \in unless THEN UNCHANGED record ELSE WriteT(c, a, t)
Step(c, a, step) == job' = [job EXCEPT ![c][a] = step]

-----------------------------------------------------------------------------
\* the removal of a send that didn't end well: `_remove_unless_taken`

Taken(c, a) == CleanUpChecks /\ run[a] \notin Gone /\ holder[a].name # c
Kept(c, a) ==
    /\ CleanUpChecks /\ run[a] \notin Gone /\ holder[a].name = c
    /\ run[a] \notin NeverLaunched \/ holder[a].taken

\* an attempt canceled before its start never comes back, nor one that was taken over: the
\* computer that made it can still send it
Removed(c, a) ==
    IF MachineRefuses /\ (run[a] \in {"canceled", "barred"} \/ holder[a].taken)
    THEN "barred" ELSE "none"

RemoveFailed(c, a) ==
    IF Taken(c, a) \/ Kept(c, a) THEN UNCHANGED <<run, lost>>
    ELSE /\ run' = [run EXCEPT ![a] = IF @ \in {"canceled", "barred"} THEN Removed(c, a)
                                       ELSE "none"]
         /\ lost' = \/ lost
                     \/ run[a] \in Results
                     \/ /\ run[a] \notin Gone
                        /\ \E d \in Computers : Unfinished(d, a) \/ taking[d] = a

-----------------------------------------------------------------------------
\* the send and the launch

Start ==
    /\ T(Starter, 1) = "none" /\ run[1] = "none" /\ holder[1].name = Nobody
    /\ WriteT(Starter, 1, "sending")
    /\ Step(Starter, 1, "making")
    /\ UNCHANGED <<run, holder, taking, lost>>

\* another session can have taken the run over again during its send: it is that session's
Mine(c, a) == T(c, a) \in {"sending", "abandoned"}
NotSending == Transfers \ {"sending"}

\* no other attempt of the run goes on, and none comes after
Alone(a) == \A b \in Attempts \ {a} :
    IF b < a THEN run[b] \in Over \cup Gone ELSE run[b] \in Gone

MakeFolder(c, a) ==
    /\ job[c][a] \in {"making", "remaking"}
    \* another session follows the attempt, made elsewhere while this send waited: it is left
    /\ IF ~Mine(c, a) THEN Step(c, a, "none") /\ UNCHANGED <<run, holder, record>>
       ELSE IF run[a] = "none" /\ (MachineRefuses => Alone(a))
       THEN /\ run' = [run EXCEPT ![a] = "partial"]
            /\ holder' = [holder EXCEPT ![a] = [name |-> c, taken |-> FALSE]]
            /\ Step(c, a, "sending")
            /\ UNCHANGED record
       ELSE \* the folder is there: another computer made this attempt of a Retry first
            /\ IF job[c][a] = "making" /\ a > 1 /\ run[a] \notin Gone /\ T(c, a) = "sending"
               THEN Write(c, a, NoRecord)
               ELSE WriteUnless(c, a, "failed", NotSending)
            /\ Step(c, a, "none")
            /\ UNCHANGED <<run, holder>>
    /\ UNCHANGED <<taking, lost>>

MarkSent(c, a) ==
    /\ job[c][a] = "sending" /\ run[a] \in {"partial", "canceled"}
    /\ run' = [run EXCEPT ![a] = IF @ = "partial" THEN "waiting" ELSE @]
    /\ Step(c, a, "answering")
    /\ UNCHANGED <<holder, record, taking, lost>>

Answer(c, a) ==
    /\ job[c][a] = "answering"
    /\ WriteUnless(c, a, "sent", NotSending)
    /\ Step(c, a, "launching")
    /\ UNCHANGED <<run, holder, taking, lost>>

\* `send` removes the folder that it made itself, if it reaches the machine, whoever follows it
SendFails(c, a, reached) ==
    /\ job[c][a] \in Sends
    /\ IF reached /\ job[c][a] \in {"sending", "answering"}
       THEN RemoveFailed(c, a)
       ELSE UNCHANGED <<run, lost>>
    /\ Step(c, a, "cut")
    /\ UNCHANGED <<holder, record, taking>>

CancelSend(c, a) ==
    /\ job[c][a] \in Sends /\ T(c, a) = "sending"
    /\ Step(c, a, "canceling")
    /\ UNCHANGED <<run, holder, record, taking, lost>>

\* the folder is removed, then the record says how the send ended
CleanUp(c, a, reached) ==
    /\ job[c][a] \in {"cut", "canceling"}
    /\ IF reached /\ Mine(c, a) THEN RemoveFailed(c, a) ELSE UNCHANGED <<run, lost>>
    /\ WriteUnless(c, a, CASE reached /\ Taken(c, a) -> "taken_over"
                           [] job[c][a] = "cut" -> "failed"
                           [] OTHER -> "send_canceled", NotSending)
    /\ Step(c, a, "none")
    /\ UNCHANGED <<holder, taking>>

\* a dropped connection: the send starts again
SendAgain(c, a, reached) ==
    /\ job[c][a] = "cut" /\ Mine(c, a)
    /\ ~(reached /\ Taken(c, a))
    /\ IF reached THEN RemoveFailed(c, a) ELSE UNCHANGED <<run, lost>>
    /\ Step(c, a, "remaking")
    /\ UNCHANGED <<holder, record, taking>>

\* `e` is "waiting" without free cores, else "on", also when the answer is lost
Launch(c, a, started, e) ==
    /\ job[c][a] = "launching"
    /\ e = "waiting" => ~started /\ run[a] = "waiting"
    /\ started => run[a] = "waiting"
    /\ run' = [run EXCEPT ![a] = IF started THEN "running" ELSE @]
    /\ Write(c, a, Observed(record[c][a], e))
    /\ Step(c, a, "none")
    /\ UNCHANGED <<holder, taking, lost>>

\* the machine starts the run before the record says so: the app can stop between the two
Starts(c, a) ==
    /\ job[c][a] = "launching" /\ run[a] = "waiting"
    /\ run' = [run EXCEPT ![a] = "running"]
    /\ UNCHANGED <<holder, record, job, taking, lost>>

\* the job ends without a word, such as when the app closes
Stop(c, a) ==
    /\ job[c][a] # "none"
    /\ Step(c, a, "none")
    /\ UNCHANGED <<run, holder, record, taking, lost>>

-----------------------------------------------------------------------------
\* Open: `follow`, with `_end_claimed_cut` and `_unknown_launch`

EndCut(c, a) ==
    /\ RemoveFailed(c, a)
    /\ WriteT(c, a, IF Taken(c, a) THEN "taken_over" ELSE "failed")

Open(c, a) ==
    /\ job[c][a] = "none"
    /\ \/ T(c, a) = "sending" /\ EndCut(c, a)
       \/ /\ T(c, a) = "sent" /\ E(c, a) = "none"
          /\ Write(c, a, Observed(record[c][a], "on"))
          /\ UNCHANGED <<run, lost>>
    /\ UNCHANGED <<holder, job, taking>>

-----------------------------------------------------------------------------
\* the machine and the check of its runs: `read_states`

End(a, r) ==
    /\ run[a] = "running"
    /\ run' = [run EXCEPT ![a] = r]
    /\ UNCHANGED <<holder, record, job, taking, lost>>

Check(c, a) ==
    LET observed == Observed(record[c][a], Says(run[a]))
        other == run[a] \notin Gone /\ holder[a].name # c
    IN  /\ Unfinished(c, a)
        /\ Write(c, a, IF other /\ taking[c] # a /\ observed.transfer = "sent"
                       THEN [observed EXCEPT !.transfer = "taken_over"] ELSE observed)
        /\ UNCHANGED <<run, holder, job, taking, lost>>

\* the check read the run waiting. The launch doesn't read who holds it
CheckLaunches(c, a) ==
    /\ E(c, a) = "waiting" /\ ~LetGo(T(c, a)) /\ run[a] = "waiting"
    /\ run' = [run EXCEPT ![a] = "running"]
    /\ UNCHANGED <<holder, record, job, taking, lost>>

-----------------------------------------------------------------------------
\* the clicks of the user

\* the Machines screen allows it for a run that no record of this computer follows
TakeOver(c, a) ==
    /\ run[a] \notin Gone /\ (holder[a].name # c \/ ~Followed(c, a)) /\ taking[c] = 0
    \* another session that retrieves it holds its claim: Retrieval.tla
    /\ job[c][a] \notin {"retrieving", "removing"}
    /\ holder' = [holder EXCEPT ![a].name = c, ![a].taken = TRUE]
    /\ taking' = [taking EXCEPT ![c] = a]
    /\ UNCHANGED <<run, record, job, lost>>

RecordTaken(c, a) ==
    /\ taking[c] = a
    /\ Write(c, a, Observed([record[c][a] EXCEPT !.transfer = "sent"], Says(run[a])))
    /\ taking' = [taking EXCEPT ![c] = 0]
    /\ UNCHANGED <<run, holder, job, lost>>

StopTaking(c) ==
    /\ taking[c] # 0
    /\ taking' = [taking EXCEPT ![c] = 0]
    /\ UNCHANGED <<run, holder, record, job, lost>>

Cancel(c, a) ==
    /\ IsLast(c, a) /\ CanCancel(c, a)
    /\ IF run[a] \notin Gone /\ holder[a].name # c
       THEN /\ IF taking[c] = a THEN UNCHANGED record
               ELSE WriteUnless(c, a, "taken_over", Transfers \ {"sent"})
            /\ UNCHANGED run
       ELSE LET r == CASE run[a] = "running" -> "failed"
                       [] run[a] \in {"partial", "waiting"} -> "canceled"
                       [] OTHER -> run[a]
            IN  /\ run' = [run EXCEPT ![a] = r]
                /\ Write(c, a, Observed(record[c][a], Says(r)))
    /\ UNCHANGED <<holder, job, taking, lost>>

Abandon(c, a) ==
    /\ HoldsMachine(c, a)
    /\ WriteT(c, a, "abandoned")
    /\ UNCHANGED <<run, holder, job, taking, lost>>

\* refused while another session still sends the run
FollowAgain(c, a) ==
    /\ T(c, a) = "abandoned"
    /\ IF E(c, a) = "none"
       THEN /\ job[c][a] = "none"
            /\ IF Kept(c, a) \/ (run[a] = "waiting" /\ holder[a].name = c)
               THEN /\ Write(c, a, [transfer |-> "sent", execution |-> "on"])
                    /\ UNCHANGED <<run, lost>>
               ELSE EndCut(c, a)
       ELSE /\ run[a] \notin Gone
            /\ WriteT(c, a, IF holder[a].name = c THEN "sent" ELSE "taken_over")
            /\ UNCHANGED <<run, lost>>
    /\ UNCHANGED <<holder, job, taking>>

\* the retrieval that the app starts, or the user
Retrieve(c, a) ==
    /\ job[c][a] = "none" /\ taking[c] # a
    /\ RetrievedAlone(c, a) \/ CanRetrieve(c, a)
    /\ WriteT(c, a, "retrieving")
    /\ Step(c, a, "retrieving")
    /\ UNCHANGED <<run, holder, taking, lost>>

Retrieved(c, a, reached) ==
    LET kept == {"removed", "abandoned"}
        mine == reached /\ run[a] \notin Gone /\ holder[a].name = c
        other == reached /\ run[a] \notin Gone /\ holder[a].name # c
    IN  /\ job[c][a] = "retrieving"
        /\ WriteUnless(c, a, CASE mine -> "retrieved" [] other -> "taken_over"
                               [] OTHER -> "failed", kept)
        /\ Step(c, a, IF mine THEN "removing" ELSE "none")
        /\ UNCHANGED <<run, holder, taking, lost>>

RemoveRetrieved(c, a) ==
    /\ job[c][a] = "removing"
    /\ IF run[a] \in Over /\ holder[a].name = c
       THEN /\ run' = [run EXCEPT ![a] = Removed(c, a)]
            /\ IF T(c, a) = "retrieved" THEN WriteT(c, a, "cleared") ELSE UNCHANGED record
       ELSE UNCHANGED <<run, record>>
    /\ Step(c, a, "none")
    /\ UNCHANGED <<holder, taking, lost>>

\* `fresh`: the screen read the run since it ended
Remove(c, a, fresh) ==
    /\ run[a] \in Over /\ holder[a].name = c
    /\ run' = [run EXCEPT ![a] = Removed(c, a)]
    /\ IF T(c, a) = "none" THEN UNCHANGED record
       ELSE Write(c, a, [Observed(record[c][a], IF fresh THEN Says(run[a]) ELSE E(c, a))
                             EXCEPT !.transfer = "removed"])
    /\ UNCHANGED <<holder, job, taking, lost>>

Retry(c, a) ==
    /\ a < Last /\ IsLast(c, a) /\ CanRetry(c, a) /\ job[c][a + 1] = "none"
    /\ LET failedSend == RetryChecks /\ E(c, a) = "none"
       IN  IF failedSend /\ Taken(c, a)
           THEN WriteT(c, a, "taken_over") /\ UNCHANGED <<run, job, lost>>
           ELSE /\ ~(failedSend /\ Kept(c, a))
                /\ IF failedSend THEN RemoveFailed(c, a) ELSE UNCHANGED <<run, lost>>
                /\ Write(c, a + 1, [NoRecord EXCEPT !.transfer = "sending"])
                /\ Step(c, a + 1, "making")
    /\ UNCHANGED <<holder, taking>>

-----------------------------------------------------------------------------

Next ==
    \/ Start
    \/ \E a \in Attempts, r \in Results : End(a, r)
    \/ \E c \in Computers : StopTaking(c)
    \/ \E c \in Computers, a \in Attempts :
        \/ MakeFolder(c, a) \/ MarkSent(c, a) \/ Answer(c, a)
        \/ CancelSend(c, a) \/ Starts(c, a) \/ Stop(c, a) \/ Open(c, a)
        \/ \E reached \in BOOLEAN :
            \/ SendFails(c, a, reached) \/ CleanUp(c, a, reached)
            \/ SendAgain(c, a, reached) \/ Retrieved(c, a, reached)
        \/ \E started \in BOOLEAN, e \in {"waiting", "on"} : Launch(c, a, started, e)
        \/ Check(c, a) \/ CheckLaunches(c, a)
        \/ TakeOver(c, a) \/ RecordTaken(c, a) \/ Cancel(c, a) \/ Abandon(c, a)
        \/ FollowAgain(c, a) \/ Retrieve(c, a) \/ RemoveRetrieved(c, a)
        \/ \E fresh \in BOOLEAN : Remove(c, a, fresh)
        \/ Retry(c, a)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
\* nothing of the attempt is under way on the computer
Idle(c, a) == job[c][a] = "none" /\ taking[c] # a

\* two attempts of a run never compute at once
OneComputation == Cardinality({a \in Attempts : run[a] = "running"}) <= 1

\* a failed send removes no results, nor a run that someone follows or takes over, also another
\* session of its computer: only the retrieval does, or the user
RunsKept == ~lost

\* a run removed from here is over: it isn't checked, and lets its machine go
RemovedIsOver == \A c \in Computers, a \in Attempts :
    T(c, a) = "removed" => ~Unfinished(c, a) /\ ~HoldsMachine(c, a)

\* once nothing is under way, the user of the computer that holds a run can act on it: from its
\* record, or by taking it over
HolderCanAct == \A c \in Computers, a \in Attempts :
    Idle(c, a) /\ run[a] \notin Gone /\ holder[a].name = c =>
        \/ ~Followed(c, a)
        \/ Unfinished(c, a) \/ T(c, a) = "abandoned"
        \/ RetrievedAlone(c, a) \/ CanRetrieve(c, a)

\* a run that goes on isn't shown as a send that failed or goes on: Open would remove it
SendIsOver == \A c \in Computers, a \in Attempts :
    Idle(c, a) /\ run[a] \in {"waiting", "running"} /\ holder[a].name = c /\ Unfinished(c, a)
        => T(c, a) \notin {"failed", "sending"}
=============================================================================
