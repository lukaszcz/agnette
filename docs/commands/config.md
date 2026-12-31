# Configuration

The [overview](index.md#configuration) introduces AgM's configuration files. This chapter
specifies the `agm config` commands and the settings shared by all commands.

| Command | Description |
|---|---|
| [`agm config copy DIRNAME`](#agm-config-copy) | Copy the project's dot config files into an existing directory |
| [`agm config env`](#agm-config-env) | Print shell statements that set the current workspace environment |
| [`agm config update`](#agm-config-update) | Create missing `config.toml` files, complete their `[deps]` tables, and commit the changes |

`agm config cp` is an alias of `agm config copy`.

## Config files

`config.toml` settings merge from these files, by key, later files overriding earlier ones:

1. `<install-prefix>/.agm/config.toml` when AgM is installed with one;
2. the selected AgM home's `config.toml` when distinct (`$AGM_HOME`, otherwise the populated
   installation home, otherwise `$HOME/.agm`);
3. `<project-config-dir>/config.toml`;
4. in a branch workspace, `<project-config-dir>/worktrees/<branch>/config.toml`, for the branch
   checked out there;
5. `./.agm/config.toml`.

So a workspace can override any project setting, except `[project] name`, which is read from the
project's file only, and `[modules] roots`, which accumulates: the roots of every layer apply.
The current workspace is the one `$REPO_DIR` names, else the one containing the current
directory.

A layer that exists but cannot be read, or is not valid TOML, fails the command that loads it:
one `error:` line on stderr naming the file (and the TOML line and column), exit 1. So does a
value of the wrong type in a table the command reads (`[exec]`, `[warnings]`, `[agent]`,
`[modules]`, `[repl]`, `[run]`), or a key one of these tables other than `[exec]` does not
define: the line names the key, the file setting it, what was expected and what was got. An
unknown `[exec]` key draws a warning and is ignored.

### Environment variables

Every string value in `config.toml` and in the [`[config]`](pkg.md#config) table of a package's
`package.toml`, including array elements and values in nested tables,
expands `$VAR` and `${VAR}` from the environment `agm` runs in, so `$VAR` has the same value as
`%${VAR}` in AgL source:

```toml
[review.main]
file = "$PROJ_DIR/notes/plans/*.md"
```

This includes `$PROJ_DIR` and `$REPO_DIR`, which a workspace session or
[`agm config env`](#agm-config-env) sets; `agm` does not define them itself.

A reference to an undefined variable stays as written, as does any other `$`. Write `\$VAR` for
a literal `$VAR`: `'\$VAR'` in a TOML literal string, `"\\$VAR"` in a basic one. Keys are not
expanded.

## `agm config copy`

```text
agm config copy [--dry-run] DIRNAME
```

Copies the dot-prefixed files and directories of the project config directory, except
`.git`, into the existing directory `DIRNAME`.

- From the main workspace, it copies the shared entries.
- From a branch workspace, it copies the shared entries first, then the matching entries of
  the workspace config, so workspace overrides shared.
- From a branch workspace, `.env` and `.env.local` are merged instead: the shared `.env` is
  copied, and `.env.local` is written with the values of the shared `.env`, shared
  `.env.local`, workspace `.env` and workspace `.env.local`, later ones overriding earlier
  ones as in `agm config env`.

Creating a worktree with `agm workspace open` or `agm worktree new` performs this copy into
the new worktree.

## `agm config env`

```text
agm config env
```

Prints the `export` and `unset` statements that turn the current environment into the
environment of the current workspace. Apply them with:

```bash
eval "$(agm config env)"
```

The environment is resolved as by `agm workspace open`:

1. `PROJ_DIR` and `REPO_DIR`;
2. the `[deps]` tables of the project and workspace `config.toml`, as
   [`<DEP>_DIR`](dependencies.md#dependency-environment) variables;
3. the project's `.env`, `.env.local`, then `env.sh`;
4. in a branch workspace, the workspace config's `.env`, `.env.local`, then `env.sh`.

In the dotenv files, `${VAR}` resolves against the workspace environment built so far plus
earlier assignments, including prior layers; `${VAR:-default}` defaults an undefined
variable. An invalid line is ignored with a warning. `env.sh` is sourced by `bash` in the
workspace directory, under `set -euo pipefail`: a failing command or a reference to an unset
variable is an error. Its output is shown, on stderr, only when sourcing fails.

## `agm config update`

```text
agm config update [--dry-run]
```

Creates the missing `config.toml` of the project and of every branch workspace under the
project config directory, completes their `[deps]` tables, and commits the result to the
config repository with the message `chore: update config`. The commit includes every
`config.toml` and any other modification of tracked files there.

A `[deps]` table is completed for the dependencies its workspace
[declares](dependencies.md#dependency-environment): its own entries and, in a branch
workspace, those of the main workspace. A dependency that only exists under `deps/`, or
that only another branch workspace declares, is not added.

- An entry that names an existing checkout of its dependency (a git checkout at
  `deps/DEP/ENTRY`) is kept, so a checkout selected with
  [`agm dep switch`](dependencies.md#agm-dep-switch) survives the update.
- A missing entry, or one naming no such checkout, is set to the default: the dependency's
  main checkout for the main workspace, and for a branch workspace the checkout named after
  its branch, else the main checkout. An entry of a dependency without any checkout is left
  as it is.

To move a workspace back to a default checkout, or to declare a dependency that is only on
disk, select the checkout with `agm dep switch`.

## Warnings

The `[warnings]` table sets the level of each named static warning for `agm exec`,
`agm check`, `agm repl` and registered package commands ([`agm test`](agl.md#agm-test) is
hermetic and ignores it). Each key is a
[warning name](../agl/reference/warnings.md#catalog), and each value is one of:

- `"allow"`: drop the warning;
- `"warn"`: report it (the default);
- `"deny"`: report it as an error, so `agm exec` runs nothing and exits 1.

```toml
[warnings]
unquoted-exec-hole = "deny"
tab-indentation = "allow"
```

Layers merge by key, the most specific layer winning. `--warning NAME=LEVEL` on the command
line overrides the table, and a source `@allow` outranks both
([`agm exec`](agl.md#agm-exec)). An unknown warning name or a level other than the three is
a host configuration error (exit 1).

## Path-valued settings

Besides [environment variables](#environment-variables), path-valued `config.toml` fields (e.g.
`[modules] lib_root`, `roots`) expand a leading `~`. One config file serves every command, so
an irrelevant broken path does not block loading; any resulting failure follows the consuming
command's normal path semantics.

A `path`-typed AgL host parameter set in config (a program argument, module parameter or
engine path setting such as `trace-file`) is path-valued too: it expands a leading `~`,
and a relative value resolves against its defining config file, else the invocation
directory when that path does not exist there ([Reading
paths](../agl/reference/types.md#reading-paths)). So are paths nested in an array or table
value, table keys included.

A parameter type with its own `Parse` instance reads a config string itself, with the
directory of the file that sets it
([details](../agl/reference/host-environment.md#a-types-own-parse)).

## Automatic commits

When the config directory is a git repository, AgM commits the changes it makes there. This
covers `agm config update`, `agm init`, `agm open`, `agm close`, `agm dep new`,
`agm dep switch`, `agm dep rm`, and `agm worktree new`, each committing the config it adds, updates, or
removes for the affected workspace.

`agm init --no-git-init` (or `--no-config-git`) creates no config git repository, which
disables these commits.
