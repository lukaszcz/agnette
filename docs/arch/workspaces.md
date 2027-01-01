# Projects and Workspaces

AgM's project-management layer turns a directory tree into an agent-oriented project: a main repository, parallel git worktrees for branches, dependency checkouts, per-workspace environment and setup, and tmux sessions. State is read from disk, never tracked separately.

## Project Layout

A project has fixed roles — repository, branch worktrees, config, dependencies, notes, scripts, and an optional package store ([package-store.md](package-store.md)) — in one of two layouts: **embedded** (under `.agm/` in the repository) or **split** (sibling directories). `project/layout.py` detects the layout and resolves role paths; no other code should assume one. The current project is found by walking up from the invocation directory, then from `$PROJ_DIR`.

## Workspaces and Worktrees

A *workspace* is the main repository or a linked worktree in the project's worktrees directory; other checkouts, such as dependencies, are not workspaces. `project_workspaces` and `current_workspace` are the single sources of that set and of the current one. Every workspace is opened through one flow in `commands/workspace/open.py`: config and environment, worktree, session.

## Dependencies

Dependencies are sibling repositories under the deps directory, each with a main checkout and per-branch checkouts. A workspace's `[deps]` config table declares its dependencies and selects one checkout of each; a branch workspace's entries override the main workspace's. Only declarations make a dependency, never the presence of a directory. `workspace_dependencies` is the one reader that every command and the environment use.

## Sync

Commands resolve branches from local refs unless asked to fetch. `sync fetch` updates the repositories and prunes stale worktrees; `sync pull` also merges the upstream, where there is one, into every workspace and dependency checkout.

## Workspace Environment and Tmux

A workspace's environment combines its dependencies' paths with the project's dotenv and shell env files. Workspace sessions are tmux sessions running a per-workspace shell wrapper, which restores the workspace's identity after the user's rc file and so keeps sessions independent of inherited tmux state.

## Code Entry Points

- `src/agnette/agm/project/layout.py` — layout detection, role paths, workspace enumeration.
- `src/agnette/agm/project/worktree.py` — worktree creation and branch/remote synchronization.
- `src/agnette/agm/project/workspace_env.py`, `workspace_shell.py`, `workspace_setup.py` — environment, shell wrapper, setup scripts.
- `src/agnette/agm/project/dependency_env.py`, `dependency_checkout.py`, `config_git.py` — dependency environment, checkout discovery, config-directory git.
- `src/agnette/vcs/git.py` — shared git integration; `vcs/checkout.py` — recognizes checkouts from their files, so finding the project runs no git; `src/agnette/agm/tmux/` — tmux sessions and layout.
- `src/agnette/agm/commands/init.py`, `workspace/`, `worktree/`, `dep/`, `sync/`, `tmux/`, `config/` — the management commands.
