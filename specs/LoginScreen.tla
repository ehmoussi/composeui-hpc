---------------------------- MODULE LoginScreen ----------------------------
(***************************************************************************)
(* The questions of ssh that Test connection shows in a window, and the    *)
(* answers of the person, in src/composeui_hpc: `use_connection` of        *)
(* app/login.py, and `TestConnection` of app/views/connection.py. What the *)
(* login does to the connection is in Login.tla.                           *)
(*                                                                         *)
(* A job of ComposeUI logs in to one machine, in its own thread. It posts  *)
(* each question to the main thread, which shows it later, and waits for   *)
(* the answer. The person types for the question that they read. `typed`   *)
(* and `inbox` hold which question of which job the answer is meant for.   *)
(* `posted`: the questions on their way to the main thread. `current`: the *)
(* job of the task, 0 without one. `forgotten`: the jobs whose messages    *)
(* ComposeUI drops, because another one replaced them, or the user opened  *)
(* a study. A job that is only canceled still posts. `wrong`: an answer    *)
(* reached another question than its own, such as a password that another   *)
(* machine gets. `screen`: the machine selected, which Test connection is   *)
(* about. `result`: the job whose end it shows, 0 without one.             *)
(*                                                                         *)
(* In the code, each question has an inbox of its own, which is stricter.   *)
(*                                                                         *)
(* Left out: the buttons, which show what ssh answers about the connection *)
(* once the job ends. The end of the app, which cancels its jobs, then     *)
(* leaves them after a few seconds. And an ssh that ends while the person  *)
(* types: the login fails once they answer.                                *)
(***************************************************************************)
EXTENDS Naturals, Sequences

CONSTANTS
    Machines, Jobs, Questions, \* Jobs and Questions are 1..N
    OneAnswer,        \* the window closes, and its field empties, as soon as the person answers
    IgnoresCanceled,  \* a question of a canceled job never shows
    HidesOnEnd,       \* a cancel, another machine or another study closes it too
    CancelsOnChange,  \* another machine cancels the login
    IgnoresLeft,      \* the end of a job shows nothing once the user left its machine
    WakesOnCancel     \* a job that waits for an answer sees its cancel

VARIABLES screen, started, current, job, posted, forgotten, shown, typed, inbox, wrong,
    result
vars ==
    <<screen, started, current, job, posted, forgotten, shown, typed, inbox, wrong, result>>

None == [job |-> 0, question |-> 0]
Each == [job : Jobs, question : Questions]

TypeOK ==
    /\ screen \in Machines /\ started \in {0} \cup Jobs /\ current \in {0} \cup Jobs
    /\ job \in [Jobs -> [step : {"none", "logs in", "waits", "ended"}, canceled : BOOLEAN,
                         machine : Machines, question : {0} \cup Questions]]
    /\ posted \subseteq Each /\ forgotten \subseteq Jobs
    /\ shown \in Each \cup {None} /\ typed \in Each \cup {None}
    /\ wrong \in BOOLEAN /\ result \in {0} \cup Jobs

Init ==
    /\ screen \in Machines /\ started = 0 /\ current = 0
    /\ job = [j \in Jobs |-> [step |-> "none", canceled |-> FALSE, machine |-> screen,
                              question |-> 0]]
    /\ posted = {} /\ forgotten = {} /\ shown = None /\ typed = None
    /\ inbox = [j \in Jobs |-> <<>>] /\ wrong = FALSE /\ result = 0

Runs(j) == j # 0 /\ job[j].step \in {"logs in", "waits"}
Cancel(j) == IF Runs(j) THEN [job EXCEPT ![j].canceled = TRUE] ELSE job
Hide == IF HidesOnEnd THEN shown' = None /\ typed' = None ELSE UNCHANGED <<shown, typed>>

\* the button shows once no login goes on: one that is canceled can still end
LogIn ==
    /\ started + 1 \in Jobs /\ ~(Runs(current) /\ ~job[current].canceled)
    /\ started' = started + 1 /\ current' = started + 1
    /\ job' = [job EXCEPT ![started + 1].step = "logs in", ![started + 1].machine = screen]
    /\ forgotten' = IF current = 0 THEN forgotten ELSE forgotten \cup {current}
    /\ result' = 0
    /\ UNCHANGED <<screen, posted, shown, typed, inbox, wrong>>

\* ssh asks: after a wrong answer, or for a code after the password
Asks(j) ==
    /\ job[j].step = "logs in" /\ job[j].question + 1 \in Questions
    /\ job' = [job EXCEPT ![j].step = "waits", ![j].question = @ + 1]
    /\ posted' = posted \cup {[job |-> j, question |-> job[j].question + 1]}
    /\ UNCHANGED <<screen, started, current, forgotten, shown, typed, inbox, wrong, result>>

