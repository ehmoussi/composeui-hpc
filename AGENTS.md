# AGENTS.md

ComposeUI HPC is a companion library of ComposeUI. It runs an app's computations on another
machine, detached: on a Linux machine over SSH, on a SLURM cluster, on this computer, and later in
WSL. The app follows the run, closes, and finds the run again when the study
opens. See `ROADMAP.md` for the plan and the design of each part, and
`docs/implementation-guide.md` for the build order and what each step writes and tests.

**Status:** early. The repository holds the layers' packages, the domain model and its
serialization (step 1), the machines (step 2), the transports (step 3), the run folder
(step 4), the plain-machine provider and the fake solver (step 5), the fake `ssh` and its
failures (step 6), Test connection (step 7), sending and retrieving (step 8), the core
bookings (step 9), the `sshd` image (step 10), the stored runs and takeover (step 11), the run
records and jobs of the app layer (step 12), the run table and the log with Cancel and the
log streams, the Machines screen and Test connection, the retrieval and its views, the machine
selector, the resources and the preview of a request, the details of a run and Retry (step 13),
the reference app `examples/app.py` (step 14), the app's files in the run folder and the
inputs' paths (step 15), the local machine's settings (step 16), the local machine on
Windows (step 17), the runs of this computer under Windows (step 18), Test connection, the app and
the packaged apps there (step 19), the runs on a SLURM cluster (step 20), the progress and
the metrics that a solver reports (step 21), and their tests.
Some of the layout below is planned, not built: the command line and WSL.

## Setup

- Package manager: [uv](https://docs.astral.sh/uv/). Python `>=3.9` (`.python-version` pins
  3.9, so that you develop on the oldest version).
- Install everything needed for development:

  ```bash
  uv sync --group dev --extra ui   # ui: ComposeUI from PyPI, without a renderer
  ```

- Always run tools through `uv run` (or the `make` targets below), never a global Python.
- Run `make hooks` once in a clone: the hooks of `.githooks/` refuse a commit on `main`, a
  branch name with a slash or the name Claude, in any case, a message with a body or trailers
  (so no `Co-Authored-By`), and a subject that is not capitalized or ends with a period. In a
  pull request, the workflow `pull-request.yml` also refuses a `fixup!` commit.

## Commands

```bash
make format    # ruff format
make lint      # ruff check
make lint_fix  # ruff check --fix
make mypy      # mypy strict on composeui_hpc, tests, examples and specs, with the ui extra
make pyright   # pyright strict on the tests and the package's __init__.py
make pyrefly   # pyrefly, strict preset, on the tests only
make ty        # ty, every rule an error, on the tests only
make check     # format + lint_fix + mypy + pyright + pyrefly + ty
make test      # pytest in parallel (pytest-xdist), with coverage of src/
make specs     # the TLA+ specs of specs/, and runs of the code against them (Linux, no Java)
make hooks     # git's hooks of .githooks/ in this clone (core.hooksPath)
```

Run a single test file or test:

```bash
uv run pytest tests/test_boundaries.py -k detection
```

Set fewer test workers on a machine short of memory: `make test PYTEST_WORKERS=8`.

## Project layout

The layout to grow into (`ROADMAP.md` §17), made a module at a time as the steps of the
implementation guide need it. Only the modules marked "built" exist today.

