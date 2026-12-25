----------------------------- MODULE MachineEdit -----------------------------
(***************************************************************************)
(* A machine that the user edits while a job makes a run hold it, in       *)
(* src/composeui_hpc: `refuse_changed` of app/checks.py and its callers,   *)
(* `check_change` and `update_machines` of runner/machines.py. See         *)
(* ROADMAP.md, section 7.                                                  *)
(*                                                                         *)
(* A run holds its machine while its record says that it goes on, or that  *)
(* it isn't retrieved: the address and the workspace then can't change.    *)
(* A record has the machine's name, not its address: a run whose machine   *)
(* has a new address is looked for in the wrong place, and shows as lost.  *)
(* With a new workspace, only the list of the machine's runs loses it. The *)
(* spec takes the two for one address.                                     *)
(*                                                                         *)
(* A job reads the machine, asks it for a few seconds, and only then       *)
(* records the run (`Hold`). An edit in between sees no run: it passes. So *)
(* the job reads the machine again once the run holds it (`Check`), and    *)
(* gives up if it has changed. With `ChecksAgain` FALSE it goes on, as in  *)
(* version 0.1.0.                                                          *)
(*                                                                         *)
(* The runs of `New` are made by the job where it read the machine: a      *)
(* start, or the next attempt that Retry makes. Those of `There` are on    *)
(* the machine before: a takeover, "Follow again", and a check that reads  *)
(* that this computer holds again a run taken over.                        *)
(*                                                                         *)
(* An edit reads the runs that hold the machine and writes the file under  *)
(* the file's lock, and a read of the machines waits for it (`Free`). The  *)
(* records have no such lock: a run can be recorded during an edit.        *)
(*                                                                         *)
(* Left out: the end of the app between `Hold` and `Check`. A run that was *)
(* there stays followed, unchecked: its record doesn't have the address to *)
(* compare. A new one was never sent. So are the runs that another app,    *)
(* with other records, has on the machine: an edit doesn't see them. And   *)
(* the second retrieval of a run already retrieved: it holds the machine   *)
(* while it goes on, and lets it go when nothing comes (Retrieval.tla).    *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    New,
    There,
    Home,        \* the address where the runs of `There` are
    Addresses,
    ChecksAgain  \* the job reads the machine again once the run holds it

Runs == New \cup There
Gone == "gone"       \* the machine is removed, or renamed
Nowhere == "nowhere"

VARIABLES
    machine,  \* its address now, or Gone
    edit,     \* the edit that has the file's lock: where it moves the machine, and what it saw
    place,    \* the address where each run is, or Nowhere
    held,     \* whether the record of each run holds the machine
    job       \* the job of each run: its step, and the address that it read

vars == <<machine, edit, place, held, job>>

NoEdit == [on |-> FALSE, to |-> Gone, refused |-> FALSE]
NoJob == [step |-> "none", at |-> Gone]

TypeOK ==
    /\ machine \in Addresses \cup {Gone}
    /\ edit \in [on : BOOLEAN, to : Addresses \cup {Gone}, refused : BOOLEAN]
    /\ place \in [Runs -> Addresses \cup {Nowhere}]
    /\ held \in [Runs -> BOOLEAN]
    /\ job \in [Runs -> [step : {"none", "asks", "holds", "sends"}, at : Addresses \cup {Gone}]]

Init ==
    /\ machine = Home
    /\ edit = NoEdit
    /\ place = [r \in Runs |-> IF r \in There THEN Home ELSE Nowhere]
    /\ held = [r \in Runs |-> FALSE]
    /\ job = [r \in Runs |-> NoJob]

\* the file's lock
Free == ~edit.on

\* an edit takes the lock and reads the runs that hold the machine
Ask(to) ==
    /\ Free /\ to # machine
    /\ edit' = [on |-> TRUE, to |-> to, refused |-> \E r \in Runs : held[r]]
    /\ UNCHANGED <<machine, place, held, job>>

\* it writes the file, unless a run held the machine, and frees the lock
Write ==
    /\ edit.on
    /\ machine' = IF edit.refused THEN machine ELSE edit.to
    /\ edit' = NoEdit
    /\ UNCHANGED <<place, held, job>>

\* a job reads the machine, then asks it whether the run can start, or who holds it
Read(r) ==
    /\ Free /\ machine # Gone
    /\ job[r] = NoJob /\ ~held[r]
    /\ job' = [job EXCEPT ![r] = [step |-> "asks", at |-> machine]]
    /\ UNCHANGED <<machine, edit, place, held>>

\* the machine doesn't answer, or refuses, such as when the run isn't there
Refused(r) ==
    /\ job[r].step = "asks"
    /\ job' = [job EXCEPT ![r] = NoJob]
    /\ UNCHANGED <<machine, edit, place, held>>

Hold(r) ==
    /\ job[r].step = "asks"
    /\ r \in There => place[r] = job[r].at
    /\ held' = [held EXCEPT ![r] = TRUE]
    /\ job' = [job EXCEPT ![r].step = "holds"]
    /\ UNCHANGED <<machine, edit, place>>

Check(r) ==
    /\ Free /\ job[r].step = "holds"
    /\ IF ChecksAgain /\ machine # job[r].at
       THEN held' = [held EXCEPT ![r] = FALSE] /\ job' = [job EXCEPT ![r] = NoJob]
       ELSE /\ job' = [job EXCEPT ![r] = IF r \in New THEN [@ EXCEPT !.step = "sends"] ELSE NoJob]
            /\ UNCHANGED held
    /\ UNCHANGED <<machine, edit, place>>

Send(r) ==
    /\ job[r].step = "sends"
    /\ place' = [place EXCEPT ![r] = job[r].at]
    /\ job' = [job EXCEPT ![r] = NoJob]
    /\ UNCHANGED <<machine, edit, held>>

Followed(r) == held[r] /\ job[r] = NoJob

\* the run is retrieved, abandoned, or taken over by another computer
LetGo(r) ==
    /\ Followed(r)
    /\ held' = [held EXCEPT ![r] = FALSE]
    /\ UNCHANGED <<machine, edit, place, job>>

Next ==
    \/ \E to \in Addresses \cup {Gone} : Ask(to)
    \/ Write
    \/ \E r \in Runs :
        Read(r) \/ Refused(r) \/ Hold(r) \/ Check(r) \/ Send(r) \/ LetGo(r)

\* a job goes on. The lock can be free only from time to time: another edit can take it
Fairness ==
    /\ WF_vars(Write)
    /\ \A r \in Runs :
        WF_vars(Refused(r) \/ Hold(r)) /\ SF_vars(Check(r)) /\ WF_vars(Send(r))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* a run that this computer follows is where its machine is
FollowedIsFound == \A r \in Runs : Followed(r) => place[r] = machine

\* a run is sent only to the machine as it is
SentWhereItIsLookedFor == \A r \in Runs : job[r].step = "sends" => job[r].at = machine

\* a job ends: a run whose machine moves again and again doesn't wait for ever
JobEnds == \A r \in Runs : job[r] # NoJob ~> job[r] = NoJob
=============================================================================
