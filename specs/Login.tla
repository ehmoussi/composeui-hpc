------------------------------- MODULE Login -------------------------------
(***************************************************************************)
(* The connection that a person opens with a password or a code, and that  *)
(* the commands of every app of the computer then use, in                  *)
(* src/composeui_hpc: runner/login.py, runner/keys.py, and `SSHTransport`  *)
(* of runner/transport/ssh.py. See ROADMAP.md, section 8. The files of the *)
(* keys are left out: `key` changes at any time.                           *)
(*                                                                         *)
(* `key`: the machine takes the user's key alone. `mark`: the file that    *)
(* says that the machine needs a person (`login_mark`). `socket`: whose    *)
(* connection the commands share: a person's, or one that ssh opened by    *)
(* itself with the key (`auto`). `lost`: the connections that stay open    *)
(* without the socket: nobody can close them. `needs`: a person answered   *)
(* since the last proof that the key is enough.                            *)
(*                                                                         *)
(* An app can crash at any step. Its ssh goes on: an answer already given  *)
(* can open the connection after the crash.                                *)
(*                                                                         *)
(* Left out: the questions about the host key, which leave no mark. A key  *)
(* that stops working between a test that passes and the removal of the    *)
(* mark: the commands then try refused logins until a person logs in. And  *)
(* that a login under way in one window goes on after "Log out" in         *)
(* another: its connection opens, and another "Log out" closes it. Two     *)
(* addresses of the same machine, such as an alias: each has a mark of its *)
(* own. And the folder of the sockets, removed while a connection is open: *)
(* the connection then ends after its time without use.                    *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS
    Apps, Checks,
    MarksBeforeAnswer, \* the mark is written before the answer goes, not once connected
    EndsAlone,         \* ssh runs `true` and ends if the socket is taken; else it is ssh -fN
    NeverDirect,       \* with the mark, ssh can't connect by itself; else a look at the socket
    TestsDirect        \* the test that removes the mark doesn't use the shared connection

VARIABLES key, mark, socket, lost, needs, app, ssh, check, test, blind
vars == <<key, mark, socket, lost, needs, app, ssh, check, test, blind>>

TypeOK ==
    /\ key \in BOOLEAN /\ mark \in BOOLEAN /\ needs \in BOOLEAN /\ blind \in BOOLEAN
    /\ socket \in {"none", "person", "auto"} /\ lost \in 0..2
    /\ app \in [Apps -> BOOLEAN]
    /\ ssh \in [Apps -> {"none", "login", "asks", "answered", "up"}]
    /\ check \in [Checks -> [step : {"idle", "goes"}, marked : BOOLEAN, after : BOOLEAN]]
    /\ test \in [Apps -> {"none", "passed"}]

Idle == [step |-> "idle", marked |-> FALSE, after |-> FALSE]
Init ==
    /\ key \in BOOLEAN /\ mark = FALSE /\ socket = "none" /\ lost = 0 /\ needs = FALSE
    /\ app = [a \in Apps |-> TRUE] /\ ssh = [a \in Apps |-> "none"]
    /\ check = [c \in Checks |-> Idle] /\ test = [a \in Apps |-> "none"] /\ blind = FALSE

\* the user clicks "Log in"
Click(a) ==
    /\ app[a] /\ ssh[a] = "none" /\ test[a] = "none"
    /\ ssh' = [ssh EXCEPT ![a] = "login"]
    /\ UNCHANGED <<key, mark, socket, lost, needs, app, check, test, blind>>

\* a connection is authenticated: it takes the socket, ends, or stays without it
Connected(who) ==
    IF socket = "none" THEN socket' = who /\ UNCHANGED lost
    ELSE /\ UNCHANGED socket
         /\ lost' = IF EndsAlone \/ who = "auto" \/ lost = 2 THEN lost ELSE lost + 1

\* the shared connection is there already, the key is enough, or the server asks
Login(a) ==
    /\ ssh[a] = "login"
    /\ \/ /\ EndsAlone /\ socket # "none" /\ ssh' = [ssh EXCEPT ![a] = "none"]
          /\ UNCHANGED <<socket, lost>>
       \/ /\ key /\ Connected("person") /\ ssh' = [ssh EXCEPT ![a] = "none"]
       \/ /\ ~key /\ ssh' = [ssh EXCEPT ![a] = "asks"] /\ UNCHANGED <<socket, lost>>
    /\ UNCHANGED <<key, mark, needs, app, check, test, blind>>

Answer(a) ==
    /\ app[a] /\ ssh[a] = "asks"
    /\ ssh' = [ssh EXCEPT ![a] = "answered"] /\ needs' = TRUE
    /\ mark' = (mark \/ MarksBeforeAnswer)
    /\ UNCHANGED <<key, socket, lost, app, check, test, blind>>

\* the server takes the answer, also when the app has crashed meanwhile
Accepted(a) ==
    /\ ssh[a] = "answered" /\ Connected("person") /\ ssh' = [ssh EXCEPT ![a] = "up"]
    /\ UNCHANGED <<key, mark, needs, app, check, test, blind>>

Noted(a) ==
    /\ app[a] /\ ssh[a] = "up" /\ ssh' = [ssh EXCEPT ![a] = "none"] /\ mark' = TRUE
    /\ UNCHANGED <<key, socket, lost, needs, app, check, test, blind>>

\* a cancel, a wrong password, or no answer in time
Ends(a) ==
    /\ ssh[a] \in {"login", "asks", "answered"} /\ ssh' = [ssh EXCEPT ![a] = "none"]
    /\ UNCHANGED <<key, mark, socket, lost, needs, app, check, test, blind>>

Crash(a) ==
    /\ app[a] /\ app' = [app EXCEPT ![a] = FALSE] /\ test' = [test EXCEPT ![a] = "none"]
    /\ ssh' = [ssh EXCEPT ![a] = IF @ = "up" THEN "none" ELSE @]
    /\ UNCHANGED <<key, mark, socket, lost, needs, check, blind>>

Restart(a) ==
    /\ ~app[a] /\ ssh[a] = "none" /\ app' = [app EXCEPT ![a] = TRUE]
    /\ UNCHANGED <<key, mark, socket, lost, needs, ssh, check, test, blind>>

\* "Log out", the network, or the time without use
Drop ==
    /\ socket # "none" /\ socket' = "none"
    /\ UNCHANGED <<key, mark, lost, needs, app, ssh, check, test, blind>>

\* a command of any app, such as the check each 30 s
Start(c) ==
    /\ check[c] = Idle
    /\ mark /\ ~NeverDirect => socket # "none"
    /\ check' = [check EXCEPT ![c] = [step |-> "goes", marked |-> mark, after |-> needs]]
    /\ UNCHANGED <<key, mark, socket, lost, needs, app, ssh, test, blind>>

Go(c) ==
    /\ check[c].step = "goes" /\ check' = [check EXCEPT ![c] = Idle]
    /\ IF socket # "none" \/ (check[c].marked /\ NeverDirect)
       THEN UNCHANGED <<socket, lost, blind>>
       ELSE IF key THEN Connected("auto") /\ UNCHANGED blind
       ELSE blind' = (blind \/ check[c].after) /\ UNCHANGED <<socket, lost>>
    /\ UNCHANGED <<key, mark, needs, app, ssh, test>>

\* Test connection, a login that asked nothing, or the end of `install_key`
TestPasses(a) ==
    /\ app[a] /\ ssh[a] = "none" /\ test[a] = "none" /\ mark
    /\ key \/ (~TestsDirect /\ socket # "none")
    /\ test' = [test EXCEPT ![a] = "passed"]
    /\ UNCHANGED <<key, mark, socket, lost, needs, app, ssh, check, blind>>

Unmark(a) ==
    /\ test[a] = "passed" /\ test' = [test EXCEPT ![a] = "none"]
    /\ mark' = FALSE /\ needs' = (needs /\ ~key)
    /\ UNCHANGED <<key, socket, lost, app, ssh, check, blind>>

\* the key is installed, or the machine stops taking it
KeyChanges ==
    /\ key => \A a \in Apps : test[a] = "none"
    /\ key' = ~key
    /\ UNCHANGED <<mark, socket, lost, needs, app, ssh, check, test, blind>>

Next ==
    \/ Drop \/ KeyChanges
    \/ \E a \in Apps : Click(a) \/ Login(a) \/ Answer(a) \/ Accepted(a) \/ Noted(a) \/ Ends(a)
                       \/ Crash(a) \/ Restart(a) \/ TestPasses(a) \/ Unmark(a)
    \/ \E c \in Checks : Start(c) \/ Go(c)
Spec == Init /\ [][Next]_vars

\* "Log out" reaches every connection still open
EachCanBeClosed == lost = 0
\* after a person had to answer, no command tries to log in without one,
\* apart from `key_is_enough`, when the user tests the connection, logs in without a
\* question, or installs a key: once before the login, and once after it
NoBlindLogin == ~blind
=============================================================================
