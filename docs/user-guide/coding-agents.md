# Using a coding agent

ComposeUI HPC has a skill for coding agents: a `SKILL.md` file that an agent, such as Claude Code,
loads when it writes code that uses the library. It holds a whole script, the rules that keep the
runs and their results safe, and links to this documentation. It doesn't replace the guides: the
agent reads them for the details.

## Install the skill

Download the file into `.agents/skills/composeui-hpc/` in your project, the skills folder that many
coding agents read:

```bash
mkdir -p .agents/skills/composeui-hpc
curl -f -o .agents/skills/composeui-hpc/SKILL.md \
  https://ehmoussi.github.io/composeui-hpc/skills/composeui-hpc/SKILL.md
```

Claude Code reads `.claude/skills/` instead: use this folder in the two commands. On Windows, run
them in Git Bash, or save the file from your browser.

Then ask your agent for what you need, for example:

> Add a "Run on the server" button to my app. It sends the case folder to our Linux server, follows
> the log of the solver, and brings the results back.

- **The skill describes the `main` branch,** as the pages at the root of this site do. The agent
  compares its names with those of the version that you installed.
- **Your copy doesn't change by itself.** Run the command again when you update ComposeUI HPC.
- **For an app made with ComposeUI,** install
  [the skill of ComposeUI](https://ehmoussi.github.io/composeui/user-guide/coding-agents.html) too:
  this one covers the runs only.

## Point the agent at the documentation

The site has an index for language models, [`llms.txt`](https://ehmoussi.github.io/composeui-hpc/llms.txt):
its pages, each with a line that says what it holds. Give this address to an agent that has no
skills, or that needs a page of this guide.
