----------------------------- MODULE SlurmStart -----------------------------
(***************************************************************************)
(* The start of one run on a SLURM cluster, its cancel and its removal,    *)
(* as ROADMAP.md, sections 9, 10 and 13, has them. The spec starts         *)
(* once the inputs are sent: RunFolder.tla has what comes before.          *)
(*                                                                         *)
(* A launch notes that it submits the run (`tried`), then runs `sbatch`.   *)
(* `sbatch` can fail for its caller though SLURM took the job: the login   *)
(* node stops, or the controller answers too late. The launch can take     *)
(* this for a refusal (`Misread`), and a later launch submits again. So    *)
(* two jobs can exist for one run. SLURM can also start a job again by     *)
(* itself, under the same ID, once its node no longer answers, while the   *)
(* command goes on there (`ghost`).                                        *)
(*                                                                         *)
(* So the folder decides, not SLURM: the first to make the file `claim`    *)
(* owns the run. The shared file system makes it for one process only. A   *)
(* job that starts and finds a claim ends at once, also its own claim: it  *)
(* was started again. A cancel makes the claim too: once it has it, no job *)
(* starts the command, also one that SLURM shows later. A check that finds *)
(* every known job ended before any claim makes it as well (`Settle`),     *)
(* such as after a `scancel` typed by hand: the end that it shows is then  *)
(* final.                                                                  *)
(*                                                                         *)
(* The jobs of a run are found by their name, which holds the run's ID:    *)
(* SLURM gives a job ID again to a later job, never this name. A command   *)
(* that asks the controller can get no answer: it then changes nothing,    *)
(* which needs no step here.                                               *)
(*                                                                         *)
(* A compute node can miss, for a while, a file that another node wrote    *)
(* (`stale` reads of NFS). Only the making of `claim` is never stale.      *)
(*                                                                         *)
(* `tried` only spares SLURM a second job: the claim alone keeps the       *)
(* command from a second start. Nor would the removal of a run in doubt    *)
(* let one start: it is refused so that nobody removes a run that waits.   *)
(*                                                                         *)
(* Constants set to FALSE give the designs that were weighed, and fail:    *)
(* `JobClaims`, a job starts the command without a claim; `CancelClaims`,  *)
(* a cancel only writes `cancel_requested`, which the job reads;           *)
(* `SettleClaims`, a check shows an end that it doesn't make final.        *)
(*                                                                         *)
(* Left out: which computer holds the run, which RunFolder.tla has; how    *)
(* the command ends, and which TERM it gets, which SlurmEnd.tla has; the   *)
(* next attempts of the run; a file system that makes one file for two     *)
(* processes; and the command of a node cut from the cluster, which nobody *)
(* can stop: it writes in its folder until it ends.                        *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Jobs,          \* the jobs that `sbatch` can make for the run
    Cancels,       \* the cancels, by two clicks or two computers
    JobClaims,
    CancelClaims,
    SettleClaims

Nobody == "nobody"
TheCancel == "cancel"  \* the claim of a cancel, or of a check that settles the run

VARIABLES
    folder,    \* "there" or "gone"
    tried,     \* `launched`: a launch is about to run `sbatch`, or did
    claim,     \* `claim`: the job that runs the command, TheCancel, or Nobody
    asked,     \* `cancel_requested`
    exited,    \* `exit_code`
    launch,    \* the launch: "none", "submits", or "waits" for the answer of `sbatch`
    job,       \* what SLURM knows of each job
    script,    \* run.sh of each job, as a process of its node
    ghost,     \* the command goes on on a node that SLURM has given up
    cancel,    \* the step of each cancel
    \* ghost variables, for the properties only
    canceled,  \* a cancel has ended with success
    starts,    \* how many times the command was started
    settled    \* a check has shown that the run ended before any claim

files == <<folder, tried, claim, asked, exited>>
slurm == <<job, script, ghost>>
marks == <<canceled, starts, settled>>
vars == <<files, launch, slurm, cancel, marks>>

\* "unseen": SLURM took it, and `squeue` doesn't show it yet. "over": also gone from `squeue`
JobStates == {"none", "unseen", "pending", "running", "completing", "over"}

\* "begins": it hasn't tried the claim. "owns": it has the claim, and hasn't started the command
Scripts == {"none", "begins", "owns", "computes", "ended"}

\* "marked": `cancel_requested` is written. "lost": a job had the claim before it. "won": it has the
\* claim, or without CancelClaims, it has only the mark
CancelSteps == {"none", "marked", "lost", "won"}

TypeOK ==
    /\ folder \in {"there", "gone"}
    /\ {tried, asked, exited, ghost, canceled, settled} \subseteq BOOLEAN
    /\ claim \in Jobs \cup {Nobody, TheCancel}
    /\ launch \in {"none", "submits", "waits"}
    /\ job \in [Jobs -> JobStates]
    /\ script \in [Jobs -> Scripts]
    /\ cancel \in [Cancels -> CancelSteps]
    /\ starts \in 0..4

Init ==
    /\ folder = "there" /\ tried = FALSE /\ claim = Nobody /\ asked = FALSE /\ exited = FALSE
    /\ launch = "none"
    /\ job = [j \in Jobs |-> "none"] /\ script = [j \in Jobs |-> "none"] /\ ghost = FALSE
    /\ cancel = [c \in Cancels |-> "none"]
    /\ canceled = FALSE /\ starts = 0 /\ settled = FALSE

There == folder = "there"
Free == claim = Nobody

\* what `squeue` shows: a job goes on until it is "over", also while SLURM ends its processes
Shown(j) == job[j] \in {"pending", "running", "completing"}
NoneShown == \A j \in Jobs : ~Shown(j)

-----------------------------------------------------------------------------
\* the launch, under the folder's lock

\* never for a run that was submitted, canceled or claimed, nor when `squeue` shows a job of its
\* name. The claim of a job can be missed: a compute node made it
Launch ==
    /\ launch = "none" /\ There /\ ~tried /\ ~asked /\ (Free \/ claim \in Jobs) /\ NoneShown
    /\ tried' = TRUE /\ launch' = "submits"
    /\ UNCHANGED <<folder, claim, asked, exited, slurm, cancel, marks>>

\* SLURM takes the job. Its answer comes in a later step, if it does
Accept(j) ==
    /\ launch = "submits" /\ job[j] = "none"
    /\ job' = [job EXCEPT ![j] = "unseen"] /\ launch' = "waits"
    /\ UNCHANGED <<files, script, ghost, cancel, marks>>

Answer ==
    /\ launch = "waits"
    /\ launch' = "none"
    /\ UNCHANGED <<files, slurm, cancel, marks>>

\* SLURM refuses the job, such as past a quota: the run waits, and is launched again. A launch
\* on a SLURM that is too old leaves the same files, without `tried` meanwhile
Refuse ==
    /\ launch = "submits"
    /\ launch' = "none" /\ tried' = FALSE
    /\ UNCHANGED <<folder, claim, asked, exited, slurm, cancel, marks>>

\* the launch takes a late answer for a refusal
Misread ==
    /\ launch = "waits"
    /\ launch' = "none" /\ tried' = FALSE
    /\ UNCHANGED <<folder, claim, asked, exited, slurm, cancel, marks>>

\* the login node stops before `sbatch`, or during it: `tried` stays, and nobody knows
Cut ==
    /\ launch \in {"submits", "waits"}
    /\ launch' = "none"
    /\ UNCHANGED <<files, slurm, cancel, marks>>

-----------------------------------------------------------------------------
\* SLURM

Show(j) ==
    /\ job[j] = "unseen"
    /\ job' = [job EXCEPT ![j] = "pending"]
    /\ UNCHANGED <<files, launch, script, ghost, cancel, marks>>

Start(j) ==
    /\ job[j] = "pending"
    /\ job' = [job EXCEPT ![j] = "running"] /\ script' = [script EXCEPT ![j] = "begins"]
    /\ UNCHANGED <<files, launch, ghost, cancel, marks>>

\* somebody else ends it: the user's own `scancel`, an administrator, a limit, a preemption
Kill(j) ==
    /\ job[j] \in {"unseen", "pending", "running"}
    /\ job' = [job EXCEPT ![j] = IF job[j] = "running" THEN "completing" ELSE "over"]
    /\ UNCHANGED <<files, launch, script, ghost, cancel, marks>>

\* SLURM ends the processes of the job, then the job. run.sh can write `exit_code` before
Clear(j) ==
    /\ job[j] = "completing"
    /\ job' = [job EXCEPT ![j] = "over"] /\ script' = [script EXCEPT ![j] = "ended"]
    /\ \/ UNCHANGED exited
       \/ script[j] = "computes" /\ There /\ exited' = TRUE
    /\ UNCHANGED <<folder, tried, claim, asked, launch, ghost, cancel, marks>>

\* the node no longer answers. The job ends, or starts again under its ID: the companion asks SLURM
\* not to, and a cluster can do it all the same. The command stops with the node, or goes on
LoseNode(j) ==
    /\ job[j] = "running"
    /\ \/ UNCHANGED <<ghost, starts>>
       \/ script[j] = "computes" /\ ghost' = TRUE /\ UNCHANGED starts
       \/ script[j] = "owns" /\ ghost' = TRUE /\ starts' = starts + 1
    /\ \E next \in {"over", "pending"} : job' = [job EXCEPT ![j] = next]
    /\ script' = [script EXCEPT ![j] = "ended"]
    /\ UNCHANGED <<files, launch, cancel, canceled, settled>>

GhostEnds ==
    /\ ghost
    /\ ghost' = FALSE /\ exited' = (exited \/ There)
    /\ UNCHANGED <<folder, tried, claim, asked, launch, job, script, cancel, marks>>

-----------------------------------------------------------------------------
\* run.sh, on a compute node

Leaves(j) == script' = [script EXCEPT ![j] = "ended"] /\ job' = [job EXCEPT ![j] = "over"]

\* it makes the claim, or finds one, or finds the folder gone, and ends
Claim(j) ==
    /\ script[j] = "begins"
    /\ IF There /\ (Free \/ ~JobClaims)
       THEN /\ claim' = IF JobClaims THEN j ELSE claim
            /\ script' = [script EXCEPT ![j] = "owns"] /\ UNCHANGED job
       ELSE Leaves(j) /\ UNCHANGED claim
    /\ UNCHANGED <<folder, tried, asked, exited, launch, ghost, cancel, marks>>

\* it reads `cancel_requested`, which it can miss, then starts the command
Compute(j) ==
    /\ script[j] = "owns"
    /\ script' = [script EXCEPT ![j] = "computes"] /\ starts' = starts + 1
    /\ UNCHANGED <<files, launch, job, ghost, cancel, canceled, settled>>

SeeCancel(j) ==
    /\ script[j] = "owns" /\ asked
    /\ Leaves(j) /\ exited' = TRUE
    /\ UNCHANGED <<folder, tried, claim, asked, launch, ghost, cancel, marks>>

End(j) ==
    /\ script[j] = "computes"
    /\ Leaves(j) /\ exited' = TRUE
    /\ UNCHANGED <<folder, tried, claim, asked, launch, ghost, cancel, marks>>

-----------------------------------------------------------------------------
\* the cancel, on the login node

Mark(c) ==
    /\ cancel[c] = "none" /\ There /\ ~exited /\ ~canceled
    /\ asked' = TRUE /\ cancel' = [cancel EXCEPT ![c] = "marked"]
    /\ UNCHANGED <<folder, tried, claim, exited, launch, slurm, marks>>

Take(c) ==
    /\ cancel[c] = "marked"
    /\ claim' = IF CancelClaims /\ Free /\ There THEN TheCancel ELSE claim
    /\ cancel' = [cancel EXCEPT ![c] = IF claim \in Jobs THEN "lost" ELSE "won"]
    /\ UNCHANGED <<folder, tried, asked, exited, launch, slurm, marks>>

\* it ends each job that `squeue` shows, and returns once none is left there. A pending one has no
\* process. How a running one gets its TERM is in SlurmEnd.tla
Stop(c, j) ==
    /\ cancel[c] \in {"lost", "won"} /\ job[j] \in {"pending", "running"}
    /\ job' = [job EXCEPT ![j] = IF job[j] = "running" THEN "completing" ELSE "over"]
    /\ UNCHANGED <<files, launch, script, ghost, cancel, marks>>

Done(c) ==
    /\ cancel[c] \in {"lost", "won"} /\ NoneShown
    /\ cancel' = [cancel EXCEPT ![c] = "none"] /\ canceled' = TRUE
    /\ UNCHANGED <<files, launch, slurm, starts, settled>>

\* the connection drops, or the controller doesn't answer: the user cancels again
Drop(c) ==
    /\ cancel[c] # "none"
    /\ cancel' = [cancel EXCEPT ![c] = "none"]
    /\ UNCHANGED <<files, launch, slurm, marks>>

-----------------------------------------------------------------------------
\* the check and the removal

\* `sacct` says that a job of the run ended, nobody has the claim, and `squeue` shows none
Settle ==
    /\ There /\ tried /\ Free /\ ~settled /\ launch = "none" /\ NoneShown
    /\ \E j \in Jobs : job[j] = "over"
    /\ settled' = TRUE /\ claim' = IF SettleClaims THEN TheCancel ELSE claim
    /\ UNCHANGED <<folder, tried, asked, exited, launch, slurm, cancel, canceled, starts>>

\* the state that a check shows, from the claim and the `exit_code` that it sees
ViewOf(seen, ended) ==
    IF ended THEN "ended"
    ELSE IF seen = TheCancel THEN "canceled"
    ELSE IF seen \in Jobs THEN IF Shown(seen) THEN "running" ELSE "stopped"
    ELSE IF ~NoneShown THEN "pending"
    ELSE IF tried THEN "unknown"
    ELSE "waiting"
View == ViewOf(claim, exited)

\* the login node can miss, for a while, what a compute node wrote. A cancel's claim is its own
Views == {ViewOf(seen, ended) : seen \in {claim} \cup (IF claim \in Jobs THEN {Nobody} ELSE {}),
                                ended \in {exited, FALSE}}

\* the folder's lock keeps the launch out. The run can't go on: it has ended, or a cancel has the
\* claim, or its job is gone from `squeue`, or it was never submitted. Once `exit_code` is there,
\* SLURM can still be ending the job. With the claim of a cancel, a job can wait in the queue: the
\* cancel was cut before it ended the job. The removal ends it (`Kill`) if SLURM answers
Remove ==
    /\ There /\ launch = "none"
    /\ Views \cap {"ended", "canceled", "stopped", "waiting"} # {}
    /\ exited \/ claim = TheCancel \/ NoneShown
    /\ folder' = "gone"
    /\ UNCHANGED <<tried, claim, asked, exited, launch, slurm, cancel, marks>>

Next ==
    \/ Launch \/ Answer \/ Refuse \/ Misread \/ Cut \/ GhostEnds \/ Settle \/ Remove
    \/ \E j \in Jobs :
        Accept(j) \/ Show(j) \/ Start(j) \/ Kill(j) \/ Clear(j) \/ LoseNode(j)
            \/ Claim(j) \/ Compute(j) \/ SeeCancel(j) \/ End(j)
    \/ \E c \in Cancels : Mark(c) \/ Take(c) \/ Done(c) \/ Drop(c) \/ \E j \in Jobs : Stop(c, j)

\* what goes on by itself: SLURM, run.sh and the cancels. No user, no failure, no late answer
Fairness ==
    /\ \A j \in Jobs :
        /\ WF_vars(Show(j)) /\ WF_vars(Clear(j)) /\ WF_vars(Claim(j))
        /\ WF_vars(Compute(j) \/ SeeCancel(j))
    /\ \A c \in Cancels :
        WF_vars(Take(c)) /\ WF_vars(Done(c)) /\ \A j \in Jobs : WF_vars(Stop(c, j))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

Computing == {j \in Jobs : script[j] = "computes"}

\* the command is started once at most, whatever the jobs: so never twice at once in one folder
StartedOnce == starts <= 1

\* once a cancel has ended, the command doesn't run, and never starts. A node cut from the
\* cluster is
\* the exception: nobody reaches it
CanceledNeverComputes == canceled => Computing = {}

\* the end that a check showed is final: the command doesn't start after it
SettledNeverComputes == settled => starts = 0

\* a run that computes keeps its folder, where its results go
RunKeepsItsFolder == Computing # {} => There

\* a run that a check shows ended, or still to submit, doesn't compute
ViewIsTrue ==
    /\ Views \cap {"canceled", "stopped", "waiting"} # {} => Computing = {}
    /\ View = "canceled" => starts = 0

\* a cancel that has ended leaves an end to show, not a doubt
CanceledIsShown == canceled /\ There => View \in {"ended", "canceled", "stopped"}

\* an end shown stays an end: never "running" or "pending" again
Final == {"ended", "canceled"}
EndIsFinal == [][(View \in Final) => (View' \in Final)]_vars

\* a cancel comes to its end, or is dropped: it never waits for ever for a job that stays
CancelEnds == \A c \in Cancels : cancel[c] # "none" ~> cancel[c] = "none"
=============================================================================
