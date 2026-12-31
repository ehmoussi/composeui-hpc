---
name: documentation-style
description: "Use before creating, editing, moving, or reviewing ComposeUI HPC documentation: README.md, ROADMAP.md, docs/ (the user guide, the technical guide, the implementation guide), CHANGELOG.md, docstrings, the help texts the runner shows (Test connection, error kinds), AGENTS.md, and skills under .agents/skills/, including documentation updates within coding tasks such as a new module, step, or behavior change. Applies ASD-STE100 writing principles, the repo's document split, and technical accuracy against the code while allowing structure and content to evolve with the task."
---

# Documentation Style

Use ASD-STE100 principles to make ComposeUI HPC documentation easier to read.
For language-only edits, simplify the English, not the meaning. For feature updates
or restructuring, change the content and organization as the task requires.
These are writing guidelines, not a fixed document template.
Do not claim formal STE compliance or certification
without a separate check against the applicable standard and dictionary.

## Docstrings

Docstrings are documentation too. Write them with the rules of "Write clear technical
English" and "Preserve the technical contract", and keep them brief.

- **Keep the repo's form.** Ruff runs with `select = ["ALL"]`: every public module, class
  and function has a docstring, and its summary is on the first line (`D212`). A class
  docstring starts with what the object is, such as "One start of a run: its number, its
  effective request, its remote folder". A function docstring starts with an imperative
  verb (`D401`). A test docstring states the behavior the test protects, as a fact: "No
  runner module imports ``composeui`` or ``composeui_hpc.app``."
- **Code names in docstrings take double backticks**, as in reStructuredText:
  ``` ``PurePosixPath`` ```. Do not use Markdown syntax in a docstring.
- **Make the first line stand alone.** A reader of `help()` or an editor's tooltip sees it
  first. Write it as one sentence that a reader understands without the code.
- **Write for the API's users, not its maintainers.** Leave out roadmap items, step
  numbers, and "to do". Put them in `ROADMAP.md`, the implementation guide, or a code
  comment.
- **Keep it true as the code changes.** When code moves out of a module, read the
  module's and the class's docstrings again. A module docstring copied from another
  module is a bug: `runner/__init__.py` describes the runner, `runner/model.py` the domain
  model.

Code comments explain *why*, not *what*. They are out of scope here, except that they
follow the same English.

## Help texts and messages

The runner's messages are read by app users, not developers: Test connection's failures
and their help, the error kinds of `classify_ssh_error`, "Started by a newer version",
"Python 3.9.17 or newer is needed to unpack results safely", a refused machine edit that
lists its runs.

- **Say what happened, then what to do.** "The key is locked. Unlock it with `ssh-add`,
  then test the connection again."
- **Name the thing the user knows:** the machine's name, the environment's name, the
  run's folder. Not an internal class or an exit code alone.
- **Keep secrets out.** No environment values, passwords or full standard input in a
  message or in `remote.log` (ROADMAP §11, §15).
- **A test owns each message's key content.** When a message changes, change its test in
  the same commit.

## Choose the right location

Each document has one audience:

