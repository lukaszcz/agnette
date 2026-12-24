# Configuration

AgM is configured through layered TOML files resolved relative to a *config context* — the user home (from which the AgM home derives), the current project directory, and the invocation directory, which together determine the workspace — and merged so that more specific scopes override more general ones. Commands read only the sections they need. `load_config_toml` (`core/toml.py`) is the one function that reads, parses and expands a config file, including a package manifest's `[config]`; the manifest model keeps that table as written, for distribution.

## Config Context

The project directory comes from walking up from the invocation directory to a recognizable project layout, else from `PROJ_DIR` ([workspaces.md](workspaces.md)), so a command behaves the same from any workspace. `context.py` also memoizes reads repeated within one invocation, keyed by content stamps of their inputs.

## AgM Home and the Standard Library

One AgM home holds config, sandbox settings, the AgL global library, and the package store: `AGM_HOME`, else a populated `<install-prefix>/.agm`, else `~/.agm`. `just install` copies the templates from the repository's `config/` into it (`tools/install_agm_config.py`) and refreshes editor highlighting assets ([highlighting.md](highlighting.md)).

The standard library resolves from `AGM_STDLIB` (unchecked override), then a development `std` checkout containing the invocation's anchor, then the active managed `std` store package, then the shipped tree located by `agnette.stdlib_locator` ([package-store.md](package-store.md)).

## Layering and Precedence

General configuration merges from least to most specific: install prefix, AgM home, project config directory, the current branch workspace's `worktrees/<branch>/` subdirectory of it (`workspace_config_dir`), then the invocation directory's `.agm/config.toml`. Tables merge by key. Loading keeps values as written; each carries its file's directory. A path-valued AgL value is read where its type is known — `std/path`'s `Parse` instance for parameters, `agl/runtime/engine_config.py` for engine settings — both through `core/path.py`: a relative path resolves against that directory when it exists there, else the invocation directory. `$VAR` references in string values expand leniently as each file loads, so an irrelevant section never prevents loading.

Sections are consumed by specific features: `[run]`, `[exec]`, `[repl]`, `[agent]` ([agents.md](agents.md)), `[modules]`, `[packages]` (exact package-version pins), `[deps]` (workspace dependency branches), `[warnings]` (static-warning levels). The `agm config` group copies project config into a workspace, prints its environment, and creates missing files.

## AgL Settings

The remaining tables address AgL declarations. A **program route** is the selected program's qualified config table; a **declaration route** is the table of the declaring module (module parameter) or function (function parameter), `[exec]` for an engine setting, and absent for a program argument. A package-registered program is also addressed by its command path, each path prefix acting as a lower-specificity group table. `@config` entries on the selected `program def`, a package's manifest `[config]`, and `@inherit` addresses (another command's configured value) supply further tiers; none applies to `agm check` or the REPL.

| Kind | Precedence (highest first) |
| --- | --- |
| Host parameters (program arguments, function and module parameters, engine settings) | CLI > `@opt-env` > program route > `@inherit` > `@config` > manifest `[config]` > declaration route > default |
| Static-warning levels | source `@allow` > `--warning` (`exec`, `check`, `repl`) > `[warnings]` > catalog default; `agm test`: no `[warnings]` |

An engine setting takes no `@opt-env` or `@inherit`, and a source write to one outranks every tier from its program point onward. For a call omitting `sandbox`, the agent's `[agent]` `sandbox` ranks between manifest `[config]` and `[exec]` ([agents.md](agents.md)).

Each concern has one owner:

- **Engine-key catalog** (`config/engine_keys.py`) — the pure schema of engine settings; their host parameters, the checker, IR validation, and the evaluator all derive from it. Text of a duration setting is read by `core/parse.py`.
- **Routes** (`config/qualified_keys.py`) — a declaration's table paths and specificity tiers, and the rule telling a nested route table from a table-valued setting.
- **Claims index** (`config/claims.py`) — `table → leaf → claimants` over the program, declaration, and manifest routes. One scan of the leaves actually set yields the values, the ambiguity errors, and the undeclared-key warnings.
- **Resolver** (`host_params/config.py`) — resolves every host parameter kind and feeds the tiers, each value with its origin (`core/origin.py:ValueOrigin`: command line, environment, or config with the setting file's directory), to preflight ([agl/hosting.md](agl/hosting.md)); the REPL, having no program, resolves engine settings through the same path. `host_params/inherit.py` resolves `@inherit` addresses against the commands registered by mounted packages; inheritance is not transitive.
- **Errors** — a malformed file raises `ConfigFileError`, which the CLI error boundary reports for any command; an invalid value raises `ConfigKeyError` (key, defining file), which the command reading that section reports.

## Sandbox Configuration

Sandbox settings are per-command JSON profiles discovered in the AgM home, the project config directory, and the invocation directory's `.sandbox/`, merged across them, and shared by `agm run` and AgL sandboxed calls ([sandbox.md](sandbox.md)).

## Code Entry Points

- `src/agnette/config/context.py` — config context, project discovery, per-invocation memo; `home.py` — AgM home resolution (a leaf).
- `src/agnette/config/general.py` — layer loading, merging, and per-feature readers.
- `src/agnette/config/engine_keys.py`, `qualified_keys.py`, `claims.py` — engine-key catalog; config routes; the claims index.
- `src/agnette/host_params/config.py`, `inherit.py` — host-parameter value resolution; `@inherit`.
- `src/agnette/config/module_roots.py` — AgL module roots; `src/agnette/stdlib_locator.py` — the shipped stdlib tree.
- `src/agnette/config/sandbox/` — sandbox settings discovery and merging.
- `src/agnette/agm/commands/config/` — the `agm config` commands; `config/` (repository root) — templates and editor integrations.
