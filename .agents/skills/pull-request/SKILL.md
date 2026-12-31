---
name: pull-request
description: "Use before pushing a ComposeUI HPC branch, opening or updating a pull request, writing its title or body, rebasing it, following its CI, or handling two pull requests that conflict or depend on each other. Holds the tests to run before a push, what the CI runs, and the rules of a rebase."
---

# Pull Request

"Pull requests" in `AGENTS.md` says what needs the user: opening a pull request, and merging it.

- **First handle each finding, and do each check that you can do,** as the `review-findings` skill
  says.
- **Ask to open the pull request once the tests of "Test before you push" pass.**
- A pull request holds closely related changes, a commit each. Put unrelated changes in separate
  pull requests, except the small fix of a finding (see the `review-findings` skill). One step of
  the implementation guide is one pull request, with its tests. Don't start step N+1 while step N's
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

## Test before you push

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

## Title and body

- The title is the commit's subject, or for several commits, one subject that covers them. The
  body says what was wrong or missing, what changes, and which tests cover it, commit by commit,
  without AI attribution (see "Commits" in `AGENTS.md`).
- Write the body for a reviewer who did not see the conversation, not as a reply to the user:
  no "I", "you", "as asked" or "as discussed". Describe the code and its behavior, in the style
  of the documentation (see the `documentation-style` skill).