| Document | Audience | Owns |
| --- | --- | --- |
| `README.md` | First-time readers, and PyPI (`readme` in `pyproject.toml`) | What the companion is, its status, installation, and links to the other documents, Getting started first |
| `ROADMAP.md` | Maintainers and the ComposeUI maintainer | The plan: goal and scope, the frontiers with ComposeUI and the apps, the design of each part, tests, packaging, the first version, later stages, open questions |
| `docs/implementation-guide.md` | Whoever builds the companion | The build order and, per step, what to write, the pitfalls, and the tests that prove it |
| `docs/getting-started.md` | App developers, on their first day | Installation and a first run, block by block, on this computer then over SSH. Its steps run as one script, then again over SSH |
| `docs/user-guide*.md` | App developers who use the companion | Tasks first (machines, runs, transfers, then Test connection for when a run can't start), then the concepts and how runs work. Later the views |
| `docs/technical-guide/*.md` | Contributors | The modules and how they fit together, the checks, the tests, the specs, the documentation's build, a release |
| `docs/_site/llms.txt` | Language models that read the site | A link to each page, with one line on what it holds |
| `docs/_site/skills/composeui-hpc/SKILL.md` | The coding agents of app developers | A script and an app to start from, the rules to keep, and links to the pages. No rule for this repository |
| `CHANGELOG.md` | Users who upgrade | The changes users see, one section per release, with "Unreleased" at the top |
| `AGENTS.md` | Coding agents | The rules that most tasks need. Each session reads it whole: a test limits its length |
| `.agents/skills/*/SKILL.md` | Coding agents | A focused workflow, such as `test-audit`. A part that few tasks need goes to a file beside it, which it links |
| Docstrings | Users of the API | What each module, class and function is or does |

- **ROADMAP sections are referenced by number.** The implementation guide, the skills,
  code comments and commit messages write "§9" or "section 9". Do not renumber or remove a
  section without updating every reference (`grep -rn "§9\|section 9"`). Add a new section at
  the end of its group, or as a `###` under an existing one.
- **One authoritative copy.** The design lives in `ROADMAP.md`; the implementation guide
  says how to build it and links back with "(§N)" instead of repeating it. When a step
  shows that the design must change, change the ROADMAP section and say so in the guide.
- **`README.md` states the status truthfully.** "Draft plan, nothing built" stays only
  while it is true. Update the status line when a step a user can try lands.
- **ROADMAP keeps the plan, not a diary.** When a step is done, the guide's table can say
  so; the ROADMAP changes only when the design changes. "History of this plan" lists
  versions of the plan, not commits.
- **Solver-specific words stay out.** The library's documents use the fake solver of
  `examples/` as their example. Code_Aster Studio, OpenFOAM or a Python script appear as
  use cases, never as the only way to read a section (implementation guide §0).
- Put agent-only rules in `AGENTS.md` or in a skill. Do not put them in the user documentation.
- Keep contents lists and in-page links such as `[Providers](#9-providers)` consistent
  with the headings. GitHub builds the anchors from the heading text, numbers included:
  renaming a heading breaks its links.

Use a different structure when it fits a document's purpose better.
The split above is a useful starting point, not a permanent requirement.

## Document a step or a module

A step in the implementation guide usually has this content, in this order:

1. The heading with the ROADMAP section it builds: "Step 3: transports (§8)".
2. What to write, as bullets, with the names the code will use.
3. A short code sketch only where the shape matters (a protocol, `run.sh`), in a fenced
   block with its language.
4. **Pitfalls**: the ones that cost a day to find, each with the reason, not only the rule.
5. **Tests**: what proves the step, in one line or a short list, matching the owning
   boundaries of the `test-audit` skill.

Use names that exist, or that the step creates. When a step lands and a name in its
sketch differs from the code, change the guide to match the code.

## Write a changelog line

A change that users see gets a line under "Unreleased" in `CHANGELOG.md`. Read the whole
"Unreleased" section before you write it:

- **Put the line under the heading of its kind,** in this order: `### Added` for a new feature,
  `### Changed` for a behavior or an API that changes, `### Fixed` for a bug. Add the heading when
  "Unreleased" doesn't have it yet, and leave out an empty one. Leave the released
  sections as they are.
- **Change the line of a change that is not released yet.** When "Unreleased" already has a
  line for the same feature or fix, change that line. Do not add a line that corrects or
  contradicts it: users never saw the first one. For example, a line says that Retry works as
  soon as a run shows `failed`. A later change refuses Retry while another session sends the
  run. Then write the refusal into that line, not into a new line.
- **Say each change once.** When two lines of "Unreleased" describe the same case, read the code
  and keep one true line.
- **Under its heading, put the line next to a line on the same topic, not first.** Two pull
  requests that each add a line at the top of a heading conflict, and the one that merges second
  needs a rebase and a new CI run. A line about a transfer goes next to the other lines
  about transfers.

## Write clear technical English

- Write short sentences. Give each sentence one main idea.
- Use short paragraphs that explain one topic.
- Prefer active voice and name the component that performs the action,
  such as the runner, the provider, the transport, `run.sh`, the app, or the user.
- Use direct instructions: "Set," "Run," "Select," and "Restart."
- Put conditions before instructions when readers need the condition first.
- Use numbered lists for ordered steps. Use bullets for options and inventories.
  In a bullet list of behaviors, start each bullet with a bold lead-in, such as
  "**`ssh` joins its arguments with spaces**".
- Split long lists and sentences instead of removing technical information.
- Use one term consistently for each concept. Avoid stylistic synonyms. Use the repo's
  terms: run, attempt, request, machine, environment, workspace, run folder, transport,
  provider, booking, Test connection, the runner layer, the app layer.
  A *job* is ComposeUI's; a *run* is ours; a SLURM job is "a SLURM job".
- Name the product "ComposeUI HPC" in prose and titles, not "the companion". Keep `composeui-hpc` in backticks
  where it is an identifier: the distribution, the command, the repository, a folder.
- In the user documentation, the user's own computer is "your computer", not "this computer".
  A remote one is "the machine" or "a server".
- Write states with their exact value in backticks: `machine_stopped`, `partly_retrieved`,
  `cancel_requested`. Keep the four states apart (§6): never merge them into one word.
- Replace complex everyday words with simpler words when the meaning stays the same.
- Avoid ambiguous pronouns, noun chains, and unexplained slash combinations.
- Keep necessary software and domain terms (`flock`, `setsid`, `ControlPath`, cgroup).
  Explain them when the audience needs it.
- Put code names in backticks: classes, attributes, modules, paths, commands, files of the
  run folder (`exit_code`, `boot_id`), extras, and `make` targets.
- Keep exact UI labels, such as "Test connection", "Run again on…", "Start next".

Use sentence length as a review signal, not a reason to damage meaning.
Aim for no more than 20 words in procedural sentences and 25 words in descriptive
sentences where practical. Split a longer sentence or use a list. Do not shorten
an exact identifier, command, or technical term to meet a word limit.

Wrap Markdown prose at 100 characters or less, as the code is (`line-length = 100`), but
never inside a link, inline code, or a table row.

## Preserve the technical contract

For language-only edits, preserve:

- Commands, code sketches, paths, URLs, identifiers, and UI labels.
- Class, field, state and file names, such as `RunRef`, `observed_at`, `waiting_for_cores`,
  `request.json`, `exit_code.tmp`.
- Exit codes and their meaning (`124`, `137`, `90`), signals (`TERM`, `KILL`), and the
  order of steps in `run.sh` and in a cancel.
- Versions and their reasons (Python 3.9, 3.9.17 and 3.10.12 for `filter="data"`),
  units, limits and defaults (`send_confirm_mb`, 104 bytes for a socket path).
- Preconditions, optional tools (`systemd-run` may be missing), platform differences
  (Linux and Windows OpenSSH, WSL), and what each provider supports.
- What is kept, recorded, exported or left out (no user name, workspace or cores in an
  export; no secrets in `remote.log`).
- Security requirements, warnings, licenses, attribution, and references.
- The project status, the maintainer's open decisions (§21), uncertainty, and limitations.
- Distinctions between confirmed and possible behavior, first version and later stages,
  and design and verified runtime behavior.

Do not turn "can" into "does," "later" into "first version," or an option into a
requirement. Keep the scope of words such as "all," "only," "never," and "up to."
Do not remove a qualification because it makes a sentence longer.

For example:

> Original: GNU `timeout` puts itself in its own process group (unless `--foreground`), so
> killing run.sh's group doesn't reach the solver, which is why it runs in the background.
>
> Revised: GNU `timeout` puts itself in its own process group, unless `--foreground` is
> given. So `kill -- -<pgid>` of `run.sh` does not reach the solver. That is why the
> command runs in the background.

For substantive updates, change examples, values, claims, and qualifications when the
requested behavior or verified facts require it. Keep related documents consistent. Do
not preserve obsolete information just to avoid a text change. If a technical claim
appears wrong, check the code in `src/composeui_hpc/`, the tests, or the tool's own
documentation (OpenSSH, GNU coreutils, `tarfile`). Make factual corrections explicit
instead of presenting them as wording-only edits.

## Python samples

`tests/test_docs.py` runs the `python` blocks of `README.md` and `docs/`, so that a sample
can't drift from the code:

- **A page's blocks run as one script,** in their order, as a reader copies them. Each block
  uses only names that a block above it or the page's text gives. A name from another page
  comes from the test's `given` lines, which the page's text must name.
- **The example values are the same on every page:** the server `user@server.example.org`, the
  workspace `/scratch/user/my-app`, the environment `stable` in `/opt/solver/1.0`, the study
  `/home/user/studies/plate`. The test makes the paths folders of its own (`EXAMPLES`); paths
  under `/usr` and `/tmp` stay as they are. A new path goes into that table, or the test
  refuses the page. The fake `ssh` ignores the address: its sameness is a convention.
- **A comment at the end of a `print(...)` is exactly the text that it prints,** and the test
  checks it. On an expression or an assignment, a comment that is a Python literal alone, such
  as `# (0, 1, 2, 3, 8)`, is its value, and the test checks it too. The test refuses a comment
  that starts with a value and goes on with words: put the reason on the line above, and the
  value alone after the code. A statement with a checked comment is alone on its line.
- **A page's script ends with its last block:** a `sys.exit` in a block doesn't stop it. A
  block that can't run, such as a part of a class with `...`, follows a `<!-- not run -->`
  line, indented as its fence. The test still parses it. Readers don't see the line.

## Editing workflow

1. Read the affected document and check `git status` and the current diff.
   Preserve unrelated work.
2. Decide which document owns the information. Read related sections before editing.
3. Make the requested change with the writing rules above. Avoid unrelated restructuring.
4. Compare the revised text with the original for technical meaning and qualifications.
5. Check contents lists, in-page anchors, "§N" references between `ROADMAP.md`,
   `docs/` and the skills, and relative links. When moving content, resolve relative paths
   from the new file's directory.
6. For language-only changes, compare fenced code blocks and inline code with the
   original. Investigate every difference; preserve exact sketches unless the task
   requires a change. Keep headings stable where practical: other documents link to them.
7. When a docstring changes, run `make lint` (the `D` rules). When a `python` block changes,
   run `uv run pytest tests/test_docs.py`. See [Python samples](#python-samples).
8. When a page is added, renamed or removed, or when its subject changes, update its entry in
   `docs/_site/llms.txt`. When the API or a behavior changes, check
   `docs/_site/skills/composeui-hpc/SKILL.md` too.
9. Run `git diff --check`, and check that no prose line passes 100 characters outside
   links, inline code and tables.
10. Report the changes and checks briefly. Do not claim checks that were not run.

Documentation-only changes do not require `make test` or `make check`.
When documentation belongs to a step, commit it with that step.