\* the main thread gets a question
Shows(q) ==
    /\ q \in posted /\ posted' = posted \ {q}
    /\ IF q.job \in forgotten \/ (IgnoresCanceled /\ job[q.job].canceled)
       THEN UNCHANGED <<shown, typed>>
       ELSE shown' = q /\ UNCHANGED typed
    /\ UNCHANGED <<screen, started, current, job, forgotten, inbox, wrong, result>>

Types ==
    /\ shown # None /\ typed = None /\ typed' = shown
    /\ UNCHANGED <<screen, started, current, job, posted, forgotten, shown, inbox, wrong, result>>

\* a click on "Answer", or a second one before the next question
Answers ==
    /\ shown # None /\ typed # None
    /\ Len(inbox[shown.job]) < 2 /\ inbox' = [inbox EXCEPT ![shown.job] = Append(@, typed)]
    /\ IF OneAnswer THEN shown' = None /\ typed' = None ELSE UNCHANGED <<shown, typed>>
    /\ UNCHANGED <<screen, started, current, job, posted, forgotten, wrong, result>>

Gets(j) ==
    /\ job[j].step = "waits" /\ inbox[j] # <<>>
    /\ wrong' = (wrong \/ Head(inbox[j]) # [job |-> j, question |-> job[j].question])
    /\ inbox' = [inbox EXCEPT ![j] = Tail(@)]
    /\ job' = [job EXCEPT ![j].step = "logs in"]
    /\ UNCHANGED <<screen, started, current, posted, forgotten, shown, typed, result>>

\* ssh ends, or the job sees its cancel
Ends(j) ==
    /\ \/ job[j].step = "logs in"
       \/ job[j].step = "waits" /\ job[j].canceled /\ WakesOnCancel
    /\ job' = [job EXCEPT ![j].step = "ended"]
    /\ result' = IF j \in forgotten \/ (IgnoresLeft /\ job[j].machine # screen)
                 THEN result ELSE j
    /\ UNCHANGED <<screen, started, current, posted, forgotten, shown, typed, inbox, wrong>>

ClicksCancel ==
    /\ Runs(current) /\ job' = Cancel(current) /\ Hide
    /\ UNCHANGED <<screen, started, current, posted, forgotten, inbox, wrong, result>>

\* the user tests a machine, another one or the same: its test replaces the login
Changes(m) ==
    /\ screen' = m /\ Hide
    /\ job' = IF CancelsOnChange THEN Cancel(current) ELSE job
    /\ forgotten' = IF CancelsOnChange /\ current # 0 THEN forgotten \cup {current} ELSE forgotten
    /\ result' = 0
    /\ UNCHANGED <<started, current, posted, inbox, wrong>>

\* the user selects another machine, without a test: what Test connection shows goes. ComposeUI
\* still hands over what the canceled job reports
Leaves(m) ==
    /\ m # screen /\ screen' = m /\ Hide /\ result' = 0
    /\ job' = IF CancelsOnChange THEN Cancel(current) ELSE job
    /\ UNCHANGED <<started, current, posted, forgotten, inbox, wrong>>

\* New or Open: ComposeUI cancels the job and drops its messages
Opens ==
    /\ current # 0 /\ current' = 0 /\ job' = Cancel(current)
    /\ forgotten' = forgotten \cup {current} /\ Hide
    /\ result' = 0
    /\ UNCHANGED <<screen, started, posted, inbox, wrong>>

Next ==
    \/ LogIn \/ Types \/ Answers \/ ClicksCancel \/ Opens
    \/ \E j \in Jobs : Asks(j) \/ Gets(j) \/ Ends(j)
    \/ \E q \in posted : Shows(q)
    \/ \E m \in Machines : Changes(m) \/ Leaves(m)

Spec == Init /\ [][Next]_vars

\* an answer reaches the question that the person read, and no other
NoWrongAnswer == ~wrong

\* the question shown is that of the machine tested, and a login waits for its answer
NoDeadQuestion ==
    shown # None =>
        /\ job[shown.job].machine = screen
        /\ job[shown.job].step = "waits" /\ ~job[shown.job].canceled
        /\ job[shown.job].question = shown.question

\* the result and the buttons that show are those of the machine selected
ResultOfScreen == result # 0 => job[result].machine = screen

\* a login that the user no longer wants can end: else its thread and its ssh stay
EachCanEnd ==
    \A j \in Jobs : job[j].canceled /\ job[j].step = "waits" => ENABLED Ends(j) \/ inbox[j] # <<>>
=============================================================================
