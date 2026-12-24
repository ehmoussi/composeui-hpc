------------------------------ MODULE TwoApps -------------------------------
(***************************************************************************)
(* The retrieval of one run by two apps of one computer, which share a     *)
(* workspace: each has its records, and the machine's files hold the same  *)
(* computer's name for both. Retrieval.tla has the steps, and checks one   *)
(* app with two files.                                                     *)
(*                                                                         *)
(* A second app multiplies the states. So the run has one file, and the    *)
(* copies are left out: they come from one app's run, as in Retrieval.tla. *)
(***************************************************************************)
EXTENDS Retrieval

SpecOfTwoApps == Init /\ [][NextWithoutCopies]_vars
=============================================================================
