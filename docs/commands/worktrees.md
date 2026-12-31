# Worktrees

`agm worktree` creates and removes Git worktrees directly. It is the low-level layer under
[`agm workspace open` and `close`](workspaces.md), which also manage the workspace's tmux
session and setup scripts; prefer those for everyday work.

| Command | Description |
|---|---|
| [`agm worktree new [-d\|--dir DIR] [--fetch \| --no-fetch] [--dry-run] BRANCH`](#agm-worktree-new) | Create a new branch worktree or check out an existing branch |
| [`agm worktree remove [-f\|--force] [--dry-run] BRANCH`](#agm-worktree-remove) | Remove a worktree and delete its local branch |

`agm wt` is an alias of `agm worktree`, and `rm` of `remove`.

## `agm worktree new`

Creates a worktree for `BRANCH` at `<worktrees-dir>/BRANCH`, creating the branch when it
does not exist, locally or on a remote. A new branch starts from the commit checked out in the
current directory's worktree. A worktree of the branch already at that path is kept as is; one
elsewhere is an error.

Inside a project, it also creates the workspace config of the branch and copies the
project's dot config files into the worktree ([`agm config copy`](config.md#agm-config-copy)).
Outside a project, it warns and runs the Git operation only, under `worktrees/` in the
repository.

- `-d`, `--dir DIR`: create the worktree under `DIR` instead of the project's default
  worktrees directory.
- `--fetch`: fetch Git remotes before resolving branches.
- `--no-fetch` (default): skip fetching Git remotes; resolve existing remote branches from
  refs already available locally.

## `agm worktree remove`

Removes the worktree that has `BRANCH` checked out, even the current one, and deletes the local
branch with `git branch -d`. The branch of the main workspace is rejected. A branch that is not
fully merged fails the deletion after its worktree is removed.

The workspace config and any tmux session stay in place;
[`agm workspace close`](workspaces.md#agm-workspace-close) removes those too, and checks the
branch before removing anything.

- `-f`, `--force`: remove the worktree despite uncommitted or untracked changes or a lock. The
  branch deletion stays safe.
