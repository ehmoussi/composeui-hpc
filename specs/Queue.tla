-------------------------------- MODULE Queue --------------------------------
(***************************************************************************)
(* The line of the runs that wait for their cores on one machine, in one   *)
(* app, and "Start next", in src/composeui_hpc/app: `read_states` and      *)
(* `_launch_line` of checks.py, `_launch` of jobs.py, and `move_ahead` and *)
(* `started_next` of records.py. See ROADMAP.md, section 9.                *)
(*                                                                         *)
(* `Big` takes every core of the machine, and each small run takes one. A  *)
(* small run that ends comes back as a new one: small runs never stop      *)
(* coming, as when a study starts one after the other.                     *)
(*                                                                         *)
(* A run that has just been sent tries its cores at once (`Send`, then     *)
(* `Launch`), without the line. A check then tries the waiting runs in     *)
(* turn (`Check`, then `Try`). Once a run waits, those behind it take only *)
(* the cores that were free then (`room`): so small runs can pass `Big`    *)
(* for ever. The cores of the last run that the user started next are kept *)
(* for it while it waits: no run behind it takes one, nor does a run sent  *)
(* since. Before, it only came first: with `KeepsCores` FALSE, small runs  *)
(* still pass it for ever.                                                 *)
(*                                                                         *)
(* A click can come during a check or a launch, which goes on with what it *)
(* read before: a few runs can still pass then, not for ever.              *)
(*                                                                         *)
(* The spec assumes that each run ends, and that the checks go on. The     *)
(* runs of another app don't read the line of this one: with `OtherApp`    *)
(* TRUE, they can take the cores of the run started next, for ever.        *)
(*                                                                         *)
(* The check takes the runs that wait, but for the one started next, in    *)
(* any order: the properties don't depend on it. Left out: the cores that  *)
(* a run may use, and a launch that fails for another reason than its      *)
(* cores, which keeps none; the start of a run and its booking, which      *)
(* Bookings.tla has; and the cancel, the removal and the takeover of a run *)
(* that waits, which then leaves the line; a click on a run that a check   *)
(* has just launched, which only stops keeping the cores of another; and   *)
(* one on a run sent while a check reads the states: this check keeps no   *)
(* core.                                                                   *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Cores,       \* numbers: a booking takes the lowest ones
    Big,
    Small,
    KeepsCores,  \* the cores of the run started next are kept for it
    OtherApp     \* another app books cores on the machine too

NoRun == "none"
Other == "other app"
Runs == Small \cup {Big}

VARIABLES
    phase,   \* each run, as its app's records and its folder say it
    core,    \* the run on each core, `Other`, or NoRun
    chosen,  \* the last run started next, or NoRun
    check,   \* the check that goes on
    stale    \* the records still say that the last run started next waits: a check launched it

vars == <<phase, core, chosen, check, stale>>

\* the check that goes on: `line` are the runs left to try, `next` the run started next as the
\* check read it, until it starts, `waited` whether a run of the line waited, and `room` the cores
\* left to those behind it
Idle == [on |-> FALSE, line |-> {}, next |-> NoRun, waited |-> FALSE, room |-> {}]

\* "new": not sent yet. "launching": it tries its cores, sent just now. "ended": for `Big` only
Phases == {"new", "launching", "waiting", "running", "ended"}

TypeOK ==
    /\ phase \in [Runs -> Phases]
    /\ core \in [Cores -> Runs \cup {Other, NoRun}]
    /\ chosen \in Runs \cup {NoRun}
    /\ check \in [on : BOOLEAN, line : SUBSET Runs, next : Runs \cup {NoRun},
                  waited : BOOLEAN, room : SUBSET Cores]
    /\ stale \in BOOLEAN

Init ==
    /\ phase = [r \in Runs |-> "new"]
    /\ core = [c \in Cores |-> NoRun]
    /\ chosen = NoRun
    /\ check = Idle
    /\ stale = FALSE

Wanted(r) == IF r = Big THEN Cardinality(Cores) ELSE 1
FreeCores == {c \in Cores : core[c] = NoRun}

\* the cores of `usable` that a booking gives to `r`: the lowest
Lowest(r, usable) ==
    {c \in usable : Cardinality({d \in usable : d < c}) < Wanted(r)}

\* `r` starts on the lowest free cores of `usable`
StartOn(r, usable) ==
    /\ phase' = [phase EXCEPT ![r] = "running"]
    /\ core' = [c \in Cores |-> IF c \in Lowest(r, usable) THEN r ELSE core[c]]

\* the run is sent: it waits for a check while the records say that the cores are kept for another
\* one, which can run already, or have ended
Send(r) ==
    LET kept == stale \/ (chosen # NoRun /\ phase[chosen] = "waiting")
    IN  /\ phase[r] = "new"
        /\ phase' = [phase EXCEPT ![r] = IF KeepsCores /\ kept THEN "waiting" ELSE "launching"]
        /\ UNCHANGED <<core, chosen, check, stale>>

Launch(r) ==
    /\ phase[r] = "launching"
    /\ IF Cardinality(FreeCores) >= Wanted(r)
       THEN StartOn(r, FreeCores)
       ELSE phase' = [phase EXCEPT ![r] = "waiting"] /\ UNCHANGED core
    /\ UNCHANGED <<chosen, check, stale>>

StartNext(r) ==
    /\ phase[r] = "waiting" /\ chosen # r
    /\ chosen' = r
    /\ stale' = FALSE
    /\ UNCHANGED <<phase, core, check>>

\* a check reads the states of the runs, records them, then reads the line
Check ==
    LET line == {r \in Runs : phase[r] = "waiting"}
    IN  /\ ~check.on /\ (line # {} \/ stale)
        /\ check' = IF line = {} THEN Idle
                    ELSE [Idle EXCEPT !.on = TRUE, !.line = line,
                                      !.next = IF chosen \in line THEN chosen ELSE NoRun]
        /\ stale' = FALSE
        /\ UNCHANGED <<phase, core, chosen>>

\* the check once it has tried `r`: its last run ends it
Tried(r, next, waited, room) ==
    IF check.line = {r} THEN Idle
    ELSE [on |-> TRUE, line |-> check.line \ {r}, next |-> next, waited |-> waited, room |-> room]

\* the check tries the next run of the line. The cores that a run behind a waiting one may take
\* can have gone to another run since
Try(r) ==
    LET usable == IF check.waited THEN check.room \cap FreeCores ELSE FreeCores
        left == IF KeepsCores /\ r = check.next THEN {} ELSE usable
    IN  /\ check.on /\ r \in check.line
        /\ check.next \in check.line => r = check.next
        /\ IF Cardinality(usable) >= Wanted(r)
           THEN /\ StartOn(r, usable)
                /\ check' = Tried(r, IF r = check.next THEN NoRun ELSE check.next, check.waited,
                                  check.room \ Lowest(r, usable))
                /\ stale' = (stale \/ r = chosen)
           ELSE /\ check' = Tried(r, check.next, TRUE, left)
                /\ UNCHANGED <<phase, core, stale>>
        /\ UNCHANGED chosen

\* a small run comes back as another run, which the user has not started next
End(r) ==
    /\ phase[r] = "running"
    /\ phase' = [phase EXCEPT ![r] = IF r = Big THEN "ended" ELSE "new"]
    /\ core' = [c \in Cores |-> IF core[c] = r THEN NoRun ELSE core[c]]
    /\ chosen' = IF r # Big /\ chosen = r THEN NoRun ELSE chosen
    /\ UNCHANGED <<check, stale>>

OtherBooks(c) ==
    /\ OtherApp /\ core[c] = NoRun
    /\ core' = [core EXCEPT ![c] = Other]
    /\ UNCHANGED <<phase, chosen, check, stale>>

OtherEnds(c) ==
    /\ core[c] = Other
    /\ core' = [core EXCEPT ![c] = NoRun]
    /\ UNCHANGED <<phase, chosen, check, stale>>

Next ==
    \/ \E r \in Runs : Send(r) \/ Launch(r) \/ StartNext(r) \/ Try(r) \/ End(r)
    \/ Check
    \/ \E c \in Cores : OtherBooks(c) \/ OtherEnds(c)

\* what comes in the end: the checks, the launches, and the ends of the runs. No run has to be
\* sent, nor started next
Fairness ==
    /\ WF_vars(Check)
    /\ WF_vars(\E r \in Runs : Try(r))
    /\ \A r \in Runs : WF_vars(Launch(r)) /\ WF_vars(End(r))
    /\ \A c \in Cores : WF_vars(OtherEnds(c))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* a run holds its cores as long as it computes, and only then
RunningHasItsCores ==
    \A r \in Runs :
        Cardinality({c \in Cores : core[c] = r}) = IF phase[r] = "running" THEN Wanted(r) ELSE 0

Started(r) == phase[r] \in {"running", "ended"}

\* the last run started next starts in the end, whatever the runs that come after it
StartedNextStarts == <>[](chosen = Big) => <>Started(Big)

\* without a click, `Big` starts at least once no small run is left
StartsOnceAlone ==
    <>[](phase[Big] = "waiting" /\ \A r \in Small : phase[r] = "new") => <>Started(Big)

\* a check starts no run behind the one started next while this one waits
NoRunPasses ==
    [][\A r \in Runs :
        r \in check.line /\ phase[r] = "waiting" /\ phase'[r] = "running" /\ check.next # r
            => check.next = NoRun \/ phase[check.next] # "waiting"]_vars
=============================================================================