```
src/composeui_hpc/
  __init__.py      # `import composeui_hpc as hpc`: the public names, imported on first use (built)
  errors.py        # every error, in one place (built)
  _pyinstaller/    # the hooks that PyInstaller finds, for a packaged app (built)
  runner/          # the runner layer: attrs, cattrs, typing-extensions (built: __init__.py)
    model.py       # machines, environments, requests, runs, states (built)
    serialization.py  # the one cattrs Converter and its hooks, format versions (built)
    cores.py       # core lists in taskset syntax: pure functions (built)
    machines.py    # machines.json, export and import, a study's choice (built)
    transport/     # ssh, local, error kinds, remote.log (built); later wsl
    providers/     # the protocol, plain machine, slurm (built); later psij and submitit
                   # (shared.py: what the providers share)
    slurm.py       # the options of sbatch, and the command of slurm_remote.py (built)
    slurm_remote.py  # the script that drives SLURM, run by the login node's python3 (built)
    windows/       # the provider of this computer under Windows, and its watcher (built)
    runfolder.py   # run.sh, request.json, the folder's creation (built)
    watch_remote.py  # watch.py of the run folder, run by the machine's python3 (built)
    transfers.py   # file lists, tar streams and their checks, the queue (built)
    bookings.py    # cores under flock, the queue of waiting runs (built)
    bookings_remote.py  # the booking script, run by the machine's python3 (built)
    locks.py       # file locks of this computer, which a crash releases (built)
    check.py       # Test connection and its help (built)
    hooks.py       # the app's version probe and checks (built)
    worker.py      # report_progress, report_metrics: standard library only (built)
    reports.py     # reads what a solver reports in its log (built)
  testing/         # the fake ssh and the fake SLURM, for these tests and the apps' (built:
                   # __init__.py, _ssh.py, _slurm.py, and ssh_errors/, what OpenSSH prints)
  app/             # the app layer on ComposeUI, `ui` extra (built: __init__.py)
    records.py     # RunRecords (built)
    checks.py      # RunChecks: the machines, and the service that checks their runs (built)
    jobs.py        # the ComposeUI jobs that drive the runner (built)
    views/         # the views (built: runs.py, machines.py, connection.py, transfers.py,
                   # selector.py, resources.py, preview.py, details.py, progress.py, texts.py)
  cli.py           # the `composeui-hpc` command
examples/          # the reference app (built: app.py) and its fake solver (built: solver.py)
tests/             # unit, transport, provider contract (built: contract/), records and jobs
                   # (built: app/), composeui, end to end (built: sshd/, and slurm/ on a real
                   # SLURM), the runs of this computer under Windows (built: windows/, with a
                   # fake Windows for Linux)
  fake/            # later wsl.exe
specs/             # TLA+ specs, checked by everystate (`make specs`; it lands in specs/vendor/)
docs/              # the guides, the API reference and the screenshots (built)
```

## Architecture rules

- **Two layers (§4).** `composeui_hpc.runner` never imports `composeui` or
  `composeui_hpc.app`. `tests/test_boundaries.py` checks it. An app's runner, a script or a
  command line uses the runner layer alone, without a UI.
- **The worker module is the exception:** `runner/worker.py` imports only the standard
  library, because it runs on compute nodes, inside the solver's own Python.
  `tests/test_boundaries.py` checks it.
- **Nothing solver-specific in the library** (implementation guide §0). A solver enters only
  through the three hooks: the command, the version probe, the extra checks. A word such as
  `export`, `.comm` or `run_aster` belongs to the app, behind a hook.
- **The example drives the API.** Check each step's API against the fake solver of
  `examples/`. Add a public API only when it serves more than one use case, or when the
  example needs it. Build only what the first version needs (§18): a public API is harder to
  take back than to add.
- **Use what ComposeUI has (§5).** The app layer builds on ComposeUI's `Jobs`, `Task`,
  `SqliteDatabase`, `shared(...)` and `per_session(...)` databases and views. Do not write
  again what ComposeUI already offers. A need that ComposeUI lacks goes to its maintainer
  (§2), not into a local copy.
- **Keep the four states apart (§6):** execution, transfer, connection and request. The native
  state of a provider stays beside them. A dropped connection is a connection state, never a
  failed run. Load the `state-machines` skill before you add, change or review code that holds
  state over time: a run's states, the run folder's files, a booking, a queue, a retry, a
  ComposeUI job.
- **JSON for the files the companion writes, not TOML:** Python has no TOML writer, and
  `tomllib` needs Python 3.11.
- **The system's OpenSSH, as a process (§8, §17).** Never an SSH library: `~/.ssh/config`, the
  agent and `ControlMaster` work exactly, and the security code is never our own.
- **A library comes in an extra, for the stage that needs it, never in the base (§17).** Check
  a new library before it comes in: its last release, its upper bounds on other libraries, and
  its Python versions against ComposeUI's.
- **Security (§15).** No secrets in a message, an export or `remote.log`: no environment
  values, passwords or full standard input. Quote every value that goes into a remote command.
  Unpack retrieved results only with our member checks and `filter="data"`; without
  `tarfile.data_filter`, refuse the retrieval. There is no unsafe fallback.

## Code style

- `ruff` with `select = ["ALL"]` and line length 100; see `pyproject.toml` for the ignore list.
  Fix lint properly rather than adding `noqa`. A justified one says why, e.g.
  `# noqa: FBT001 (pytest parameter)`, or in a comment above it.
