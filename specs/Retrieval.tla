----------------------------- MODULE Retrieval ------------------------------
(***************************************************************************)
(* The results of one run that has ended: which files come to a computer,  *)
(* into which folder, and when the run's folder leaves the machine. In     *)
(* src/composeui_hpc: app/jobs.py, and `retrieve`, `take_over` and         *)
(* `remove` of runner/providers/plain.py, and of                           *)
(* runner/windows/provider.py. See ROADMAP.md, section 11.                 *)
(*                                                                         *)
(* An app has its records and its claims. A click can come from another    *)
(* session of the app, with the same records: only a claim stops it. Two   *)
(* apps can share a computer, whose name the machine's `retrieved` and     *)
(* `holder` files hold: TwoApps.tla has them.                              *)
(*                                                                         *)
(* The user can delete results, take the run over into another folder, or  *)
(* give it another input folder, at any moment. A job can stop at any step *)
(* without a word, as when its app closes.                                 *)
(*                                                                         *)
(* The look at the disk and the removal that follows it are one step: a    *)
(* file that the user deletes between the two is as one deleted once the   *)
(* run's folder is gone. So are the stream of the files and their moves    *)
(* into place, under the folder's lock and in one job.                     *)
(*                                                                         *)
(* A partial retrieval is recorded before the machine's `retrieved` file   *)
(* is written, and the code does so after: a `Stop` between the two leaves *)
(* the same files in both. A takeover records the run's folder and its     *)
(* state in one step, where the code has two: `StopTaking`, then           *)
(* `Relocate`, give what an app that stops between them leaves.            *)
(*                                                                         *)
(* A run already retrieved stays so when a retrieval fails: `failed`, it   *)
(* would hold its machine again (MachineEdit.tla). It keeps the new choice *)
(* if the files are here, as when the machine can't note them. Else it gets*)
(* its choice of before back, also after a `Stop`.                         *)
(*                                                                         *)
(* On a cluster, the run's files are on a file system that nodes share.    *)
(* The login node can list a folder as it was some seconds ago, such as    *)
(* before the run ended when the user copied files then: files miss. So    *)
(* the login node asks the file server for each folder before it lists it  *)
(* (`ListsAll`). A size can still be old there: the removal then finds that *)
(* a file here differs, and keeps the folder.                              *)
(*                                                                         *)
(* Two runs in the folder that the user chose don't mix: each has its own  *)
(* folder there, as in a study. So one run is enough.                      *)
(*                                                                         *)
(* Left out: the runs that go on, but for their copies; the retries of a   *)
(* dropped connection, which are the retrieval that fails, then starts     *)
(* again; the removal and the abandon by the user, which Records.tla has;  *)
(* the content of a file, so its size, which the removal compares; `fsync`,*)
(* as a power cut isn't modeled; and that an app counts only the files that*)
(* it received itself, not those of the computer's other app, when it looks*)
(* whether those that the user chose are here.                             *)
(***************************************************************************)
EXTENDS FiniteSets

CONSTANTS
    Files,
    Folders,        \* the input folders of the studies, on each computer
    Apps,
    OneComputer,    \* the apps share a computer
    LooksAtDisk,    \* the retrieval and the removal look for the files in place
    ClaimsTakeover, \* a takeover and a new input folder wait for the other sessions
    KeepsChoice,    \* the record notes what the user chose to retrieve
    ListsAll,       \* a listing has every file of the run, also on a cluster
    NamesApp        \* a takeover writes its app in `taken_over`, not its computer alone

Computer(a) == IF OneComputer THEN "laptop" ELSE a
Computers == {Computer(a) : a \in Apps}
Every == "every"

VARIABLES
    there,     \* the run's folder is on the machine
    holder,    \* the computer that holds the run, and its app, or `Every`
    retrieved, \* the machine's `retrieved` file: the files that each computer retrieved
    here,      \* the files of the run in each folder of each computer
    record,    \* each app's transfer state and input folder of the run, what the user chose at the
               \* last retrieval, or nothing: the files, and another folder or none. During a
               \* retrieval, `was` says whether the run was retrieved before, and `before` what
               \* the user had chosen then
    job,       \* the retrieval of each app, which holds the claim of the run
    copying,   \* the folder where each app copies files, or nothing: the claim of its copies
    taking,    \* the folder for the run that an app takes over, or nothing: it holds both claims
    bad        \* ghost: what went wrong

vars == <<there, holder, retrieved, here, record, job, copying, taking, bad>>

\* "cleared": retrieved, then removed from the machine: `removed_after_retrieval`
Transfers == {"none", "sent", "waiting_for_choice", "retrieving", "retrieved",
              "partly_retrieved", "failed", "taken_over", "cleared"}
Steps == {"none", "listing", "receiving", "received", "ending", "removing",
          "clearing"}

\* `folder`: the run's when the job began. `into`: where its files come
NoJob == [step |-> "none", files |-> {}, folder |-> CHOOSE d \in Folders : TRUE,
          into |-> CHOOSE d \in Folders : TRUE]

Choices == [files : SUBSET Files, into : SUBSET Folders]

TypeOK ==
    /\ there \in BOOLEAN
    /\ holder \in [computer : Computers, app : Apps \cup {Every}]
    /\ retrieved \in [Computers -> SUBSET Files]
    /\ here \in [Computers -> [Folders -> SUBSET Files]]
    /\ record \in [Apps -> [transfer : Transfers, folder : Folders, choice : SUBSET Choices,
                           was : BOOLEAN, before : SUBSET Choices]]
    /\ job \in [Apps -> [step : Steps, files : SUBSET Files, folder : Folders, into : Folders]]
    /\ copying \in [Apps -> SUBSET Folders]
    /\ taking \in [Apps -> SUBSET Folders]
    /\ bad \subseteq {"lost", "elsewhere", "untrue", "taken"}

\* the run has ended: the app that started it follows it
Init ==
    /\ there = TRUE
    /\ \E a \in Apps, d \in Folders :
        /\ holder = [computer |-> Computer(a), app |-> Every]
        /\ record = [b \in Apps |->
                        [transfer |-> IF b = a THEN "sent" ELSE "none", folder |-> d,
                         choice |-> {}, was |-> FALSE, before |-> {}]]
    /\ retrieved = [c \in Computers |-> {}]
    /\ here = [c \in Computers |-> [d \in Folders |-> {}]]
    /\ job = [a \in Apps |-> NoJob]
    /\ copying = [a \in Apps |-> {}]
    /\ taking = [a \in Apps |-> {}]
    /\ bad = {}

-----------------------------------------------------------------------------
Transfer(a) == record[a].transfer
Folder(a) == record[a].folder
Choice(a) == CHOOSE c \in record[a].choice : TRUE
\* where the files come: the folder that the user chose, or the run's
Destination(into, folder) == IF into = {} THEN folder ELSE CHOOSE d \in into : TRUE
Write(a, t) == record' = [record EXCEPT
    ![a].transfer = t,
    ![a].was = IF t = "retrieving" THEN @ ELSE FALSE,
    ![a].before = IF t = "retrieving" THEN @ ELSE {}]
Step(a, s) == job' = [job EXCEPT ![a].step = s]
EndJob(a) == job' = [job EXCEPT ![a] = NoJob]
Goes(wrong, name) == bad' = IF wrong THEN bad \cup {name} ELSE bad

Holds(a) ==
    /\ holder.computer = Computer(a)
    /\ NamesApp => holder.app \in {a, Every}

\* the claims, as a session finds them. `Unclaimed`: of the transfers
Unclaimed(a) == job[a].step = "none" /\ (ClaimsTakeover => taking[a] = {})
NoCopy(a) == copying[a] = {} /\ (ClaimsTakeover => taking[a] = {})

InPlace(a, d) ==
    retrieved[Computer(a)] \cap (IF LooksAtDisk THEN here[Computer(a)][d] ELSE Files)

-----------------------------------------------------------------------------
\* the retrieval

\* by itself: at the end of the run, or after a stop. A choice that the stop cut goes on
Start(a) ==
    /\ Unclaimed(a) /\ Transfer(a) \in {"sent", "retrieving"}
    /\ job' = [job EXCEPT ![a] = [step |-> "listing", files |-> {}, folder |-> Folder(a),
                                  into |-> IF KeepsChoice /\ record[a].choice # {}
                                           THEN Destination(Choice(a).into, Folder(a))
                                           ELSE Folder(a)]]
    /\ UNCHANGED <<there, holder, retrieved, here, record, copying, taking, bad>>

\* the user's choice of files, into the run's folder or another. The record notes it: a
\* retrieval that a stop cuts goes on with it
Choose(a, files, into) ==
    /\ Unclaimed(a)
    /\ Transfer(a) \in {"sent", "waiting_for_choice", "retrieved", "partly_retrieved", "failed"}
    /\ job' = [job EXCEPT ![a] = [step |-> "receiving", files |-> files, folder |-> Folder(a),
                                  into |-> Destination(into, Folder(a))]]
    /\ record' = [record EXCEPT ![a].transfer = "retrieving",
                                ![a].choice = {[files |-> files, into |-> into]},
                                ![a].was = Transfer(a) = "retrieved",
                                ![a].before = IF Transfer(a) = "retrieved"
                                               THEN record[a].choice ELSE {}]
    /\ UNCHANGED <<there, holder, retrieved, here, copying, taking, bad>>

\* a run that was retrieved stays so. It keeps the new choice if its files are `in` their folder
WriteFailure(a, in) ==
    IF record[a].was
    THEN record' = [record EXCEPT ![a] = [@ EXCEPT
            !.transfer = "retrieved",
            !.choice = IF record[a].choice # {} /\ Choice(a).files \subseteq in THEN @
                       ELSE record[a].before,
            !.was = FALSE, !.before = {}]]
    ELSE Write(a, "failed")

\* `some` files can be here, but not all
Fails(a, some) ==
    LET in == here[Computer(a)][job[a].into] \cup some
    IN  /\ job[a].step \in {"listing", "receiving"}
        /\ some # {} => there /\ Holds(a) /\ some \subseteq job[a].files /\ some # job[a].files
        /\ IF there /\ ~Holds(a) THEN Write(a, "taken_over") ELSE WriteFailure(a, in)
        /\ here' = [here EXCEPT ![Computer(a)][job[a].into] = in]
        /\ EndJob(a)
        /\ UNCHANGED <<there, holder, retrieved, copying, taking, bad>>

\* every file came, but the machine can't note them, such as when it no longer answers
FailsToNote(a) ==
    /\ job[a].step = "received" /\ Transfer(a) = "retrieving"
    /\ WriteFailure(a, here[Computer(a)][job[a].into])
    /\ EndJob(a)
    /\ UNCHANGED <<there, holder, retrieved, here, copying, taking, bad>>

\* what the machine can list of the run's files
Listings == IF ListsAll THEN {Files} ELSE SUBSET Files

\* big results wait for the user's choice, but for those that they chose already
List(a, big, listed) ==
    LET chosen == KeepsChoice /\ record[a].choice # {}
        missing == IF chosen THEN Choice(a).files ELSE listed \ InPlace(a, job[a].into)
    IN  /\ job[a].step = "listing" /\ there /\ Holds(a)
        /\ IF missing = {} THEN Step(a, "ending") /\ UNCHANGED record
           ELSE IF big /\ ~chosen THEN EndJob(a) /\ Write(a, "waiting_for_choice")
           ELSE /\ job' = [job EXCEPT ![a].step = "receiving", ![a].files = missing]
                /\ Write(a, "retrieving")
        \* the run shows as retrieved without a byte received
        /\ Goes(missing = {} /\ ~(Files \subseteq here[Computer(a)][job[a].into]), "untrue")
        /\ UNCHANGED <<there, holder, retrieved, here, copying, taking>>

\* a file that another program holds open can stay out: the run is partly retrieved
Receive(a, files) ==
    /\ job[a].step = "receiving" /\ there /\ Holds(a)
    /\ files \subseteq job[a].files
    /\ here' = [here EXCEPT ![Computer(a)][job[a].into] = @ \cup files]
    /\ job' = [job EXCEPT ![a].step = "received", ![a].files = files]
    /\ Write(a, IF files = job[a].files THEN Transfer(a) ELSE "partly_retrieved")
    /\ UNCHANGED <<there, holder, retrieved, copying, taking, bad>>

\* the machine's `retrieved` file, also after another app took the run over
Note(a) ==
    /\ job[a].step = "received"
    /\ retrieved' = IF there THEN [retrieved EXCEPT ![Computer(a)] = @ \cup job[a].files]
                    ELSE retrieved
    /\ IF Transfer(a) = "partly_retrieved" THEN EndJob(a) ELSE Step(a, "ending")
    /\ UNCHANGED <<there, holder, here, record, copying, taking, bad>>

\* from now on, the session shows the run free; the claim stays until the removal
End(a) ==
    /\ job[a].step = "ending"
    /\ Write(a, "retrieved") /\ Step(a, "removing")
    /\ Goes(Folder(a) # job[a].folder, "elsewhere")
    /\ UNCHANGED <<there, holder, retrieved, here, copying, taking>>

\* the run's folder on the machine, then the record. It is listed again before
Remove(a, listed) ==
    LET mine == here[Computer(a)]
        kept == InPlace(a, job[a].folder) \cup InPlace(a, job[a].into)
    IN  /\ job[a].step = "removing"
        /\ IF there /\ Holds(a) /\ listed \subseteq kept
           THEN /\ there' = FALSE /\ Step(a, "clearing")
                /\ bad' = bad
                    \cup (IF Files \subseteq UNION {mine[d] : d \in Folders} THEN {} ELSE {"lost"})
                    \cup (IF holder.app \in {a, Every} THEN {} ELSE {"taken"})
           ELSE EndJob(a) /\ UNCHANGED <<there, bad>>
        /\ UNCHANGED <<holder, retrieved, here, record, copying, taking>>

RecordRemoved(a) ==
    /\ job[a].step = "clearing" /\ EndJob(a) /\ Write(a, "cleared")
    /\ UNCHANGED <<there, holder, retrieved, here, copying, taking, bad>>

Stop(a) ==
    /\ job[a].step # "none" /\ EndJob(a)
    /\ UNCHANGED <<there, holder, retrieved, here, record, copying, taking, bad>>

-----------------------------------------------------------------------------
\* what else can use or change the run's folder

\* on the machine, then in the records
TakeOver(a, d) ==
    /\ there /\ taking[a] = {}
    /\ ClaimsTakeover => Unclaimed(a) /\ NoCopy(a)
    /\ holder' = [computer |-> Computer(a), app |-> a]
    /\ taking' = [taking EXCEPT ![a] = {d}]
    /\ UNCHANGED <<there, retrieved, here, record, job, copying, bad>>

RecordTaken(a) ==
    /\ taking[a] # {}
    /\ record' = [record EXCEPT ![a] = [transfer |-> "sent",
                                        folder |-> CHOOSE d \in taking[a] : TRUE,
                                        choice |-> {}, was |-> FALSE,
                                        before |-> {}]]
    /\ taking' = [taking EXCEPT ![a] = {}]
    /\ UNCHANGED <<there, holder, retrieved, here, job, copying, bad>>

StopTaking(a) ==
    /\ taking[a] # {} /\ taking' = [taking EXCEPT ![a] = {}]
    /\ UNCHANGED <<there, holder, retrieved, here, record, job, copying, bad>>

\* `relocate`. The session that removes the run's folder can: it has every file by then
Relocate(a, d) ==
    /\ Transfer(a) # "none" /\ d # Folder(a)
    /\ ClaimsTakeover => (Unclaimed(a) \/ job[a].step \in {"removing", "clearing"}) /\ NoCopy(a)
    /\ record' = [record EXCEPT ![a].folder = d]
    /\ UNCHANGED <<there, holder, retrieved, here, job, copying, taking, bad>>

\* "Fetch a copy", which can outlast the run
Copy(a) ==
    /\ Transfer(a) = "sent" /\ NoCopy(a)
    /\ copying' = [copying EXCEPT ![a] = {Folder(a)}]
    /\ UNCHANGED <<there, holder, retrieved, here, record, job, taking, bad>>

EndCopy(a) ==
    /\ copying[a] # {} /\ copying' = [copying EXCEPT ![a] = {}]
    /\ Goes(Folder(a) \notin copying[a], "elsewhere")
    /\ UNCHANGED <<there, holder, retrieved, here, record, job, taking>>

\* the user deletes the results in a folder
Delete(c, d) ==
    /\ here[c][d] # {} /\ here' = [here EXCEPT ![c][d] = {}]
    /\ UNCHANGED <<there, holder, retrieved, record, job, copying, taking, bad>>

-----------------------------------------------------------------------------
NextWithoutCopies ==
    \/ \E a \in Apps :
        \/ Start(a) \/ FailsToNote(a) \/ Note(a) \/ End(a) \/ RecordRemoved(a)
        \/ \E listed \in Listings : Remove(a, listed)
        \/ Stop(a)
        \/ \E files \in (SUBSET Files) \ {{}}, into \in {{}} \cup {{d} : d \in Folders} :
            Choose(a, files, into)
        \/ \E some \in SUBSET Files : Fails(a, some)
        \/ \E big \in BOOLEAN, listed \in Listings : List(a, big, listed)
        \/ \E files \in (SUBSET Files) \ {{}} : Receive(a, files)
        \/ RecordTaken(a) \/ StopTaking(a)
        \/ \E d \in Folders : TakeOver(a, d) \/ Relocate(a, d)
    \/ \E c \in Computers, d \in Folders : Delete(c, d)

Next == NextWithoutCopies \/ \E a \in Apps : Copy(a) \/ EndCopy(a)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------
\* the app never removes the last copy of a file
LastCopyKept == "lost" \notin bad

\* the files of a retrieval or a copy come into the folder that the run has at its end
FilesInTheStudy == "elsewhere" \notin bad

\* a run that shows as retrieved with nothing to receive has its files in its folder
NothingToReceiveIsTrue == "untrue" \notin bad

\* the files that the user chose come where they chose, also after a stop
ChoiceKept ==
    \A a \in Apps : job[a].step = "receiving" /\ record[a].choice # {} =>
        /\ job[a].files = Choice(a).files
        /\ job[a].into = Destination(Choice(a).into, job[a].folder)

\* an app never removes the run that another one took over
TakenIsKept == "taken" \notin bad
=============================================================================
