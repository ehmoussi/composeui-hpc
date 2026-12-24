------------------------------ MODULE RunFolder ------------------------------
(***************************************************************************)
(* The run folder of one run on a plain machine, from its send to its      *)
(* removal, in src/composeui_hpc/runner: runfolder.py, and `send`,         *)
(* `launch`, `cancel`, `take_over` and `remove` in providers/plain.py. See *)
(* ROADMAP.md, sections 10, 11 and 13.                                     *)
(*                                                                         *)
(* `Sender` makes the folder, sends the inputs and marks the run sent. Any *)
(* computer can take the run over at any moment, as after it listed the    *)
(* machine's runs. The computer in `holder` alone cancels the run and      *)
(* removes it. Any computer can launch it: the code doesn't read `holder`  *)
(* for that, and one that lost the run may not know it yet. It doesn't     *)
(* read `state` either: the spec assumes that a computer launches only a   *)
(* run whose `state` says `sent`, as the app layer does.                   *)
(*                                                                         *)
(* A send can fail for its computer at any step (`Cut`), also once the     *)
(* machine has marked the run sent, such as when the computer slept before *)
(* the answer. The computer then removes the folder (`CleanUp`), unless    *)
(* a computer took the run over, or launched it. Before, it did so without *)
(* reading either: with `CleanUpChecks` FALSE, it removes a run that       *)
(* another computer took over.                                             *)
(*                                                                         *)
(* A takeover, a removal, and run.sh's `pid` are one step each: they run   *)
(* under the folder's lock. A launch takes another lock: the run.sh of one *)
(* that comes in the middle of a removal finds the folder gone, and ends.  *)
(* A cancel takes no lock, and is several steps.                           *)
(* Two launches at once start run.sh once, which Bookings.tla checks with  *)
(* the cores.                                                              *)
(*                                                                         *)
(* A run.sh that can't write its `pid`, such as on a full disk, removes    *)
(* `launched` and ends: the run can be launched again. The launch that     *)
(* waits for the `pid` removes `launched` for a run.sh that ended without  *)
(* one, such as without setsid (`Freed`). Once no launch waits, the lock   *)
(* of run.sh on `launched` tells whether it goes on: a run whose run.sh    *)
(* died can be removed, and the next launch removes `launched` first. A    *)
(* run.sh of version 0.1.0 is left out: its `launched` stays.              *)
(*                                                                         *)
(* The folder's creation is one step too: its files come together, `lock`  *)
(* before `request.json`, which a takeover reads first.                    *)
(*                                                                         *)
(* Left out: the retrievals and the copies, which Retrieval.tla has; two   *)
(* apps on one computer, which TwoApps.tla has; a folder that another      *)
(* version wrote; what run.sh and a cancel write to say how the run ended; *)
(* and the send tried again, which makes a new folder with the same name   *)
(* once the first one is gone, unless the run was canceled or removed:     *)
(* Records.tla has it.                                                     *)
(***************************************************************************)

CONSTANTS
    Computers,
    Sender,         \* the computer that starts the run
    CleanUpChecks   \* a failed send reads who holds the run, and whether it was launched
                    \* or taken over

Nobody == "nobody"

VARIABLES
    folder,    \* "none", "there" or "gone"
    holder,    \* `name`: the computer that the `holder` file names, or Nobody. `taken`: whether a
               \* computer took the run over, as the `taken_over` file says
    \* whether each file is written; what they say once the folder is gone doesn't matter
    sent,      \* `state` says that the inputs are sent
    launched,
    asked,     \* `cancel_requested`
    pid,
    exited,    \* `exit_code`
    script,    \* run.sh, as a process of the machine
    sending,   \* the send, as its computer knows it
    cancel,    \* the step of each computer's cancel
    \* ghost variables, for the properties only
    remover,   \* the computer that removed the folder, or Nobody
    canceled   \* whether a cancel has ended with success

files == <<sent, launched, asked, pid, exited>>
vars == <<folder, holder, files, script, sending, cancel, remover, canceled>>

\* "starting": run.sh has no `pid` yet. "ready": it has, and hasn't read `cancel_requested`.
\* "computing": the command runs. "ended": the process is gone
Scripts == {"none", "starting", "ready", "computing", "ended"}

\* "looked": it found no `pid`. "marked": it has written `cancel_requested` since. "found": it
\* found a `pid`, and has written `cancel_requested`
Cancels == {"none", "looked", "marked", "found"}

TypeOK ==
    /\ folder \in {"none", "there", "gone"}
    /\ holder \in [name : Computers \cup {Nobody}, taken : BOOLEAN]
    /\ {sent, launched, asked, pid, exited, canceled} \subseteq BOOLEAN
    /\ script \in Scripts
    /\ sending \in {"new", "going", "done", "cut", "failed"}
    /\ cancel \in [Computers -> Cancels]
    /\ remover \in Computers \cup {Nobody}

Init ==
    /\ folder = "none" /\ holder = [name |-> Nobody, taken |-> FALSE]
    /\ sent = FALSE /\ launched = FALSE /\ asked = FALSE /\ pid = FALSE /\ exited = FALSE
    /\ script = "none" /\ sending = "new"
    /\ cancel = [c \in Computers |-> "none"]
    /\ remover = Nobody /\ canceled = FALSE

There == folder = "there"

-----------------------------------------------------------------------------
\* the send

Create ==
    /\ sending = "new"
    /\ folder' = "there" /\ holder' = [name |-> Sender, taken |-> FALSE]
    /\ sending' = "going"
    /\ UNCHANGED <<files, script, cancel, remover, canceled>>

\* `_SENT`: the machine marks the run sent
MarkSent ==
    /\ sending = "going" /\ There /\ ~sent
    /\ sent' = TRUE
    /\ UNCHANGED <<folder, holder, launched, asked, pid, exited, script, sending, cancel,
                   remover, canceled>>

\* the computer has the answer
Answer ==
    /\ sending = "going" /\ sent
    /\ sending' = "done"
    /\ UNCHANGED <<folder, holder, files, script, cancel, remover, canceled>>

\* the send fails for the computer: a lost connection, a full disk, a user who cancels
Cut ==
    /\ sending = "going"
    /\ sending' = "cut"
    /\ UNCHANGED <<folder, holder, files, script, cancel, remover, canceled>>

-----------------------------------------------------------------------------
\* the removal

\* `_REMOVE`: `c` holds the run, and the run can't go on
CanRemove(c) ==
    /\ There /\ holder.name = c
    /\ \/ exited
       \/ pid /\ script = "ended"
       \/ ~pid /\ (launched => asked \/ script = "ended")

Removed(c) == folder' = "gone" /\ remover' = c

Remove(c) ==
    /\ CanRemove(c)
    /\ Removed(c)
    /\ UNCHANGED <<holder, files, script, sending, cancel, canceled>>

\* `remove_failed_send`: the send that failed removes its folder, if nobody launched
\* the run nor took it over
CleanUp ==
    /\ sending = "cut"
    /\ sending' = "failed"
    /\ IF There /\ (CleanUpChecks => CanRemove(Sender) /\ ~launched /\ ~holder.taken)
       THEN Removed(Sender)
       ELSE UNCHANGED <<folder, remover>>
    /\ UNCHANGED <<holder, files, script, cancel, canceled>>

-----------------------------------------------------------------------------
\* the takeover, the launch and run.sh

TakeOver(c) ==
    /\ There
    /\ holder' = [name |-> c, taken |-> TRUE]
    /\ UNCHANGED <<folder, files, script, sending, cancel, remover, canceled>>

\* the sender launches the run once its send has ended or failed. Another session of its computer can
\* launch it before, once the run was taken over
Launch(c) ==
    /\ There /\ sent /\ ~launched
    /\ c = Sender => sending \in {"done", "failed"} \/ holder.taken  \* by another session
    /\ launched' = TRUE /\ script' = "starting"
    /\ UNCHANGED <<folder, holder, sent, asked, pid, exited, sending, cancel, remover, canceled>>

\* under the folder's lock: run.sh writes `pid`, or finds the folder gone and ends
WritePid ==
    /\ script = "starting"
    /\ IF There THEN pid' = TRUE /\ script' = "ready" ELSE script' = "ended" /\ UNCHANGED pid
    /\ UNCHANGED <<folder, holder, sent, launched, asked, exited, sending, cancel, remover,
                   canceled>>

\* under the folder's lock too: the disk refuses `pid`
PidRefused ==
    /\ script = "starting" /\ There
    /\ launched' = FALSE /\ script' = "ended"
    /\ UNCHANGED <<folder, holder, sent, asked, pid, exited, sending, cancel, remover, canceled>>

\* run.sh ended before its `pid` (`Crash`): the launch that waits for it removes `launched`,
\* or the next launch does. It takes no lock of the folder
Freed ==
    /\ script = "ended" /\ There /\ launched /\ ~pid
    /\ launched' = FALSE
    /\ UNCHANGED <<folder, holder, sent, asked, pid, exited, script, sending, cancel, remover,
                   canceled>>

\* the last read before the command starts
ReadCancel ==
    /\ script = "ready"
    /\ IF asked THEN script' = "ended" /\ exited' = TRUE
                ELSE script' = "computing" /\ UNCHANGED exited
    /\ UNCHANGED <<folder, holder, sent, launched, asked, pid, sending, cancel, remover, canceled>>

End ==
    /\ script = "computing"
    /\ script' = "ended" /\ exited' = TRUE
    /\ UNCHANGED <<folder, holder, sent, launched, asked, pid, sending, cancel, remover, canceled>>

\* run.sh is gone without `exit_code`, such as when the machine restarts
Crash ==
    /\ script \in {"starting", "ready", "computing"}
    /\ script' = "ended"
    /\ UNCHANGED <<folder, holder, files, sending, cancel, remover, canceled>>

-----------------------------------------------------------------------------
\* the cancel

\* it reads `holder`, `exit_code` and `pid`. With a `pid`, it marks the cancel, then stops run.sh
Look(c) ==
    /\ There /\ holder.name = c /\ ~exited /\ cancel[c] = "none"
    /\ cancel' = [cancel EXCEPT ![c] = IF pid THEN "found" ELSE "looked"]
    /\ asked' = (asked \/ pid)
    /\ UNCHANGED <<folder, holder, sent, launched, pid, exited, script, sending, remover,
                   canceled>>

\* without a `pid`, it marks the cancel. run.sh may have written `pid`, and passed its own read
\* of the mark, since: `Reread`. In a folder gone, the mark fails, and so does the cancel
Mark(c) ==
    /\ cancel[c] = "looked"
    /\ asked' = (asked \/ There)
    /\ cancel' = [cancel EXCEPT ![c] = IF There THEN "marked" ELSE "none"]
    /\ UNCHANGED <<folder, holder, sent, launched, pid, exited, script, sending, remover,
                   canceled>>

\* without a `pid` still, the cancel ends: run.sh, if it starts, reads the mark
Reread(c) ==
    /\ cancel[c] = "marked"
    /\ IF There /\ pid
       THEN cancel' = [cancel EXCEPT ![c] = "found"] /\ UNCHANGED canceled
       ELSE cancel' = [cancel EXCEPT ![c] = "none"] /\ canceled' = TRUE
    /\ UNCHANGED <<folder, holder, files, script, sending, remover>>

\* TERM, then KILL: run.sh and its command have ended when the cancel does
Stop(c) ==
    /\ cancel[c] = "found"
    /\ cancel' = [cancel EXCEPT ![c] = "none"]
    /\ canceled' = TRUE
    /\ IF script \in {"ready", "computing"}
       THEN script' = "ended" /\ exited' = TRUE
       ELSE UNCHANGED <<script, exited>>
    /\ UNCHANGED <<folder, holder, sent, launched, asked, pid, sending, remover>>

Next ==
    \/ Create \/ MarkSent \/ Answer \/ Cut \/ CleanUp
    \/ WritePid \/ PidRefused \/ Freed \/ ReadCancel \/ End \/ Crash
    \/ \E c \in Computers :
        TakeOver(c) \/ Launch(c) \/ Remove(c) \/ Look(c) \/ Mark(c) \/ Reread(c) \/ Stop(c)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------

\* only the computer that holds a run removes it
RemovedByItsHolder == folder = "gone" => remover = holder.name

\* a run that goes on keeps its folder, where its results go: so no command starts once the
\* folder is removed. A run that starts keeps it too, unless a cancel was asked
RunKeepsItsFolder ==
    /\ script \in {"ready", "computing"} => There
    /\ script = "starting" /\ ~asked => There

\* once a cancel has ended, the command doesn't run, and never starts
CanceledNeverComputes == canceled => script # "computing"

\* a send that fails leaves no folder behind, when nobody took the run over nor launched it
FailedSendLeavesNothing ==
    [][sending = "cut" /\ sending' = "failed"
            /\ holder.name = Sender /\ ~holder.taken /\ ~launched
        => folder' = "gone"]_vars

\* nor does it remove what a run computed, also when its computer took the run back
FailedSendKeepsResults ==
    [][sending = "cut" /\ sending' = "failed" /\ There /\ exited => folder' = "there"]_vars

\* nor a run that a computer took over, also its own, from another session: that one follows it
FailedSendKeepsTakenRun ==
    [][sending = "cut" /\ sending' = "failed" /\ There /\ holder.taken => folder' = "there"]_vars
=============================================================================