- `mypy` must pass in strict mode, with the extra checks in `pyproject.toml`. `pyright`
  (strict), `pyrefly` (strict preset) and `ty` (every rule an error) must also pass on the
  tests: they check `tests/`, and pyright also checks `src/composeui_hpc/__init__.py`, where it
  refuses a name of `__all__` that the file doesn't import. Fully type-annotate new code; the
  package ships `py.typed`. Mark each method that overrides a base class's method with
  `@override` from `typing_extensions`, below `@property` when the method has one.
- Every Python module starts with `from __future__ import annotations` (after its docstring).
  Ruff enforces it (`required-imports`, rule I002) and `make lint_fix` adds it to a new file.
  Annotations are then strings, so don't quote them.
- **Stay compatible with Python 3.9.** In the `attrs` classes that `cattrs` reads, use
  `Optional[...]`, `Union[...]` from `typing`, not `X | Y`: `cattrs` evaluates those
  annotations at runtime, and `X | Y` fails there on 3.9. Ruff's `UP007` and `UP045` are off
  for this reason. Elsewhere, `from __future__ import annotations` makes `X | Y` safe. No
  `match`, no parenthesized context managers, no `zip(strict=True)`, no `itertools.pairwise`,
  no `tomllib`.
- Import a field's type at run time in the module that defines the `attrs` class, not under
  `TYPE_CHECKING`: `attrs` resolves it there. Ruff knows (`runtime-evaluated-decorators` lists
  `attrs.define` and `attrs.frozen`). Define these classes at module level.
- **Domain classes are frozen `attrs` classes** (`@attrs.frozen`), with tuples instead of lists
  so they stay hashable. States are `enum.Enum`s with string values, as stored in the files.
- **Make an invalid state impossible to write; test only what a type can't see.** A test checks
  the cases it builds; mypy refuses the bad value everywhere. Three forms:
  - **A decision on an enum names each value, then calls `assert_never`** (`typing_extensions`).
    Never a `dict` or a `frozenset` of some values: a new value then takes a default without a
    word. Python 3.9 has no `match`: write one `if value is X:` per value. Coverage skips
    the `assert_never` line.
  - **Fields that are set together are one field:** one `Optional` class whose fields are
    required, not two `Optional` fields that must agree.
  - **Kinds with other fields are other classes,** not one class with `Optional` fields. When the
    caller handles each kind apart, return them apart (`StoredRuns.runs` and `.unreadable`), so
    that it needs no `isinstance`.

  A type sees one process. The files on a machine, the order between processes and a dropped
  connection still need the `state-machines` table and their tests. A type change to a public
  class changes the API: weigh it, and say so in its commit.
- Use one `cattrs.Converter` (`runner/serialization.py`), and give its hooks their type
  explicitly (`CONVERTER.register_structure_hook(cls, func)`) rather than as a bare decorator,
  which reads the annotation.
- Put imports only needed for typing under `if TYPE_CHECKING:`.
- Match the existing comment density: brief docstrings, comments explain *why*.

## Plan before you change the code

Before you change code, tests or documentation, give the user a plan and wait for their
approval. For a bug fix, the plan is the cause that you found, the fix, and its test.

The user does not have the code or the documents in mind. Write the plan so that they can judge
it without them:

- **Start from the situation, not from the code.** Say what the app's user sees and does, on
  which computer, such as "a tab of the web app starts a run on the machine `server`, and checks
  it every 30 s". Then show the problem on one real case: the lines of `examples/app.py`, a real
  run, what goes wrong. Only then name the classes and functions that change.
- **Explain each name in one line before you use it:** a class, a function, a state, a file, a
  rule, a skill, a git command. "`RunJobs`, the object that drives the runs of one tab" is
  enough.
- **Show each change that the user must judge with an example:** the app's code before and after,
  what the screen shows, the same case before and after.
- **Show each option in the same form,** the other options included, so that the user can compare
  them side by side. Compare them with the simplest option, which can be to change nothing.
- **Say why the steps come in this order.** Check what each step needs from the others: a test
  that a later step depends on comes first.
- **List the public names that the change adds or changes,** and the tests and the documents that
  it changes, with the `CHANGELOG.md` line.
- **Say what can't be checked before the merge,** and the limits that remain, each with its
  reason.
- **Check that each question is still needed.** Explaining it again often shows that one option is
  worse on every point, or that the decision can wait. Then drop the question.

