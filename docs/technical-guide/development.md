# Development

This page shows how to set up the repository, run the checks and the tests, build the documentation,
and release a version. The rules for contributors, human or agent, are in
[`AGENTS.md`](../../AGENTS.md).

## Setup

The repository uses [uv](https://docs.astral.sh/uv/). `.python-version` pins Python 3.9, so that
you develop on the oldest version that ComposeUI HPC supports.

```bash
uv sync --group dev --extra ui   # ComposeUI, without a renderer
```

`[tool.uv.sources]` in `pyproject.toml` can take ComposeUI from a commit of its repository, while
the code needs a change that no release of ComposeUI has.

Always run the tools through `uv run`, or the `make` targets below, never a global Python.

Run `make hooks` once in a clone. It sets git's `core.hooksPath` to `.githooks/`, whose hooks
check a commit's branch and message against a part of the rules of `AGENTS.md` ("Commits" and
"Pull requests"):

- `pre-commit` refuses a commit on `main`, and a branch name with a slash or the name Claude, in
  any case.
- `commit-msg` refuses a message with a body or trailers, such as `Co-Authored-By`, and a subject
  that is not capitalized or ends with a period.

## The checks of a pull request

Two workflows run on each pull request:

- **`ci.yml`** runs the checks, the tests, the specs and the documentation's build. Its job
  "Required checks" passes only when the other jobs that run on a pull request pass. One exception:
  GitHub cancels the job `macos` when it finds no Mac for it. "Required checks" then passes with a
  warning. A macOS test that fails still blocks the merge. A job of a matrix has a name that changes
  with the matrix, such as `check (3.9)`, so the ruleset requires "Required checks" in their place.
  A new push to the pull request cancels its run on the older commit.
- **`pull-request.yml`** runs the hooks of `.githooks/` on the branch's name and on each commit's
  message. Its job `commits` also refuses a `fixup!` commit: fold it into its commit first.

The ruleset of `main`, in the repository's settings on GitHub, requires a pull request and the
two checks "Required checks" and `commits`. It refuses a push to `main`, a forced push, and a
merge commit. It allows only "Rebase and merge": each commit of the pull request comes on `main`
as it is, its message the subject alone. It does not require an up-to-date branch: a pull request
without a conflict merges as it is.

The pull request's run is the whole suite, so a branch needs no run before it. To test a change to
what `ci.yml` does when started by hand, start it on the pushed branch:

```bash
gh workflow run ci.yml --ref <branch>
```

