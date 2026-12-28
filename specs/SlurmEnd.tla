------------------------------ MODULE SlurmEnd ------------------------------
(***************************************************************************)
(* The end of one run on a SLURM cluster, and the state that a check shows *)
(* for it, as ROADMAP.md, sections 9 and 13, has them. The spec            *)
(* starts once the command computes: SlurmStart.tla has what comes before. *)
(*                                                                         *)
(* The command can end by itself, at the run's time limit, which watch.py  *)
(* holds as on a plain machine, by a cancel, or by SLURM: its own limit,   *)
(* somebody's `scancel`, a preemption, the memory, a node that fails.      *)
(*                                                                         *)
(* SLURM sends TERM to every process of the job, the command               *)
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
(*     have no accounting: `sacct` then says so, always. `squeue` can say  *)
(*     the same for some minutes: the spec has the two as one source.      *)
(* A check reads them in this order. When `squeue` no longer shows the job *)
(* and `exit_code` is missing, it waits for longer than the file system    *)
(* can be late (`late`) before it believes `sacct` alone.                  *)
(*                                                                         *)
(* `exit_code` holds the code and what ended the command, in one file: in  *)
(* two, a login node can see the one and miss the other. watch.py first    *)
(* ends what the command left, which can outlast the grace of a cancel. So *)
(* it notes the same line in `command_ended` before (`noted`): when the    *)
(* job is killed in between, the cancel that killed it, or a check, takes  *)
(* the end from there.                                                     *)
(*                                                                         *)
(* SLURM can suspend the job, then let it go on: its processes stand still *)
(* and take no signal but the one that ends the job. A cancel then ends it *)
(* with a plain `scancel`.                                                 *)
(*                                                                         *)
(* Constants set to FALSE give the designs that were weighed, and fail:    *)
(* `BatchOnly`, a cancel is a plain `scancel`; `KnowsSender`, a cancel is  *)
(* a TERM too, which watch.py takes SLURM's for; `QueueFirst`, a check     *)
(* reads the files before `squeue`; `WaitsForFile`, it believes `sacct` as *)
(* soon as the job has left `squeue`; `OneFile`, the code and its cause    *)
(* are two files; `NotesEnd`, nothing reads `command_ended`; `EndsDoubt`,  *)
(* a cancel leaves a run whose end is known, but not its reason.           *)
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
(* that refuses `exit_code`; a job that SLURM queues again, whose claim    *)
(* SlurmStart.tla has; a cancel of a job that was suspended once its       *)
(* command had a TERM: SLURM then sends another; and a command that goes on *)
(* on a node cut from the cluster.                                         *)
(***************************************************************************)
CONSTANTS
    Cancels,
    BatchOnly,
    KnowsSender,
    QueueFirst,
    WaitsForFile,
    OneFile,
    NotesEnd,
    EndsDoubt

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
    script,    \* "waits" for the command, "notes" its end, "writes" `exit_code`, "leaves", "ended"
    job,       \* what `squeue` shows: "running", "suspended", "completing", or "over"
    verdict,   \* what SLURM has decided, or None
    accounts,  \* the cluster has accounting
    sacct,     \* what `sacct` gives: a verdict, or None
    cancel,    \* the step of each cancel
    asked,     \* `cancel_requested`, written on the login node
    noted,     \* `command_ended`: the same, before watch.py ends what the command left
    file,      \* `exit_code`: its code and its cause
    seen,      \* what the login node sees of it: "code", "cause"
    late,      \* the job is over for longer than a file can be late
    kept,      \* `slurm_end`: the verdict that a check found and keeps, or None
    check,     \* a check: its step, and what it has read
    shown,     \* the state that the last check gave
    again      \* the companion has sent TERM to a command that had one: for the properties only

run == <<command, code, cause, passing, outside, script>>
slurm == <<job, verdict, accounts, sacct>>
disk == <<asked, noted, file, seen, late, kept>>
vars == <<run, slurm, cancel, disk, check, shown, again>>

NoFile == [code |-> None, cause |-> None]
Steps == {"first", "second", "third"}
NoCheck == [step |-> "first", job |-> "running", late |-> FALSE, asked |-> FALSE,
            code |-> None, cause |-> None, noted |-> NoFile]

\* "asked": `cancel_requested` is written. "told": run.sh got its USR1. "killed": the grace is over,
\* and KILL is sent. "waits": SLURM ends the job already
CancelSteps == {"none", "asked", "told", "killed", "waits", "done"}
Jobs == {"running", "suspended", "completing", "over"}
Ends == {"completed", "failed", "timeout", "canceled"}

TypeOK ==
    /\ command \in {"computes", "saves", "ended"}
    /\ code \in Codes \cup {None} /\ cause \in Causes \cup {None}
    /\ {passing, outside, accounts, asked, late, again} \subseteq BOOLEAN
    /\ script \in {"waits", "notes", "writes", "leaves", "ended"}
    /\ job \in Jobs
    /\ {verdict, sacct, kept} \subseteq Verdicts \cup {None}
    /\ cancel \in [Cancels -> CancelSteps]
    /\ {noted, file} \subseteq [code : Codes \cup {None}, cause : Causes \cup {None}]
    /\ seen \subseteq {"code", "cause"}
    /\ check \in [step : Steps, job : Jobs, late : BOOLEAN,
                  asked : BOOLEAN, code : Codes \cup {None}, cause : Causes \cup {None},
                  noted : [code : Codes \cup {None}, cause : Causes \cup {None}]]
    /\ shown \in Ends \cup {"running", "unknown"}

Init ==
    /\ command = "computes" /\ code = None /\ cause = None
    /\ passing = FALSE /\ outside = FALSE /\ script = "waits"
    /\ job = "running" /\ verdict = None /\ accounts \in BOOLEAN /\ sacct = None
    /\ cancel = [c \in Cancels |-> "none"]
    /\ asked = FALSE /\ noted = NoFile /\ file = NoFile /\ seen = {} /\ late = FALSE /\ kept = None
    /\ check = NoCheck /\ shown = "running" /\ again = FALSE

Computes == command # "ended"
\* the processes of a suspended job stand still
Moves == job # "suspended"

-----------------------------------------------------------------------------
\* the command, watch.py and run.sh, on the compute node

UnchangedByRun == UNCHANGED <<slurm, cancel, asked, late, kept, check, shown>>
UnchangedByWatch == UnchangedByRun /\ UNCHANGED noted

End(c) ==
    /\ Computes /\ Moves
    /\ c = "stopped" => command = "saves"
    /\ command' = "ended" /\ code' = c
    /\ UNCHANGED <<cause, passing, outside, script, file, seen, again>>
    /\ UnchangedByWatch

\* watch.py sends TERM to the command
Sends == command' = "saves" /\ again' = (again \/ command = "saves")

\* the run's own limit, which comes before SLURM's
Limit ==
    /\ script = "waits" /\ Moves /\ Computes /\ cause = None /\ ~outside
    /\ cause' = "limit" /\ Sends
    /\ UNCHANGED <<code, passing, outside, script, file, seen>>
    /\ UnchangedByWatch

\* the USR1 of run.sh
TakePassed ==
    /\ script = "waits" /\ Moves /\ Computes /\ passing
    /\ passing' = FALSE
    /\ IF cause = None /\ ~(KnowsSender /\ outside)
       THEN cause' = "cancel" /\ Sends
       ELSE UNCHANGED <<cause, command, again>>
    /\ UNCHANGED <<code, outside, script, file, seen>>
    /\ UnchangedByWatch

\* a TERM of SLURM: the command got its own
TakeOutside ==
    /\ script = "waits" /\ Moves /\ Computes /\ outside
    /\ outside' = FALSE
    /\ IF cause = None
       THEN /\ cause' = IF KnowsSender THEN "slurm" ELSE "cancel"
            /\ IF KnowsSender THEN UNCHANGED <<command, again>> ELSE Sends
       ELSE UNCHANGED <<cause, command, again>>
    /\ UNCHANGED <<code, passing, script, file, seen>>
    /\ UnchangedByWatch

\* a command that ended with a TERM of SLURM still to take: watch.py takes it before it decides.
\* SLURM signals one process after the other, so this TERM can also come too late for watch.py:
\* nothing then says what ended the command
Reap ==
    /\ script = "waits" /\ Moves /\ ~Computes
    /\ script' = "notes"
    /\ cause' \in IF cause = None /\ outside /\ code = "stopped"
                 THEN {IF KnowsSender THEN "slurm" ELSE "cancel", None} ELSE {cause}
    /\ passing' = FALSE /\ outside' = FALSE
    /\ UNCHANGED <<command, code, file, seen, again>>
    /\ UnchangedByWatch

Note ==
    /\ script = "notes" /\ Moves
    /\ script' = "writes" /\ noted' = [code |-> code, cause |-> cause]
    /\ UNCHANGED <<command, code, cause, passing, outside, file, seen, again>>
    /\ UnchangedByRun

\* once nothing that the command left goes on
Write ==
    /\ script = "writes" /\ Moves
    /\ script' = "leaves" /\ file' = [code |-> code, cause |-> cause]
    /\ UNCHANGED <<command, code, cause, passing, outside, seen, again>>
    /\ UnchangedByWatch

\* run.sh ends with the code of the command, or 124 after the time limit. SLURM decides from this
\* code, unless it had decided before
Leave ==
    /\ script = "leaves" /\ Moves
    /\ script' = "ended" /\ job' = "over"
    /\ verdict' = IF verdict # None THEN verdict
                  ELSE IF code = "zero" /\ cause # "limit" THEN "COMPLETED" ELSE "FAILED"
    /\ UNCHANGED <<command, code, cause, passing, outside, accounts, sacct, cancel, disk, check,
                   shown, again>>

-----------------------------------------------------------------------------
\* SLURM

\* TERM to every process of the job
SlurmTerm(why) ==
    /\ job \in {"running", "suspended"} /\ verdict = None /\ script # "ended"
    /\ job' = "completing" /\ verdict' = why
    /\ command' = IF Computes THEN "saves" ELSE command
    /\ outside' = (script = "waits")
    /\ UNCHANGED <<code, cause, passing, script, accounts, sacct, cancel, disk, check, shown,
                   again>>

Suspend ==
    /\ job = "running" /\ verdict = None /\ job' = "suspended"
    /\ UNCHANGED <<run, verdict, accounts, sacct, cancel, disk, check, shown, again>>

Resume ==
    /\ job = "suspended" /\ job' = "running"
    /\ UNCHANGED <<run, verdict, accounts, sacct, cancel, disk, check, shown, again>>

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
       \/ job \in {"running", "suspended"} /\ verdict = None /\ verdict' = "OTHER"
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
    /\ UNCHANGED <<run, slurm, cancel, asked, noted, file, late, kept, check, shown, again>>

\* longer than a file can be late: what is written is seen
Late ==
    /\ job = "over" /\ ~late /\ (file # NoFile => seen = {"code", "cause"})
    /\ late' = TRUE
    /\ UNCHANGED <<run, slurm, cancel, asked, noted, file, seen, kept, check, shown, again>>

-----------------------------------------------------------------------------
\* the cancel, on the login node

UnchangedByCancel == UNCHANGED <<accounts, sacct, noted, late, kept, check, shown>>

\* a cancel marks a run that `squeue` still shows: an ended one stays as it is, unless nobody can
\* say how it ended. The spec takes the look and the mark as one step
Ask(c) ==
    /\ cancel[c] = "none" /\ "code" \notin seen
    /\ job # "over" \/ (late /\ kept = None /\ shown = "unknown" /\ noted = NoFile)
    /\ asked' = TRUE /\ cancel' = [cancel EXCEPT ![c] = "asked"]
    /\ UNCHANGED <<run, job, verdict, file, seen, again>>
    /\ UnchangedByCancel

\* the command's end is known, but not why SLURM ended it: a cancel gives its own word, once
\* `sacct` has answered that it knows none
EndDoubt ==
    /\ EndsDoubt /\ shown = "unknown" /\ job = "over" /\ late
    /\ accounts /\ sacct = None /\ kept = None
    /\ "code" \in seen \/ noted # NoFile
    /\ asked' = TRUE /\ kept' = "CANCELLED"
    /\ UNCHANGED <<run, slurm, cancel, noted, file, seen, late, check, shown, again>>

\* USR1 to run.sh alone, unless SLURM ends the job already. A suspended job takes no such signal: a
\* plain `scancel` tells every process, KILL included. So does each cancel without `BatchOnly`: and
\* run.sh, which finds the cancel asked, passes it on too
Tell(c) ==
    /\ cancel[c] = "asked"
    /\ cancel' = [cancel EXCEPT ![c] = CASE job = "running" -> "told"
                                         [] job = "suspended" -> "killed"
                                         [] OTHER -> "waits"]
    /\ passing' = (passing \/ (job = "running" /\ script = "waits"))
    /\ IF job = "suspended"
       THEN /\ job' = "completing" /\ verdict' = IF verdict = None THEN "CANCELLED" ELSE verdict
            /\ command' = IF Computes THEN "saves" ELSE command
            /\ outside' = (script = "waits") /\ UNCHANGED again
       ELSE /\ UNCHANGED outside
            /\ IF BatchOnly \/ job # "running"
               THEN UNCHANGED <<command, job, verdict, again>>
               ELSE /\ job' = "completing"
                    /\ verdict' = IF verdict = None THEN "CANCELLED" ELSE verdict
                    /\ command' = IF Computes THEN "saves" ELSE command
                    /\ again' = (again \/ command = "saves")
    /\ UNCHANGED <<code, cause, script, asked, file, seen>>
    /\ UnchangedByCancel

\* the grace is over, and the job goes on: SLURM kills all of it
Kill(c) ==
    /\ cancel[c] = "told" /\ job # "over"
    /\ cancel' = [cancel EXCEPT ![c] = "killed"]
    /\ Killed /\ verdict' = IF verdict = None THEN "CANCELLED" ELSE verdict
    /\ UNCHANGED <<cause, asked, file, seen, again>>
    /\ UnchangedByCancel

\* the job is over. The cancel that killed it writes `exit_code` in the place of run.sh, with the
\* end that watch.py noted, if it did. It makes a new file, which the file system refuses when there
\* is one, also unseen
Finish(c) ==
    /\ cancel[c] \in {"told", "killed", "waits"} /\ job = "over"
    /\ cancel' = [cancel EXCEPT ![c] = "done"]
    /\ IF cancel[c] = "killed" /\ file = NoFile
       THEN /\ file' = IF NotesEnd /\ noted # NoFile THEN noted
                       ELSE [code |-> "stopped", cause |-> "cancel"]
            /\ seen' = {"code", "cause"}
       ELSE UNCHANGED <<file, seen>>
    /\ UNCHANGED <<run, job, verdict, asked, again>>
    /\ UnchangedByCancel

-----------------------------------------------------------------------------
\* the check

Queue(read) == [read EXCEPT !.job = job, !.late = late]
\* `command_ended` is read once the job is over for longer than a file can be late
Files(read) == [read EXCEPT !.asked = asked,
                            !.noted = IF NotesEnd /\ late THEN noted ELSE NoFile,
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

\* the state that the three sources say. Without `exit_code`, the end that watch.py noted counts
State(found) ==
    LET noFile == found.code = None /\ found.job = "over" /\ found.late
        read == IF noFile THEN [found EXCEPT !.code = found.noted.code, !.cause = found.noted.cause]
                ELSE found
        word == IF kept # None THEN kept ELSE sacct
    IN
    IF read.code # None
    THEN CASE read.cause = "limit" -> "timeout"
           [] read.cause = "cancel" -> IF read.code = "zero" THEN "completed" ELSE "canceled"
           \* SLURM ended it, or killed it: only `sacct` tells why. A command that saved, then ended
           \* with 0, completed, but for a time limit
           [] read.cause = "slurm" \/ (read.cause = None /\ read.code = "stopped") ->
                IF word = None
                THEN Silent(read, IF read.code = "zero" THEN "completed"
                                  \* the TERM can be that of a cancel's plain `scancel`
                                  ELSE IF read.cause = "slurm" /\ read.asked THEN "canceled"
                                  ELSE "failed")
                ELSE IF read.code = "zero" /\ word # "TIMEOUT" THEN "completed" ELSE Said(word)
           [] OTHER -> IF read.code = "zero" THEN "completed" ELSE "failed"
    ELSE IF read.job # "over" THEN "running"
    ELSE IF WaitsForFile /\ ~read.late THEN "running"
    \* a cancel that comes after the end was read doesn't change it
    ELSE IF kept # None THEN Said(kept)
    \* as on a plain machine. The cancel that killed the job may not have written `exit_code` yet
    ELSE IF read.asked THEN "canceled"
    ELSE IF sacct = None THEN "unknown"
    ELSE Said(sacct)

\* `sacct` is read here. What it says is kept, unless the run shows as canceled
ReadThird ==
    /\ check.step = "third"
    /\ shown' = State(check) /\ check' = NoCheck
    /\ kept' = IF kept = None /\ check.job = "over" /\ (check.code # None \/ ~check.asked)
               THEN sacct ELSE kept
    /\ UNCHANGED <<run, slurm, cancel, asked, noted, file, seen, late, again>>

Next ==
    \/ \E c \in Codes : End(c)
    \/ Limit \/ TakePassed \/ TakeOutside \/ Reap \/ Note \/ Write \/ Leave
    \/ \E why \in {"CANCELLED", "TIMEOUT", "OTHER"} : SlurmTerm(why)
    \/ Suspend \/ Resume \/ OutOfMemory \/ SlurmKill \/ Account
    \/ See("code") \/ See("cause") \/ Late
    \/ \E c \in Cancels : Ask(c) \/ Tell(c) \/ Kill(c) \/ Finish(c)
    \/ EndDoubt \/ ReadFirst \/ ReadSecond \/ ReadThird

\* a command that saves ends, or is killed. One that computes can go on for ever
Fairness ==
    /\ WF_vars(TakePassed) /\ WF_vars(TakeOutside) /\ WF_vars(Reap) /\ WF_vars(Note)
    /\ WF_vars(Write)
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

\* these judge the end that watch.py saw (`noted`), not what the companion wrote of it: a cancel can
\* write `exit_code` itself. Only a job killed before watch.py could note anything hides its end
\*
\* a run whose command ended by itself with 0 is completed, whatever crossed its end. So is one
\* that a cancel told, and that saved its results and ended with 0
SuccessIsCompleted ==
    shown \in Ends /\ noted.code = "zero" /\ noted.cause \in {None, "cancel"} => shown = "completed"

CompletedSucceeded == shown = "completed" => code = "zero"
TimeoutWasReached == shown = "timeout" => cause = "limit" \/ verdict = "TIMEOUT"
CanceledWasAsked == shown = "canceled" => asked \/ verdict = "CANCELLED"

\* the time limit shows as one, also when the command saves its results and ends with 0
LimitIsTimeout == shown \in Ends /\ noted.cause = "limit" => shown = "timeout"

\* a run that a cancel ended isn't shown as failed
CancelIsShown == shown \in Ends /\ noted.cause = "cancel" => shown \in {"canceled", "completed"}

\* a cancel ends a suspended job with a plain `scancel`, whose TERM looks like SLURM's own. The run is
\* canceled all the same, also when SLURM forgot the job
ScancelIsShown ==
    shown \in Ends /\ asked /\ verdict = "CANCELLED" /\ noted.cause = "slurm" /\ noted.code # "zero"
        => shown = "canceled"

\* once a cancel has returned, nothing computes
CancelStops == (\E c \in Cancels : cancel[c] = "done") => ~Computes

\* what a next check would show of an ended run is what was shown: the check above reads no more
SameEnd ==
    shown \in Ends /\ late /\ (accounts => sacct # None)
        => State(Files(Queue(NoCheck))) = shown

\* a user can always end the doubt: no run stays `unknown` after a cancel
DoubtCanEnd ==
    shown = "unknown" /\ job = "over" /\ late /\ kept = None /\ sacct = None /\ ~asked =>
        ENABLED EndDoubt \/ \E c \in Cancels : cancel[c] # "none" \/ ENABLED Ask(c)
DoubtEnds == [][EndDoubt => State(Files(Queue(NoCheck)))' \in Ends]_vars

\* a cancel ends the run, and each end is shown. It stays `unknown` in one case: SLURM killed a run,
\* which left no `exit_code`, on a cluster without accounting
CancelEnds == \A c \in Cancels : cancel[c] # "none" ~> cancel[c] = "done"
EndIsShown ==
    job = "over" ~> shown \in Ends \/ (shown = "unknown" /\ ~accounts /\ file = NoFile)
=============================================================================