Ask the plan's open questions as "Questions to the user" says. Once the user approves the plan,
do all of it, tests and documentation included, without asking again. Ask again only when the
work must leave the plan: another design, a public name that the plan did not name, a test or
a document that the plan did not name, or a finding that "Handle a finding" says to ask about.

## Handle a finding

A finding is a limit or a defect that you or a subagent found, while you plan, write or review. Two
kinds need no rating:

- **A broken rule in what the change adds or changes,** such as a rule of this file or of a skill,
  or a text or a screenshot that no longer matches the code: fix it.
- **A limit that the approved plan states:** the user decided it. Give it a line in the final
  report.

Rate each other finding, so that the work goes to what people meet:

1. **The scenario.** Say what the user of an app, or a developer who uses ComposeUI HPC, does to
   meet the problem, with a plausible app and machine. If you find no such scenario, say so.
2. **The likelihood** that real use meets it:
   - **Common:** normal use meets it, such as a run that shows the wrong state after each cancel.
   - **Occasional:** it needs a particular but credible situation, such as a connection that drops
     during a transfer, or a machine that restarts during a run.
   - **Rare:** it needs several coincidences, such as two computers that take over the same run in
     the same second while the connection drops, or you found no real use that meets it.
3. **The severity** if it happens. These are severe: lost results, a security hole, a wrong state or
   result that nothing signals, cores that stay booked, a run that nobody can stop, and an app that
   stops or stays blocked. An inconvenience is not.

Rate from the code and the scenario, not from how hard the fix is. When you hesitate between two
likelihoods, give the higher one. A test that fails by chance is common: CI runs it each time.

Then act on the rating, and on where the problem comes from:

| | The change made it, or made it worse | It was there before |
| --- | --- | --- |
| Common or occasional | Fix it | Fix it if the fix is small, else an issue |
| Rare and severe | Fix it if the fix is small, else ask the user | Fix it if the fix is small, else an issue |
| Rare and not severe | A line in the final report | A line in the final report |

- A fix is small when it changes a few lines, in a file that the change already touches, without a
  change of the API. The fix of a finding that was there before gets a commit of its own.
- When the table says to fix a finding and you can't, say what prevents it, and ask the user.
  "It takes long" and "the tests must run again" prevent nothing.
- Ask at once when the answer can change the design. Keep the other questions, and the issues to
  open, for one list. Give it after the last review and before the full test run, because a fix
  after the run needs a new run. Check the fixes that the user chooses from this list yourself, as
  after the second review. Give each one its scenario, its rating and your advice. Include the tests
  and the documents that a fix changes and that the plan did not name. Open the issues once the user
  agrees.
- Never open an issue for a security hole: issues are public. Tell the user only.

**Do each check that you can do before the pull request:** those of the plan and of the skills that
apply, and a try in the real app, such as in a browser, when the diff changes what its user sees or
does. "It takes long" and "the tests cover it" are no reasons to skip one. When something prevents a
check, tell the user before you ask to open the pull request. A check that only the CI can run waits
for the CI: look there that it ran and passed.

### Label an issue

An issue for a finding holds its scenario, its rating, its cause in the code and what a fix needs.
Search the open issues first. When the problem is already there, propose what to add, and open
nothing. Give an issue these labels:

- **Its kind:** `bug`, `enhancement`, `performance`, `documentation` or `tests`.
- **Its part:** `runner`, `app`, both, or no label when it is in neither.
- **Its likelihood:** `common`, `occasional` or `rare`.
- **Its severity:** `severe`, or no label.
- **Its origin:** `found in review`, for one that an agent found and no user reported.

## Have the diff reviewed by subagents

Before you report the work done, start subagents to review the branch's whole diff, not only the
last step. The diff includes the changes not committed yet: add the new files with
`git add -N <file>`, then use `git diff $(git merge-base origin/main HEAD)`. Give each subagent
the diff and its task, not your conclusions, so that it does not only confirm them.

- **One subagent per skill that applies, except `documentation-style`.** A skill applies when the
  diff changes what its description names, such as `state-machines` for a run's state, a lock or
  a ComposeUI job, and `test-audit` for a test. Skip the others.
