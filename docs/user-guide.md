# User guide

This guide shows how to run an app's computations on other machines with composeui-hpc. It
covers the runner layer, `composeui_hpc.runner`, which is built today. To install the library
and run a first computation, read the [README](../README.md) first. To change the library
itself, read the [technical guide](technical-guide.md).

The examples use the fake solver of [`examples/solver.py`](../examples/solver.py) as the app's
solver. A machine named `server` stands for a Linux machine that you reach over SSH.

## Pages of this guide

- [Core concepts](user-guide/core-concepts.md)
  - [Two layers](user-guide/core-concepts.md#two-layers)
  - [Machines, requests, runs and attempts](user-guide/core-concepts.md#machines-requests-runs-and-attempts)
  - [The run folder is the authority](user-guide/core-concepts.md#the-run-folder-is-the-authority)
  - [Four states, kept apart](user-guide/core-concepts.md#four-states-kept-apart)
  - [The three hooks of an app](user-guide/core-concepts.md#the-three-hooks-of-an-app)
- [Machines and environments](user-guide/machines.md)
  - [Describe a machine](user-guide/machines.md#describe-a-machine)
  - [Core lists](user-guide/machines.md#core-lists)
  - [Load and save `machines.json`](user-guide/machines.md#load-and-save-machinesjson)
  - [Share a machine with colleagues](user-guide/machines.md#share-a-machine-with-colleagues)
  - [A study's choice of machine](user-guide/machines.md#a-studys-choice-of-machine)
- [Test connection](user-guide/test-connection.md)
  - [Run the checks](user-guide/test-connection.md#run-the-checks)
  - [The steps](user-guide/test-connection.md#the-steps)
  - [The app's hooks](user-guide/test-connection.md#the-apps-hooks)
  - [SSH failures and their help](user-guide/test-connection.md#ssh-failures-and-their-help)
- [Runs](user-guide/runs.md)
  - [Transports](user-guide/runs.md#transports)
  - [Make a request](user-guide/runs.md#make-a-request)
  - [Start a run](user-guide/runs.md#start-a-run)
  - [What `run.sh` does](user-guide/runs.md#what-runsh-does)
  - [Caps on time, memory and cores](user-guide/runs.md#caps-on-time-memory-and-cores)
  - [Core bookings](user-guide/runs.md#core-bookings)
  - [Read the states](user-guide/runs.md#read-the-states)
  - [Follow the log](user-guide/runs.md#follow-the-log)
  - [Cancel a run](user-guide/runs.md#cancel-a-run)
  - [Errors](user-guide/runs.md#errors)
  - [Diagnosis: `remote.log`](user-guide/runs.md#diagnosis-remotelog)
- [Sending and retrieving](user-guide/transfers.md)
  - [List the inputs](user-guide/transfers.md#list-the-inputs)
  - [Send the inputs](user-guide/transfers.md#send-the-inputs)
  - [List the results](user-guide/transfers.md#list-the-results)
  - [Retrieve the results](user-guide/transfers.md#retrieve-the-results)
  - [The queue per machine](user-guide/transfers.md#the-queue-per-machine)

```{toctree}
:hidden:

user-guide/core-concepts
user-guide/machines
user-guide/test-connection
user-guide/runs
user-guide/transfers
```
