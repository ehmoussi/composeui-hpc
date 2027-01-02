----------------------------- MODULE AttemptLog -----------------------------
(* The log of a run tried again, as the app reads it: `RunLog` and `RunProgress` show one attempt,
   the last one or the one that the user chooses in their list or with "Log...".
   The other actors are the job of the retry, which records the attempt before it sends it, and
   another computer, which can make the same attempt first: the retry is then forgotten here.

   The stream of a log ends for good when the run folder isn't on the machine. So a log read too
   early says that it is gone, while the attempt goes on.

   Attempt 1 has ended, and its folder stays. Attempt 2 is the retry. Left out: a dropped
   connection, the removal of a folder after its retrieval, a takeover, a third attempt, a
   stream that fails, and another run selected. An attempt abandoned before a check saw it is left out too: no view reads
   its log until it is followed again, when the record says "sent". *)
EXTENDS Naturals

CONSTANTS
    FollowsNew,     \* the views go to a later attempt as it comes
    FollowsBack,    \* they come back to the attempt before, once the later one is forgotten
    KeepsChoice,    \* another change of the records leaves the attempt that the user chose
    WaitsForSent,   \* the log of an attempt is read only once the record says that it is sent
    ReadsAgain      \* after Open, which stops the stream, the same log is read again

VARIABLES
    record,     \* attempt 2 in the records
    folder,     \* who made its folder on the machine
    changed,    \* the records changed since the views last showed them
    last,       \* the last attempt that the views list
    readable,   \* the views show that the log of this attempt can be read
    chosen,     \* what the user chose since the last attempt came; 0 for nothing
    logOf,      \* the attempt whose log shows
    stream      \* the stream of this log

vars == <<record, folder, changed, last, readable, chosen, logOf, stream>>

TypeOK ==
    /\ record \in {"none", "sending", "sent", "failed", "forgotten"}
    /\ folder \in {"none", "ours", "theirs"}
    /\ changed \in BOOLEAN
    /\ last \in 1..2
    /\ readable \in BOOLEAN
    /\ chosen \in 0..2
    /\ logOf \in 1..2
    /\ stream \in {"waiting", "reading", "shown", "gone", "stopped"}

Init ==
    /\ record = "none"
    /\ folder = "none"
    /\ changed = FALSE
    /\ last = 1
    /\ readable = TRUE
    /\ chosen = 0
    /\ logOf = 1
    /\ stream = "shown"

views == <<last, readable, chosen, logOf, stream>>

\* ---- the job of the retry, and the other computer

Record ==
    /\ record = "none"
    /\ record' = "sending"
    /\ changed' = TRUE
    /\ UNCHANGED <<folder, views>>

MakeFolder ==
    /\ record = "sending"
    /\ folder = "none"
    /\ folder' = "ours"
    /\ UNCHANGED <<record, changed, views>>

OtherMakesFolder ==
    /\ record \in {"none", "sending"}
    /\ folder = "none"
    /\ folder' = "theirs"
    /\ UNCHANGED <<record, changed, views>>

Sent ==
    /\ record = "sending"
    /\ folder = "ours"
    /\ record' = "sent"
    /\ changed' = TRUE
    /\ UNCHANGED <<folder, views>>

\* the send fails, and its folder is removed
SendFails ==
    /\ record = "sending"
    /\ folder # "theirs"
    /\ record' = "failed"
    /\ folder' = "none"
    /\ changed' = TRUE
    /\ UNCHANGED views

Forget ==
    /\ record = "sending"
    /\ folder = "theirs"
    /\ record' = "forgotten"
    /\ changed' = TRUE
    /\ UNCHANGED <<folder, views>>

\* ---- the views, on the main thread: they show the records as they are now

\* the stream once the views show attempt `n`: one that they show already goes on
StreamOf(n, canRead) ==
    IF /\ n = logOf
       /\ ~(stream = "waiting" /\ canRead)
       /\ ~(stream = "stopped" /\ ReadsAgain)
    THEN stream
    ELSE IF canRead \/ ~WaitsForSent THEN "reading" ELSE "waiting"

Show ==
    LET new == IF record \in {"sending", "sent", "failed"} THEN 2 ELSE 1
        canRead == record = "sent"
        shown == IF new > last /\ FollowsNew THEN new
                 ELSE IF new < logOf /\ FollowsBack THEN new
                 ELSE IF KeepsChoice THEN logOf ELSE new
    IN  /\ changed
        /\ changed' = FALSE
        /\ last' = new
        /\ readable' = (new = 1 \/ canRead)
        /\ chosen' = IF new > last \/ new < chosen THEN 0 ELSE chosen
        /\ logOf' = shown
        /\ stream' = StreamOf(shown, shown = 1 \/ canRead)
        /\ UNCHANGED <<record, folder>>

\* the user chooses an attempt in the list, or clicks its "Log..."
Choose(n) ==
    /\ n <= last
    /\ chosen' = n
    /\ logOf' = n
    /\ stream' = StreamOf(n, n < last \/ readable)
    /\ UNCHANGED <<record, folder, changed, last, readable>>

\* the same study opened again: the app shows its records once it is open
Open ==
    /\ stream' = "stopped"
    /\ changed' = TRUE
    /\ UNCHANGED <<record, folder, last, readable, chosen, logOf>>

\* ---- the stream: it reads the folder, or ends without it

Read ==
    /\ stream = "reading"
    /\ stream' = IF logOf = 1 \/ folder # "none" THEN "shown" ELSE "gone"
    /\ UNCHANGED <<record, folder, changed, last, readable, chosen, logOf>>

Next ==
    \/ Record \/ MakeFolder \/ OtherMakesFolder \/ Sent \/ SendFails \/ Forget
    \/ Show \/ Open \/ Read
    \/ \E n \in 1..2 : Choose(n)

Spec == Init /\ [][Next]_vars

\* once the views show the records as they are, the attempt that shows is the user's choice, or the
\* last one
ShowsTheChoice == ~changed => logOf = IF chosen = 0 THEN last ELSE chosen

\* and its log is read if it was sent
ReadsIt ==
    ~changed /\ (logOf < last \/ readable) => stream \in {"reading", "shown"}

\* no view says that the log is gone: each attempt whose folder isn't there was never sent
NeverGone == stream # "gone"
=============================================================================
