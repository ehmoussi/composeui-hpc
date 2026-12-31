# Audit existing tests

How to find tests of low value, prove it, and remove them. The gate for a new test, the junk
patterns and the validation steps are in the [skill](SKILL.md): an audit uses them too.
Aim for confidence, not for a number of deletions.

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
owner boundary, merge into parametrized case, delete) plus its evidence fields. Land it as several
focused commits, each passing validation on its own.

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
