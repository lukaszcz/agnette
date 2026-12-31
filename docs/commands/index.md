# AgM overview

AgM (Agnette Manager) is the CLI agent project manager of Agnette (Agentic Notation &
Execution Toolkit). The `agm` executable manages **projects**: a repository, its branch
worktrees, dependency checkouts, per-workspace environment and setup, tmux sessions, and
sandboxed commands. It also runs AgL (Agnette Language) programs and manages AgL packages.

This page explains the concepts and the everyday workflow. Every command, option and
configuration key is specified in the [command reference](#command-reference) chapters.

## Projects

A project is a directory tree with fixed roles, read from disk; AgM keeps no separate
database. `agm init` creates it in one of two layouts:

```text
split                          embedded
myproject/                     myproject/           <- the main repository
├── repo/        main repo     ├── .agm/
├── worktrees/                 │   ├── worktrees/
├── deps/                      │   ├── deps/
├── notes/                     │   ├── notes/
├── scripts/                   │   ├── scripts/
└── config/                    │   └── config/
                               └── <repository files>
```

- **Split** keeps the repository in `repo/` beside the AgM directories. It is the default
  when `agm init` clones a repository or starts in a directory that is not a git repository.
- **Embedded** keeps the AgM directories in `.agm/` inside an existing repository, ignored
  through `.gitignore`. It is the default when the project directory is already a git
  repository.

| Role | Split | Embedded | Contents |
| --- | --- | --- | --- |
| Project directory | `myproject/` | `myproject/.agm/` | The directory that holds the roles below; `PROJ_DIR` |
| Main repository | `repo/` | `myproject/` | The main workspace |
| Worktrees | `worktrees/` | `.agm/worktrees/` | One git worktree per branch workspace, at `worktrees/<branch>` |
| Dependencies | `deps/` | `.agm/deps/` | Dependency checkouts, at `deps/<dep>/<checkout>` |
| Notes | `notes/` | `.agm/notes/` | Project notes kept outside the repository, in a git repository of their own |
| Scripts | `scripts/` | `.agm/scripts/` | The project's own AgL programs and [packages](pkg.md), kept outside the repository, in a git repository of their own |
| Config | `config/` | `.agm/config/` | Project and workspace [configuration](#configuration), in a git repository of its own |
| Package store | `packages/` | `.agm/packages/` | Project-local AgL packages, created by the first [`agm pkg install --project`](pkg.md) |

A command finds its project by walking up from the current directory to the nearest
project layout, and otherwise uses `PROJ_DIR`, so it behaves the same from any directory
of the project.

## Workspaces

A **workspace** is a checkout of the repository that AgM manages as a unit: its files, its
configuration and environment, its selected dependency checkouts, and its tmux session.

- The **main workspace** is the main repository. It is named `repo`, or by the branch it has
  checked out.
- A **branch workspace** is a git worktree under the worktrees directory, named by its
  branch. `agm open BRANCH` creates it, with the branch if needed, and `agm close BRANCH`
  removes it.

Each workspace has its own tmux session, named after the project (the main workspace) or
`<project>/<branch>`. Opening a workspace starts the session in the workspace directory with
the [workspace environment](#environment-variables) loaded; a newly created workspace also
runs its [setup scripts](#setup-scripts) once.

A **dependency** is another repository checked out under `deps/`. Each workspace declares
its dependencies and selects one checkout of each, so two branches can build against
different dependency branches at the same time; see [Dependencies](dependencies.md).

## Environment variables

AgM sets these in every workspace session, and `agm config env` prints them for any other
shell:

| Variable | Value |
| --- | --- |
| `PROJ_DIR` | The project directory: the project root in the split layout, its `.agm/` in the embedded one |
| `REPO_DIR` | The directory of the current workspace: the main repository or the branch worktree |
| `<DEP>_DIR` | The checkout the workspace selects for dependency `DEP`: the name in upper case with each run of other characters replaced by `_`, so `my-lib` gives `MY_LIB_DIR` |

The workspace environment is built in this order, later steps overriding earlier ones:

1. `PROJ_DIR` and `REPO_DIR`.
2. `<DEP>_DIR` from the `[deps]` tables of the project and workspace `config.toml`.
3. The project's `.env`, `.env.local`, then `env.sh`.
4. In a branch workspace, the workspace's `.env`, `.env.local`, then `env.sh`.

To load it into a shell outside a workspace session, or to refresh it after editing a config
file:

```bash
eval "$(agm config env)"
```

AgM itself reads these variables:

| Variable | Effect |
| --- | --- |
| `PROJ_DIR` | The project to use when the current directory is not inside one |
| `REPO_DIR` | The current workspace, when it names one of the project's; otherwise the workspace is found from the current directory |
| `AGM_HOME` | The AgM home, which holds the user-level `config.toml`, sandbox settings, the global AgL library and the package store. Defaults to `<prefix>/.agm` for an executable installed as `<prefix>/bin/agm`, if that directory holds a package store index, else `~/.agm` |
| `AGM_STDLIB` | Replaces the AgL standard library ([module resolution](agl.md#module-resolution)) |
| `XDG_CACHE_HOME` | Where AgM keeps its caches, in `agm/`: per-session shell files (`agm/shell/`), help pages (`agm/help/`), and compiled AgL code; defaults to `~/.cache` |

## Configuration

### `config.toml`

Settings are layered TOML files, merged by key, later layers overriding earlier ones:

1. `<install-prefix>/.agm/config.toml`, when AgM is installed under a prefix;
2. the AgM home's `config.toml`;
3. the project's `config/config.toml`;
4. in a branch workspace, its `config/worktrees/<branch>/config.toml`;
5. `.agm/config.toml` in the directory `agm` is invoked from.

String values expand `$VAR` and `${VAR}` when the variable is defined
([Environment variables](config.md#environment-variables)).

| Table | Configures | Reference |
| --- | --- | --- |
| `[project]` | `name`: the project name, used for tmux session names; read from the project's `config.toml` only | [Workspaces](workspaces.md) |
| `[deps]` | The dependencies of each workspace and the checkout it selects for each; maintained by `agm dep` | [Dependencies](dependencies.md) |
| `[run]`, `[run.<command>]` | Sandbox memory and swap limits, pseudo-terminal, command aliases | [Sandboxing](run.md) |
| `[exec]`, `[repl]`, `[agent]`, `[modules]` | AgL engine settings, REPL settings, agent defaults, module roots | [AgL workflow DSL](agl.md) |
| `[warnings]` | Levels of AgL static warnings | [Configuration](config.md#warnings) |
| `[packages]` | Package version pins | [Packages](pkg.md) |
| Program and module tables | Arguments of AgL programs and parameters of AgL modules | [Host environment](../agl/reference/host-environment.md) |

### The project config directory

The config directory holds what is shared by the whole project, and under `worktrees/` one
subdirectory per branch workspace for what differs there:

```text
config/
├── config.toml        project settings and [deps]
├── .env, .env.local   environment variables, dotenv syntax
├── env.sh             environment variables, sourced by bash
├── setup.sh           setup script run in a new workspace
├── sandbox/           sandbox settings, <command>.json and default.json
├── .<name>            other dot files and directories, copied into each new worktree
└── worktrees/
    └── <branch>/      workspace config: config.toml (settings and [deps]), .env,
                       .env.local, env.sh, dot files
```

- **Environment files** feed the [workspace environment](#environment-variables). Use `.env`
  for plain assignments, `.env.local` for local overrides of them, and `env.sh` when shell
  logic is needed.
- **Dot files** such as `.env` or an editor or agent settings directory are copied into a
  branch worktree when it is created, the workspace's own copies overriding the shared ones.
  [`agm config copy`](config.md) repeats the copy into any directory.
- **Workspace config** is created with the workspace. A new branch workspace inherits the
  dependencies of its parent workspace, and the files of the parent's workspace config when
  the parent is itself a branch workspace.
- **Version control.** When the config directory is a git repository, as `agm init` makes it,
  AgM commits the changes it makes there.

### Setup scripts

A new workspace runs its executable setup scripts once, in this order, with the workspace
environment and the workspace directory as the working directory:

1. the project's `config/setup.sh`;
2. the workspace's `.config/setup.sh`;
3. the workspace's `.setup.sh`.

`agm workspace setup` runs them again in the current workspace.

### Sandbox settings

[`agm run`](run.md) and AgL agent calls run commands in a sandbox whose filesystem and
network policy comes from JSON settings files: `<command>.json`, else `default.json`, merged
from the AgM home's `sandbox/`, the project's `config/sandbox/`, and `.sandbox/` in the
invocation directory.

## Basic usage

Create a project around a repository and enter it:

```bash
agm init myproject https://github.com/org/repo.git   # split layout, clone into repo/
cd myproject
agm open repo                 # tmux session of the main workspace
```

In an existing repository, `agm init` alone creates the embedded layout.

Work on a branch in its own workspace:

```bash
agm open feat/login           # create the branch, its worktree and its session
agm open -p main feat/search  # base a new branch on main
agm workspace list            # the main workspace and every branch workspace
agm close feat/login          # remove the worktree, the branch and the session
```

Add a dependency and select a checkout for the current workspace:

```bash
agm dep new https://github.com/org/lib.git   # clone into deps/lib/, export LIB_DIR
agm dep switch -b lib feat/login             # a branch of lib for this workspace
```

Keep everything current, and run commands and workflows:

```bash
agm sync pull                 # fetch, then merge in every workspace and dependency
agm run claude                # run a command in the sandbox
agm exec workflow.agl         # run an AgL program
agm test                      # run the tests of the package here
```

## Command reference

```text
agm <command> [options] [args]
```

- `agm help` prints the command overview, and `agm help <command>` a command's or group's
  help; every command also accepts `-h`/`--help`.
- `--dry-run`, on the commands whose usage lists it, prints the planned actions as `dry-run:`
  lines instead of performing them. Its standard output holds nothing else: progress headings
  are marked `dry-run:` too, and result lines are omitted.
- `agm --version` prints the AgM and AgL standard-library versions.
- `agm --install-completion` installs shell completion for the current shell, and
  `agm --show-completion` prints the completion script. Upgrading AgM does not update an
  installed script; install it again to get changes to it.

| Chapter | Commands |
| ------- | -------- |
| [Workspace and project lifecycle](workspaces.md) | `agm init`, `agm open`/`close`, `agm workspace`/`wsp`, `agm sync` |
| [Dependencies](dependencies.md) | `agm dep` |
| [Configuration](config.md) | `agm config` copy/env/update, `[warnings]`, path-valued settings |
| [Sandboxing](run.md) | `agm run` |
| [Worktrees](worktrees.md) | `agm worktree`/`wt` |
| [tmux sessions](tmux.md) | `agm tmux` |
| [AgL workflow DSL](agl.md) | `agm exec`, `agm check`, `agm test`, `agm repl` |
| [Packages](pkg.md) | `agm pkg` init/check/create/install/switch/uninstall/list/info/sync |
| [Development tooling](dev.md) | `agm dev highlight`, `agm dev definition` |

Packages can register their `program def` entries as further `agm` commands; `agm help`
lists them under *Registered commands*.
