----------------------------- MODULE WindowsEnd -----------------------------
(***************************************************************************)
(* The end of one run of this computer on Windows, and the state that the  *)
(* app shows for it. No code yet: the design of the provider that comes.   *)
(* RunEnd.tla has Linux's.                                                 *)
(*                                                                         *)
(* One process, the watcher, runs the command in a job of Windows, and     *)
(* decides alone how it ends: by itself, at its time limit or by a cancel. *)
(* It sends Ctrl+Break once, for the first of the two that comes, and ends *)
(* the job after a grace. A cancel only writes `cancel_requested`, which   *)
(* the watcher reads, then waits for the end.                              *)
(*                                                                         *)
(* The spec starts once `pid` is written: WindowsStart.tla has what comes  *)
(* before.                                                                 *)
(*                                                                         *)
(* The watcher can be killed at any step. Windows ends its job a moment    *)
(* later: nothing goes on without it, so nobody else sends Ctrl+Break, and *)
(* Linux's `term_sending` and `term_sent` go. It can also hang, such as    *)
(* when a user suspends it (`Hangs`): a cancel then kills it after a time  *)
(* longer than its grace (`KillsHung`), and writes the end in its place.   *)
(* With `KillsHung` FALSE, this cancel never ends the run.                 *)
(*                                                                         *)
(* The watcher writes how the run ended before `command_ended`, then ends  *)
(* what the command left, then writes `exit_code`. A check reads whether   *)
(* the run goes on first, then the code, then the marks (`AliveFirst`).    *)
(* With `AliveFirst` FALSE, it can show a completed run as stopped.        *)
(*                                                                         *)
(* A cancel can be stopped between two of its steps (`Cut`), as when the   *)
(* app closes. The user then cancels again.                                *)
(*                                                                         *)
(* Windows ends the job when its last handle closes. Only the watcher has  *)
(* one (`OneHandle`): the command doesn't inherit it, and a cancel looks   *)
(* at the processes, not at the job. With `OneHandle` FALSE, a cancel that *)
(* waits for the end of the job keeps it alive, for ever.                  *)
(*                                                                         *)
(* A cancel that kills a watcher that hangs loses what the command would   *)
(* have saved.                                                             *)
(*                                                                         *)
(* Left out: a disk that refuses a file; a file that a reader holds open,  *)
(* which its writer writes again; a set-up that fails before the command;  *)
(* a process that Windows can't end; one that the command left, which a    *)
(* cancel can't see once the watcher died, until the job ends; a session   *)
(* that ends and stops the command before the watcher, which can then      *)
(* write `failed`; and the memory limit, which the first version doesn't   *)
(* apply.                                                                  *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Cancels,     \* the cancels of the run, by two clicks or two apps
    KillsHung,   \* a cancel kills a watcher that doesn't end the run in time
    OneHandle,   \* only the watcher has a handle of the job
    AliveFirst   \* a check reads whether the run goes on before its code

NoCode == "none"
\* "limit": the code of the time limit, which a command can give itself. "killed": the job's end
Codes == {"zero", "error", "limit", "killed"}

VARIABLES
    watch,    \* the watcher
    hung,     \* it doesn't go on any more
    command,  \* "none", "computes", "saves" once it got Ctrl+Break, or "ended"
    code,     \* the exit code of the command, once it has ended
    left,     \* the command has ended, and left processes that compute
    by,       \* what the watcher decided: "none", "limit" or "cancel"
    timer,    \* "counts", or "over" once the limit is reached
    cancel,   \* the step of each cancel
    \* the files
    asked,    \* `cancel_requested`
    canceled,
    limited,  \* `time_limit_reached`
    written,  \* `command_ended`, or NoCode
    exited,   \* `exit_code`, or NoCode
    check,    \* a check of the run: its step, and what it has read
    shown     \* the state that the last check gave

files == <<asked, canceled, limited, written, exited>>
process == <<watch, hung, command, code, left, by, timer>>
checks == <<check, shown>>
vars == <<process, cancel, files, checks>>

\* "reads": it looks for `cancel_requested`. "runs": the command. "graces": it has sent Ctrl+Break.
\* "reaped": it has the code. "marked": it has written `canceled` or `time_limit_reached`, or none.
\* "written": `command_ended` too, and it ends what is left
Watching == {"reads", "runs", "graces", "reaped", "marked", "written"}

\* "asked": it has written `cancel_requested`, and waits. "killed": it has killed the watcher.
\* "marked": it has written `canceled` in its place, or not. "cut": it was stopped on the way
CancelSteps == {"none", "found", "asked", "killed", "marked", "done", "cut"}

Ends == {"completed", "failed", "timeout", "canceled", "machine_stopped"}

TypeOK ==
    /\ watch \in Watching \cup {"done", "killed"}
    /\ command \in {"none", "computes", "saves", "ended"}
    /\ {code, written, exited} \subseteq Codes \cup {NoCode}
    /\ {hung, left, asked, canceled, limited} \subseteq BOOLEAN
    /\ by \in {"none", "limit", "cancel"} /\ timer \in {"counts", "over"}
    /\ cancel \in [Cancels -> CancelSteps]
    /\ check \in [step : {"first", "second", "marks"}, alive : BOOLEAN, code : Codes \cup {NoCode}]
    /\ shown \in Ends \cup {"running"}

NoCheck == [step |-> "first", alive |-> TRUE, code |-> NoCode]

Init ==
    /\ watch = "reads" /\ hung = FALSE /\ command = "none" /\ code = NoCode /\ left = FALSE
    /\ by = "none" /\ timer = "counts" /\ cancel = [c \in Cancels |-> "none"]
    /\ asked = FALSE /\ canceled = FALSE /\ limited = FALSE
    /\ written = NoCode /\ exited = NoCode
    /\ check = NoCheck /\ shown = "running"

Watches == watch \in Watching
Computes == command \in {"computes", "saves"}
Alive == Watches \/ Computes \/ left

-----------------------------------------------------------------------------
\* the watcher

At(step) == watch = step /\ ~hung
UnchangedByWatch == UNCHANGED <<hung, cancel, asked, exited, checks>>

ReadCancel ==
    /\ At("reads")
    /\ IF asked
       THEN watch' = "reaped" /\ command' = "ended" /\ code' = "killed" /\ by' = "cancel"
       ELSE watch' = "runs" /\ command' = "computes" /\ UNCHANGED <<code, by>>
    /\ UNCHANGED <<left, timer, canceled, limited, written>> /\ UnchangedByWatch

\* the command can have ended just before, or end by itself during the grace
Decide(why) ==
    /\ At("runs") /\ watch' = "graces" /\ by' = why
    /\ command' = IF Computes THEN "saves" ELSE command
    /\ UNCHANGED <<code, left, timer, canceled, limited, written>> /\ UnchangedByWatch

TakeCancel == asked /\ Decide("cancel")
TakeLimit == timer = "over" /\ Decide("limit")

\* the grace is over: the job ends, and all that it holds
EndJob ==
    /\ At("graces") /\ Computes
    /\ command' = "ended" /\ code' = "killed"
    /\ UNCHANGED <<watch, left, by, timer, canceled, limited, written>> /\ UnchangedByWatch

Reap ==
    /\ (At("runs") \/ At("graces")) /\ command = "ended"
    /\ watch' = "reaped"
    /\ UNCHANGED <<command, code, left, by, timer, canceled, limited, written>>
    /\ UnchangedByWatch

Mark ==
    /\ At("reaped") /\ watch' = "marked"
    /\ canceled' = (canceled \/ by = "cancel") /\ limited' = (by = "limit")
    /\ UNCHANGED <<command, code, left, by, timer, written>> /\ UnchangedByWatch

WriteEnded ==
    /\ At("marked") /\ watch' = "written"
    /\ written' = IF by = "limit" THEN "limit" ELSE code
    /\ UNCHANGED <<command, code, left, by, timer, canceled, limited>> /\ UnchangedByWatch

EndLeft ==
    /\ At("written") /\ left /\ left' = FALSE
    /\ UNCHANGED <<watch, command, code, by, timer, canceled, limited, written>>
    /\ UnchangedByWatch

WriteExitCode ==
    /\ At("written") /\ ~left /\ watch' = "done" /\ exited' = written
    /\ UNCHANGED <<hung, command, code, left, by, timer, cancel, asked, canceled, limited, written,
                   checks>>

-----------------------------------------------------------------------------
\* the command, the clock, and what kills

CommandEnds ==
    /\ Computes /\ command' = "ended"
    /\ code' \in {"zero", "error", "limit"} /\ left' \in BOOLEAN
    /\ UNCHANGED <<watch, hung, by, timer, cancel, files, checks>>

ReachLimit ==
    /\ timer = "counts" /\ Watches /\ timer' = "over"
    /\ UNCHANGED <<watch, hung, command, code, left, by, cancel, files, checks>>

Hangs ==
    /\ Watches /\ ~hung /\ hung' = TRUE
    /\ UNCHANGED <<watch, command, code, left, by, timer, cancel, files, checks>>

WatchKilled ==
    /\ Watches /\ watch' = "killed" /\ hung' = FALSE
    /\ UNCHANGED <<command, code, left, by, timer, cancel, files, checks>>

\* Windows ends the job of the watcher, a moment after it
JobEnds ==
    /\ watch = "killed" /\ (Computes \/ left)
    /\ OneHandle \/ \A c \in Cancels : cancel[c] # "killed"
    /\ command' = "ended" /\ code' = (IF Computes THEN "killed" ELSE code) /\ left' = FALSE
    /\ UNCHANGED <<watch, hung, by, timer, cancel, files, checks>>

\* the computer stops, or the user's session ends: nothing goes on
MachineStops ==
    /\ Alive /\ watch' = "killed" /\ hung' = FALSE /\ left' = FALSE
    /\ command' = "ended" /\ code' = (IF command = "ended" THEN code ELSE "killed")
    /\ cancel' = [c \in Cancels |-> IF cancel[c] = "none" THEN "none" ELSE "cut"]
    /\ UNCHANGED <<by, timer, files, checks>>

-----------------------------------------------------------------------------
\* a cancel

Step(c, from, to) == cancel[c] = from /\ cancel' = [cancel EXCEPT ![c] = to]

\* a run that has ended is left as it is
Look(c) ==
    /\ Step(c, "none", IF Alive /\ exited = NoCode THEN "found" ELSE "done")
    /\ UNCHANGED <<process, files, checks>>

Ask(c) ==
    /\ Step(c, "found", "asked") /\ asked' = TRUE
    /\ UNCHANGED <<process, canceled, limited, written, exited, checks>>

\* it sees the end: `exit_code`, or nothing that goes on
See(c) ==
    /\ exited # NoCode /\ Step(c, "asked", "done")
    /\ UNCHANGED <<process, files, checks>>

\* the watcher hangs, or was killed
Kill(c) ==
    /\ exited = NoCode /\ (IF KillsHung THEN hung \/ ~Watches ELSE ~Watches)
    /\ Step(c, "asked", "killed")
    /\ watch' = "killed" /\ hung' = FALSE
    /\ UNCHANGED <<command, code, left, by, timer, files, checks>>

WriteInstead(c) ==
    /\ ~Alive /\ Step(c, "killed", IF exited = NoCode THEN "marked" ELSE "done")
    /\ canceled' = (canceled \/ (exited = NoCode /\ written = NoCode))
    /\ UNCHANGED <<process, asked, limited, written, exited, checks>>

WriteCode(c) ==
    /\ Step(c, "marked", "done")
    /\ exited' = IF exited # NoCode THEN exited ELSE IF written = NoCode THEN "killed" ELSE written
    /\ UNCHANGED <<process, asked, canceled, limited, written, checks>>

Cut(c) ==
    /\ cancel[c] \notin {"none", "done", "cut"} /\ cancel' = [cancel EXCEPT ![c] = "cut"]
    /\ UNCHANGED <<process, files, checks>>

-----------------------------------------------------------------------------
\* a check: three reads, one after the other

ReadCodeNow(alive) == IF exited # NoCode THEN exited ELSE IF alive THEN NoCode ELSE written

ReadFirst ==
    /\ check.step = "first"
    /\ check' = IF AliveFirst THEN [NoCheck EXCEPT !.step = "second", !.alive = Alive]
                ELSE [NoCheck EXCEPT !.step = "second", !.code = ReadCodeNow(FALSE)]
    /\ UNCHANGED <<process, cancel, files, shown>>

ReadSecond ==
    /\ check.step = "second"
    /\ check' = IF AliveFirst
                THEN [check EXCEPT !.step = "marks", !.code = ReadCodeNow(check.alive)]
                ELSE [check EXCEPT !.step = "marks", !.alive = Alive]
    /\ UNCHANGED <<process, cancel, files, shown>>

\* `_ended` and `_folder_state` of providers/plain.py, whose rules stay
ReadMarks ==
    /\ check.step = "marks" /\ check' = NoCheck
    /\ shown' = IF check.code # NoCode
                THEN IF check.code = "zero" THEN "completed"
                     ELSE IF canceled THEN "canceled"
                     ELSE IF check.code = "limit" /\ limited THEN "timeout"
                     ELSE "failed"
                ELSE IF check.alive THEN "running"
                ELSE IF asked THEN "canceled" ELSE "machine_stopped"
    /\ UNCHANGED <<process, cancel, files>>

-----------------------------------------------------------------------------

Next ==
    \/ ReadCancel \/ TakeCancel \/ TakeLimit \/ EndJob \/ Reap \/ Mark \/ WriteEnded \/ EndLeft
    \/ WriteExitCode
    \/ CommandEnds \/ ReachLimit \/ Hangs \/ WatchKilled \/ JobEnds \/ MachineStops
    \/ \E c \in Cancels :
        Look(c) \/ Ask(c) \/ See(c) \/ Kill(c) \/ WriteInstead(c) \/ WriteCode(c) \/ Cut(c)
    \/ ReadFirst \/ ReadSecond \/ ReadMarks

\* the watcher goes on unless it hangs, and so do Windows and the cancels. A command can compute
\* for ever
Fairness ==
    /\ WF_vars(ReadCancel) /\ WF_vars(TakeCancel \/ TakeLimit) /\ WF_vars(EndJob) /\ WF_vars(Reap)
    /\ WF_vars(Mark) /\ WF_vars(WriteEnded) /\ WF_vars(EndLeft) /\ WF_vars(WriteExitCode)
    /\ WF_vars(JobEnds)
    /\ \A c \in Cancels :
        /\ WF_vars(Ask(c)) /\ WF_vars(See(c)) /\ WF_vars(Kill(c))
        /\ WF_vars(WriteInstead(c)) /\ WF_vars(WriteCode(c))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* the watcher was killed before it wrote how the command ended
Lost == watch = "killed" /\ written = NoCode

SuccessIsCompleted ==
    shown \in Ends /\ code = "zero" /\ by # "limit" /\ ~Lost => shown = "completed"

LimitIsTimeout == shown \in Ends /\ by = "limit" /\ ~Lost => shown = "timeout"

TimeoutWasReached == shown = "timeout" => by = "limit"

CancelIsShown ==
    shown \in Ends /\ by = "cancel" /\ code # "zero" /\ ~Lost => shown = "canceled"

CanceledWasAsked == shown = "canceled" => asked

\* once a cancel has ended, nothing of the run goes on
CancelEnds == \A c \in Cancels : cancel[c] = "done" => ~Alive \/ exited # NoCode

\* `exit_code`, and a state that shows an end, say that nothing of the run computes
EndsAreEnds == exited # NoCode \/ shown \in Ends => ~Computes /\ ~left

\* the watcher decides once: the command never gets a second Ctrl+Break
DecidesOnce == [][by # "none" => by' = by /\ ~(watch = "graces" /\ watch' = "runs")]_vars

\* the watcher ends the command only after a Ctrl+Break
SavesFirst == [][~hung /\ watch \in Watching /\ watch' \in Watching /\ code' = "killed" /\ Computes
                   => command = "saves"]_vars

\* the state that says how a run ended never changes, but for a cancel that crosses a stop
EndIsFinal ==
    [][shown' # shown /\ shown \in Ends => shown = "machine_stopped" /\ shown' = "canceled"]_vars

\* a cancel that goes on to its end ends the run, also when the watcher hangs
AskedEnds == \A c \in Cancels : cancel[c] = "asked" ~> ~Alive \/ cancel[c] = "cut"

\* a run ends after its time limit, unless the watcher hangs: only a cancel ends it then
LimitEnds == timer = "over" ~> ~Computes \/ hung
=============================================================================