- **One subagent for the documentation, also when the diff changes no document.** It checks that
  the documentation matches the code:
  - **The text.** It searches `README.md`, `ROADMAP.md`, `docs/`, the docstrings, the help texts,
    `CHANGELOG.md`, this file and `.agents/skills/` for each name and behavior that the diff
    changes, and reports the text that no longer matches the code.
  - **The screenshots.** When the diff changes what a view shows (a view, a label, a message, a
    state, `examples/app.py` or `docs/screenshots.py`), it finds the scenes of `docs/screenshots.py`
    that show it, opens their images in `docs/images/`, and reports each image that no longer
    matches the code, with its scene. It also checks the steps of the tutorial of
    `docs/getting-started.md` against the example app. Take the reported scenes again with
    `make screenshots SCENES="..."`. A scene that the diff doesn't change, but that was wrong before
    the branch, is a finding to rate. Then compare the new images with the old ones before you
    commit them: keep the old ones when they show the same.
  - **The changelog.** It reads the whole "Unreleased" section of `CHANGELOG.md`, and reports two
    lines that contradict each other or say the same change twice.

  It applies the `documentation-style` skill to the text that it reads.

Ask each subagent to rate its findings, as "Handle a finding" says. Then judge each finding
yourself, in the code: a subagent can be wrong.

- **Check that the problem is real.** Reject a finding only when it is false, or when it is a matter
  of taste that breaks no written rule.
- **Rate it yourself,** with your own scenario, likelihood and severity. Do not take the subagent's
  rating as it is: you know the change and what the user asked for, and it does not.
- **When the two ratings differ, look for the fact that explains it,** such as a caller that the
  subagent did not read. Without one, keep the higher rating.

Put each fix in the commit that it belongs to.

**Review twice at most, with one exception.** The first review reads the whole diff. Start the
second one only when a fix changes behavior or adds code. It reads those fixes only, with the
subagents whose skill they concern. After it, check your fixes yourself. The exception is the fix of
a finding that is common or severe: start a subagent again for it.

Report which subagents ran, what you fixed, which findings you rejected, with the reason, which ones
became an issue, and which ones you left, with a line for each. Give both ratings when they differ.

## Questions to the user

A question must make sense on its own, without the code open. Before a design question, write in
this order, in the same message as the question:

1. **The situation,** as the app's user sees it: who does what, on which computer.
2. **The problem,** with one concrete example: real paths, a real run, what goes wrong. Say who
   needs the change, and what happens if we do nothing.
3. **The choices,** each as what it changes for the user or the app's developer. For an API, show
   the calling code before and after.
4. **Your recommendation,** its reason and its cost.

- Ask one question at a time. Don't list the later ones. The list of findings of "Handle a finding"
  is the exception.
- Explain a class, a state or a function before you use its name.
- Repeat what the question needs: don't write "point 3" or "option B" alone.
- When a request goes against a written rule (`ROADMAP.md`, the guide, this file), say so first.
  Recall the rule in plain words, in the user's language: what it allows today, its reason if
  one is written, and what would change. A quote or a "§N" alone is not enough.
- If the user doesn't understand, don't rephrase the choices. Start again from the situation, and
  check that the question is still needed.

## Permission for documentation and tests

- Ask the user for explicit permission before creating, editing, moving, or deleting
  documentation or tests.
- Permission to implement a feature or fix a bug does not authorize documentation or test
  changes. Ask first when those changes are needed by the rules below.
- A plan or a fix that the user approves covers its tests and documentation, when the proposal
  names them. Ask again only for a change that the proposal did not name.

## Testing

Load the `test-audit` skill before you write, change or review a test. The test levels and the
cases already known to matter are in `ROADMAP.md` §16.

- Every behavior change needs a test in `tests/`.
- `make test` runs the tests in parallel, a worker per CPU (pytest-xdist): a test must not
  depend on another's state or order.
- **The documentation's samples run in `tests/test_docs.py`.** A `python` block of `README.md`
  or `docs/` runs there, or follows `<!-- not run -->`. The `documentation-style` skill says
  how to write one.
- `make test` fails below 100% coverage of lines and branches (`fail_under` in
  `pyproject.toml`). A new line or branch comes with its test, or with a `# pragma: no cover` or
  `# pragma: no branch` that says why no test reaches it.
- **No network in the ordinary tests.** The fake `ssh` of `composeui_hpc.testing`, and later the
  fake `wsl.exe` of `tests/fake/` (§16), play the machine in a temporary folder, and a test makes
  them fail in a given way. Tests that need the `sshd` image, the SLURM image
  or ComposeUI are marked, and skip without it.
