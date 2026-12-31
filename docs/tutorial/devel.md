# Development workflows

Agnette ships a package of ready-made workflows, `devel`: commands that plan, implement,
review, and merge changes with agents. They are AgL programs like the ones you wrote in the
previous chapters, only larger. This chapter uses them to add a feature to `linkcheck`:
checking the `#anchor` part of links.

## Set the agents

The `devel` commands follow the [configuration rules](commands.md#configure-a-command) of any
command, so one group table selects the agent for all of them. Each command also has a
parameter for every role it plays, which lets a different model review code than the one that
wrote it. In `linkcheck/config/config.toml`:

```toml
[devel]
agent = "claude/opus@high"        # every devel command

[devel.review]
agent = "codex@high"              # reviews come from another model

[devel.deliver]
exec-agent = "claude/sonnet"      # a faster model implements the tasks
```

The commands that review as one of their steps, such as `devel refine` and `devel deliver`,
take their review agent from `[devel.review]`, so it is set once.

## Plan

Open a workspace for the feature. Its session runs `setup.sh` from
[Configuration](configuration.md#set-up-new-workspaces), so the virtual environment is ready:

```bash
agm open feat/anchors
```

In the new session:

```bash
agm devel plan
```

Your editor (`$VISUAL` or `$EDITOR`) opens on the planning prompt. Replace its `<PROBLEM>`
line with the feature:

```text
linkcheck ignores the #anchor part of a link. Report a link as broken when its target file has
no heading that produces the anchor. Cover links within one file, such as [usage](#usage).
```

Save and quit, and the agent's interactive UI takes over the terminal. The prompt tells the
agent to ask about every major decision instead of assuming, so expect questions, here
probably about how a heading becomes an anchor. When you leave the chat, the plan is in
`.agent-files/PLAN.md`, the input of the next step.

## Deliver

```bash
agm devel deliver .agent-files/PLAN.md
```

`deliver` runs unattended:

1. The orchestrator agent splits the plan into task files under `.agent-files/tasks/`, with a
   progress file that tracks them.
2. For each task, the executor agent implements it and commits.
3. The orchestrator verifies the task against its acceptance criteria and sends it back to
   the executor until it is complete.
4. A cleanup pass simplifies the task's changes and commits the result.

If the run is interrupted, start it again: it continues with the next unfinished task. Some
options:

```bash
agm devel deliver .agent-files/PLAN.md --max-refine-steps 2    # also review and fix each task
agm devel deliver .agent-files/PLAN.md -j 3                    # three tasks at a time
```

With `-j`, each task runs in a temporary worktree of its own, and its branch is merged when it
is done. For a change this small, `agm devel implement-plan` is the lighter alternative: it
divides the plan into tasks and implements them in a single agent session, which delegates to
its own subagents.

## Review and refine

Review the whole branch:

```bash
agm devel review "against main"
```

```text
{"issues": [{"severity": "MEDIUM", "location": "src/linkcheck/__init__.py:21", "description":
"Headings inside fenced code blocks are collected as anchors."}]}
```

The scope is free text for the agent: `"against main"`, `"the last commit"`,
`"the test suite"`. `review` only reports. `refine` acts on the report:

```bash
agm devel refine "against main"
```

It reviews, has the revise agent check each issue and fix the valid ones, and repeats until a
review finds no valid issue of medium or higher severity, for at most `--max-steps` rounds.
If the last round still found one, it ends with a warning.
Two more commands improve what is there:

```bash
agm devel simplify "against main"    # find and apply cleanups; changes stay uncommitted
agm lc fix-tests                     # the command from the previous chapter
```

The files that the commands write (the plan, the tasks, saved reviews, and a trace of every
run under `logs/`) are in `.agent-files/`, which git ignores.

## Merge

Commit what is pending and bring the branch up to date with `main`:

```bash
agm devel commit
agm devel merge main
```

`merge` runs `git merge`; if there are conflicts, the agent resolves them and finishes the
merge. Then, from the main session:

```bash
git merge feat/anchors
agm close feat/anchors
```

## The `devel` commands

| Command | What it does |
|---|---|
| `agm devel plan`, `agm devel design` | Write a plan, or a researched design document, in an interactive chat |
| `agm devel deliver PLAN` | Split a plan into tasks; implement, verify, and clean up each |
| `agm devel implement-plan` | Divide a plan into tasks and implement them in a single agent session |
| `agm devel make-tasks PLAN`, `agm devel implement-tasks` | The two steps of `implement-plan`, one at a time |
| `agm devel review SCOPE` | Report issues by severity |
| `agm devel revise FILE` | Fix the valid issues of a saved review |
| `agm devel refine SCOPE` | Review and fix in a loop |
| `agm devel simplify [SCOPE]` | Find and apply cleanups |
| `agm devel refine-tests` | Strengthen the test suite, guided by mutation testing |
| `agm devel commit`, `agm devel merge REF` | Commit pending changes; merge and resolve conflicts |

`agm help devel` lists them, and `agm devel COMMAND --help` shows the options of each.

## Where to go next

- The [sources of `devel`](https://github.com/lukaszcz/agm/tree/main/packages/devel/src) are
  the best examples of larger AgL programs: sessions, parallel workers, generic functions.
- The [AgL language reference](../agl/reference/index.md) specifies the language, and the
  standard library modules are documented in their
  [sources](https://github.com/lukaszcz/agm/tree/main/packages/stdlib/src).
- The [AgM command reference](../commands/index.md) specifies every command, option, and
  configuration key.
