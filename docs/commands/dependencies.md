# Dependencies

A dependency is another repository checked out under the project's `deps/` directory, so
that workspaces can build and test against it. `agm dep` clones dependencies, adds
checkouts of their branches, and records which checkout each workspace uses.

| Command | Description |
|---|---|
| [`agm dep list [-v\|--verbose] [--all]`](#agm-dep-list) | List dependency checkouts |
| [`agm dep new [-b\|--branch BRANCH] [--dry-run] REPO_URL`](#agm-dep-new) | Clone a new dependency |
| [`agm dep switch [-b\|--branch] [--fetch \| --no-fetch] [--dry-run] DEP BRANCH`](#agm-dep-switch) | Select or add a dependency checkout |
| [`agm dep rm [--dry-run] DEP/NAME_OR_BRANCH \| DEP/repo \| DEP/MAIN_CHECKOUT`](#agm-dep-rm) | Remove a dependency checkout or worktree |
| [`agm dep rm --all [--dry-run] DEP`](#agm-dep-rm) | Remove an entire dependency directory |

`agm dep remove` is an alias of `agm dep rm`.

## Layout

```text
deps/
└── lib/               the dependency DEP, named after its repository
    ├── main/          the main checkout, named after the branch it was cloned from
    └── feat/login/    a linked worktree for another branch
```

Each dependency directory holds a main checkout, a clone, and any number of Git worktrees
linked to it. A checkout is named by its path under `deps/DEP/`.

## Dependency environment

A workspace declares its dependencies, and selects one checkout of each, in the `[deps]`
table of its `config.toml`: `config/config.toml` for the main workspace,
`config/worktrees/<branch>/config.toml` for a branch workspace.

```toml
[deps]
my-lib = "feat/app"
```

Environment loading turns each entry into a `_DIR` path variable before `.env` and `env.sh`
load: the entry above provides
`MY_LIB_DIR=/path/to/proj/deps/my-lib/feat/app`. The variable name is
the dependency name in upper case, with each run of characters other than letters and digits
replaced by `_`, and a `_` before a leading digit.

A branch workspace also inherits the main workspace's entries: its dependencies are its own
entries and the main workspace's, its own entry for a dependency overriding the main one.
[`agm dep list`](#agm-dep-list), the environment, and every command below use these same
dependencies.

Only these commands add an entry, so a directory under `deps/` is not by itself a dependency
of any workspace:

- [`agm dep new`](#agm-dep-new) and [`agm dep switch`](#agm-dep-switch) declare a dependency
  for the current workspace.
- [`agm init`](workspaces.md#agm-init) declares the dependencies already under `deps/` for
  the main workspace while no config declares any, as when a project with checked-out
  dependencies is first initialized.
- Opening a branch workspace gives it the dependencies of its parent workspace (the main
  workspace by default; a branch parent's include the main workspace's): for each, the
  checkout named after the new branch when it exists, else the dependency's main checkout.
  A branch parent's config files are copied first, so its own selections carry over.
- [`agm config update`](config.md#agm-config-update) gives every branch workspace the
  dependencies of the main workspace that it lacks, and repairs entries that name no
  existing checkout.

A dependency that one branch workspace declares therefore stays out of the main workspace
and of unrelated branch workspaces. [`agm dep rm`](#agm-dep-rm) removes or repoints the
entries of what it removes.

## `agm dep list`

Lists the dependencies of the current workspace, its own and inherited ones, as
`DEP/CHECKOUT` with the checkout it selects.

- `-v`, `--verbose`: show the checkout path after each entry, and mark an entry inherited
  from the main workspace with `(inherited)`.
- `--all`: list all dependency checkouts on disk instead of only the current workspace's
  dependencies.

## `agm dep new`

Clones `REPO_URL` into `deps/DEP/BRANCH`, where `DEP` is the repository name, and selects
that checkout for the current workspace. An existing `deps/DEP` is an error.

- `-b`, `--branch BRANCH`: clone the dependency's initial checkout from `BRANCH` instead of
  its default branch.

## `agm dep switch`

Selects `DEP`'s checkout for `BRANCH` in the current workspace's `[deps]` table. In a branch
workspace this entry overrides one inherited from the main workspace, which is left
unchanged.

- A checkout at `deps/DEP/BRANCH`, or one that has `BRANCH` checked out, is selected as is.
- Otherwise AgM adds a worktree of `BRANCH` at `deps/DEP/BRANCH` and selects it.

Options:

- `-b`, `--branch`: create `BRANCH` from the dependency's default branch before adding the
  worktree; without this flag, `BRANCH` must already exist.
- `--fetch`: fetch Git remotes before resolving branches.
- `--no-fetch` (default): skip fetching Git remotes; resolve existing remote branches from
  refs already available locally.

## `agm dep rm`

Targets:

- `DEP/NAME_OR_BRANCH`: remove a linked worktree, by directory name under `deps/DEP/` or by
  checked-out branch name, and delete its local branch with `git branch -d`.
- `DEP/repo`, or `DEP/MAIN_CHECKOUT` with the main checkout's directory name: remove the main
  checkout, and with it the dependency directory. This is an error while linked worktrees
  exist.
- `--all DEP`: remove the entire dependency directory, including the main checkout and any
  linked worktrees with their local branches.

Removing a whole dependency (`--all`, or its main checkout) deletes its entry from every
`[deps]` table. Removing a worktree makes every entry that selected it select the main
checkout instead. Each changed config file is reported.

Removal targets must be relative paths without `.` or `..` components. A dependency must
resolve below `deps/`, and its worktrees below that dependency's directory.

AgM checks every worktree it is to remove before removing any. A worktree that is locked, has
uncommitted or untracked files or initialized submodules, or is on a branch that is not fully
merged is an error that changes nothing. With `--all`, so is a detached worktree or one outside
the dependency.