- **TLA+ specs:** when you change code that a spec of `specs/` models, change the spec in the same
  commit and run `make specs`. `Bookings.tla` models the core bookings and the start of a run:
  `runner/bookings.py`, `runner/bookings_remote.py`, and `launch` in `runner/providers/plain.py`.
  It models how a run's end frees its cores too: `chpc_finish` of `run.sh` in
  `runner/runfolder.py`, and `cancel` and `remove` in `runner/providers/plain.py`.
  `RunFolder.tla` models a run folder from its send to its removal: `run.sh` in
  `runner/runfolder.py`, and `send`, `launch`, `cancel`, `take_over` and `remove` in
  `runner/providers/plain.py`.
  `Records.tla` models what the apps of two computers record of a run: the send, Open, the check,
  the takeover and the clicks of `app/jobs.py`, `app/checks.py`, and the rules of `app/records.py`.
  It models the attempts that the machine refuses too: `_CREATE` in `runner/runfolder.py`, and the
  `NEVER_SENT` file that `remove` leaves in `runner/providers/plain.py`.
  `Retries.tla` takes the same steps with a second attempt.
  `Retrieval.tla` models the files of an ended run, from its machine to the studies: the retrieval,
  the takeover, `relocate`, the copies and their claims in `app/jobs.py`, `note_before` in
  `app/records.py`, and `retrieve`, `take_over` and `remove` in `runner/providers/plain.py` and in
  `runner/windows/provider.py`, and `refresh_results` in `runner/slurm_remote.py`.
  `TwoApps.tla` takes the same steps with a second app on the computer. The recorders of these two
  run on both providers.
  `Queue.tla` models the line of the runs that wait for their cores: `read_states` and
  `_launch_line` in `app/checks.py`, `_launch` in `app/jobs.py`, and `move_ahead` and
  `started_next` in `app/records.py`.
  `MachineEdit.tla` models the edit of a machine while a job makes a run hold it:
  `refuse_changed` in `app/checks.py`, its callers there and in `app/jobs.py`, `withdraw` and
  `put_back` in `app/records.py`, and `check_change`, `load_machines` and `update_machines` in
  `runner/machines.py`.
  `RunEnd.tla` models the end of a run and the state that shows it: `run.sh` in
  `runner/runfolder.py`, `runner/watch_remote.py`, `cancel` and `_STATES` in
  `runner/providers/plain.py`, and `folder_state` in `runner/providers/shared.py`.
  `SlurmStart.tla` models the submission of a run to a SLURM cluster, its cancel and its removal:
  `launch`, `cancel`, `settle` and `over` in `runner/slurm_remote.py`, and `_CLAIM` in
  `runner/runfolder.py`.
  `SlurmEnd.tla` models the end of such a run and the state that shows it: `slurm_script` in
  `runner/runfolder.py`, `runner/watch_remote.py`, `states`, `note_end`, `use_noted_end`,
  `end_doubt` and `end_jobs` in `runner/slurm_remote.py`, and `_state` in
  `runner/providers/slurm.py`. Their recorders run on the fake SLURM of `composeui_hpc.testing`.
  `WindowsStart.tla` models the start of the runs of this computer under Windows, their bookings and
  their removal: `_begin` in `runner/windows/watcher.py`, `runner/windows/bookings.py`, and `cancel`
  and `_remove` in `runner/windows/provider.py`.
  `WindowsEnd.tla` models the end of such a run: `_Run` in `runner/windows/watcher.py`, and
  `cancel`, `_end_instead` and `_observe` in `runner/windows/provider.py`. Their recorders run on
  the fake Windows of `tests/windows/fake.py`.
  - The spec's `.cfg` records what checking it finds (`\* checked: N distinct states, depth D`).
    Change the line with the spec: a checker that misses states passes a broken spec.
  - The `specs/*_traces.py` record runs of the real code, and everystate checks that the spec allows
    each. When it refuses one, the spec no longer describes the code: fix the spec or the code, not
    the trace.
- **Provider contract tests** run the same tests on each provider: start, states, cancel, take
  over.
- **Wait for the work, not for a time.** A test that reads what another process or thread does
  waits for that state explicitly, never for a fixed sleep: a slow CI runner fails it.
- Concurrency coverage must not depend on scheduling. Explicitly arrange and verify the
  waiting, cancellation, or cleanup state that a test protects, such as two bookings at once.
- Use a Hypothesis property test for a rule of a pure function, such as the parsing of a core
  list, or when two implementations must agree. Pin each input that found a bug with
  `@example(...)`, and break the code to show the property fails.
