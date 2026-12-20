# Agnette tutorial

Agnette is a toolkit for developing software with coding agents. It has two parts, both behind
the `agm` executable:

- **AgM** manages the project: a git worktree and a tmux session per branch, shared
  configuration, and sandboxed commands.
- **AgL** is a small typed language for scripting agents and shell commands. A workflow
  written in it becomes an `agm` command.

This tutorial uses both on one toy project: `linkcheck`, a Python command-line tool that
reports broken links in Markdown files. Each chapter continues from the state the previous one
leaves behind.

| Chapter | What you do |
|---|---|
| [Projects and workspaces](projects.md) | Create the project, work on a branch in its own workspace, run sandboxed commands |
| [Configuration](configuration.md) | Prepare new workspaces, set their environment, choose agents |
| [Shell commands and agents](agl.md) | Write AgL programs that run commands and call agents with typed results |
| [Workflows](workflows.md) | Combine them with loops, functions, parallel processes, and error handling |
| [Custom commands](commands.md) | Turn a program into an `agm` command with options and configuration |
| [Development workflows](devel.md) | Plan, implement, review, and merge a feature with the `devel` package |

## Before you start

You need:

- **Agnette.** `just install` in a checkout of the
  [repository](https://github.com/lukaszcz/agm) installs `agm`, the AgL standard library, and
  the `devel` package used in the last chapter.
- **`git`, `tmux`, and [`uv`](https://docs.astral.sh/uv/)**, which manages the example's Python
  environment.
- **An agent CLI** you are signed in to: Claude Code (`claude`), Codex (`codex`), or Pi (`pi`).
  The examples use Claude Code; [Configuration](configuration.md#choose-the-agents) shows how
  to select another.
- **[`srt`](https://github.com/anthropic-experimental/sandbox-runtime)**, the sandbox that
  `agm run` and agent calls use by default.

Check the installation:

```bash
agm --version
```

The tutorial assumes you know the shell, git, and how to work with a coding agent; it explains
AgL from scratch. Agents are not deterministic, so the agent output shown here is indicative
only.

Start: [Projects and workspaces](projects.md).
