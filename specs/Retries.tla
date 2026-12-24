------------------------------- MODULE Retries -------------------------------
(***************************************************************************)
(* The attempts of one run, which two computers can each make: two never   *)
(* compute at once. Records.tla has the steps, and checks the other        *)
(* properties with one attempt.                                            *)
(*                                                                         *)
(* A second attempt multiplies the states. So the steps that change        *)
(* neither what computes nor what a computer can try again are left out:   *)
(* the retrieval, the abandon, and the run that completes, which has no    *)
(* Retry.                                                                  *)
(* The user's cancel of a send is left out too: it ends the send as a      *)
(* failure does. A takeover is one step, and a removal knows how the run   *)
(* ended: Records.tla cuts the first, and has the other.                   *)
(***************************************************************************)
EXTENDS Records

TakeOverAtOnce(c, a) ==
    /\ run[a] \notin Gone /\ (holder[a].name # c \/ ~Followed(c, a))
    /\ holder' = [holder EXCEPT ![a].name = c, ![a].taken = TRUE]
    /\ Write(c, a, Observed([record[c][a] EXCEPT !.transfer = "sent"], Says(run[a])))
    /\ UNCHANGED <<run, job, taking, lost>>

NextOfRetries ==
    \/ Start
    \/ \E a \in Attempts : End(a, "failed")
    \/ \E c \in Computers, a \in Attempts :
        \/ MakeFolder(c, a) \/ MarkSent(c, a) \/ Answer(c, a)
        \/ Starts(c, a) \/ Stop(c, a) \/ Open(c, a)
        \/ \E reached \in BOOLEAN :
            SendFails(c, a, reached) \/ CleanUp(c, a, reached) \/ SendAgain(c, a, reached)
        \/ \E started \in BOOLEAN, e \in {"waiting", "on"} : Launch(c, a, started, e)
        \/ Check(c, a) \/ CheckLaunches(c, a)
        \/ TakeOverAtOnce(c, a) \/ Cancel(c, a) \/ Remove(c, a, TRUE) \/ Retry(c, a)

SpecOfRetries == Init /\ [][NextOfRetries]_vars
=============================================================================