- The client-side tests (paths, names, tar, help texts) must also pass on Windows.
- While you work, run the tests of the files that you change and of what depends on them. Run
  `make format lint_fix` before a commit. The type checks and the whole suite run on GitHub before
  the pull request (see "Check the branch on GitHub").

## Documentation

Load the `documentation-style` skill before you write or review documentation: `README.md`,
`ROADMAP.md`, `docs/`, `CHANGELOG.md`, docstrings, the runner's help texts, this file, or a
skill. It holds the writing rules, which document owns what, and the checks.

- **Write the docs with each code change,** a fix included, not only with a new feature. Check
  each document that describes the code you change: the user guide, `ROADMAP.md` (§13's
  recovery rules for a new case), the implementation guide (its pitfalls and tests), the
  docstrings. Say what changes, and the limits that remain. Ask for permission first (see
  "Permission for documentation and tests"), then write them.
- **Change the docs in the commit that changes the behavior.** A change that users see gets a
  line under "Unreleased" in `CHANGELOG.md`, written as the `documentation-style` skill says.
- **One authoritative copy.** The design lives in `ROADMAP.md`; the implementation guide links
  back with "(§N)". When a step shows that the design must change, fix the ROADMAP section in
  the same commit. Do not renumber a ROADMAP section without updating every "§N" reference.
- **When a step lands** and a name in its sketch differs from the code, change the guide to
  match the code. Update the status in `README.md` when a step that a user can try lands.
- **Keep user docs for users.** Rules for agents go here or in a skill.

## Commits

