# Agnette tutorial

Agnette is a toolkit for developing software with coding agents. It has two parts, both behind
the `agm` executable:

- **AgM** manages the project: a git worktree and a tmux session per branch, shared
  configuration, and sandboxed commands.
- **AgL** is a small typed language for scripting agents and shell commands. A workflow
  written in it becomes an `agm` command.

This tutorial uses both on one toy project: `linkcheck`, a Python command-line tool that
reports broken links in Markdown files.

| Chapter | What you do |
|---|---|
| [Projects and workspaces](projects.md) | Create the project, work on a branch in its own workspace, run sandboxed commands |
| [Configuration](configuration.md) | Prepare new workspaces, set their environment, choose agents |
| [Shell commands and agents](agl.md) | Write AgL programs that run commands and call agents with typed results |
| [Workflows](workflows.md) | Combine them with loops, functions, parallel processes, error handling, and tests |
| [Custom commands](commands.md) | Turn a program into an `agm` command with options and configuration |
| [Development workflows](devel.md) | Plan, implement, review, and merge a feature with the `devel` package |

The tutorial assumes you know the shell, git, and basic programming; it explains AgL from scratch. The agent output shown is indicative only.

## Before you start

You need:

- **Agnette.** `just install` in a checkout of the
  [repository](https://github.com/lukaszcz/agm) installs `agm`, the AgL standard library, and
  the `devel` package used in the last chapter.
- **`git`, `tmux`, and [`uv`](https://docs.astral.sh/uv/)**.
- **An agent CLI** you are signed in to: Claude Code (`claude`), Codex (`codex`), or Pi (`pi`).
  The examples use Claude Code; [Configuration](configuration.md#choose-the-agents) shows how
  to select another.
- **[`srt`](https://github.com/anthropic-experimental/sandbox-runtime)** 0.0.56 or later, the
  sandbox that `agm run` and agent calls use by default.

Check the installation:

```bash
agm --version
```

The installer automatically sets up an Emacs mode for AgL, which is activated for any `*.agl` file. For Doom Emacs, you might need to set up the AgL mode manually – follow the instructions printed by the installer.

**Note**: For convenient AgM usage, it pays to have a reasonable terminal (we recommend [Ghostty](https://ghostty.org) or [Kitty](https://sw.kovidgoyal.net/kitty/)), [configure tmux](https://github.com/lukaszcz/config/blob/main/tmux/.tmux.conf), and install some CLI/TUI tooling, like editors and diff viewers, to avoid switching away from the terminal too often. This [example config](https://github.com/lukaszcz/config) installs [micro](https://micro-editor.github.io), [mcat](https://github.com/Skardyy/mcat), [bat](https://github.com/sharkdp/bat), [yazi](https://yazi-rs.github.io), [fd](https://github.com/sharkdp/fd), [ripgrep](https://github.com/burntsushi/ripgrep), [fzf](https://junegunn.github.io/fzf/), and custom forks of [DiffNav](https://github.com/lukaszcz/diffnav-extra) and [JLess](https://github.com/lukaszcz/jless-extra).

Start: [Projects and workspaces](projects.md).
