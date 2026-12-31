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

## Skills

Load the skill of `.agents/skills/` before you start the work that it covers, and again in a new
session. It holds rules that this file doesn't repeat.

| Before you | Load |
| --- | --- |
| Change code that holds state over time: a run's states, the run folder's files, a booking, a queue, a retry, a ComposeUI job, or a TLA+ spec of `specs/` | `state-machines` |
| Write, change or review a test | `test-audit` |
| Report a change as done, or decide what to do with a problem that you found | `review-findings` |
| Push a branch, or open, rebase or follow a pull request | `pull-request` |
| Write or review documentation: `README.md`, `ROADMAP.md`, `docs/`, `CHANGELOG.md`, a docstring, a help text of the runner, this file or a skill | `documentation-style` |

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
  failed run.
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
  a booking behind. An actor can be an app, a computer, a job, a run, its cancel, or the cleanup
  that follows a crash or a dropped connection.
- **It needs none** for a pure function, a view, a text, or a state that a single thread changes and
  that no interruption leaves half done. When you hesitate, the `state-machines` skill says how to
  decide.
- **A draft needs no approval.** Load the `state-machines` skill to write it. The plan then says
  what the spec checks and which wrong orders it found. When the change touches code that holds
  state over time and needs no spec, the plan says why in one line.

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
do all of it without asking again. Never ask for permission to change tests or documentation: write
those that the change needs, also when the plan did not name them. Ask again only when the work must
leave the plan: another design, a public name that the plan did not name, or a finding that the
`review-findings` skill says to ask about.

Before you report the work done, load the `review-findings` skill, and have the branch's whole diff
reviewed by subagents as it says. Each time you or a subagent find a defect, a limitation or a
slowness, also outside your work, decide with this skill whether to fix it or to propose an issue.
Don't leave it as a remark. Never open an issue for a security hole, as issues are public: tell the
user only.

## Questions to the user

A question must make sense on its own, without the code open. Before a design question, write in
this order, in the same message as the question:

1. **The situation,** as the app's user sees it: who does what, on which computer.
2. **The problem,** with one concrete example: real paths, a real run, what goes wrong. Say who
   needs the change, and what happens if we do nothing.
3. **The choices,** each as what it changes for the user or the app's developer. For an API, show
   the calling code before and after.
4. **Your recommendation,** its reason and its cost.

- Ask one question at a time. Don't list the later ones. The list of findings of the
  `review-findings` skill is the exception.
- Explain a class, a state or a function before you use its name.
- Repeat what the question needs: don't write "point 3" or "option B" alone.
- When a request goes against a written rule (`ROADMAP.md`, the guide, this file), say so first.
  Recall the rule in plain words, in the user's language: what it allows today, its reason if
  one is written, and what would change. A quote or a "§N" alone is not enough.
- If the user doesn't understand, don't rephrase the choices. Start again from the situation, and
  check that the question is still needed.

## Testing

Load the `test-audit` skill before you write, change or review a test. It holds the gate that a new
test passes, and says which test owns which behavior. The rules of every change:

- Every behavior change needs a test in `tests/`.
- A test must fail without the change that it protects. Break the code to see it.
- A test that reads what another process or thread does waits for that state, never for a fixed
  sleep: a slow CI runner fails it. It must not depend on another test's state or order.
- `make test` fails below 100% coverage of lines and branches. A new line comes with its test, or
  with a `# pragma: no cover` or `# pragma: no branch` that says why no test reaches it.
- No network in the ordinary tests: the fake `ssh` of `composeui_hpc.testing` plays the machine.
- The client-side tests (paths, names, tar, help texts) must also pass on Windows.
- When you change code that a TLA+ spec of `specs/` models, change the spec in the same commit and
  run `make specs`. To know whether one does, search the names that you change in
  `.agents/skills/state-machines/specs.md`.
- While you work, run the tests of the files that you change and of what depends on them. Run
  `make format lint_fix` before a commit. The whole suite runs once, in the pull request's CI: don't
  run it before.

## Documentation

Load the `documentation-style` skill before you write or review documentation: `README.md`,
`ROADMAP.md`, `docs/`, `CHANGELOG.md`, docstrings, the runner's help texts, this file, or a
skill. It holds the writing rules, which document owns what, and the checks.

- **Write the docs with each code change,** a fix included, not only with a new feature. Check
  each document that describes the code you change: the user guide, `ROADMAP.md` (§13's
  recovery rules for a new case), the implementation guide (its pitfalls and tests), the
  docstrings. Say what changes, and the limits that remain.
- **Change the docs in the commit that changes the behavior.** A change that users see gets a
  line under "Unreleased" in `CHANGELOG.md`, written as the `documentation-style` skill says.
- **One authoritative copy.** The design lives in `ROADMAP.md`; the implementation guide links
  back with "(§N)". When a step shows that the design must change, fix the ROADMAP section in
  the same commit. Do not renumber a ROADMAP section without updating every "§N" reference.
- **When a step lands** and a name in its sketch differs from the code, change the guide to
  match the code. Update the status in `README.md` when a step that a user can try lands.
- **Keep user docs for users.** Rules for agents go here or in a skill.

## Commits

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
  it starts: a rebase on a newer `origin/main` is a separate decision (see the `pull-request`
  skill).

## Pull requests

- Every change goes through a pull request. Never commit or push on `main`. Never merge a pull
  request: the user merges it.
- **Ask once, before you open the pull request:** "Open the pull request?", with the commit's
  subject. The later pushes, which fix what its CI and its review find, need no question.
- Load the `pull-request` skill before you push, open, rebase or update one. It holds the tests to
  run first, and what to do with two that conflict.