This run has the jobs of `ci.yml` that a pull request has, but tests fewer versions of Python: the
job `check` runs on 3.9 and 3.15, and `windows` on 3.9. `pull-request.yml` does not run. A new run
by hand on the same branch cancels the older one. Its last job is "Checks started by hand", not
"Required checks": it does not count for the merge.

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
make docs      # the documentation site, in docs/_build/html
make docs_release  # the pages of the latest release, under stable/ of this site
make screenshots  # the views' images of the user guide, in docs/images/
make hooks     # git's hooks of .githooks/ in this clone
```

Run a single test file or test:

```bash
uv run pytest tests/test_transfers.py -k partial
```

On a machine short of memory, set fewer test workers: `make test PYTEST_WORKERS=8`.

Before you push, run the tests of the files that you changed and of what depends on them. Run the
type checks after a change to Python code, `make specs` after a change to `specs/` or to the code
that a spec models, and `make docs` after a change to the documentation, the changelog or a
docstring. After a change to `docs/conf.py`, the templates or the styles, run
`make docs docs_release`. The pull request's CI runs the whole suite. `make test` fails below 100%
coverage of lines and branches.

## The tests

| Level | Where | What it covers |
| --- | --- | --- |
| Unit | `tests/test_*.py` | The model, serialization, core lists, machines, file lists, tar checks, help texts |
| Transport | `tests/test_transport.py`, `tests/test_ssh_*.py`, `tests/test_login.py`, `tests/test_keys.py` | The fake `ssh`: each error kind, a drop after N bytes, timeouts, the logins of a person, the installation of a key |
| Provider contract | `tests/contract/` | Start, states, cancel and take over, the same tests on each transport |
| End to end | `tests/sshd/` | A real `sshd`: a real run, its caps, its cores |
| Real SLURM | `tests/slurm/` | The provider of a cluster on a real SLURM: its queue, its signals, its accounts |

- **No network in the ordinary tests.** `composeui_hpc.testing` ships a fake `ssh`, `_ssh.py`, for
  the apps' tests too. The `fake_ssh` fixture puts it first on `PATH`. It reads only the options of
  the shared connection and of the login, and runs the command with `sh -c` in a temporary folder
  that plays the machine. `FAKE_SSH_FAIL` makes it fail as OpenSSH does, with the real error output
  of `testing/ssh_errors/`: `login_refused`, `key_locked`, `hang`, `drop_after=<bytes>`, and the
  others. `FAKE_SSH_LOGIN` makes it ask for answers.
- **The end-to-end tests** are marked `sshd`. They start the image of `tests/sshd/` with Docker,
  or use the machine of the `ssh` config file that `COMPOSEUI_HPC_SSHD_CONFIG` names, with
  `Host composeui-hpc-sshd`. Without either, they are skipped. Their `ssh` never reads your own
  `~/.ssh/config`, keys or agent.
- **The tests on a real SLURM** are marked `slurm`.
  `COMPOSEUI_HPC_SLURM=1 uv run pytest tests/slurm` builds the image of `tests/slurm/` with Docker,
  a cluster of two nodes in one container, and starts it with the capabilities that `slurmd` needs.
  Without the variable, they are skipped. The other tests of the provider use the fake SLURM of
  `composeui_hpc.testing`, `_slurm.py`.
- **The client-side tests** (paths, names, tar, help texts) also pass on Windows. The CI job `macos`
  runs those of the write to the disk, of the login with a password and of the installation of a
  key.
- **A packaged app:** `tests/windows/test_packaged.py` packages one with PyInstaller, on Windows,
  where PyInstaller is installed: `uv run --with pyinstaller pytest tests/windows/test_packaged.py`.
  Nuitka takes minutes: after a change of `runner/windows/packaged.py`, package an app with it by
  hand, with the options of the user guide. Start a run, close the app, and check that the run goes
  on and that no second window opens.
- **Wait for the work, not for a time.** A test that reads what another process does waits for
  that state explicitly, never for a fixed sleep.

### The TLA+ specs

A model checker finds an order of events that no test tries. `specs/` holds TLA+ specs: models of a
state that several actors read or change, such as machines, apps, sessions, or a run and its cancel,
or that a crash can leave half done. `specs/Bookings.tla` models the core bookings, the start of a
run and how its end frees its cores. `specs/RunFolder.tla` models a run folder from its send to its
removal, with the takeovers and the cancels. `specs/Inputs.tla` models the inputs that a machine
keeps for the next runs. `specs/Records.tla` models what the apps of two computers record of a run,
and what they decide from it. `specs/Retries.tla` takes the same steps with a second attempt.
`specs/Retrieval.tla` models the files of an ended run, from its machine to the studies, and
`specs/TwoApps.tla` takes the same steps with a second app on the computer. `specs/Queue.tla` models
the line of the runs that wait for their cores, and "Start next". It also checks that the run
started next starts in the end, not only that nothing wrong happens. `specs/MachineEdit.tla` models
the edit of a machine while a run starts on it, is taken over or is followed again.
`specs/Login.tla` models the connection that a person opens with a password, and that every app of
the computer uses. `specs/LoginScreen.tla` models the questions of this login in Test connection,
and the clicks that answer, cancel or replace it. `specs/AttemptLog.tla` models the log of a run
tried again, as the views read it while the new attempt is sent, fails or is forgotten, and the
attempt that the user chooses.
`specs/RunEnd.tla` models the end of a run, by itself, at its time limit or by cancels, and the
state that shows it. `specs/SlurmStart.tla` and `specs/SlurmEnd.tla` model the start and the end of
a run on a SLURM cluster. `specs/WindowsStart.tla` and `specs/WindowsEnd.tla` model the start and
the end of a run of this computer under Windows. The first comment of each spec says what it leaves
out and what it assumes.

- **`make specs` checks each spec in every state that it can reach,** with everystate, a TLA+ model
  checker without Java. The spec's `.cfg` file names the properties to check.
- **The `.cfg` also records what the check finds,** in a comment:
  `\* checked: N distinct states, depth D`. `make specs` fails on other numbers. Change the line
  with the spec: a checker that misses states would pass a broken spec.
- **Then `make specs` compares the code with the spec.** `specs/bookings_traces.py`,
  `specs/run_folder_traces.py`, `specs/inputs_traces.py` and `specs/run_end_traces.py` record runs
  of the real `PlainProvider`, in a `HOME` of their own. `specs/records_traces.py` and
  `specs/retries_traces.py` do so for the `RunJobs` of two computers, `specs/retrieval_traces.py`
  for the sessions of an app, `specs/two_apps_traces.py` for two apps, `specs/queue_traces.py` for
  the line of an app, and `specs/machine_edit_traces.py` for an app whose machine is edited.
  `specs/windows_start_traces.py` and `specs/windows_end_traces.py` record the real
  `WindowsProvider` and its watcher, on the fake Windows of `tests/windows/fake.py`.
  `specs/slurm_start_traces.py` and `specs/slurm_end_traces.py` record the real `SlurmProvider`, on
  the fake SLURM. `specs/retrieval_traces.py` and `specs/two_apps_traces.py` run on both providers.
  `specs/login_traces.py` records the real `open_connection`, `install_key` and `SSHTransport`, on
  the fake `ssh`. `specs/login_screen_traces.py` records the clicks of a user in the real
  `TestConnection`, and `specs/attempt_log_traces.py` a retry in the real `RunAttempts` and
  `RunLog`. Then everystate checks that the spec allows each. A run that it
  refuses means that the spec no longer describes the code.
- **everystate is downloaded once** into `specs/vendor/`, which is not committed. Its version and
  the SHA-256 of its archives are in the `Makefile`: change them together.
- **CI also checks the specs with TLC,** TLA+'s first model checker. It must find the same numbers.

## The documentation

The site is built with [Sphinx](https://www.sphinx-doc.org/), [MyST](https://myst-parser.readthedocs.io/)
for the Markdown pages, and the [Furo](https://pradyunsg.me/furo/) theme. `make docs` installs
the `docs` group and the `ui` extra itself. Don't run `uv sync --group docs`: it leaves out the
extra, so it removes ComposeUI, and the tests of the app layer then skip.

```bash
make docs          # any warning fails the build
make docs_release  # then the pages of the latest release, in docs/_build/html/stable
```

- **The site holds two versions:** the pages of `main` at its root, and those of the latest release
  under `stable/`. The menu "Documentation version" goes from one to the other. `make docs_release`
  builds the pages of the release's tag with its own code, but with the `docs/conf.py`, the
  templates and the styles of your branch. So a change to these files must work with the pages of
  the latest release too.
- **CI builds both versions** in the job `docs`, and `tests/test_docs_site.py` checks the built
  site: its menu, its styles and its sitemap. To run this test on your build, set
  `COMPOSEUI_HPC_DOCS_SITE=docs/_build/html`. A push to `main` publishes the site, and so does a
  release's tag. For the tag, the environment `github-pages`, in the repository's settings, must
  allow the tags `v*`.
- **The links to the site by its address** are checked at the end of `make docs`, in the README, the
  changelog, `llms.txt` and the guides (`docs/_ext/sitelinks.py`). A page or an anchor that doesn't
  exist fails the build. A link under `stable/` is checked against the pages of `main`: check
  yourself that the release has the page.
- **`docs/_site/llms.txt` is an index of the site for language models:** a coding agent reads it to
  find the right page. Give each new page an entry there, and each new page of the API reference its
  name in the entry "API reference": `tests/test_llms_txt.py` fails without them.
- **`docs/_site/skills/composeui-hpc/SKILL.md` is the skill that users install** for their coding
  agents. Change it with the API that it describes. `tests/test_docs.py` runs its script, and
  `tests/test_agent_skill.py` checks its names.
- **Google** reads `sitemap.xml`, which lists the pages of both versions, and the tag of
  `docs/conf.py` that proves who owns the site.
- **The guides are Markdown** in `docs/`, and read the same on GitHub and on the site. A link to
  a file outside `docs/`, such as `../ROADMAP.md`, goes to the file in the repository:
  `docs/conf.py` rewrites it. `COMPOSEUI_HPC_REPOSITORY_URL` sets the repository of those links
  and of the sidebar's. `COMPOSEUI_HPC_DOCS_REF` is the version of the pages: `main`, or the
  release's tag, which `make docs_release` sets. Any value but `main` builds pages for `stable/`.
- **The API reference** is built from the docstrings, with `autodoc`: `docs/api/` holds one page
  per module.
- **The logos** are `docs/_static/composeui-hpc-logo-light.svg` and `-dark.svg`: ComposeUI's logo,
  with "HPC" in the same font, Hanken Grotesk SemiBold, as outlines. The README shows them too.
- **The writing rules** are in the `documentation-style` skill, under `.agents/skills/`.

### The screenshots

The images of the views in the user guide are made by `docs/screenshots.py`. Take them again after
each change to a view:

```bash
uv sync --all-extras --group screenshots
uv run --group screenshots playwright install chromium  # once
make screenshots                    # every scene, on Qt, Textual and the web
make screenshots SCENES="runs copies"  # some of them
```

- **mypy checks the script before any scene,** and a type error stops `make screenshots`.
  `make mypy` and CI don't check it: they would need the screenshots group and every
  extra in each job.
- **The script makes a study first, for real.** It runs the fake solver of `examples/` on your
  computer through `RunJobs`: a run retrieved, a run that failed, one waiting for the choice of
  its files, one partly retrieved, and one that goes on. Its folders are in a temporary folder,
  with its own `HOME`: your bookings and your machines are not read. The fake `ssh` of
  `composeui_hpc.testing` plays the server `cluster`.
- **Each scene is a main view set up on these runs,** captured once its views have read what
  they show. A scene's image is `docs/images/<scene>-<renderer>.png`. Add a scene to `scenes()`
  for a new view, then show its images in the guide.
- **Qt renders offscreen,** on the screen of 1920 x 1080 pixels of `docs/qt_screen.json`: Qt's own
  offscreen screen is 800 pixels wide, and a dialog opens within its screen. Textual's screen is
  exported as an SVG, then drawn as a PNG by Chromium. Chromium shows the web page too.
- **A dialog's image shows the dialog alone, whole.** The script makes the window or the
  terminal taller until only a script scrolls in the dialog, then cuts the image to the dialog's
  frame. On the web, the script hides the page under the dialog, so the round corners are
  transparent. On Textual, the image stops inside the frame's border, whose color lets the screen
  under the dialog show through. On Qt, a dialog's image has the size
  at which the dialog opens, or is taller when one of its tables scrolls.

## Release a version

`.github/workflows/release.yml` publishes the package to PyPI with
[Trusted Publishing](https://docs.pypi.org/trusted-publishers/): PyPI trusts the workflow, so the
repository stores no token.

Once, on [PyPI](https://pypi.org/manage/account/publishing/) and on
[TestPyPI](https://test.pypi.org/manage/account/publishing/), add a publisher for the project
`composeui-hpc`: the owner `ehmoussi`, the repository `composeui-hpc`, the workflow `release.yml`,
and the environment `pypi` (`testpypi` on TestPyPI). In the repository's settings, add the two
environments, each with a reviewer. The environment `github-pages` must also allow the tags `v*`:
see [The documentation](#the-documentation).

To release a version, for example 0.2.0:

1. In a pull request, give the version its entry in `CHANGELOG.md`: put
   `## [0.2.0] - 2027-01-20`, with the day's date, below `## [Unreleased]`. At the end of the
   file, add the version's link, and make the `[Unreleased]` link start at `v0.2.0`. In
   `docs/getting-started.md`, change the versions that an app should depend on, such as
   `composeui-hpc>=0.2.0,<0.3`. If `pyproject.toml` has a `[tool.uv.sources]` for ComposeUI, first
   wait for the release of ComposeUI that has this commit: the published package ignores this table.
   Then remove it, raise the lower bounds of the extras to that release, and run `uv lock`.
