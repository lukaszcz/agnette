# Configuration

AgM is configured through layered TOML files, merged so that more specific scopes override more general ones. Files are resolved relative to a *config context*: the user home, the current project, and the invocation directory. Commands read only the sections they need, so an invalid section affects only the commands that use it.

## AgM Home and the Standard Library

One AgM home holds config, sandbox settings, the AgL global library, and the package store. `AGM_HOME` selects it; otherwise it is an installation-local `.agm`, else `~/.agm`. `just install` copies the templates from the repository's `config/` into it.

The standard library is chosen per invocation: the `AGM_STDLIB` override, a development `std` checkout being worked in, the managed store package, then the shipped tree ([package-store.md](package-store.md)).

## Layering

General configuration merges, from least to most specific: install prefix, AgM home, project config directory, the current branch workspace's part of it, and the invocation directory's `.agm/config.toml`. Tables merge by key.

Each value keeps the directory of the file that set it. A relative path is therefore interpreted only where its AgL type is known, against that directory, rather than while loading.

The `agm config` commands copy project config into a workspace, print its environment, and create missing files.

## AgL Settings

Configuration can set any AgL host parameter: program arguments, module and function parameters, and engine settings. Values reach a parameter through several routes:

- a **program route** — the selected program's config table, also addressed by its registered command path;
- a **declaration route** — the table of the module or function declaring the parameter, or `[exec]` for an engine setting; program arguments have none;
- in-source and packaged defaults — `@inherit` (another command's configured value), `@config` on the program, and a package manifest's `[config]`.

| Kind | Precedence (highest first) |
| --- | --- |
| Host parameters | CLI > `@opt-env` > program route > `@inherit` > `@config` > manifest `[config]` > declaration route > default |
| Static-warning levels | source `@allow` > `--warning` > `[warnings]` > catalog default; `agm test` ignores `[warnings]` |

An engine setting takes no `@opt-env` or `@inherit`, and a source write to one outranks every tier from that program point on. For a call omitting `sandbox`, the agent's `[agent]` `sandbox` ranks between manifest `[config]` and `[exec]` ([agents.md](agents.md)). The REPL has no program, so only the CLI and declaration routes apply there.

Each concern has one owner:

- **Engine-key catalog** — the pure schema of engine settings, from which the checker, evaluator, and hosts all derive.
- **Routes** — which tables address a declaration.
- **Claims index** — which parameters address each configured key. Values, ambiguity errors, and undeclared-key warnings all come from it.
- **Resolver** — `host_params/config.py` resolves every parameter kind for every host and hands ranked values to preflight, which decodes only the winners ([agl/hosting.md](agl/hosting.md)).

## Sandbox Configuration

Sandbox settings are per-command JSON profiles discovered in the AgM home, the project config directory, and the invocation directory, and shared by `agm run` and AgL sandboxed calls ([sandbox.md](sandbox.md)).

## Code Entry Points

- `src/agnette/config/context.py` — config context, project discovery, per-invocation memo; `home.py` — AgM home resolution.
- `src/agnette/config/general.py` — layer loading, merging, and per-feature readers; `src/agnette/core/toml.py` — the one config-file loader.
- `src/agnette/config/engine_keys.py`, `qualified_keys.py`, `claims.py` — engine-key catalog, config routes, claims index.
- `src/agnette/host_params/config.py`, `inherit.py` — host-parameter value resolution; `@inherit`.
- `src/agnette/config/module_roots.py` — AgL module roots and standard-library selection; `src/agnette/stdlib_locator.py` — the shipped tree.
- `src/agnette/config/sandbox/` — sandbox settings discovery and merging.
- `src/agnette/agm/commands/config/` — the `agm config` commands; `config/` (repository root) — templates and editor integrations.
