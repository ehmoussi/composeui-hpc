# AGENTS.md

ComposeUI HPC is a companion library of ComposeUI. It runs an app's computations on another
machine, detached: on a Linux machine over SSH, in WSL, on this computer, and later on a
cluster's scheduler. The app follows the run, closes, and finds the run again when the study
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
Windows (step 17), and their tests.
Some of the layout below is planned, not built: the worker module, the command line, WSL and
SLURM.

## Setup

- Package manager: [uv](https://docs.astral.sh/uv/). Python `>=3.9` (`.python-version` pins
  3.9, so that you develop on the oldest version).
- Install everything needed for development:

  ```bash
  uv sync --group dev --all-extras   # extras: ui (ComposeUI, from its git main branch)
  ```

- Always run tools through `uv run` (or the `make` targets below), never a global Python.

## Commands

```bash
make format    # ruff format
make lint      # ruff check
make lint_fix  # ruff check --fix
make mypy      # mypy strict on the composeui_hpc and tests packages, all extras installed
make pyright   # pyright strict on the tests only
make pyrefly   # pyrefly, strict preset, on the tests only
make ty        # ty, every rule an error, on the tests only
make check     # format + lint_fix + mypy + pyright + pyrefly + ty
make test      # pytest in parallel (pytest-xdist), with coverage of src/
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
  runner/          # the runner layer: attrs and cattrs only, no ComposeUI (built: __init__.py)
    model.py       # machines, environments, requests, runs, states (built)
    serialization.py  # the one cattrs Converter and its hooks, format versions (built)
    cores.py       # core lists in taskset syntax: pure functions (built)
    machines.py    # machines.json, export and import, a study's choice (built)
    transport/     # ssh, local, error kinds, remote.log (built); later wsl
    providers/     # the protocol, plain machine (built); slurm, later psij and submitit
    runfolder.py   # run.sh, request.json, the folder's creation (built)
    transfers.py   # file lists, tar streams and their checks, the queue (built)
    bookings.py    # cores under flock, the queue of waiting runs (built)
    bookings_remote.py  # the booking script, run by the machine's python3 (built)
    check.py       # Test connection and its help (built)
    hooks.py       # the app's version probe and checks (built)
    worker.py      # report_progress, report_metrics: standard library only
  testing/         # the fake ssh, for these tests and the apps' (built: __init__.py, _ssh.py,
                   # and ssh_errors/, what OpenSSH prints)
  app/             # the app layer on ComposeUI, `ui` extra (built: __init__.py)
    records.py     # RunRecords (built)
    jobs.py        # the ComposeUI jobs that drive the runner (built)
    views/         # the views (built: runs.py, machines.py, connection.py, transfers.py,
                   # selector.py, resources.py, preview.py, details.py, texts.py)
  cli.py           # the `composeui-hpc` command
examples/          # the reference app (built: app.py) and its fake solver (built: solver.py)
tests/             # unit, transport, provider contract (built: contract/), records and jobs
                   # (built: app/), composeui, end to end (built: sshd/)
  fake/            # later wsl.exe
docs/              # the implementation guide; later the user guide
```

## Architecture rules

- **Two layers (§4).** `composeui_hpc.runner` never imports `composeui` or
  `composeui_hpc.app`. `tests/test_boundaries.py` checks it. An app's runner, a script or a
  command line uses the runner layer alone, without a UI.
- **The worker module is the exception:** `runner/worker.py` imports only the standard
  library, because it runs on compute nodes, inside the solver's own Python. A test checks it
  when the module lands.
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
- **Keep the four states apart (§6):** execution, transfer, connection and the native state of
  a provider. A dropped connection is a connection state, never a failed run. Load the
  `state-machines` skill before you add, change or review code that holds state over time:
  a run's states, the run folder's files, a booking, a queue, a retry, a ComposeUI job.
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
  tests: they check only `tests/`. Fully type-annotate new code; the package ships `py.typed`.
  Mark each method that overrides a base class's method with `@override` from
  `typing_extensions`, below `@property` when the method has one.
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