2. Once the pull request is merged, run the Release workflow by hand on `main`, in the
   repository's Actions, and approve the deployment to `testpypi`. This dry run stops after the
   install from TestPyPI. It publishes a development version, such as `0.1.1.dev12` after
   `v0.1.0`: only a tag gives the release's version. Approve or cancel it before you push the
   tag: one release runs at a time.
3. Tag `main`'s commit, and push the tag. "Rebase and merge" makes new commits: the commits of the
   pull request's branch are not in `main`'s history.

   ```bash
   git fetch origin
   git tag -a v0.2.0 -m v0.2.0 origin/main
   git push origin v0.2.0
   ```
4. In the run of the Release workflow, approve the deployment to `testpypi`, then the one to
   `pypi` (Review deployments).

What the workflow does with a tag, in this order:

- **It checks the commit.** The tag must be on `main`. The tests run again, those of the `sshd`
  image included.
- **It checks the build.** The version must be the tag's, and `CHANGELOG.md` must have a dated
  entry for it.
- **It publishes to TestPyPI, and installs the version from there,** on Python 3.9 and 3.13, without
  an extra and with each one. The dependencies come from PyPI. It imports each public name. TestPyPI
  can list a new version late: the install waits up to 20 minutes. If it still fails, rerun the
  failed jobs.
- **It publishes to PyPI,** then creates the tag's GitHub release, with the changelog entry as its
  notes and the built files. PyPI never accepts a version's number twice: a mistake in a release
  needs a new version.

The tag also starts `ci.yml`, whose jobs `docs` and `pages` publish the release's pages under
[`stable/`](https://ehmoussi.github.io/composeui-hpc/stable/) of the documentation site. They don't
wait for the Release workflow. If the release fails and you delete its tag, run the last `ci.yml`
of `main` again: the site then shows the release before it.
