---
name: test-audit
description: "Invoke whenever writing, changing, reviewing, or sweeping ComposeUI HPC tests: unit, transport, provider contract, records, end-to-end (sshd) and property tests. Authoring gate for new tests plus audit workflow for low-value, implementation-coupled, or duplicative tests and the test-only production seams they demand."
---

# Test Audit

Three modes, one value bar. Authoring mode gates every new or changed test at
write time. Audit mode runs focused sweeps of tests that re-assert source,
duplicate stronger proof, couple behavior to implementation, or keep test-only
production seams alive. Campaign mode prunes one whole layer's test surface; see
[Campaign mode](#campaign-mode). Optimize for confidence, not deletion count.

The test levels and the cases already known to matter are in `ROADMAP.md` §16;
the order the modules are built in is in `docs/implementation-guide.md` §2. Read
both before judging a test.

## Authoring gate

Before adding any test, answer six questions; a missing answer means do not
add it yet:

1. What observable behavior, invariant, or independent contract does it protect?
2. What credible regression makes it fail?
3. Why does existing coverage not already catch that failure? Each contract has
   one primary test owner at the strongest boundary (see
   [Owning boundaries](#owning-boundaries)); another level needs its own distinct
   risk, such as quoting through a real remote shell, a detached process that
   outlives the test, or a cap only a real `sshd` applies. Prefer extending a
   `pytest.mark.parametrize` case or a shared fixture (the `provider` fixture of
   the contract tests) over a near-duplicate test; consolidate duplicated setup
   in the same change.
4. Does it need a production seam (public helper, flag, wrapper, injection hook)
   that no production caller needs? If yes, move the test to the real boundary
   instead. Injecting a clock, a transport or a path is not such a seam when
   production code takes it too.
5. If timing matters, how does it prove the intended overlap or event ordering
   occurred? A final result alone does not prove that a second booking waited on
   the lock, that a cancel arrived while the run was `sent`, or that a reader saw
   `exit_code` mid-write.
6. Can a type make the failure impossible to write? An enum value left out of a
   decision, two `Optional` fields that must agree, a field that one kind of
   object never has: change the type (`AGENTS.md`, "Code style"), and let mypy
   refuse it. Write a test only for what the type can't see, such as the files
   on a machine or the order between processes.

Then check the test against every [junk pattern](#junk-patterns); a match fails
the gate unless the [retention bar](#retention-bar) names the contract it
independently guards. A test that would break under behavior-preserving
refactoring is asserting implementation, not behavior; rewrite it at the
owning boundary before landing it.

Bug regression tests must fail on the pre-fix code for the intended reason and
pass after the owner-boundary repair. A regression test that never demonstrably
failed proves the fake, not the fix. One regression at the owner boundary covers
the bug; do not replay it for every provider when the contract tests already run
it on each.

## Owning boundaries

- **Pure runner code** (`runner/model.py`, `runner/serialization.py`,
  `runner/machines.py`, `parse_cores`, `classify_ssh_error`, the tar member
  checks, the `states()` line parser): unit tests with no transport and no
  process. Feed the parsers real samples (`composeui_hpc/testing/ssh_errors/` holds real
  OpenSSH stderr from Linux and Windows), not strings written to match the code.
- **The domain model**: a round trip goes object → JSON text → object and
  compares with the original; reading a hand-written JSON file checks the format
  that run folders already on machines use. Unknown keys are refused; a newer
  `format_version` gives "started by a newer version", checked before cattrs
  reads the rest.
- **Transports**: `LocalTransport` runs for real. `SSHTransport` runs against the
  fake `ssh` (`composeui_hpc.testing`, first on `PATH`), which runs the command with
  `sh -c` in a temporary folder. Argv builder tests that check the exact command
  line are a real contract here: `ssh` joins its arguments and the remote shell
  parses them again, so the quoting (`shlex.join` after `--`) is the behavior.
  Prove it once by running a command with spaces, quotes and `$` through the fake
  `ssh` too.
- **`run.sh`**: a snapshot of the generated text is cheap and catches an
  unintended change, but it proves nothing about what the script does. The exit
  codes (`124`, `137` with and without `canceled`), the `TERM`
  forwarding, `finish` running after a signal, and `exit_code` never read empty
  are owned by running the script: locally, then on the `sshd` image.
- **Providers**: `tests/contract/test_every_provider.py` for what any provider
  keeps, `test_provider.py` for `run.sh`, parametrized over the `provider`
  fixture (local, fake `ssh`, `sshd`). Start, follow, states, cancel
  and take over are tested there once, not per provider. A provider-only test
  needs a code path only that provider has (`squeue` parsing, `sacct`).
- **Transfers**: build hostile archives in the test (absolute names, `..`,
  symlinks and hard links out of the folder, devices, a drop after N bytes) and
  unpack them through the real retrieval, then assert on the file system. The
  refusal on a Python without `tarfile.data_filter` is owned by the CI job on
  3.9.16; do not fake it with a monkeypatched `hasattr` alone.
- **Bookings**: real processes and the real `flock` script, never threads in one
  interpreter standing in for two apps.
- **Records and the app layer** (`app/`): records and recovery are unit tested
  on a temporary folder; views are tested without a backend, through their
  view objects. Drawing on Qt, Textual or the web is ComposeUI's, which tests
  its backends: a test here that needs a backend is skipped in the CI, so it
  protects nothing.
- **End to end** (`tests/sshd/`, marked `sshd`): only what needs a real machine:
  the caps (`taskset` cores per process, `systemd-run` memory, `timeout`),
  `TMPDIR`, a second app instance taking a run over. Do not repeat a contract
  test there unless the real `sshd` can break it differently.
- **The documentation's samples**: `tests/test_docs.py` runs the `python` blocks of
  `README.md` and `docs/`, page by page, and checks the results that their comments state.
  It owns "a sample runs as its page says", not the behavior the sample shows: that stays
  with the owner above.
- **Architecture**: `tests/test_boundaries.py` owns "the runner imports neither
  ComposeUI nor `composeui_hpc.app`" and "the worker module imports only the
  standard library". Extend it for new rules rather than writing a second walker.

When a function accepts values from a dependency, include a representative
runtime type that dependency produces, not only built-in equivalents, where the
difference is credible: a `PurePosixPath` read back from JSON, a timezone-aware
`datetime` from another zone, bytes in a non-UTF-8 log.

## Waiting for work in another process

A detached run, a `tail -F`, a booking held by another process: a test that
reads what they do must wait for them, not for time. A `time.sleep(0.5)` passes
on a fast machine and fails on a slow CI runner (Windows, Python 3.9).

- **Detached runs:** poll the run folder's files (`state`, `exit_code`, `pid`)
  or the provider's `states()` in a bounded loop with a deadline, and fail with
  the last state seen when it passes. Read `exit_code` only once `state` says
  `ended`.
- **Following the log:** read the stream until the run ends, not for N seconds.
  A reconnect test restarts at a byte offset the test computed from what it
  already read, in bytes, not characters.
- **"Survives the test process":** start the run from a child process, end that
  child, then check from the test that the run goes on and ends. A run started
  from the test process itself proves nothing about detaching.
- **Cleanup:** every test that starts a run kills its session (`pkill -KILL -s
  <sid>`, or the provider's cancel) in a `finally` or a fixture finalizer, even
  when an assertion fails. A leftover solver makes a later test flaky.
- **Stop the app before its machine goes.** A test of the app layer closes its
  apps, then calls `stop_apps`: it ends their jobs and the service of their
  checks, and waits for every job's thread (`end_jobs`). Do it before the fake
  `ssh` ends, the `sshd` folder goes, or the test kills its runs. A canceled job
  goes on until it next looks whether it was canceled, such as at the end of a
  command: it can still book cores, launch a run, or reach the real `ssh`. The
  end of a service waits a few seconds for its own jobs, then logs a warning,
  which `stopped_in_time` turns into a failure.
- **Without a file to watch,** poll the state the test reads, in a bounded loop,
  then assert it.
- **A recorded state comes before the end of the work.** A retrieval's job
  writes its last state and lets the run go in one step, then calls the app
  (`transfer_ended`), then ends. A test that asserts the call waits for the call,
  or for the job's end. A test that acts on the state that it waited for needs no
  more: the state allows the click. When such a test fails, look for a job that
  shows a state before it lets the run go: that is a bug of the job, not of the
  test.

Polling proves eventual completion, not overlap. To test a race, hold the
required state, verify it was reached, then trigger the competing event: hold
`flock` from the test, check the second booking reports that it waits, then
release. A fake solver that blocks until a file appears holds a run in
`running` for as long as the test needs. Use bounded waits to fail if work
stalls, not to arrange its order. Release gates in `finally`.

Start order is not arrival order. Two bookings started one after the other can
reach the lock in either order. When the expectation depends on that order,
start the next only once the test has seen the previous one arrive.

Coverage of a waiting, cancellation, or cleanup path needs a test that
explicitly exercises it. A run that happens to end before the cancel covers the
cleanup branch only by chance. Check platform skips too: a POSIX-only test
cannot guarantee coverage of shared client code on Windows, and §16 requires the
client-side tests (paths, names, tar, help texts) to run there.

## Time and randomness

- Inject the clock (run IDs, `observed_at`, "last seen 10 min ago", a stale
  booking) instead of patching `datetime` or sleeping past a threshold.
- A run ID test checks the format, that a later ID sorts after an earlier one,
  and that two IDs in the same second differ. It does not compare with the same
  formula the code uses.
- Datetimes in tests carry a timezone; a naive one is an input the code refuses,
  and a test of that refusal says so in its name.

## Property-based tests (Hypothesis)

Add `hypothesis` to the `dev` group with the first property test. Use one where:

- **A pure rule covers a wide space of inputs:** `parse_cores` and `format_cores`
  round trip; serialization round trip of every model class; the tar member
  checks (no drawn name leads out of the destination); the `states()` line
  parser (a bad line leaves that run unchanged, the others update); `shlex`
  quoting through the fake `ssh` (the remote side receives the argv sent).
- **A state machine has a small model:** bookings (book, release, stale, "Start
  next") on a fake clock, or a run's execution and transfer states.

Don't copy the rule from the code under test: compare with an oracle of the
test's own (`shlex.split`, `os.path.realpath` of the unpacked file, a set of
cores). Write it so it can fail:

- **Draw from small pools:** core lists that overlap, names with `..`, `/`,
  spaces and quotes, offsets inside the log, not past its end.
- **Pin what it found** with `@example(...)` or a parametrized row.
- **Discard only for the reason the test expects:** `reject()` for that one
  refusal (check its message); any other error fails the test.

## Junk patterns

The shared checklist for both modes: the authoring gate rejects a new test that
matches one, and audits hunt for existing tests that do.

- assertion-free coverage probes (build a request, serialize it, assert nothing);
- self-comparisons: construct an `attrs` instance and read the same field back,
  or check that `frozen` raises (attrs owns that);
- "round-trip" tests that only check one direction, or that compare the output
  with another call of the same converter;
- copied inventories: a hardcoded list of enum values or class fields that the
  test then compares with the enum or the class, instead of a fixed JSON sample
  of the stored format;
- whole-text snapshots of `run.sh` or a command line used as the only proof of
  behavior the script's run should show;
- exact source, import, or string greps where a behavioral check exists (the
  boundary test is the exception: see the retention bar);
- the same contract replayed per provider outside the contract tests;
- a fake `ssh` or fake solver that implements the asserted behavior: one that
  writes `exit_code` itself, answers `states()` from a table, or skips the remote
  shell, so the test checks the fake;
- `MagicMock` transports that record argv and return canned output where the
  fake `ssh` or `LocalTransport` could run it;
- tar safety tested on the checking helper alone, never through a real archive
  and a real unpack;
- bookings or races tested with threads in one process, or with `time.sleep`
  arranging the order;
- fixed sleeps before reading a detached run's files or a log;
- a test that starts a process and leaves it running when it fails;
- tests that pass only on Linux because they build remote paths with `Path` or
  `os.path` (remote paths are always `PurePosixPath`);
- tests whose only purpose is preserving test-only exports, globals, or wrappers;
- dead production code whose only callers are tests;
- negative controls that pass for an unrelated reason, such as a refused request
  refused by another check than the one the test names, or an `ssh` error
  classified `unknown` because the sample never reached the matcher;
- property tests whose expected value repeats the code's own formula, or whose
  inputs never reach the case their name promises;
- assertions of an invariant that a type already holds, such as an `attempt` that
  is not `None` on a class whose `attempt` can't be `None`.

## Value bar

Tests justify their maintenance cost by protecting behavior, a credible
regression, or an independently meaningful contract. In an audit, an existing
test that must change for behavior-preserving source reorganization is suspect,
not automatically deletable; the authoring gate still rejects new ones.

Before judging a candidate, read the complete test and production owner, its
callers and callees, the other providers or transports, overlapping tests
(including `examples/` the tests drive), the relevant ROADMAP section and
implementation-guide step, and `git log -p` history. When the test claims
dependency-backed behavior (cattrs hooks, `tarfile` filters, `shlex`, OpenSSH
messages, GNU `timeout` process groups), check the dependency's source under
`.venv/` or its documentation directly.

## Discovery

Keep discovery read-only and report evidence before editing. For broad scope,
split discovery into lanes (parallel agents only when the user asks for them):

- model and machines (`runner/model.py`, `runner/serialization.py`,
  `runner/machines.py`);
- transports and the fake `ssh` (`runner/transport/`, `testing/`);
- run folder and providers (`runner/runfolder.py`, `runner/providers/`,
  `tests/contract/`);
- transfers, check and bookings (`runner/transfers.py`, `runner/check.py`,
  `runner/bookings.py`);
- end to end (`tests/sshd/`);
- app layer (`app/`);
- a cross-cutting sweep (the same contract asserted at several levels, examples
  used as fixtures, coverage-only tests).

Use `make test` coverage output (`--cov-report=term-missing`) to find untested
branches, but never write a test just to cover a line. Outside campaign mode,
prefer a few high-confidence candidates over a large speculative inventory.

## Retention bar

Keep a test when it independently enforces a public runner API, the provider
contract, the stored formats (`request.json`, `machines.json`, the run folder's
files, `FORMAT_VERSION` handling), what export leaves out (user name, workspace,
cores), command-line quoting, tar unpacking safety, booking exclusion, the
error kinds and their help, Python 3.9 compatibility, Windows client-side
behavior, or an architecture rule. Also keep:

- order when order is observable (`exit_code` written before `state` says
  `ended`);
- regressions with a credible failure mode, and each case listed in ROADMAP §16;
- source or import inspection when it is the cheapest independent guard, such
  as `tests/test_boundaries.py`: it fails when the contract changes and survives
  an identifier-only refactor;
- a retained test that fails on the baseline: treat it as a possible product
  bug, reproduce it, and repair the owner rather than deleting it.

Static or slow is not a deletion reason. A test that resembles implementation
may still be the independent contract; prove otherwise before removing it.

## Candidate evidence

Record every field below before editing. A missing field means the candidate is
not ready for deletion:

- exact test name and location (`tests/<file>.py::<test>`);
- what failure it can actually detect;
- non-test callers of the covered production or support seam;
- stronger remaining owner-boundary proof, or why no proof is needed;
- relevant history (`git log -L` / `git log -S`) and why the test or seam exists;
- production or test-support deletion unlocked;
- risk and the focused validation command.

## Edit shape

Choose one coherent batch, usually one module or one test level. Delete obsolete
test-only exports, globals, wrappers, and dead production paths instead of
preserving aliases. Move retained regressions to their canonical owners (pure
rules to unit tests, provider behavior to the contract tests). Prefer
net-negative production LOC. Keep `ruff` (`select = ["ALL"]`) and `mypy
--strict` clean without new `noqa`; tests stay fully annotated and target
Python 3.9 (`Optional[...]` in `attrs` classes, no `match`).

## Campaign mode

Campaign mode sweeps every test of one layer or level in a single pass. Before
starting, list every test in scope with a one-line verdict (keep, rewrite at
owner boundary, merge into parametrized case, delete) plus its evidence fields,
and get the user's go-ahead on that inventory before editing. Land it as several
focused commits, each passing validation on its own.

## Validation

1. Run the smallest owner and sibling tests: `uv run pytest tests/<file>.py -k <filter>`.
2. For deleted tests, confirm the contract is still owned: run the remaining
   owner test, temporarily break the production code to show it fails, and
   revert the break.
3. For a test that waits on a detached run, a log or another process, slow that
   work down: make the fake solver sleep before writing its log or exiting. For a
   test of the app layer, also delay `app/jobs.py` and `app/checks.py` just before
   each job lets its run go (the `discard` or `del` of its mark, such as in `_last`), and before
   each call of the app (`transfer_ended`). The test must still pass; a test that
   waits on time fails. Revert the delay.
4. For concurrency tests (bookings, cancel during `sent`, two readers of
   `exit_code`), temporarily break the lock or the atomic write and verify the
   test fails for that reason. Restore the code. Repeat the test group several
   times (`-n 0` and with workers): each run must pass. Repetition supplements
   explicit ordering; it does not replace it.
5. For a property test, break each part of the code it checks, one at a time,
   run it a few times without saved inputs (`rm -rf .hypothesis`) and once with
   `CI=true`, and pin cases until it fails each time. Revert each break.
6. Run `make lint`, then `git diff --check`.
7. Run `make mypy`, then the tests of the files that you changed and of what
   depends on them. When transports, providers or `run.sh` changed, also run the
   `sshd` tests that cover the change, and check they passed rather than skipped.
8. Inspect `git diff --numstat`; report production and examples separately from
   tests and test support.
9. After final audit edits, have the diff reviewed by subagents, as AGENTS.md says in "Have the
   diff reviewed by subagents".
10. The whole suite runs in the pull request's CI, as AGENTS.md says in "Pull
    requests". It includes the `sshd` tests, Windows, and Python 3.9.16 for the
    tar refusal. Once it passes, compare the coverage in the log of the job
    `check (3.9)` with that of the last run on `main`, and explain any drop.
    Report each job that did not run, such as `macos` without a Mac.

## Landing and continuation

Commit, push, or open a PR only as AGENTS.md says in "Pull requests". Commit
subjects are short, imperative and capitalized, one focused change per commit.
After landing, refresh from the current branch and rerun
read-only discovery for the next high-confidence batch.

## Handoff

Report:

- root cause and removed low-value categories;
- production owner simplifications;
- retained false positives and why they remain valuable;
- focused and full proof actually run, with coverage before and after;
- production versus test LOC;
- commit or PR state;
- named follow-ups.
