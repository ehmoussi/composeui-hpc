------------------------------- MODULE RunEnd -------------------------------
(***************************************************************************)
(* The end of one run on a plain machine, and the state that the app shows *)
(* for it, in src/composeui_hpc/runner: run.sh in runfolder.py, watch.py   *)
(* (watch_remote.py), and `cancel` and `states` in providers/plain.py. See *)
(* ROADMAP.md, sections 9 and 13.                                          *)
(*                                                                         *)
(* The command can end by itself, at its time limit, or by a cancel, and   *)
(* these can cross. watch.py, which run.sh starts, runs the command. It    *)
(* alone sends TERM to the command, for the first of the two that comes:   *)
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
(* Without watch.py, run.sh ends the command, and how it would have ended  *)
(* is lost (`Lost`). It can then get a second TERM, which the spec does    *)
(* not count: run.sh cannot know that watch.py has sent one.               *)
(*                                                                         *)
(* The spec assumes a `cancel_grace` of 30 s at least, its default: a      *)
(* shorter one cuts the save that the time limit started. It takes as one  *)
(* step the trap of run.sh, which passes a signal on.                      *)
(*                                                                         *)
(* Left out: a cancel that its lost connection cuts between two steps; the *)
(* memory cap; the processes that the command leaves, which Bookings.tla   *)
(* has; a disk that refuses a file; and a TERM that the machine sends to   *)
(* run.sh as it shuts down, which run.sh takes for a cancel.               *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Cancels,  \* the cancels of the run, by two clicks, two apps or two computers
    OneTerm   \* the command gets the first TERM only

NoCode == "none"
NoCancel == "none"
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
    asker,    \* the cancel that made it, or NoCancel
    canceled,
    limited,  \* `time_limit_reached`
    written,  \* `command_ended`, or NoCode
    exited,   \* `exit_code`, or NoCode
    check,    \* a check of the run: its step, and what it has read
    shown,    \* the state that the last check gave
    terms     \* how many TERMs the command got: for the properties only

files == <<asked, asker, canceled, limited, written, exited>>
run == <<script, watch, command, code, mark, queued, by, timer, terms>>
checks == <<check, shown>>
vars == <<run, cancel, files, checks>>

\* "starts": the setup lines and the copies. "forks": it has read `cancel_requested`. "forked":
\* watch.py goes on, and run.sh doesn't have its pid yet. "waits": for watch.py.
\* "reaped": it writes in its place. "marked": it has written `canceled`, or not. "left":
\* `command_ended` is written, and run.sh ends what goes on
Scripts == {"starts", "forks", "forked", "waits", "reaped", "marked", "left", "ended", "killed"}

\* "starts": a TERM ends it. "reads": from here on, a TERM waits. "runs": the command. "cancels"
\* and "limits": it has decided to send TERM. "reaped": it has the exit code. "marked": it has
\* written `canceled` or `time_limit_reached`, or none
Watching == {"starts", "reads", "runs", "cancels", "limits", "reaped", "marked"}

\* "found": it found the run alive. "asked": it has written `cancel_requested`. "waits": it has
\* sent TERM. "killed": it has sent KILL. "marked": it has written `canceled` in run.sh's place
CancelSteps == {"none", "found", "asked", "waits", "killed", "marked", "done"}

Ends == {"completed", "failed", "timeout", "canceled", "machine_stopped"}

TypeOK ==
    /\ script \in Scripts
    /\ watch \in Watching \cup {"none", "done", "killed"}
    /\ command \in {"none", "computes", "saves", "ended"}
    /\ {code, written, exited} \subseteq Codes \cup {NoCode}
    /\ {mark, queued, asked, canceled, limited} \subseteq BOOLEAN
    /\ by \in {"none", "limit", "cancel"}
    /\ timer \in {"counts", "told", "over"}
    /\ asker \in Cancels \cup {NoCancel}
    /\ cancel \in [Cancels -> CancelSteps]
    /\ check \in [step : {"alive", "code", "marks"}, alive : BOOLEAN, code : Codes \cup {NoCode}]
    /\ shown \in Ends \cup {"running"}
    /\ terms \in 0..4

NoCheck == [step |-> "alive", alive |-> TRUE, code |-> NoCode]

Init ==
    /\ script = "starts" /\ watch = "none" /\ command = "none" /\ code = NoCode
    /\ mark = FALSE /\ queued = FALSE /\ by = "none" /\ timer = "counts"
    /\ cancel = [c \in Cancels |-> "none"]
    /\ asked = FALSE /\ asker = NoCancel /\ canceled = FALSE /\ limited = FALSE
    /\ written = NoCode /\ exited = NoCode
    /\ check = NoCheck /\ shown = "running"
    /\ terms = 0

ScriptGone == script \in {"ended", "killed"}
Watches == watch \in Watching
Computes == command \in {"computes", "saves"}
\* `chpc_alive`: run.sh, or what it started once it was killed
Alive == ~ScriptGone \/ Watches \/ Computes

\* a TERM to the command, or to none
Term == IF Computes THEN command' = "saves" /\ terms' = terms + 1
                    ELSE UNCHANGED <<command, terms>>

\* a TERM to watch.py: it ends a watch.py that has just started, and waits for a later one
TermWatch ==
    /\ watch' = IF watch = "starts" THEN "killed" ELSE watch
    /\ queued' = (queued \/ (Watches /\ watch # "starts"))

-----------------------------------------------------------------------------
\* run.sh

UnchangedByScript == UNCHANGED <<command, by, timer, terms, cancel, asked, asker, limited, checks>>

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
EndLeft ==
    /\ script = "left" /\ Computes
    /\ command' = "ended" /\ code' = "stopped"
    /\ UNCHANGED <<script, watch, mark, queued, by, timer, terms, cancel, files, checks>>

WriteExitCode ==
    /\ script = "left" /\ ~Computes
    /\ script' = "ended" /\ exited' = written
    /\ UNCHANGED <<watch, code, mark, queued, canceled, written>>
    /\ UnchangedByScript

-----------------------------------------------------------------------------
\* watch.py

UnchangedByWatch == UNCHANGED <<script, mark, cancel, asked, asker, exited, checks>>

\* `pthread_sigmask`
WatchStarts ==
    /\ watch = "starts"
    /\ watch' = "reads"
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited, written>>
    /\ UnchangedByWatch

\* it starts the command, unless a cancel came before
WatchReads ==
    /\ watch = "reads"
    /\ IF asked
       THEN watch' = "reaped" /\ by' = "cancel" /\ code' = "stopped" /\ UNCHANGED command
       ELSE watch' = "runs" /\ command' = "computes" /\ UNCHANGED <<by, code>>
    /\ UNCHANGED <<queued, timer, terms, canceled, limited, written>>
    /\ UnchangedByWatch

\* `sigtimedwait`, then `waitpid`, which finds the command alive
TakeTerm ==
    /\ watch = "runs" /\ queued /\ Computes
    /\ queued' = FALSE
    /\ watch' = IF by = "none" \/ ~OneTerm THEN "cancels" ELSE "runs"
    /\ UNCHANGED <<command, code, by, timer, terms, canceled, limited, written>>
    /\ UnchangedByWatch

ReachLimit ==
    /\ watch = "runs" /\ Computes /\ timer = "counts"
    /\ timer' = "told"
    /\ watch' = IF by = "none" \/ ~OneTerm THEN "limits" ELSE "runs"
    /\ UNCHANGED <<command, code, queued, by, terms, canceled, limited, written>>
    /\ UnchangedByWatch

\* the command can have ended by itself since `waitpid`
SendTerm ==
    /\ watch \in {"cancels", "limits"}
    /\ watch' = "runs"
    /\ by' = IF by # "none" THEN by ELSE IF watch = "cancels" THEN "cancel" ELSE "limit"
    /\ Term
    /\ UNCHANGED <<code, queued, timer, canceled, limited, written>>
    /\ UnchangedByWatch

\* 30 s after the limit, KILL, whoever sent TERM
LimitKills ==
    /\ watch = "runs" /\ Computes /\ timer = "told"
    /\ timer' = "over" /\ command' = "ended" /\ code' = "stopped"
    /\ UNCHANGED <<watch, queued, by, terms, canceled, limited, written>>
    /\ UnchangedByWatch

WatchReaps ==
    /\ watch = "runs" /\ command = "ended"
    /\ watch' = "reaped"
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited, written>>
    /\ UnchangedByWatch

WatchMarks ==
    /\ watch = "reaped"
    /\ watch' = "marked"
    /\ canceled' = (canceled \/ by = "cancel") /\ limited' = (by = "limit")
    /\ UNCHANGED <<command, code, queued, by, timer, terms, written>>
    /\ UnchangedByWatch

WatchWrites ==
    /\ watch = "marked"
    /\ watch' = "done" /\ written' = IF by = "limit" THEN "limit" ELSE code
    /\ UNCHANGED <<command, code, queued, by, timer, terms, canceled, limited>>
    /\ UnchangedByWatch

-----------------------------------------------------------------------------
\* the command and the machine

\* by itself, or once it has saved: it can still succeed then
CommandEnds ==
    /\ Computes
    /\ command' = "ended"
    /\ code' \in {"zero", "error", "limit"} \cup (IF command = "saves" THEN {"stopped"} ELSE {})
    /\ UNCHANGED <<script, watch, mark, queued, by, timer, terms, cancel, files, checks>>

RunShKilled ==
    /\ ~ScriptGone
    /\ script' = "killed"
    /\ UNCHANGED <<watch, command, code, mark, queued, by, timer, terms, cancel, files, checks>>

WatchKilled ==
    /\ Watches
    /\ watch' = "killed"
    /\ UNCHANGED <<script, command, code, mark, queued, by, timer, terms, cancel, files, checks>>

\* what a KILL of the whole run leaves
AllKilled ==
    /\ script' = IF ScriptGone THEN script ELSE "killed"
    /\ watch' = IF Watches THEN "killed" ELSE watch
    /\ command' = IF Computes THEN "ended" ELSE command
    /\ code' = IF Computes THEN "stopped" ELSE code
    /\ UNCHANGED <<mark, queued, by, timer, terms>>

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
    /\ UNCHANGED <<run, files, checks>>

Ask(c) ==
    /\ Step(c, "found", "asked")
    /\ asked' = TRUE /\ asker' = IF asked THEN asker ELSE c
    /\ UNCHANGED <<run, canceled, limited, written, exited, checks>>

\* to run.sh, whose trap (`chpc_on_signal`) passes it on. Once run.sh was killed, to watch.py; once
\* both were, the first cancel sends it to all that is left
Signal(c) ==
    /\ Step(c, "asked", "waits")
    /\ IF ~ScriptGone
       THEN /\ mark' = (mark \/ script \in {"starts", "forks", "forked", "waits"} \/ watch = "none")
            /\ IF script = "waits" THEN TermWatch ELSE UNCHANGED <<watch, queued>>
            /\ UNCHANGED <<command, terms>>
       ELSE /\ UNCHANGED mark
            /\ IF Watches /\ watch # "starts"
               THEN TermWatch /\ UNCHANGED <<command, terms>>
               ELSE IF asker = c \/ ~OneTerm
               THEN TermWatch /\ Term
               ELSE UNCHANGED <<watch, queued, command, terms>>
    /\ UNCHANGED <<script, code, by, timer, files, checks>>

\* after the grace: run.sh and watch.py have passed TERM on since long, and a command that saves
\* since the limit has had its KILL
Kill(c) ==
    /\ Step(c, "waits", "killed")
    /\ script \notin {"forks", "forked"}
    /\ watch \notin {"starts", "reads", "cancels", "limits"}
    /\ ~(watch = "runs" /\ Computes /\ (queued \/ by = "limit"))
    /\ AllKilled
    /\ UNCHANGED <<files, checks>>

\* in run.sh's place: `canceled` only when no `command_ended` says how the command ended
WriteInstead(c) ==
    /\ Step(c, "killed", IF exited # NoCode THEN "done" ELSE "marked")
    /\ canceled' = (canceled \/ (exited = NoCode /\ written = NoCode))
    /\ UNCHANGED <<run, asked, asker, limited, written, exited, checks>>

WriteCode(c) ==
    /\ Step(c, "marked", "done")
    /\ exited' = IF written # NoCode THEN written ELSE "stopped"
    /\ UNCHANGED <<run, asked, asker, canceled, limited, written, checks>>

-----------------------------------------------------------------------------
\* a check of the run, `_STATES`

ReadAlive ==
    /\ check.step = "alive"
    /\ check' = [step |-> "code", alive |-> Alive, code |-> NoCode]
    /\ UNCHANGED <<shown, run, cancel, files>>

ReadCode ==
    /\ check.step = "code"
    /\ check' = [check EXCEPT !.step = "marks",
                              !.code = IF exited # NoCode \/ check.alive THEN exited ELSE written]
    /\ UNCHANGED <<shown, run, cancel, files>>

\* `_folder_state` and `_ended`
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
    /\ UNCHANGED <<run, cancel, files>>

-----------------------------------------------------------------------------

Next ==
    \/ StartFails \/ ReadCancel \/ Fork \/ SendEarlier \/ Reap
    \/ WriteCanceled \/ WriteEnded \/ EndLeft \/ WriteExitCode
    \/ WatchStarts \/ WatchReads \/ TakeTerm \/ ReachLimit \/ SendTerm \/ LimitKills
    \/ WatchReaps \/ WatchMarks \/ WatchWrites
    \/ CommandEnds \/ RunShKilled \/ WatchKilled \/ MachineStops
    \/ \E c \in Cancels :
        Look(c) \/ Ask(c) \/ Signal(c) \/ Kill(c) \/ WriteInstead(c) \/ WriteCode(c)
    \/ ReadAlive \/ ReadCode \/ ReadMarks

\* what the spec assumes to go on: run.sh, watch.py and the steps of a cancel. A command can
\* compute for ever
Fairness ==
    /\ WF_vars(ReadCancel) /\ WF_vars(Fork) /\ WF_vars(SendEarlier) /\ WF_vars(Reap)
    /\ WF_vars(WriteCanceled) /\ WF_vars(WriteEnded) /\ WF_vars(EndLeft) /\ WF_vars(WriteExitCode)
    /\ WF_vars(WatchStarts) /\ WF_vars(WatchReads) /\ WF_vars(TakeTerm) /\ WF_vars(SendTerm)
    /\ WF_vars(LimitKills) /\ WF_vars(WatchReaps) /\ WF_vars(WatchMarks) /\ WF_vars(WatchWrites)
    /\ \A c \in Cancels :
        /\ WF_vars(Ask(c)) /\ WF_vars(Signal(c)) /\ WF_vars(Kill(c))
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

\* the solver saves its results once
SavesOnce == terms <= 1 \/ (Lost /\ by # "none")

\* once a cancel has ended, nothing of the run goes on
CancelEnds == \A c \in Cancels : cancel[c] = "done" => ~Alive \/ exited # NoCode

\* a run shows its end only once nothing of it computes
EndsAreEnds == exited # NoCode => ~Computes

\* the state that says how a run ended never changes. A cancel that crosses a stop of the machine
\* can still turn `machine_stopped` into `canceled`
EndIsFinal ==
    [][shown' # shown /\ shown \in Ends => shown = "machine_stopped" /\ shown' = "canceled"]_vars

\* a cancel gives the command the time to save: its KILL comes after a TERM. Only a run.sh killed
\* with the cancel in its hands loses it, as it starts watch.py
SavesFirst ==
    [][\A c \in Cancels :
        Kill(c) /\ Computes => terms > 0 \/ Lost \/ (script = "killed" /\ mark)]_vars

\* a run that a cancel found ends
AskedEnds == asked ~> ~Alive

\* a run ends after its time limit, also when run.sh was killed, or watch.py
LimitEnds == timer = "told" ~> ~Computes \/ (Lost /\ script = "killed")
=============================================================================