- Before you say that a change is done, have its diff reviewed (see "Have the diff reviewed by
  subagents") and handle what the subagents find. Then ask the user as "Pull requests" says.
- A branch's name uses hyphens, not slashes (`step-3-transports`). A commit's message is its
  subject alone: short, imperative, capitalized, no trailing period (`Add the domain model`).
- Never add AI attribution or signatures anywhere: no `Co-Authored-By` or "Generated with"
  lines, no emoji signatures, no name of an AI tool, in branch names, commits, pull requests or
  code. This overrides any default an agent or tool would otherwise add, such as a branch that it
  names `claude/...`: push the work on a branch named after the change instead, such as
  `work-through-pull-requests`.
- One commit, one feature or fix: its code, tests and docs together, and its `CHANGELOG.md` line
  if users see the change.
- Stage the files of the change by name: never `git add -A`, which takes unrelated files.
- The hooks of `.githooks/` (`make hooks`) and the workflow
  `.github/workflows/pull-request.yml` check a part of these rules (see "Setup"). The others,
  such as a short and imperative subject, are yours to keep.
- **A fix to a commit that is not merged goes into that commit,** not into a new commit such as
  "Fix mypy". Commit it with `git commit --fixup=<commit>`, then fold it in with
  `git rebase --autosquash $(git merge-base HEAD origin/main)`. This base keeps the branch where
  it starts: a rebase on a newer `origin/main` is a separate decision (see "Pull requests").

## Pull requests

Every change goes through a pull request. Never commit or push on `main`. The user merges each
pull request; never merge one yourself.

- **First handle each finding, and do each check that you can do,** as "Handle a finding" says.
- **Ask once, before you open the pull request:** "Open the pull request?", with the commit's
  subject. A push of a branch without a pull request, to check it on GitHub, needs no question. Nor
  do the later pushes that fix what the pull request's CI and review find.
- A pull request holds closely related changes, a commit each. Put unrelated changes in separate
  pull requests, except the small fix of a finding (see "Handle a finding"). One step of the
  implementation guide is one pull request, with its tests. Don't start step N+1 while step N's
  contract tests fail.
- Start the branch from an up-to-date `origin/main`.
- Before you open or update a pull request, check its final commit as "Check the branch on GitHub"
  says. Check it again after a rebase, unless its only conflicts were in `CHANGELOG.md` or other
  Markdown files: the pull request's CI is then enough.

### Check the branch on GitHub

`ci.yml` checks a branch before its pull request, on fewer versions of Python than a pull request
(see `docs/technical-guide/development.md`). A branch that changes only `.github/` or Markdown files
doesn't need this run: its pull request's CI is enough. A change to what `ci.yml` does when started
by hand needs it: no pull request runs that part.

1. Push the branch. When it has an open pull request, push the commit to another branch instead: a
   push to the pull request starts its whole CI.
2. Start the run with `gh workflow run ci.yml --ref <branch>`. Find it with
   `gh run list --workflow ci.yml --branch <branch> --event workflow_dispatch --json databaseId,headSha,status`,
   and check that `headSha` is the commit to test.
3. Wait with a command in the background that ends at the first job that fails, or when the run
   ends:
   `until gh run view <run-id> --json status,jobs -q '.status, .jobs[].conclusion' | grep -qxE 'completed|failure'; do sleep 60; done`.
   Read the failed job's log with `gh run view <run-id> --log-failed`, or with
   `gh api repos/{owner}/{repo}/actions/jobs/<job-id>/logs` while the run goes on.
4. Fix the cause in the commit that it belongs to, push, and start the run again. The new run
   cancels the older one.

The job `macos` can wait a long time for a Mac, and "Checks started by hand" waits for it. When
every other job passed, don't wait for these two, unless the change touches how files are put on the
disk (`runner/transfers.py`). Say so when you ask to open the pull request. When GitHub finds no
Mac, it cancels `macos` and shows the whole run as failed: read the result of "Checks started by
hand", which passes in that case.

### Wait for the pull requests that conflict

Each push to a pull request runs the whole CI: the tests on each Python from 3.9 to 3.15, the
end-to-end tests on the `sshd` image, and the checks of the branch and its commits. `main` does not
require an up-to-date branch, so a pull request without a conflict merges as it is. A conflict makes
the pull request that merges second rebase and run the CI again. Before you open or update a pull
request, find the open pull requests that conflict with your branch, and wait for them:

1. List the pull requests that are not drafts and were updated in the last 7 days:
   `gh pr list --search "draft:false updated:>=$(date -d '7 days ago' +%F)" --json number,headRefName`.
   Leave out the one of your branch. The author does not tell them apart: the same GitHub account
   opens every pull request.
2. Test each with `git fetch origin pull/N/head`, then
   `git merge-tree --write-tree --name-only --no-messages FETCH_HEAD HEAD`. This command merges
   the two branches without changing a file. It exits with 1 on a conflict, and lists the files
   in conflict after the tree's id. Trust the exit code, not the list: a conflict can list no
   file.
3. When only `CHANGELOG.md` conflicts, move your line next to a line on the same topic (see the
   `documentation-style` skill), and test again.
4. When another file conflicts, tell the user which pull request you wait for. Wait with a command
   in the background that ends when the pull request is merged or closed, such as
   `until gh pr view N --json state -q .state | grep -qxE 'MERGED|CLOSED'; do sleep 120; done`.
   Then run `git fetch origin` and `git rebase origin/main`, and check the branch on GitHub again.
   When the pull request is still open after a day, tell the user and stop waiting.

When your pull requests depend on each other, open one at a time in the same way: push the next
once the previous one merges.

### Follow the CI until it passes

After you push, follow the pull request's CI until it passes, or until each failure left is one
that the branch does not cause. Keep the session open until then: in WSL, no event from GitHub
reaches the agent. Only the end of a command in the background does.

- **Wait with a command in the background,** not with a sleep in the foreground:
  `gh pr checks N --watch --fail-fast`. It ends at the first failure, or when every check passes.
  Just after a push, it can end at once with "no checks reported": the runs don't exist yet.
  Then start it again. The checks of a run started by hand on the same commit can show there too:
  cancel that run if it still goes on, and tell its checks apart with
  `gh pr checks N --json name,event,bucket,link`.
- **On a failure,** find the run's id in the link that `gh pr checks N --json name,bucket,link`
  gives (`.../actions/runs/<run-id>/job/<job-id>`), and read the log with
  `gh run view <run-id> --log-failed`. Fix the cause in the commit that it
  belongs to (see "Commits"), check the fix as "Check the branch on GitHub" says, push with
  `git push --force-with-lease`, and wait again. `--force-with-lease` refuses the push if the
  branch on GitHub changed since your last fetch.
- **When a check fails for an unrelated reason,** such as a flaky test, show that `main` fails the
  same way before you say so.
- **Review comments** are handled in the same way: a fix in its commit, then a push.

### Title and body

- The title is the commit's subject, or for several commits, one subject that covers them. The
  body says what was wrong or missing, what changes, and which tests cover it, commit by commit,
  without AI attribution (see "Commits").
- Write the body for a reviewer who did not see the conversation, not as a reply to the user:
  no "I", "you", "as asked" or "as discussed". Describe the code and its behavior, in the style
  of the documentation (see the `documentation-style` skill).
