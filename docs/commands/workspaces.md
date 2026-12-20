# Workspace and project lifecycle commands

These commands create a project and open, close, list and synchronize its workspaces. The
[overview](index.md) explains projects, workspaces and their configuration.

| Command | Description |
|---|---|
| [`agm init`](#agm-init) | Initialize a project, optionally cloning a repository |
| [`agm workspace open`](#agm-workspace-open) | Open the main workspace or a branch workspace, creating or checking it out when needed |
| [`agm workspace close`](#agm-workspace-close) | Remove a branch workspace and close its tmux session |
| [`agm workspace list`](#agm-workspace-list) | List the project's workspaces |
| [`agm workspace setup`](#agm-workspace-setup) | Run the setup scripts of the current workspace |
| [`agm workspace shell-regen`](#agm-workspace-shell-regen) | Regenerate a session's shell wrapper and rc files |
| [`agm sync fetch`](#agm-sync) | Fetch the main repository and the dependencies, and create missing tracking branches |
| [`agm sync pull`](#agm-sync) | Fetch, then merge in every workspace and dependency |

`agm wsp` is an alias of `agm workspace`, and `agm open` and `agm close` are shortcuts for
`agm workspace open` and `agm workspace close`.

## Workspaces

An AgM workspace is the main repository or a linked Git worktree in the project's worktrees
directory, combined with AgM project config, workspace config, dependency environment, setup
scripts, and tmux session lifecycle.

- The **main workspace** is the main repository, named `repo`.
- A **branch workspace** is named by its path under the worktrees directory, which is the
  branch it was opened for.
- Other Git worktrees of the repository, including ones nested inside a branch workspace's
  checkout, are not workspaces.

## `agm workspace open`

```text
agm workspace open [-d|--detach] [-n|--num-panes PANES] [-p|--parent PARENT]
                   [--fetch | --no-fetch] [--dry-run] TARGET
```

Opens the tmux session of a workspace, creating the workspace first when `TARGET` has none.

| `TARGET` | Result |
|---|---|
| `repo`, or the branch checked out in the main workspace | Opens the main workspace |
| A branch with a workspace | Opens that workspace |
| A local branch without a workspace | Checks the branch out into a new worktree, then opens it |
| A branch that exists only on a remote | Creates it as a tracking branch of the remote that carries it, then as above; a branch carried by several remotes is ambiguous and rejected |
| A branch that does not exist | Creates it from `--parent`, or from the main workspace's current branch, then as above |

Options:

- `-d`, `--detach`: create the tmux session without attaching.
- `-n`, `--num-panes PANES`: create the session with `PANES` panes (default 4), in AgM's
  [grid layout](tmux.md#agm-tmux-layout).
- `-p`, `--parent PARENT`: base a newly created branch on `PARENT`. With an existing target
  branch it is ignored with a warning, since it only bases new branches; with an existing
  target workspace it is an error.
- `--fetch`: fetch Git remotes before resolving branch targets. It is not needed when opening
  the main workspace.
- `--no-fetch` (default): resolve remote branches from local refs, without network access.
  [`agm sync fetch`](#agm-sync) refreshes them.

A workspace whose tmux session is already running is an error, raised before fetching or
changing workspace state; attach to the running session instead.

A branch whose workspace config directory `config/<branch>` would collide with a project-level
entry of the [config directory](index.md#the-project-config-directory) cannot have a
workspace: `sandbox`, and any name starting with `config.toml`, `env.sh`, or `setup.sh` as a
path component. Such a target is an error.

A workspace that `open` creates also gets its workspace config, with the dependencies of its
parent workspace, the project's dot config files copied into its worktree, and its
[setup scripts](#agm-workspace-setup) run in the new session. Opening an existing workspace
runs no setup.

### Session shell

Each session runs the user's real interactive shell (`zsh`, `bash` or `sh`) through a
wrapper:

- The wrapper sources `~/.zshrc`, `~/.bashrc` or `~/.shrc`, preserving keybindings, prompts,
  completions and aliases. It then restores the project and workspace paths selected by
  `agm workspace open` and runs `eval "$(agm config env)"`, so the workspace environment wins
  over the user's rc file and inherited tmux state.
- The session exports the wrapper as `$SHELL`. Invoked with arguments, as by
  `$SHELL -c COMMAND`, the wrapper runs the real shell with them unchanged.
- The wrapper and its rc files live under `$XDG_CACHE_HOME/agm/shell/<key>/` (defaulting to
  `~/.cache/agm/shell/<key>/`), keyed by session name; nothing is written under the
  project's `.agent-files/`.
- `agm workspace open` recreates the per-session directory, cleaning any stale files, and
  `agm workspace close` removes it. A wrapper that finds an rc file missing rewrites it.

## `agm workspace close`

```text
agm workspace close [-f|--force] [-D] [--keep-branch] [--keep-workspace] [--dry-run] BRANCH
```

Removes the worktree and workspace config of a branch workspace, safe-deletes its branch
(`git branch -d`), and closes its tmux session if one is running.

- `-f`, `--force`: force remove the worktree, even with untracked or uncommitted changes,
  and force delete the branch (`git branch -D`). Implies `-D`.
- `-D`: force delete the branch (`git branch -D`) instead of safe delete (`git branch -d`).
- `--keep-branch`: remove the worktree but keep the local branch.
- `--keep-workspace`: keep the worktree, the local branch and the workspace config, and only
  close the session. Implies `--keep-branch`.

Notes:

- Only branch workspaces can be closed: `repo` and the main workspace's branch are rejected.
- A project-level config entry is never removed as a workspace config, even when a workspace
  created outside AgM is named like it.
- `BRANCH` names the workspace, so it is closed even when its checkout has switched branches
  or detached HEAD.
- The worktree is removed only if the branch deletion would succeed: a branch that is not
  fully merged is an error without `-D`.

## `agm workspace list`

```text
agm workspace list [-v|--verbose]
```

Lists every workspace of the project, whether or not its session is running.

- The main workspace is listed first, by its checked-out branch.
- Branch workspaces follow, sorted by name; `(detached)` or `(on OTHER)` marks a checkout
  whose HEAD is detached or on another branch.
- A leading `*` marks the current workspace.
- `-v`, `--verbose` shows the workspace directory after each workspace.

## `agm workspace setup`

```text
agm workspace setup [--dry-run]
```

Runs the executable setup scripts of the current workspace with `bash`, in the workspace
directory and with the workspace environment, in this order:

1. project-level `config/setup.sh`
2. workspace-local `.config/setup.sh`
3. workspace-local `.setup.sh`

`agm workspace open` runs it once in the session of a workspace it creates.

## `agm workspace shell-regen`

```text
agm workspace shell-regen [--dry-run] SHELL_DIR
```

Rewrites the wrapper and rc files of a [session shell](#session-shell) into the existing
per-session directory `SHELL_DIR`. It is meant for manual recovery, and reads the project and
workspace paths from `PROJ_DIR` and `REPO_DIR`.

## `agm init`

```text
agm init [LAYOUT] [GIT] [--dry-run] [PROJECT_NAME]
agm init [LAYOUT] [GIT] [--dry-run] [-b|--branch BRANCH] [PROJECT_NAME] REPO_URL
agm init --clone [LAYOUT] [GIT] [--dry-run] [-b|--branch BRANCH] REPO_URL

LAYOUT: --embedded | --split
GIT:    --no-git-init | --no-repo-git | --no-config-git | --no-notes-git
```

Initializes a project: creates the directories of the chosen
[layout](index.md#projects), an `env.sh` and an executable `setup.sh` in the config
directory, and records the project name in `config.toml`. With `REPO_URL`, it clones the
repository as the main repository. While no config declares a dependency, those already
checked out under `deps/` are [declared](dependencies.md#dependency-environment) for the main
workspace; a later `init` changes no declaration.

The project directory is

- the current directory by default;
- a child directory named `PROJECT_NAME` when given;
- a child directory named after `REPO_URL` with `--clone`.

The layout is

- embedded with `--embedded`, split with `--split`;
- otherwise split when `REPO_URL` is given;
- otherwise embedded when the project directory is already a git repository, else split.

Options:

- `--embedded`: force the embedded layout, with AgM data under `.agm/`.
- `--split`: force the split layout, with `repo/`, `deps/`, `notes/`, `worktrees/`, and
  `config/`.
- `--clone`: initialize a child directory derived from `REPO_URL` when no `PROJECT_NAME` is
  provided.
- `-b`, `--branch BRANCH`: clone this branch; requires `REPO_URL`.
- `--no-git-init`: do not create git repositories in `repo/`, `config/`, and `notes/`.
- `--no-repo-git`: do not create a git repository in `repo/`.
- `--no-config-git`: do not create a git repository in `config/`.
- `--no-notes-git`: do not create a git repository in `notes/`.

Embedded layout:

- AgM adds `.agm` and `.agent-files` to the repository's `.gitignore`.
- When the repository has no commits, AgM creates its initial commit containing the
  generated `.gitignore`.
- With `REPO_URL`, the repository is cloned into the project directory, which must not exist
  or must be empty.

Split layout:

- Without `REPO_URL`, AgM initializes `repo/` as an empty git repository. With it, `repo/`
  must not exist or must be empty.
- AgM writes a `.agent-files` entry into `repo/.gitignore` and the repository's
  `info/exclude`, leaving the tracked tree untouched; every branch worktree inherits the
  `info/exclude` copy, so agent artifacts never make a workspace look dirty.

## `agm sync`

```text
agm sync fetch [--dry-run]
agm sync pull [--dry-run]
```

`agm sync fetch`, for the main repository and each dependency:

1. prunes stale Git worktree registrations, those whose directories no longer exist;
2. fetches all remotes, pruning deleted remote branches (`git fetch --all --prune`);
3. creates a local tracking branch for each `origin` branch that has none and is not merged
   into `origin`'s default branch.

`agm sync pull` runs `agm sync fetch`, then `git merge` in the main workspace, each branch
workspace, and each dependency checkout or worktree. It relies on each worktree's current
branch upstream, matching plain `git merge`.
