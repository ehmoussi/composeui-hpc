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
the metrics that a solver reports (step 21), the inputs that a machine keeps (step 22), and their
tests.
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
    login.py       # the login of a person: a password, a code, the connection kept (built)
    keys.py        # the installation of the user's key (built)
    providers/     # the protocol, plain machine, slurm (built); later psij and submitit
                   # (shared.py: what the providers share)
    slurm.py       # the options of sbatch, and the command of slurm_remote.py (built)
    slurm_remote.py  # the script that drives SLURM, run by the login node's python3 (built)
    windows/       # the provider of this computer under Windows, and its watcher (built)
    runfolder.py   # run.sh, request.json, the folder's creation (built)
    watch_remote.py  # watch.py of the run folder, run by the machine's python3 (built)
    transfers.py   # file lists, tar streams and their checks, the queue (built)
    inputs.py      # the big inputs that a machine keeps for the next runs (built)
    inputs_remote.py  # the script that keeps and gives them, run by the machine's python3 (built)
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
                   # selector.py, resources.py, preview.py, details.py, progress.py, kept.py,
                   # texts.py)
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

## Start with the TLA+ spec

When a change needs a TLA+ spec, start with the spec, without being asked: before the plan, the code
and the tests. The model checker then finds a wrong order of events while the design is still easy
to change.

- **A change needs a spec** when several actors read or change the same state, and a wrong order of
  their steps can lose results, start a run twice, show a wrong state, or leave a file, a process or
  a booking behind. The actors can be two apps, two computers, two jobs of an app, or a run and its
  cancel. They can also be one process that a crash or a dropped connection interrupts, and the
  cleanup or the retry that comes after it. For example, a cleanup removes a file that a run is
  about to read.
- **It needs none** for a pure function, a view, a text, or a state that a single thread reads and
  changes and that no interruption leaves half done. Nor does a change to code that a spec models,
  when the steps and their order stay the same. When you hesitate, write the table of the
  `state-machines` skill: the change needs a spec when a "cannot happen" or an "ignore" of the table
  relies on an order between actors, and a wrong answer there has one of the effects above.
- **Extend the spec that models this state,** if there is one ("Testing" lists them). Else write a
  new one, with its `.cfg`. For a bug, first make the checker find it in the spec.
- **Turn off each rule that the design relies on,** with a constant such as `OneCommand` of
  `specs/Bookings.cfg`: the check must then fail. Else the rule isn't needed, or the spec doesn't
  check it.
- **Check a draft alone,** with `specs/vendor/everystate-*/everystate -config specs/Name.cfg
  specs/Name.tla`. `make specs` downloads everystate. It also compares the specs with the code, so
  it can fail until the code follows the new design.
- **A draft needs no permission.** Commit it with the code, once the plan is approved. The plan says
  in plain words what the spec checks, which wrong orders the checker found, how the design avoids
  them, and what the spec leaves out. For a new spec, it also names the recorder to add to
  `RECORDERS` of `specs/check_specs.py`, and the documents that describe the specs. When the change
  touches code that holds state over time and needs no spec, the plan says why in one line.
- **Refine the spec while you write the code.** When the code needs a step, a state or a failure
  that the spec doesn't have, change the spec and check it again, then write the code. "Testing"
  says how to keep the spec true to the code.

## Plan before you change the code

Before you change code, tests or documentation, give the user a plan and wait for their
approval. For a bug fix, the plan is the cause that you found, the fix, and its test. Only the draft
of a TLA+ spec comes before the plan (see "Start with the TLA+ spec").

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
- **Say what can't be checked before the merge,** with the reason.
- **State the limitations that you can't remove in this change,** each with what prevents it. Remove
  the others.
- **Check that each question is still needed.** Explaining it again often shows that one option is
  worse on every point, or that the decision can wait. Then drop the question.

Ask the plan's open questions as "Questions to the user" says. Once the user approves the plan,
do all of it, tests and documentation included, without asking again. Ask again only when the
work must leave the plan: another design, a public name that the plan did not name, a test or
a document that the plan did not name, or a finding that "Handle a finding" says to ask about.

## Handle a finding

A finding is a defect, a limitation or a slowness that you or a subagent found, while you plan,
write or review, also when your work has nothing to do with it.

- **Fix it** when the fix is small. Fix it too when your change made the problem or made it worse,
  unless the problem is both rare and not severe. The fix of a problem that was there before gets a
  commit of its own. "It takes long" and "the tests must run again" are no reasons to leave one.
- **A fix is small** when it changes a few lines, in a file that the change already touches, without
  a change of the API.
- **Ask the user first** only when the fix has a tradeoff, such as a change of the API, a behavior
  lost or something else made slower, when something prevents it, or when another rule or a skill
  says to propose it first.
- **Else propose an issue,** with your advice. The user decides. A limitation that the approved
  plan states is decided already: don't propose it again.
- **Rare** means that real use needs several coincidences to meet it, such as two computers that
  take over the same run in the same second while the connection drops, or that you found no real
  use that meets it. One credible situation, such as a connection that drops during a transfer or a
  machine that restarts during a run, is not rare. Nor is a broken rule of this file or of a skill,
  a text or a screenshot that no longer matches the code, or a test that fails by chance: CI runs it
  each time. When you hesitate, it is not rare.
- **Severe** means lost results, a security hole, a wrong state or result that nothing signals,
  cores that stay booked, a run that nobody can stop, or an app that stops or stays blocked.
- **Only suspected:** check it. When the check is long and the problem isn't in your change, propose
  an issue that says what to check. Don't change code before the check.
