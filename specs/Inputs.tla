------------------------------- MODULE Inputs -------------------------------
(***************************************************************************)
(* The inputs that a machine keeps, so that a send doesn't send them       *)
(* again: src/composeui_hpc/runner/inputs.py, inputs_remote.py, `send` and *)
(* `remove_kept_inputs` in providers/plain.py, and the `send_id` of        *)
(* runfolder.py.                                                           *)
(* See ROADMAP.md, section 11.                                             *)
(*                                                                         *)
(* Each run sends one input, a file that the user can edit at any moment,  *)
(* and that the studies of the runs share. The store has a folder for each *)
(* study, which holds copies, each under the SHA-256 of its content: here, *)
(* its content. A send reads which ones the machine has, in any study, and *)
(* hashes its file. If the machine has it, it copies it into the run       *)
(* folder (the taker), which then links it in the folder of the run's      *)
(* study. Else the file is sent. Then the machine copies the input into    *)
(* the folder of the run's study (the keeper), and the send marks the run  *)
(* sent.                                                                   *)
(*                                                                         *)
(* No lock protects the store. A removal can come at any step: of an input *)
(* (`Trim`), or of a study that the user has finished (`Remove`). A copy   *)
(* there can be damaged, as by a power cut (`Damage`).                     *)
(*                                                                         *)
(* A computer can lose its connection at any step (`Cut`), or stop waiting *)
(* for the keeper (`Impatient`). The taker or the keeper goes on then: it  *)
(* can work while the send is tried again, in a new folder of the same     *)
(* name, or while the command computes and changes its input in place.     *)
(*                                                                         *)
(* Each constant is a rule of the code. With NamesByContent FALSE, the     *)
(* store holds a copy under the name of another content. With OwnFolders   *)
(* FALSE, the removal of a study takes the inputs of another one. With     *)
(* StaysRemoved FALSE, a copy that was going on brings a removed study     *)
(* back. With another one FALSE, a run computes with another input than    *)
(* the one that its user sent.                                             *)
(*                                                                         *)
(* Left out: the sizes, which only spare a hash; the takeover, the cancel  *)
(* and the removal of a run, which RunFolder.tla has; a study's folder     *)
(* without inputs; a send of several batches, whose next one can make a    *)
(* removed study again, for its own files. A link is an entry              *)
(* of its own here: `Damage` can touch one link and not the other, which   *)
(* only adds cases.                                                        *)
(***************************************************************************)

EXTENDS Naturals

CONSTANTS
    Runs,
    Contents,       \* the contents that the user gives to the file
    Tries,          \* how many times a send is tried
    Copies,         \* the run gets a copy, never a hard link into the store
    Verifies,       \* the taker hashes what it wrote
    NamesByContent, \* the keeper names a copy by what it wrote, not by what the send says
    StaysInFolder,  \* the taker writes into the folder of its own try only
    OwnFolders,     \* each study has its own folder in the store, with a link to a shared copy
    StaysRemoved    \* a copy never makes its study's folder again

Nothing == "nothing"
Part == "part"        \* a file half written
Changed == "changed"  \* what the command wrote in its input
Damaged == "damaged"

\* each run is of its own study: the studies are named as their runs
Studies == Runs

VARIABLES
    file,    \* the content of the study's file
    store,   \* what the machine holds under the name of each content
    run,     \* each run: `step`, `try`, `listed` (the content when the user clicked on Run),
             \* `input` (the file in the run folder), `linked` (it is the store's file too)
    taker,   \* the copy from the store to each run, by the try that started it
    keeper,  \* the copy from each run to the store: what it read, or Nothing
    late,    \* the runs whose study's folder went since their copy began
    wrong    \* a removal took an input of another study, or a removed study got one back

vars == <<file, store, run, taker, keeper, late, wrong>>
\* what the code doesn't have: they only serve `RemovesOneStudy`
ghosts == <<late, wrong>>

Steps == {"new", "asked", "taking", "sending", "keeping", "sent", "computing", "cut", "failed"}
Held == Contents \cup {Nothing, Damaged, Changed}
Idle == [step |-> "none", from |-> Nothing, place |-> Nothing]

TypeOK ==
    /\ file \in Contents
    /\ store \in [Studies -> [Contents -> Held]]
    /\ late \subseteq Runs /\ wrong \in BOOLEAN
    /\ run \in [Runs -> [step : Steps, try : 1..Tries, listed : Contents \cup {Nothing},
                         input : Held \cup {Part}, linked : BOOLEAN]]
    /\ taker \in [Runs -> [1..Tries -> [step : {"none", "called", "copying"}, from : Held,
                                      place : Studies \cup {Nothing}]]]
    /\ keeper \in [Runs -> Held]

Init ==
    /\ file \in Contents
    /\ store = [s \in Studies |-> [c \in Contents |-> Nothing]]
    /\ late = {} /\ wrong = FALSE
    /\ run = [r \in Runs |-> [step |-> "new", try |-> 1, listed |-> Nothing,
                              input |-> Nothing, linked |-> FALSE]]
    /\ taker = [r \in Runs |-> [t \in 1..Tries |-> Idle]]
    /\ keeper = [r \in Runs |-> Nothing]

-----------------------------------------------------------------------------
\* the user, the disk of the machine, and the store's limits

Edit(c) == file' = c /\ c # file /\ UNCHANGED <<store, run, taker, keeper, ghosts>>

Damage(s, c) ==
    /\ store[s][c] \notin {Nothing, Damaged}
    /\ store' = [store EXCEPT ![s][c] = Damaged]
    /\ UNCHANGED <<file, run, taker, keeper, ghosts>>

Trim(s, c) ==
    /\ store[s][c] # Nothing
    /\ store' = [store EXCEPT ![s][c] = Nothing]
    /\ UNCHANGED <<file, run, taker, keeper, ghosts>>

\* a copy that goes on, from the run to its study or from the store to the run
Busy(r) == keeper[r] # Nothing \/ \E t \in 1..Tries : taker[r][t].step = "copying"

\* the user removes the inputs of the study `s`: its folder gets another name, at once
Remove(s) ==
    /\ \E c \in Contents : store[s][c] # Nothing
    /\ store' = [q \in Studies |-> [c \in Contents |->
                    IF q = s \/ (~OwnFolders /\ store[s][c] # Nothing) THEN Nothing
                    ELSE store[q][c]]]
    /\ wrong' = (wrong \/ \E q \in Studies \ {s} : store'[q] # store[q])
    /\ late' = IF Busy(s) THEN late \cup {s} ELSE late
    /\ UNCHANGED <<file, run, taker, keeper>>

-----------------------------------------------------------------------------
\* the send

\* the click on Run dates the file; the first try starts
Click(r) ==
    /\ run[r].step = "new" /\ run[r].try = 1 /\ run[r].listed = Nothing
    /\ run' = [run EXCEPT ![r].step = "asked", ![r].listed = file]
    /\ UNCHANGED <<file, store, taker, keeper, ghosts>>

\* the hash of the file, which must still have its date. The machine may have the content
Hash(r) ==
    /\ run[r].step = "asked"
    /\ \/ /\ file # run[r].listed
          /\ run' = [run EXCEPT ![r].step = "failed"]
          /\ UNCHANGED taker
       \/ /\ file = run[r].listed /\ (\E s \in Studies : store[s][file] # Nothing)
          /\ run' = [run EXCEPT ![r].step = "taking"]
          /\ taker' = [taker EXCEPT ![r][run[r].try] = [step |-> "called", from |-> Nothing,
                                                       place |-> Nothing]]
       \/ /\ file = run[r].listed
          /\ run' = [run EXCEPT ![r].step = "sending"]
          /\ UNCHANGED taker
    /\ UNCHANGED <<file, store, keeper, ghosts>>

\* the run folder that the taker of the try `t` writes into is there. A taker that starts late finds
\* the `send_id` of another try in the folder. One that has entered its folder finds it gone
Reaches(r, t) == run[r].try = t \/ ~StaysInFolder

\* the taker opens the copy: a removal since then changes nothing for it
Open(r, t) ==
    /\ taker[r][t].step = "called"
    /\ \E s \in Studies :
       LET got == store[s][run[r].listed] IN
       /\ got = Nothing => \A q \in Studies : store[q][run[r].listed] = Nothing
       /\ IF got = Nothing \/ ~Reaches(r, t)
           THEN /\ taker' = [taker EXCEPT ![r][t] = Idle]
                /\ run' = IF run[r].try = t /\ run[r].step = "taking"
                          THEN [run EXCEPT ![r].step = "sending"] ELSE run
           ELSE /\ taker' = [taker EXCEPT ![r][t] = [step |-> "copying", from |-> got,
                                                           place |-> s]]
                /\ run' = [run EXCEPT ![r].input = Part]
    /\ UNCHANGED <<file, store, keeper, ghosts>>

\* the copy ends. A copy that isn't what its name says is removed, on both sides: the file is sent
Taken(r, t) ==
    /\ taker[r][t].step = "copying"
    /\ taker' = [taker EXCEPT ![r][t] = Idle]
    /\ LET good == ~Verifies \/ taker[r][t].from = run[r].listed
           waits == run[r].try = t /\ run[r].step = "taking"
       IN /\ run' = IF ~Reaches(r, t) THEN run
                    ELSE [run EXCEPT
                            ![r].input = IF good THEN taker[r][t].from ELSE Nothing,
                            ![r].linked = good /\ ~Copies,
                            ![r].step = IF ~waits THEN @ ELSE IF good THEN "sent" ELSE "sending"]
          \* a good copy of another study gets a link in the folder of this one
          /\ LET c == run[r].listed
                 there == store[taker[r][t].place][c]
                 links == good /\ store[r][c] = Nothing /\ there # Nothing
                          /\ (r \notin late \/ ~StaysRemoved)
             IN /\ store' = IF ~good THEN [store EXCEPT ![taker[r][t].place][c] = Nothing]
                            ELSE IF links THEN [store EXCEPT ![r][c] = there] ELSE store
                /\ wrong' = (wrong \/ (links /\ r \in late))
    /\ late' = IF \/ keeper[r] # Nothing
                  \/ \E q \in 1..Tries : q # t /\ taker[r][q].step = "copying"
               THEN late ELSE late \ {r}
    /\ UNCHANGED <<file, keeper>>

\* the tar stream: a file that changed since its date fails the send
Send(r) ==
    /\ run[r].step = "sending"
    /\ run' = IF file = run[r].listed
              THEN [run EXCEPT ![r].input = file, ![r].linked = FALSE, ![r].step = "keeping"]
              ELSE [run EXCEPT ![r].step = "failed"]
    /\ UNCHANGED <<file, store, taker, keeper, ghosts>>

\* the keeper reads the input, then its copy gets its name. The send waits for it, or not
Read(r) ==
    /\ run[r].step = "keeping" /\ keeper[r] = Nothing
    /\ keeper' = [keeper EXCEPT ![r] = run[r].input]
    /\ UNCHANGED <<file, store, run, taker, ghosts>>

\* a slow keeper reads again what the command changed: the copy holds what it read last
ReadAgain(r) ==
    /\ keeper[r] # Nothing /\ run[r].input \in Held \ {Nothing}
    /\ keeper' = [keeper EXCEPT ![r] = run[r].input]
    /\ UNCHANGED <<file, store, run, taker, ghosts>>

Kept(r) ==
    /\ keeper[r] # Nothing
    /\ keeper' = [keeper EXCEPT ![r] = Nothing]
    /\ LET name == IF NamesByContent THEN keeper[r] ELSE run[r].listed
           adds == name \in Contents /\ (r \notin late \/ ~StaysRemoved)
       IN /\ store' = IF adds THEN [store EXCEPT ![r][name] = keeper[r]] ELSE store
          /\ wrong' = (wrong \/ (adds /\ r \in late))
    /\ late' = IF \E t \in 1..Tries : taker[r][t].step = "copying" THEN late ELSE late \ {r}
    /\ run' = IF run[r].step = "keeping" THEN [run EXCEPT ![r].step = "sent"] ELSE run
    /\ UNCHANGED <<file, taker>>

\* the keeper takes too long, or failed: the run doesn't need it
Impatient(r) ==
    /\ run[r].step = "keeping"
    /\ run' = [run EXCEPT ![r].step = "sent"]
    /\ UNCHANGED <<file, store, taker, keeper, ghosts>>

\* the connection drops: the folder goes, and the send is tried again in a new one
Cut(r) ==
    /\ run[r].step \in {"asked", "taking", "sending", "keeping"}
    /\ run' = [run EXCEPT ![r].step = "cut", ![r].input = Nothing, ![r].linked = FALSE]
    /\ UNCHANGED <<file, store, taker, keeper, ghosts>>

Again(r) ==
    /\ run[r].step = "cut" /\ run[r].try < Tries
    /\ run' = [run EXCEPT ![r].step = "asked", ![r].try = @ + 1]
    /\ UNCHANGED <<file, store, taker, keeper, ghosts>>

-----------------------------------------------------------------------------
\* the command

Start(r) ==
    /\ run[r].step = "sent"
    /\ run' = [run EXCEPT ![r].step = "computing"]
    /\ UNCHANGED <<file, store, taker, keeper, ghosts>>

\* the command writes in its input, in place: a hard link changes the store with it, and the input
\* of each other run that has a link to the same copy
Write(r) ==
    /\ run[r].step = "computing" /\ run[r].input # Changed
    /\ run' = [q \in Runs |->
                IF q = r \/ (run[r].linked /\ run[q].linked /\ run[q].listed = run[r].listed)
                THEN [run[q] EXCEPT !.input = Changed] ELSE run[q]]
    /\ store' = IF ~run[r].linked THEN store
                ELSE [s \in Studies |-> [store[s] EXCEPT ![run[r].listed] =
                        IF @ = Nothing THEN Nothing ELSE Changed]]
    /\ UNCHANGED <<file, taker, keeper, ghosts>>

Next ==
    \/ \E c \in Contents : Edit(c)
    \/ \E s \in Studies : Remove(s) \/ \E c \in Contents : Damage(s, c) \/ Trim(s, c)
    \/ \E r \in Runs :
        \/ Click(r) \/ Hash(r) \/ Send(r) \/ Read(r) \/ ReadAgain(r) \/ Kept(r) \/ Impatient(r)
        \/ Cut(r) \/ Again(r) \/ Start(r) \/ Write(r)
        \/ \E t \in 1..Tries : Open(r, t) \/ Taken(r, t)

Spec == Init /\ [][Next]_vars

-----------------------------------------------------------------------------

\* a run that can start, or that computes, has the input that its user sent, whole. Only its own
\* command changes it
RightInput ==
    \A r \in Runs :
        /\ run[r].step = "sent" => run[r].input = run[r].listed
        /\ run[r].step = "computing" => run[r].input \in {run[r].listed, Changed}

\* a copy says what it is, unless the disk damaged it
StoreSaysWhatItHolds == \A s \in Studies, c \in Contents : store[s][c] \in {Nothing, c, Damaged}

\* the removal of a study's inputs takes no other study's, and a copy that was going on doesn't
\* bring one back
RemovesOneStudy == ~wrong
=============================================================================