## Questions to the user

A question must make sense on its own, without the code open. Before a design question, write in
this order, in the same message as the question:

1. **The situation,** as the app's user sees it: who does what, on which computer.
2. **The problem,** with one concrete example: real paths, a real run, what goes wrong. Say who
   needs the change, and what happens if we do nothing.
3. **The choices,** each as what it changes for the user or the app's developer. For an API, show
   the calling code before and after.
4. **Your recommendation,** its reason and its cost.

- Ask one question at a time. Don't list the later ones.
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
- `make test` fails below 100% coverage of lines and branches (`fail_under` in
  `pyproject.toml`). A new line comes with its test, or with a `# pragma: no cover` that says
  why no test reaches it.
- **No network in the ordinary tests.** The fake `ssh` of `composeui_hpc.testing`, and later the
  fake `wsl.exe` of `tests/fake/` (§16), play the machine in a temporary folder, and a test makes
  them fail in a given way. Tests that need the `sshd` image or ComposeUI are marked, and skip
  without it.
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
- `make check test` must be clean before committing.

## Documentation

Load the `documentation-style` skill before you write or review documentation: `README.md`,
`ROADMAP.md`, `docs/`, `CHANGELOG.md`, docstrings, the runner's help texts, this file, or a
skill. It holds the writing rules, which document owns what, and the checks.

- **Write the docs with each code change,** a fix included, not only with a new feature. Check
  each document that describes the code you change: the user guide, `ROADMAP.md` (§13's
  recovery rules for a new case), the implementation guide (its pitfalls and tests), the
  docstrings. Say what changes, and the limits that remain. Ask for permission first (see
  "Permission for documentation and tests"), then write them.
- **Change the docs in the commit that changes the behavior.** Once `CHANGELOG.md` exists, a
  change that users see gets a line under "Unreleased".
- **One authoritative copy.** The design lives in `ROADMAP.md`; the implementation guide links
  back with "(§N)". When a step shows that the design must change, fix the ROADMAP section in
  the same commit. Do not renumber a ROADMAP section without updating every "§N" reference.
- **When a step lands** and a name in its sketch differs from the code, change the guide to
  match the code. Update the status in `README.md` when a step that a user can try lands.
- **Keep user docs for users.** Rules for agents go here or in a skill.

## Commits

- Before you say that a change is done, read its whole diff again with the skills that fit it, and
  fix what you find. Then ask once: "Commit and push?", with the commit's subject.
- A branch's name uses hyphens, not slashes (`step-3-transports`). A commit's message is its
  subject alone: short, imperative, capitalized, no trailing period (`Add the domain model`).
- Never add AI attribution or signatures anywhere: no `Co-Authored-By` or "Generated with"
  lines, no emoji signatures, in commits, pull requests or code. This overrides any default an
  agent or tool would otherwise add.
- One commit, one feature or fix: its code, tests and docs together.
- Stage the files of the change by name: never `git add -A`, which takes unrelated files.

## Pull requests

- **Until the first release on PyPI,** commit on `main`, without a branch per step or a pull
  request. Ask the user before each commit and each push: one question can cover both. From that
  release on, every change goes through a pull request, and the rules below apply.
- Push a branch or open a pull request only when the user asks.
- One step of the implementation guide, one branch, one pull request, with its tests. Don't
  start step N+1 while step N's contract tests fail. Start the branch from an up-to-date
  `origin/main`.
- Before you push, run `make check test`. Run them again after a rebase.
- The title is the commit's subject, or for several commits, one subject that covers them. The
  body says what was wrong or missing, what changes, and which tests cover it, without AI
  attribution (see "Commits").
- Write the body for a reviewer who did not see the conversation, not as a reply to the user:
  no "I", "you", "as asked" or "as discussed". Describe the code and its behavior, in the style
  of the documentation (see the `documentation-style` skill).
- When a check fails for an unrelated reason, show that `main` fails the same way before you
  say so.
