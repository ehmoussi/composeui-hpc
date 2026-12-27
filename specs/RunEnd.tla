------------------------------- MODULE RunEnd -------------------------------
(***************************************************************************)
(* The end of one run on a plain machine, and the state that the app shows *)
(* for it, in src/composeui_hpc/runner: run.sh in runfolder.py, watch.py   *)
(* (watch_remote.py), and `cancel` and `states` in providers/plain.py. See *)
(* ROADMAP.md, sections 9 and 13.                                          *)
(*                                                                         *)
(* The command can end by itself, at its time limit, or by a cancel, and   *)
(* these can cross. watch.py, which run.sh starts, runs the command. While *)
(* it goes on, it alone sends TERM, for the first of the two that comes:   *)
(* this one decides how the run ended. 30 s after the limit, it sends      *)
(* KILL, whoever sent TERM. A cancel sends TERM to run.sh, which passes it *)
(* on to watch.py, then KILL to the whole run after its grace. The files   *)
(* that watch.py, run.sh and the cancel write say how the run ended, and a *)
(* check reads them one after the other, at any moment.                    *)
(*                                                                         *)
(* The spec starts once `pid` is written: RunFolder.tla has what comes     *)
(* before. The setup lines and the copies of earlier runs are one step,    *)
(* `starts`, which can fail.                                               *)
(*                                                                         *)
(* A solver saves its results on TERM, and a second one breaks the save    *)
(* (`OneTerm`). With `OneTerm` FALSE, each cancel and the limit send one.  *)
(*                                                                         *)
(* run.sh and watch.py can be killed, each alone or with the command, at   *)
(* any step. Without run.sh, watch.py goes on, and the cancels signal it.  *)
(* One killed with the TERM in its hands leaves the command without it:    *)
(* the cancel sends it again (`Again`, `Tell`). Without both, a cancel     *)
(* signals the command itself. Without watch.py, run.sh ends the command,  *)
(* and how it would have ended is lost (`Lost`).                           *)
(*                                                                         *)
(* Who sends TERM writes `term_sending` just before, and `term_sent` just  *)
(* after. `term_sent` says that the command got its TERM: nobody sends     *)
(* another. `term_sending` alone leaves a doubt: run.sh and the cancels    *)
(* then give a grace first (`LeftTells`, `Doubt`), so that a command that  *)
(* got its TERM saves its results. So does an earlier cancel, for a cancel *)
(* only: it can be an older app's (`OlderTells`), which writes neither. A  *)
(* lock lets one cancel at a time send TERM and write the files. The spec  *)
(* takes `term_sending` and the TERM after it as one moment, to count a    *)
(* grace.                                                                  *)
(*                                                                         *)
(* A cancel's grace starts once it sees `term_sent` (`See`), whoever sent  *)
(* TERM. watch.py removes both files once the command has ended: the       *)
(* processes that the command left got none.                               *)
(*                                                                         *)
(* A cancel can be stopped between two of its steps (`Cut`), as when the   *)
(* machine closes its session. The user then cancels again.                *)
(*                                                                         *)
(* The spec assumes a `cancel_grace` of 30 s at least, its default: a      *)
(* shorter one cuts the save that the time limit started. It takes as one  *)
(* step the trap of run.sh, which passes a signal on.                      *)
(*                                                                         *)
(* Left out: the memory cap; the processes that the command leaves, which  *)
(* Bookings.tla has; a disk that refuses a file; the folder of an older    *)
(* version, whose watch.py does not write `term_sent`; an older app's      *)
(* cancel that is not the first, or that comes while watch.py lives or     *)
(* after a TERM: it sends TERM without a look at the files; and a TERM     *)
(* that the machine sends to run.sh as it shuts down, which run.sh takes   *)
(* for a cancel.                                                           *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Cancels,  \* the cancels of the run, by two clicks, two apps or two computers
    OneTerm   \* the command gets the first TERM only

NoCode == "none"
\* "zero": the command succeeded. "error": it failed. "stopped": 143 or 137. "limit": 124, which
\* watch.py writes when the limit ended the command, and which a command can give itself
Codes == {"zero", "error", "limit", "stopped"}

VARIABLES
    script,   \* run.sh
    watch,    \* watch.py
    command,  \* "none", "computes", "saves" once it got TERM, or "ended"
    code,     \* the exit code of the command, once it has ended
    mark,     \* `chpc_cancel`: run.sh has got a cancel
    queued,   \* a TERM waits for watch.py to take it
    by,       \* `ended_by`: "none", "limit" or "cancel"
    timer,    \* "counts", "told" once the limit is reached, "over" 30 s later
    cancel,   \* the step of each cancel
    \* the files
    asked,    \* `cancel_requested`
    sending,  \* `term_sending`: the command may have got a TERM
    termed,   \* `term_sent`: it got one
    canceled,
    limited,  \* `time_limit_reached`
    written,  \* `command_ended`, or NoCode
    exited,   \* `exit_code`, or NoCode
    check,    \* a check of the run: its step, and what it has read
    shown,    \* the state that the last check gave
    maker,    \* the cancel that made `cancel_requested`, or "none"
    waited,   \* the cancels in doubt whose grace started after the last write of `sending`
    terms,    \* how many TERMs the command got: for the properties only
    since     \* who gave a whole grace since the last TERM: the same

files == <<asked, sending, termed, canceled, limited, written, exited>>
run == <<script, watch, command, code, mark, queued, by, timer, terms>>
ghosts == <<maker, waited, since>>
checks == <<check, shown>>
vars == <<run, ghosts, cancel, files, checks>>

\* "starts": the setup lines and the copies. "forks": it has read `cancel_requested`. "forked":
\* watch.py goes on, and run.sh doesn't have its pid yet. "waits": for watch.py.
\* "reaped": it writes in its place. "marked": it has written `canceled`, or not. "left":
\* `command_ended` is written, and run.sh ends what goes on. "tells": it has written `term_sending`.
\* "notes": it has sent TERM. "kills": it has written `term_sent`
Scripts == {"starts", "forks", "forked", "waits", "reaped", "marked", "left", "tells", "notes",
            "kills", "ended", "killed"}

\* "starts": a TERM ends it. "reads": from here on, a TERM waits. "runs": the command. "cancels" and
\* "limits": it has decided to send TERM. "notes": it has sent it. "reaped": it has the exit code.
\* "marked": it has written `canceled` or `time_limit_reached`, or none
Watching == {"starts", "reads", "runs", "cancels", "limits", "notes", "reaped", "marked"}

\* "found": it found the run alive. "asked": it has written `cancel_requested`. "tells": it has
\* the lock, and has written `term_sending`. "notes": it has sent TERM to the command. "waits": it
\* has let the lock go, or it waits for TERM to be sent. "graces": it has seen
\* `term_sent`, and its grace counts from there. "older": it is an older app's.
\* "killed": it has sent KILL.
\* "marked": it has written `canceled` in run.sh's place. "cut": it was stopped on the way
CancelSteps == {"none", "found", "asked", "tells", "notes", "waits", "graces", "older", "killed",
                "marked", "done", "cut"}

Ends == {"completed", "failed", "timeout", "canceled", "machine_stopped"}

TypeOK ==
    /\ script \in Scripts
    /\ watch \in Watching \cup {"none", "done", "killed"}
    /\ command \in {"none", "computes", "saves", "ended"}
    /\ {code, written, exited} \subseteq Codes \cup {NoCode}
    /\ {mark, queued, asked, sending, termed, canceled, limited} \subseteq BOOLEAN
    /\ by \in {"none", "limit", "cancel"}
    /\ timer \in {"counts", "told", "over"}
    /\ cancel \in [Cancels -> CancelSteps]
    /\ check \in [step : {"alive", "code", "marks"}, alive : BOOLEAN, code : Codes \cup {NoCode}]
    /\ shown \in Ends \cup {"running"}
    /\ maker \in Cancels \cup {"none"}
    /\ waited \subseteq Cancels /\ since \subseteq Cancels \cup {"run.sh"}
    /\ terms \in 0..5

NoCheck == [step |-> "alive", alive |-> TRUE, code |-> NoCode]

Init ==
    /\ script = "starts" /\ watch = "none" /\ command = "none" /\ code = NoCode
    /\ mark = FALSE /\ queued = FALSE /\ by = "none" /\ timer = "counts"
    /\ cancel = [c \in Cancels |-> "none"]
    /\ asked = FALSE /\ sending = FALSE /\ termed = FALSE /\ canceled = FALSE /\ limited = FALSE
    /\ written = NoCode /\ exited = NoCode
    /\ check = NoCheck /\ shown = "running"
    /\ terms = 0 /\ maker = "none" /\ waited = {} /\ since = {}

ScriptGone == script \in {"ended", "killed"}
Watches == watch \in Watching
Computes == command \in {"computes", "saves"}
\* `chpc_alive`: run.sh, or what it started once it was killed
Alive == ~ScriptGone \/ Watches \/ Computes

\* a TERM to the command, or to none
Term == IF Computes THEN command' = "saves" /\ terms' = terms + 1
                    ELSE UNCHANGED <<command, terms>>

\* once the command has ended, nothing depends on its TERMs any more, nor on who sends them and
\* when: forgetting them keeps the states few
Forget ==
    /\ queued' = FALSE /\ timer' = "over" /\ terms' = 0
    /\ maker' = "none" /\ waited' = {} /\ since' = {}

\* a TERM to watch.py: it ends a watch.py that has just started, and waits for a later one
TermWatch ==
    /\ watch' = IF watch = "starts" THEN "killed" ELSE watch
    /\ queued' = (queued \/ (Watches /\ watch # "starts" /\ command # "ended"))

-----------------------------------------------------------------------------
\* run.sh

UnchangedByScript ==
    UNCHANGED <<command, by, timer, terms, ghosts, cancel, asked, sending, termed, limited, checks>>

\* a setup line or a copy fails: the command never starts
StartFails ==
    /\ script = "starts"
    /\ script' = "reaped" /\ code' = "error"
    /\ UNCHANGED <<watch, mark, queued, canceled, written, exited>>
    /\ UnchangedByScript

\* the last read of `cancel_requested` before watch.py
ReadCancel ==
    /\ script = "starts"
    /\ IF mark \/ asked
       THEN script' = "reaped" /\ code' = "stopped" /\ mark' = TRUE
       ELSE script' = "forks" /\ UNCHANGED <<code, mark>>
    /\ UNCHANGED <<watch, queued, canceled, written, exited>>
    /\ UnchangedByScript

Fork ==
    /\ script = "forks"
    /\ script' = "forked" /\ watch' = "starts"
    /\ UNCHANGED <<code, mark, queued, canceled, written, exited>>
    /\ UnchangedByScript

\* a cancel that came before watch.py had a pid: run.sh passes it on now
SendEarlier ==
    /\ script = "forked"
    /\ script' = "waits"
    /\ IF mark THEN TermWatch ELSE UNCHANGED <<watch, queued>>
    /\ UNCHANGED <<code, mark, canceled, written, exited>>
    /\ UnchangedByScript

Reap ==
    /\ script = "waits" /\ ~Watches
    /\ script' = IF written # NoCode THEN "left" ELSE "reaped"
    /\ UNCHANGED <<watch, code, mark, queued, canceled, written, exited>>
    /\ UnchangedByScript

\* `chpc_finish`, when watch.py never started, or was killed
WriteCanceled ==
    /\ script = "reaped"
    /\ script' = "marked" /\ canceled' = (canceled \/ mark)
    /\ UNCHANGED <<watch, code, mark, queued, written, exited>>
    /\ UnchangedByScript

WriteEnded ==
    /\ script = "marked"
    /\ script' = "left" /\ written' = IF watch = "none" THEN code ELSE "stopped"
    /\ UNCHANGED <<watch, code, mark, queued, canceled, exited>>
    /\ UnchangedByScript

\* `chpc_end_left`: a command whose watch.py was killed goes on until here
UnchangedByEnd ==
    UNCHANGED <<watch, mark, queued, by, timer, maker, cancel, asked, canceled, limited, written,
                exited, checks>>

\* `term_sending` is there when watch.py was killed around its TERM: this one comes after a grace
LeftTells ==
    /\ script = "left" /\ Computes /\ ~termed
    /\ script' = "tells" /\ sending' = TRUE /\ waited' = {}
    /\ since' = since \cup (IF sending THEN {"run.sh"} ELSE {})
    /\ UNCHANGED <<command, code, terms, termed>>
    /\ UnchangedByEnd

LeftSends ==
    /\ script = "tells"
    /\ script' = "notes" /\ Term /\ since' = {}
    /\ UNCHANGED <<code, sending, termed, waited>>
    /\ UnchangedByEnd

LeftNotes ==
    /\ script = "notes"
    /\ script' = "kills" /\ termed' = TRUE
    /\ UNCHANGED <<command, code, terms, sending, waited, since>>
    /\ UnchangedByEnd

\* a grace after TERM, KILL
LeftKills ==
    /\ script = "kills" \/ (script = "left" /\ termed)
    /\ Computes
    /\ command' = "ended" /\ code' = "stopped" /\ Forget
    /\ UNCHANGED <<script, watch, mark, by, cancel, files, checks>>

WriteExitCode ==
    /\ script \in {"left", "kills"} /\ ~Computes
    /\ script' = "ended" /\ exited' = written
    /\ UNCHANGED <<watch, code, mark, queued, canceled, written>>
    /\ UnchangedByScript

-----------------------------------------------------------------------------
\* watch.py

UnchangedByWatch == UNCHANGED <<script, mark, maker, cancel, asked, exited, checks>>

\* `pthread_sigmask`
WatchStarts ==
    /\ watch = "starts"
    /\ watch' = "reads"
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited, written, termed,
                   sending, waited, since>>
    /\ UnchangedByWatch

\* it starts the command, unless a cancel came before
WatchReads ==
    /\ watch = "reads"
    /\ IF asked
       THEN watch' = "reaped" /\ by' = "cancel" /\ code' = "stopped" /\ UNCHANGED command
       ELSE watch' = "runs" /\ command' = "computes" /\ UNCHANGED <<by, code>>
    /\ UNCHANGED <<queued, timer, terms, canceled, limited, written, termed, sending, waited,
                   since>>
    /\ UnchangedByWatch

\* `sigtimedwait`, then `waitpid`, which finds the command alive
TakeTerm ==
    /\ watch = "runs" /\ queued /\ Computes
    /\ queued' = FALSE
    /\ watch' = IF by = "none" \/ ~OneTerm THEN "cancels" ELSE "runs"
    /\ UNCHANGED <<command, code, by, timer, terms, canceled, limited, written, termed, sending,
                   waited, since>>
    /\ UnchangedByWatch

ReachLimit ==
    /\ watch = "runs" /\ Computes /\ timer = "counts"
    /\ timer' = "told"
    /\ watch' = IF by = "none" \/ ~OneTerm THEN "limits" ELSE "runs"
    /\ UNCHANGED <<command, code, queued, by, terms, canceled, limited, written, termed, sending,
                   waited, since>>
    /\ UnchangedByWatch

\* it writes `term_sending`
Intend ==
    /\ watch \in {"cancels", "limits"} /\ ~sending
    /\ sending' = TRUE /\ waited' = {} /\ UNCHANGED since
    /\ UNCHANGED <<watch, command, code, queued, by, timer, terms, canceled, limited, written,
                   termed>>
    /\ UnchangedByWatch

\* the command can have ended by itself since `waitpid`
SendTerm ==
    /\ watch \in {"cancels", "limits"} /\ sending
    /\ watch' = "notes"
    /\ by' = IF by # "none" THEN by ELSE IF watch = "cancels" THEN "cancel" ELSE "limit"
    /\ Term
    /\ UNCHANGED <<code, queued, timer, canceled, limited, written, termed, sending, waited,
                   since>>
    /\ UnchangedByWatch

NoteTerm ==
    /\ watch = "notes"
    /\ watch' = "runs" /\ termed' = TRUE
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited, written, sending,
                   waited, since>>
    /\ UnchangedByWatch

\* 30 s after the limit, KILL, whoever sent TERM
LimitKills ==
    /\ watch = "runs" /\ Computes /\ timer = "told"
    /\ command' = "ended" /\ code' = "stopped" /\ Forget
    /\ UNCHANGED <<script, watch, mark, by, cancel, files, checks>>

WatchReaps ==
    /\ watch = "runs" /\ command = "ended"
    /\ watch' = "reaped"
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited, written, termed,
                   sending, waited, since>>
    /\ UnchangedByWatch

WatchMarks ==
    /\ watch = "reaped"
    /\ watch' = "marked"
    /\ canceled' = (canceled \/ by = "cancel") /\ limited' = (by = "limit")
    /\ termed' = FALSE /\ sending' = FALSE /\ waited' = {}
    /\ UNCHANGED <<command, code, queued, by, timer, terms, written, since>>
    /\ UnchangedByWatch

WatchWrites ==
    /\ watch = "marked"
    /\ watch' = "done" /\ written' = IF by = "limit" THEN "limit" ELSE code
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited, termed, sending,
                   waited, since>>
    /\ UnchangedByWatch

-----------------------------------------------------------------------------
\* the command and the machine

\* by itself, or once it has saved: it can still succeed then
CommandEnds ==
    /\ Computes
    /\ command' = "ended"
    /\ code' \in {"zero", "error", "limit"} \cup (IF command = "saves" THEN {"stopped"} ELSE {})
    /\ Forget
    /\ UNCHANGED <<script, watch, mark, by, cancel, files, checks>>

RunShKilled ==
    /\ ~ScriptGone
    /\ script' = "killed"
    /\ UNCHANGED <<watch, command, code, mark, queued, by, timer, terms, ghosts, cancel, files,
                   checks>>

WatchKilled ==
    /\ Watches
    /\ watch' = "killed"
    /\ UNCHANGED <<script, command, code, mark, queued, by, timer, terms, ghosts, cancel,
                   files, checks>>

\* what a KILL of the whole run leaves
AllKilled ==
    /\ script' = IF ScriptGone THEN script ELSE "killed"
    /\ watch' = IF Watches THEN "killed" ELSE watch
    /\ command' = IF Computes THEN "ended" ELSE command
    /\ code' = IF Computes THEN "stopped" ELSE code
    /\ IF Computes THEN Forget ELSE UNCHANGED <<queued, timer, terms, ghosts>>
    /\ UNCHANGED <<mark, by>>

MachineStops ==
    /\ Alive
    /\ AllKilled
    /\ UNCHANGED <<cancel, files, checks>>

-----------------------------------------------------------------------------
\* the cancel

Step(c, from, to) == cancel[c] = from /\ cancel' = [cancel EXCEPT ![c] = to]

\* a run that has ended is left as it is
Look(c) ==
    /\ Step(c, "none", IF exited = NoCode /\ Alive THEN "found" ELSE "done")
    /\ UNCHANGED <<run, ghosts, files, checks>>

Ask(c) ==
    /\ Step(c, "found", "asked")
    /\ asked' = TRUE /\ maker' = IF asked \/ command = "ended" THEN maker ELSE c
    /\ UNCHANGED <<run, waited, since, sending, termed, canceled, limited, written, exited,
                   checks>>

\* to run.sh, whose trap (`chpc_on_signal`) passes it on. Once run.sh was killed, to watch.py. Once
\* both were, `Tell` has the rest
Signal(c) ==
    /\ Step(c, "asked", "waits")
    /\ IF ~ScriptGone
       THEN /\ mark' = (mark \/ script \in {"starts", "forks", "forked", "waits"} \/ watch = "none")
            /\ IF script = "waits" THEN TermWatch ELSE UNCHANGED <<watch, queued>>
       ELSE /\ UNCHANGED mark
            /\ IF Watches THEN TermWatch ELSE UNCHANGED <<watch, queued>>
    /\ UNCHANGED <<script, command, code, by, timer, terms, ghosts, files, checks>>

\* the first cancel is an older app's: it sends TERM to what is left at once, without a file, then
\* KILL. It is taken as one moment with its `cancel_requested`
OlderTells(c) ==
    /\ ScriptGone /\ ~Watches /\ Computes /\ maker = c /\ waited = {}
    /\ ~sending /\ ~termed
    /\ Step(c, "asked", "older")
    /\ Term /\ since' = {}
    /\ UNCHANGED <<script, watch, code, mark, queued, by, timer, maker, waited, files, checks>>

\* run.sh was killed before it passed TERM on to watch.py: it is sent again
Again(c) ==
    /\ cancel[c] = "waits" /\ ScriptGone
    /\ watch = "runs" /\ Computes /\ by = "none" /\ ~queued
    /\ queued' = TRUE
    /\ UNCHANGED <<script, watch, command, code, mark, by, timer, terms, ghosts, cancel, files,
                   checks>>

\* only the command goes on, and no file says that it got its TERM
Untold == ScriptGone /\ ~Watches /\ Computes /\ (~termed \/ ~OneTerm)

\* it may have got one: from the maker of `term_sending`, or from an earlier cancel, which can be an
\* older app's. In both cases, a grace comes first
Doubtful(c) == OneTerm /\ (sending \/ maker # c)

Doubt(c) ==
    /\ cancel[c] = "waits" /\ Untold /\ Doubtful(c) /\ c \notin waited
    /\ "tells" \notin {cancel[o] : o \in Cancels}
    /\ waited' = waited \cup {c} /\ since' = since \cup {c}
    /\ UNCHANGED <<run, maker, cancel, files, checks>>

\* under the lock, it writes `term_sending`, unless another wrote it since its grace started. The
\* lock makes this look and this write one step: a test of the code holds it
Tell(c) ==
    /\ Untold /\ (~Doubtful(c) \/ c \in waited)
    /\ \A o \in Cancels : cancel[o] \notin {"tells", "notes"}
    /\ Step(c, "waits", "tells")
    /\ sending' = TRUE /\ waited' = {}
    /\ UNCHANGED <<run, maker, since, asked, termed, canceled, limited, written, exited, checks>>

\* to all that is left: nothing, when the command has just ended
Send(c) ==
    /\ Step(c, "tells", IF Computes THEN "notes" ELSE "waits")
    /\ Term /\ since' = {}
    /\ UNCHANGED <<script, watch, code, mark, queued, by, timer, maker, waited, files, checks>>

\* it writes `term_sent`, and lets the lock go
Note(c) ==
    /\ Step(c, "notes", "waits")
    /\ termed' = TRUE
    /\ UNCHANGED <<run, ghosts, asked, sending, canceled, limited, written, exited, checks>>

\* its grace starts
See(c) ==
    /\ Step(c, "waits", "graces") /\ termed
    /\ UNCHANGED <<run, ghosts, files, checks>>

\* after the grace: run.sh and watch.py have passed TERM on since long, and a command that saves
\* since the limit has had its KILL. Without `term_sent`, the command has ended: while it computes,
\* the one that has to send its TERM does it first
Kill(c) ==
    /\ cancel[c] \in {"graces", "older"} \/ (cancel[c] = "waits" /\ ~termed /\ ~Computes)
    /\ cancel' = [cancel EXCEPT ![c] = "killed"]
    /\ script \notin {"forks", "forked"}
    /\ watch \notin {"starts", "reads", "cancels", "limits", "notes"}
    /\ ~(watch = "runs" /\ Computes /\ (queued \/ by = "limit"))
    /\ AllKilled
    /\ UNCHANGED <<files, checks>>

\* in run.sh's place: `canceled` only when no `command_ended` says how the command ended
WriteInstead(c) ==
    /\ Step(c, "killed", IF exited # NoCode THEN "done" ELSE "marked")
    /\ canceled' = (canceled \/ (exited = NoCode /\ written = NoCode))
    /\ UNCHANGED <<run, ghosts, asked, sending, termed, limited, written, exited, checks>>

WriteCode(c) ==
    /\ Step(c, "marked", "done")
    /\ exited' = IF written # NoCode THEN written ELSE "stopped"
    /\ UNCHANGED <<run, ghosts, asked, sending, termed, canceled, limited, written, checks>>

\* it is stopped on the way: the user can cancel again
Cut(c) ==
    /\ cancel[c] \notin {"none", "done", "cut"}
    /\ cancel' = [cancel EXCEPT ![c] = "cut"]
    /\ UNCHANGED <<script, watch, command, code, mark, queued, by, timer, terms, ghosts, files,
                   checks>>

-----------------------------------------------------------------------------
\* a check of the run, `_STATES`

ReadAlive ==
    /\ check.step = "alive"
    /\ check' = [step |-> "code", alive |-> Alive, code |-> NoCode]
    /\ UNCHANGED <<shown, run, ghosts, cancel, files>>

ReadCode ==
    /\ check.step = "code"
    /\ check' = [check EXCEPT !.step = "marks",
                              !.code = IF exited # NoCode \/ check.alive THEN exited ELSE written]
    /\ UNCHANGED <<shown, run, ghosts, cancel, files>>

\* `folder_state` and `_ended` of providers/shared.py
ReadMarks ==
    /\ check.step = "marks"
    /\ shown' = CASE check.code = "zero" -> "completed"
                  [] check.code # NoCode /\ canceled -> "canceled"
                  [] check.code = "limit" /\ limited -> "timeout"
                  [] check.code # NoCode -> "failed"
                  [] check.alive -> "running"
                  [] asked -> "canceled"
                  [] OTHER -> "machine_stopped"
    /\ check' = NoCheck
    /\ UNCHANGED <<run, ghosts, cancel, files>>

-----------------------------------------------------------------------------

Next ==
    \/ StartFails \/ ReadCancel \/ Fork \/ SendEarlier \/ Reap
    \/ WriteCanceled \/ WriteEnded
    \/ LeftTells \/ LeftSends \/ LeftNotes \/ LeftKills \/ WriteExitCode
    \/ WatchStarts \/ WatchReads \/ TakeTerm \/ ReachLimit \/ Intend \/ SendTerm \/ NoteTerm
    \/ LimitKills
    \/ WatchReaps \/ WatchMarks \/ WatchWrites
    \/ CommandEnds \/ RunShKilled \/ WatchKilled \/ MachineStops
    \/ \E c \in Cancels :
        Look(c) \/ Ask(c) \/ Signal(c) \/ OlderTells(c) \/ Again(c) \/ Doubt(c) \/ Tell(c)
        \/ Send(c) \/ Note(c) \/ See(c) \/ Kill(c)
        \/ WriteInstead(c) \/ WriteCode(c) \/ Cut(c)
    \/ ReadAlive \/ ReadCode \/ ReadMarks

\* what the spec assumes to go on: run.sh, watch.py and the steps of a cancel. A command can
\* compute for ever
Fairness ==
    /\ WF_vars(ReadCancel) /\ WF_vars(Fork) /\ WF_vars(SendEarlier) /\ WF_vars(Reap)
    /\ WF_vars(WriteCanceled) /\ WF_vars(WriteEnded) /\ WF_vars(WriteExitCode)
    /\ WF_vars(LeftTells) /\ WF_vars(LeftSends) /\ WF_vars(LeftNotes) /\ WF_vars(LeftKills)
    /\ WF_vars(Intend)
    /\ WF_vars(WatchStarts) /\ WF_vars(WatchReads) /\ WF_vars(TakeTerm) /\ WF_vars(SendTerm)
    /\ WF_vars(NoteTerm)
    /\ WF_vars(LimitKills) /\ WF_vars(WatchReaps) /\ WF_vars(WatchMarks) /\ WF_vars(WatchWrites)
    /\ \A c \in Cancels :
        /\ WF_vars(Ask(c)) /\ WF_vars(Signal(c)) /\ WF_vars(Again(c))
        /\ SF_vars(Doubt(c)) /\ SF_vars(Tell(c)) /\ WF_vars(Send(c)) /\ WF_vars(Note(c))
        /\ WF_vars(See(c)) /\ WF_vars(Kill(c))
        /\ WF_vars(WriteInstead(c)) /\ WF_vars(WriteCode(c))

Spec == Init /\ [][Next]_vars /\ Fairness

-----------------------------------------------------------------------------

\* watch.py was killed before it wrote how the command ended
Lost == watch = "killed"

\* a run whose command succeeded shows `completed`, also when a cancel crossed its end. After its
\* time limit, a run is `timeout`, whatever its command gives
SuccessIsCompleted ==
    shown \in Ends /\ code = "zero" /\ by # "limit" /\ ~Lost => shown = "completed"

\* a run that its time limit ended shows it, whatever the cancels that came later
LimitIsTimeout == shown \in Ends /\ by = "limit" /\ ~Lost => shown = "timeout"

\* and only this run
TimeoutWasReached == shown = "timeout" => by = "limit"

\* a run that a cancel ended shows it, unless its command still succeeded
CancelIsShown ==
    shown \in Ends /\ by = "cancel" /\ code # "zero" /\ ~Lost => shown = "canceled"

CanceledWasAsked == shown = "canceled" => asked

\* the solver saves its results once: a TERM never comes in the grace of an earlier one
SavesOnce ==
    [][terms' > terms /\ terms > 0 =>
        \/ script = "tells" /\ script' # script /\ "run.sh" \in since
        \/ \E c \in since \cap Cancels : cancel[c] = "tells" /\ cancel'[c] # "tells"]_vars

\* once a cancel has ended, nothing of the run goes on
CancelEnds == \A c \in Cancels : cancel[c] = "done" => ~Alive \/ exited # NoCode

\* a run shows its end only once nothing of it computes
EndsAreEnds == exited # NoCode => ~Computes

\* the state that says how a run ended never changes. A cancel that crosses a stop of the machine
\* can still turn `machine_stopped` into `canceled`
EndIsFinal ==
    [][shown' # shown /\ shown \in Ends => shown = "machine_stopped" /\ shown' = "canceled"]_vars

\* the command has the time to save: a KILL comes a grace after a TERM, whoever sent it
SavesFirst ==
    [][/\ \A c \in Cancels : Kill(c) /\ Computes => terms > 0 /\ cancel[c] \in {"graces", "older"}
       /\ LeftKills => terms > 0]_vars

\* a cancel that goes on to its end ends the run, whatever became of another
AskedEnds == \A c \in Cancels : cancel[c] = "asked" ~> ~Alive \/ cancel[c] = "cut"

\* a run ends after its time limit, also when run.sh or watch.py was killed, but not both
LimitEnds == timer = "told" ~> ~Computes \/ (Lost /\ script = "killed")
=============================================================================
