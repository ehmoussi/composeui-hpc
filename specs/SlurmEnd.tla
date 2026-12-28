------------------------------ MODULE SlurmEnd ------------------------------
(***************************************************************************)
(* The end of one run on a SLURM cluster, and the state that a check shows *)
(* for it, before the code. See ROADMAP.md, sections 9 and 13. The spec    *)
(* starts once the command computes: SlurmStart.tla has what comes before. *)
(*                                                                         *)
(* The command can end by itself, at the run's time limit, which watch.py  *)
(* holds as on a plain machine, by a cancel, or by SLURM: its own limit,   *)
(* somebody's `scancel`, a preemption, the memory, a node that fails.      *)
(*                                                                         *)
(* SLURM sends TERM to every process of the job at once, the command       *)
(* included, then KILL a time after (`KillWait`). A solver saves its       *)
(* results on TERM, and a second one breaks the save. So a cancel sends    *)
(* another signal, USR1, to run.sh alone (`scancel --batch`). run.sh       *)
(* passes it on to watch.py, which sends the command its only TERM. SLURM  *)
(* never sends USR1 by itself: a TERM that watch.py gets is SLURM's, the   *)
(* command got its own already, and watch.py sends none.                   *)
(*                                                                         *)
(* Three sources say how the run ended, each late in its own way:          *)
(*   - `squeue` shows the job until SLURM has ended its processes;         *)
(*   - `exit_code`, which run.sh writes last. A compute node writes it,    *)
(*     and the login node can miss it for a while. A job that SLURM kills  *)
(*     leaves none;                                                        *)
(*   - `sacct` gives nothing, or an old state, for a while. A cluster can  *)
(*     have no accounting: `sacct` then says so, always.                   *)
(* A check reads them in this order. When `squeue` no longer shows the job *)
(* and `exit_code` is missing, it waits for longer than the file system    *)
(* can be late (`late`) before it believes `sacct` alone.                  *)
(*                                                                         *)
(* `exit_code` holds the code and what ended the command, in one file: in  *)
(* two, a login node can see the one and miss the other.                   *)
(*                                                                         *)
(* Constants set to FALSE give the designs that were weighed, and fail:    *)
(* `BatchOnly`, a cancel is a plain `scancel`; `KnowsSender`, a cancel is  *)
(* a TERM too, which watch.py takes SLURM's for; `QueueFirst`, a check     *)
(* reads the files before `squeue`; `WaitsForFile`, it believes `sacct` as *)
(* soon as the job has left `squeue`; `OneFile`, the code and its cause    *)
(* are two files.                                                          *)
(*                                                                         *)
(* The companion marks a cancel on the login node before any signal, and a *)
(* check finds this mark once the job is over: without `exit_code`, the    *)
(* run is then canceled, whatever `sacct` says.                            *)
(*                                                                         *)
(* A command that gives no answer, such as a `squeue` that times out,      *)
(* leaves the state as it was: it needs no step here. Left out: run.sh or  *)
(* watch.py killed alone, which RunEnd.tla has; what the command leaves in *)
(* the background, which SLURM ends with the job; a TERM of SLURM after    *)
(* that of a cancel or of the limit, which nobody can hold back; a disk    *)
(* that refuses `exit_code`; and a command that goes on on a node cut from *)
(* the cluster.                                                            *)
(***************************************************************************)
CONSTANTS
    Cancels,
    BatchOnly,
    KnowsSender,
    QueueFirst,
    WaitsForFile,
    OneFile

None == "none"
\* "stopped": 143, 137, or what a solver gives once it has saved. "zero" can come after a TERM too
Codes == {"zero", "error", "stopped"}
\* what SLURM can say of a job that has ended. "OTHER": the memory, a preemption, a node that fails
Verdicts == {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OTHER"}
Causes == {"cancel", "limit", "slurm"}

VARIABLES
    command,   \* "computes", "saves" once it got a TERM, or "ended"
    code,      \* its exit code
    cause,     \* what watch.py saw end the command first, or None: it ended by itself
    passing,   \* run.sh got the USR1 of a cancel, and watch.py hasn't taken it
    outside,   \* watch.py got a TERM of SLURM, and hasn't taken it
    script,    \* "waits" for the command, "writes" `exit_code`, "leaves", or "ended"
    job,       \* what `squeue` shows: "running", "completing", or "over"
    verdict,   \* what SLURM has decided, or None
    accounts,  \* the cluster has accounting
    sacct,     \* what `sacct` gives: a verdict, or None
    cancel,    \* the step of each cancel
    asked,     \* `cancel_requested`, written on the login node
    file,      \* `exit_code`: its code and its cause
    seen,      \* what the login node sees of it: "code", "cause"
    late,      \* the job is over for longer than a file can be late
    check,     \* a check: its step, and what it has read
    shown,     \* the state that the last check gave
    again      \* the companion has sent TERM to a command that had one: for the properties only

run == <<command, code, cause, passing, outside, script>>
slurm == <<job, verdict, accounts, sacct>>
disk == <<asked, file, seen, late>>
vars == <<run, slurm, cancel, disk, check, shown, again>>

NoFile == [code |-> None, cause |-> None]
Steps == {"first", "second", "third"}
NoCheck == [step |-> "first", job |-> "running", late |-> FALSE, asked |-> FALSE,
            code |-> None, cause |-> None]

\* "asked": `cancel_requested` is written. "told": run.sh got its USR1. "killed": the grace is over,
\* and KILL is sent. "waits": SLURM ends the job already
CancelSteps == {"none", "asked", "told", "killed", "waits", "done"}
Ends == {"completed", "failed", "timeout", "canceled"}

TypeOK ==
    /\ command \in {"computes", "saves", "ended"}
    /\ code \in Codes \cup {None} /\ cause \in Causes \cup {None}
    /\ {passing, outside, accounts, asked, late, again} \subseteq BOOLEAN
    /\ script \in {"waits", "writes", "leaves", "ended"}
    /\ job \in {"running", "completing", "over"}
    /\ {verdict, sacct} \subseteq Verdicts \cup {None}
    /\ cancel \in [Cancels -> CancelSteps]
    /\ file \in [code : Codes \cup {None}, cause : Causes \cup {None}]
    /\ seen \subseteq {"code", "cause"}
    /\ check \in [step : Steps, job : {"running", "completing", "over"}, late : BOOLEAN,
                  asked : BOOLEAN, code : Codes \cup {None}, cause : Causes \cup {None}]
    /\ shown \in Ends \cup {"running", "unknown"}

Init ==
    /\ command = "computes" /\ code = None /\ cause = None
    /\ passing = FALSE /\ outside = FALSE /\ script = "waits"
    /\ job = "running" /\ verdict = None /\ accounts \in BOOLEAN /\ sacct = None
    /\ cancel = [c \in Cancels |-> "none"]
    /\ asked = FALSE /\ file = NoFile /\ seen = {} /\ late = FALSE
    /\ check = NoCheck /\ shown = "running" /\ again = FALSE

Computes == command # "ended"

-----------------------------------------------------------------------------
\* the command, watch.py and run.sh, on the compute node

UnchangedByRun == UNCHANGED <<slurm, cancel, asked, late, check, shown>>

End(c) ==
    /\ Computes
    /\ c = "stopped" => command = "saves"
    /\ command' = "ended" /\ code' = c
    /\ UNCHANGED <<cause, passing, outside, script, file, seen, again>>
    /\ UnchangedByRun

\* watch.py sends TERM to the command
Sends == command' = "saves" /\ again' = (again \/ command = "saves")

\* the run's own limit, which comes before SLURM's
Limit ==
    /\ script = "waits" /\ Computes /\ cause = None /\ ~outside
    /\ cause' = "limit" /\ Sends
    /\ UNCHANGED <<code, passing, outside, script, file, seen>>
    /\ UnchangedByRun

\* the USR1 of run.sh
TakePassed ==
    /\ script = "waits" /\ Computes /\ passing
    /\ passing' = FALSE
    /\ IF cause = None /\ ~(KnowsSender /\ outside)
       THEN cause' = "cancel" /\ Sends
       ELSE UNCHANGED <<cause, command, again>>
    /\ UNCHANGED <<code, outside, script, file, seen>>
    /\ UnchangedByRun

\* a TERM of SLURM: the command got its own
TakeOutside ==
    /\ script = "waits" /\ Computes /\ outside
    /\ outside' = FALSE
    /\ IF cause = None
       THEN /\ cause' = IF KnowsSender THEN "slurm" ELSE "cancel"
            /\ IF KnowsSender THEN UNCHANGED <<command, again>> ELSE Sends
       ELSE UNCHANGED <<cause, command, again>>
    /\ UNCHANGED <<code, passing, script, file, seen>>
    /\ UnchangedByRun

\* a command that ended with a TERM of SLURM still to take: watch.py takes it before it decides
Reap ==
    /\ script = "waits" /\ ~Computes
    /\ script' = "writes"
    /\ cause' = IF cause = None /\ outside /\ code = "stopped"
                THEN IF KnowsSender THEN "slurm" ELSE "cancel" ELSE cause
    /\ passing' = FALSE /\ outside' = FALSE
    /\ UNCHANGED <<command, code, file, seen, again>>
    /\ UnchangedByRun

Write ==
    /\ script = "writes"
    /\ script' = "leaves" /\ file' = [code |-> code, cause |-> cause]
    /\ UNCHANGED <<command, code, cause, passing, outside, seen, again>>
    /\ UnchangedByRun

\* run.sh ends. SLURM decides from its code, unless it had decided before
Leave ==
    /\ script = "leaves"
    /\ script' = "ended" /\ job' = "over"
    /\ verdict' = IF verdict # None THEN verdict
                  ELSE IF code = "zero" THEN "COMPLETED" ELSE "FAILED"
    /\ UNCHANGED <<command, code, cause, passing, outside, accounts, sacct, cancel, disk, check,
                   shown, again>>

-----------------------------------------------------------------------------
\* SLURM

\* TERM to every process of the job
SlurmTerm(why) ==
    /\ job = "running" /\ verdict = None /\ script # "ended"
    /\ job' = "completing" /\ verdict' = why
    /\ command' = IF Computes THEN "saves" ELSE command
    /\ outside' = (script = "waits")
    /\ UNCHANGED <<code, cause, passing, script, accounts, sacct, cancel, disk, check, shown,
                   again>>

\* the kernel kills the command alone, for its memory: run.sh goes on
OutOfMemory ==
    /\ job = "running" /\ verdict = None /\ Computes
    /\ command' = "ended" /\ code' = "stopped" /\ verdict' = "OTHER"
    /\ UNCHANGED <<cause, passing, outside, script, job, accounts, sacct, cancel, disk, check,
                   shown, again>>

Killed ==
    /\ script' = "ended" /\ job' = "over" /\ command' = "ended"
    /\ code' = IF Computes THEN "stopped" ELSE code
    /\ passing' = FALSE /\ outside' = FALSE

\* KILL, `KillWait` after TERM; or the node fails, without a word
SlurmKill ==
    /\ script # "ended"
    /\ \/ job = "completing" /\ UNCHANGED verdict
       \/ job = "running" /\ verdict = None /\ verdict' = "OTHER"
    /\ Killed
    /\ UNCHANGED <<cause, accounts, sacct, cancel, disk, check, shown, again>>

Account ==
    /\ accounts /\ verdict # None /\ job = "over" /\ sacct # verdict
    /\ sacct' = verdict
    /\ UNCHANGED <<run, job, verdict, accounts, cancel, disk, check, shown, again>>

-----------------------------------------------------------------------------
\* the file system

See(part) ==
    /\ file # NoFile /\ part \notin seen
    /\ seen' = IF OneFile THEN {"code", "cause"} ELSE seen \cup {part}
    /\ UNCHANGED <<run, slurm, cancel, asked, file, late, check, shown, again>>

\* longer than a file can be late: what is written is seen
Late ==
    /\ job = "over" /\ ~late /\ (file # NoFile => seen = {"code", "cause"})
    /\ late' = TRUE
    /\ UNCHANGED <<run, slurm, cancel, asked, file, seen, check, shown, again>>

-----------------------------------------------------------------------------
\* the cancel, on the login node

UnchangedByCancel == UNCHANGED <<accounts, sacct, late, check, shown>>

\* a cancel marks a run that `squeue` still shows: an ended one stays as it is. The spec takes the
\* look and the mark as one step
Ask(c) ==
    /\ cancel[c] = "none" /\ "code" \notin seen /\ job # "over"
    /\ asked' = TRUE /\ cancel' = [cancel EXCEPT ![c] = "asked"]
    /\ UNCHANGED <<run, job, verdict, file, seen, again>>
    /\ UnchangedByCancel

\* USR1 to run.sh alone, unless SLURM ends the job already. A plain `scancel` tells every
\* process, and
\* run.sh, which finds the cancel asked, passes it on too
Tell(c) ==
    /\ cancel[c] = "asked"
    /\ cancel' = [cancel EXCEPT ![c] = IF job = "running" THEN "told" ELSE "waits"]
    /\ passing' = (passing \/ (job = "running" /\ script = "waits"))
    /\ IF BatchOnly \/ job # "running"
       THEN UNCHANGED <<command, job, verdict, again>>
       ELSE /\ job' = "completing" /\ verdict' = IF verdict = None THEN "CANCELLED" ELSE verdict
            /\ command' = IF Computes THEN "saves" ELSE command
            /\ again' = (again \/ command = "saves")
    /\ UNCHANGED <<code, cause, outside, script, asked, file, seen>>
    /\ UnchangedByCancel

\* the grace is over, and the job goes on: SLURM kills all of it
Kill(c) ==
    /\ cancel[c] = "told" /\ job # "over"
    /\ cancel' = [cancel EXCEPT ![c] = "killed"]
    /\ Killed /\ verdict' = IF verdict = None THEN "CANCELLED" ELSE verdict
    /\ UNCHANGED <<cause, asked, file, seen, again>>
    /\ UnchangedByCancel

\* the job is over. The cancel that killed it writes `exit_code` in the place of run.sh, unless
\* there
\* is one: it makes a new file, which the file system refuses when it exists, also unseen
Finish(c) ==
    /\ cancel[c] \in {"told", "killed", "waits"} /\ job = "over"
    /\ cancel' = [cancel EXCEPT ![c] = "done"]
    /\ IF cancel[c] = "killed" /\ file = NoFile
       THEN file' = [code |-> "stopped", cause |-> "cancel"] /\ seen' = {"code", "cause"}
       ELSE UNCHANGED <<file, seen>>
    /\ UNCHANGED <<run, job, verdict, asked, again>>
    /\ UnchangedByCancel

-----------------------------------------------------------------------------
\* the check

Queue(read) == [read EXCEPT !.job = job, !.late = late]
Files(read) == [read EXCEPT !.asked = asked,
                            !.code = IF "code" \in seen THEN file.code ELSE None,
                            !.cause = IF "cause" \in seen THEN file.cause ELSE None]

UnchangedByCheck == UNCHANGED <<run, slurm, cancel, disk, again>>

ReadFirst ==
    /\ check.step = "first" /\ shown \notin Ends
    /\ check' = [(IF QueueFirst THEN Queue(check) ELSE Files(check)) EXCEPT !.step = "second"]
    /\ UNCHANGED shown
    /\ UnchangedByCheck

ReadSecond ==
    /\ check.step = "second"
    /\ check' = [(IF QueueFirst THEN Files(check) ELSE Queue(check)) EXCEPT !.step = "third"]
    /\ UNCHANGED shown
    /\ UnchangedByCheck

Said(word) ==
    CASE word = "COMPLETED" -> "completed"
      [] word = "CANCELLED" -> "canceled"
      [] word = "TIMEOUT" -> "timeout"
      [] OTHER -> "failed"

\* no source says how it ended: it can still come, unless the cluster has no accounting
Silent(read, without) ==
    IF ~accounts THEN without ELSE IF read.late THEN "unknown" ELSE "running"

\* the state that the three sources say
State(read) ==
    IF read.code # None
    THEN CASE read.cause = "limit" -> "timeout"
           [] read.cause = "cancel" -> IF read.code = "zero" THEN "completed" ELSE "canceled"
           \* SLURM ended it, or killed it: only `sacct` tells why. A command that saved, then ended
           \* with 0, completed, but for a time limit
           [] read.cause = "slurm" \/ (read.cause = None /\ read.code = "stopped") ->
                IF sacct = None
                THEN Silent(read, IF read.code = "zero" THEN "completed" ELSE "failed")
                ELSE IF read.code = "zero" /\ sacct # "TIMEOUT" THEN "completed" ELSE Said(sacct)
           [] OTHER -> IF read.code = "zero" THEN "completed" ELSE "failed"
    ELSE IF read.job # "over" THEN "running"
    ELSE IF WaitsForFile /\ ~read.late THEN "running"
    \* as on a plain machine. The cancel that killed the job may not have written `exit_code` yet
    ELSE IF read.asked THEN "canceled"
    ELSE IF sacct = None THEN "unknown"
    ELSE Said(sacct)

\* `sacct` is read here
ReadThird ==
    /\ check.step = "third"
    /\ shown' = State(check) /\ check' = NoCheck
    /\ UnchangedByCheck

Next ==
    \/ \E c \in Codes : End(c)
    \/ Limit \/ TakePassed \/ TakeOutside \/ Reap \/ Write \/ Leave
    \/ \E why \in {"CANCELLED", "TIMEOUT", "OTHER"} : SlurmTerm(why)
    \/ OutOfMemory \/ SlurmKill \/ Account
    \/ See("code") \/ See("cause") \/ Late
    \/ \E c \in Cancels : Ask(c) \/ Tell(c) \/ Kill(c) \/ Finish(c)
    \/ ReadFirst \/ ReadSecond \/ ReadThird

\* a command that saves ends, or is killed. One that computes can go on for ever
Fairness ==
    /\ WF_vars(TakePassed) /\ WF_vars(TakeOutside) /\ WF_vars(Reap) /\ WF_vars(Write)
    /\ WF_vars(Leave)
    /\ WF_vars(job = "completing" /\ SlurmKill) /\ WF_vars(Account)
    /\ WF_vars(See("code")) /\ WF_vars(See("cause")) /\ WF_vars(Late)
    /\ \A c \in Cancels : WF_vars(Tell(c)) /\ WF_vars(Kill(c)) /\ WF_vars(Finish(c))
    /\ WF_vars(ReadFirst) /\ WF_vars(ReadSecond) /\ WF_vars(ReadThird)

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* the companion never sends a second TERM, which breaks the save of a solver
OneTerm == ~again

\* a run that a check shows ended doesn't compute
EndsAreEnds == shown \in Ends => ~Computes

\* a run whose command ended by itself with 0 is completed, whatever crossed its end, once
\* run.sh wrote
\* it. So is one that a cancel told, and that saved its results and ended with 0
SuccessIsCompleted ==
    shown \in Ends /\ file.code = "zero" /\ file.cause \in {None, "cancel"} => shown = "completed"

CompletedSucceeded == shown = "completed" => code = "zero"
TimeoutWasReached == shown = "timeout" => cause = "limit" \/ verdict = "TIMEOUT"
CanceledWasAsked == shown = "canceled" => asked \/ verdict = "CANCELLED"

\* the time limit shows as one, also when the command saves its results and ends with 0
LimitIsTimeout == shown \in Ends /\ file.cause = "limit" => shown = "timeout"

\* a run that a cancel ended isn't shown as failed
CancelIsShown == shown \in Ends /\ file.cause = "cancel" => shown \in {"canceled", "completed"}

\* once a cancel has returned, nothing computes
CancelStops == (\E c \in Cancels : cancel[c] = "done") => ~Computes

\* what a next check would show of an ended run is what was shown: the check above reads no more
SameEnd ==
    shown \in Ends /\ late /\ (accounts => sacct # None)
        => State(Files(Queue(NoCheck))) = shown

\* a cancel ends the run, and each end is shown. It stays `unknown` in one case: SLURM killed a run,
\* which left no `exit_code`, on a cluster without accounting
CancelEnds == \A c \in Cancels : cancel[c] # "none" ~> cancel[c] = "done"
EndIsShown ==
    job = "over" ~> shown \in Ends \/ (shown = "unknown" /\ ~accounts /\ file = NoFile)
=============================================================================
