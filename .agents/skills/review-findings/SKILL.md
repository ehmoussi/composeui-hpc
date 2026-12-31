---
name: review-findings
description: "Use before reporting a change of ComposeUI HPC as done, to have the branch's whole diff reviewed by subagents and to do the checks that come before the pull request, and each time you or a subagent find a defect, a limitation or a slowness, also one that has nothing to do with the work: says whether to fix it now or propose an issue, and how to write and label the issue."
---

# Review and Findings

## Have the diff reviewed by subagents

Before you report the work done, start subagents to review the branch's whole diff, not only the
last step. The diff includes the changes not committed yet: add the new files with
`git add -N <file>`, then use `git diff $(git merge-base origin/main HEAD)`. Give each subagent
the diff and its task, not your conclusions, so that it does not only confirm them.

- **One subagent per skill that applies, except `documentation-style`, `review-findings` and
  `pull-request`.** A skill applies when the diff changes what its description names, such as
  `state-machines` for a run's state, a lock or a ComposeUI job, and `test-audit` for a test. Skip
  the others.
- **One subagent for the documentation, also when the diff changes no document.** It checks that
  the documentation matches the code:
  - **The text.** It searches `README.md`, `ROADMAP.md`, `docs/`, the docstrings, the help texts,
    `CHANGELOG.md`, `AGENTS.md` and `.agents/skills/` for each name and behavior that the diff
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

## Do each check that you can do

Do each check that you can do before the pull request: those of the plan and of the skills that
apply, and a try in the real app, such as in a browser, when the diff changes what its user sees or
does. "It takes long" and "the tests cover it" are no reasons to skip one. When something prevents a
check, tell the user before you ask to open the pull request. A check that only the CI can run waits
for the CI: look there that it ran and passed.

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
  machine that restarts during a run, is not rare. Nor is a broken rule of `AGENTS.md` or of a
  skill, a text or a screenshot that no longer matches the code, or a test that fails by chance: CI
  runs it each time. When you hesitate, it is not rare.
- **Severe** means lost results, a security hole, a wrong state or result that nothing signals,
  cores that stay booked, a run that nobody can stop, or an app that stops or stays blocked.
- **Only suspected:** check it. When the check is long and the problem isn't in your change, propose
  an issue that says what to check. Don't change code before the check.
- **Ask at once when the answer can change the design.** Keep the other questions, and the issues to
  open, for one list, after the last review and before you ask to open the pull request. Say for
  each one what a user does to meet it, and your advice. Open the issues once the user agrees.
- **Never open an issue for a security hole:** issues are public. Tell the user only.

## Label an issue

An issue for a finding holds what a user does to meet it, its likelihood and severity, its cause in
the code and what a fix needs. Search the open issues first. When the problem is already there,
propose what to add, and open nothing. Give an issue these labels:

- **Its kind:** `bug`, `enhancement`, `performance`, `documentation` or `tests`.
- **Its part:** `runner`, `app`, both, or no label when it is in neither.
- **Its likelihood:** `common` when normal use meets it, `occasional` when it needs a particular but
  credible situation, such as a connection that drops during a transfer, or `rare`.
- **Its severity:** `severe`, or no label.
- **Its origin:** `found in review`, for one that an agent found and no user reported.