- **Ask at once when the answer can change the design.** Keep the other questions, and the issues to
  open, for one list, after the last review and before you ask to open the pull request. Say for
  each one what a user does to meet it, and your advice. Name the tests and the documents that a fix
  changes and that the plan did not name. Open the issues once the user agrees.
- **Never open an issue for a security hole:** issues are public. Tell the user only.

**Do each check that you can do before the pull request:** those of the plan and of the skills that
apply, and a try in the real app, such as in a browser, when the diff changes what its user sees or
does. "It takes long" and "the tests cover it" are no reasons to skip one. When something prevents a
check, tell the user before you ask to open the pull request. A check that only the CI can run waits
for the CI: look there that it ran and passed.

### Label an issue

An issue for a finding holds what a user does to meet it, its likelihood and severity, its cause in
the code and what a fix needs. Search the open issues first. When the problem is already there,
propose what to add, and open nothing. Give an issue these labels:

- **Its kind:** `bug`, `enhancement`, `performance`, `documentation` or `tests`.
- **Its part:** `runner`, `app`, both, or no label when it is in neither.
- **Its likelihood:** `common` when normal use meets it, `occasional` when it needs a particular but
  credible situation, such as a connection that drops during a transfer, or `rare`.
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
    the branch, is a finding to handle. Then compare the new images with the old ones before you
    commit them: keep the old ones when they show the same.
  - **The changelog.** It reads the whole "Unreleased" section of `CHANGELOG.md`, and reports two
    lines that contradict each other or say the same change twice.

  It applies the `documentation-style` skill to the text that it reads.

Check each finding yourself, in the code: a subagent can be wrong. Reject one only when it is false,
or when it is a matter of taste that breaks no written rule. Then handle it as "Handle a finding"
says.

Put each fix in the commit that it belongs to.

**Review twice at most, with one exception.** The first review reads the whole diff. Start the
second one only when a fix changes behavior or adds code. It reads those fixes only, with the
subagents whose skill they concern. After it, check your fixes yourself. The exception is the fix of
a finding that is severe or not rare: start a subagent again for it.

Report which subagents ran, what you fixed, which findings you rejected, with the reason, and which
ones you propose as an issue.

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
  documentation or tests. The draft of a TLA+ spec needs none (see "Start with the TLA+ spec").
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
  `Inputs.tla` models the inputs that a machine keeps: `runner/inputs.py`,
  `runner/inputs_remote.py`, `send` and `remove_kept_inputs` in `runner/providers/plain.py`, and
  the `send_id` of `create_run_folder` in `runner/runfolder.py`.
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
  `Login.tla` models the connection that a person opens to a machine that asks for a password, and
  that every app of the computer uses: `runner/login.py`, `runner/keys.py`, and `login_mark`,
  `SSHTransport.options` and `key_is_enough` in `runner/transport/ssh.py`.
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
  `make format lint_fix` before a commit. The whole suite runs once, in the pull request's CI: don't
  run it before (see "Test before you push").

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
  subject, once the tests of "Test before you push" pass. The later pushes, which fix what its CI
  and its review find, need no question.
- A pull request holds closely related changes, a commit each. Put unrelated changes in separate
  pull requests, except the small fix of a finding (see "Handle a finding"). One step of the
  implementation guide is one pull request, with its tests. Don't start step N+1 while step N's
  contract tests fail.
- Start the branch from an up-to-date `origin/main`.
- When pull requests depend on each other, open one at a time. Push the next once the previous one
  merges, rebased on `origin/main` and tested again.
- Of two pull requests that conflict, the one with the lower number goes first. Rebase yours on the
  other's branch at once, and open it as a draft on `main`. Rebase it again when that branch
  changes. Once the other merges, rebase only your commits on `origin/main`, push, and take yours
  out of draft. A pull request without a conflict merges as it is, also when `main` has moved.
- After you push, follow the pull request's CI until it passes, or until each failure left is one
  that the branch does not cause. Fold each fix into the commit that it belongs to, test it as "Test
  before you push" says, push with `git push --force-with-lease`, and follow the CI again. Review
  comments are handled in the same way.
- When a check fails for an unrelated reason, such as a flaky test, show that `main` fails the same
  way before you say so.

### Test before you push

The pull request's CI is the whole suite: the tests on Linux with each Python from 3.9 to 3.15, a
part of them on Windows and macOS, the end-to-end tests, a real SLURM, the specs, the type checks
and the documentation's build. Don't run the whole suite before it, here or on GitHub. Before you
push, run here:

- the tests of the files that you changed and of what depends on them;
- `make mypy` after a change to Python code, and `make pyright pyrefly ty` after a change to
  `tests/` or to the package's `__init__.py`;
- `make specs` after a change to `specs/` or to the code that a spec models;
- `make docs` after a change to `docs/`, the README, `CHANGELOG.md` or a docstring, and
  `make docs docs_release` after a change to `docs/conf.py`, `docs/_static/` or `docs/_templates/`,
  which the pages of the latest release use too.

Run them again after a rebase, unless its only conflicts were in `CHANGELOG.md` or other Markdown
files. Then push to the pull request's own branch, also when it is already open: the new run cancels
the older one.

Start `ci.yml` by hand, with `gh workflow run ci.yml --ref <branch>`, only to test a change to what
it does when started by hand: no pull request runs that part.

### Title and body

- The title is the commit's subject, or for several commits, one subject that covers them. The
  body says what was wrong or missing, what changes, and which tests cover it, commit by commit,
  without AI attribution (see "Commits").
- Write the body for a reviewer who did not see the conversation, not as a reply to the user:
  no "I", "you", "as asked" or "as discussed". Describe the code and its behavior, in the style
  of the documentation (see the `documentation-style` skill).
