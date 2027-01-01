# CLI and Command Dispatch

AgM's entry point is a Typer application that defines the command tree, parses arguments into typed containers, and dispatches to command modules. The CLI layer is thin: it validates and packages inputs; the command module owns the work.

## Command Tree

`src/agnette/agm/commands/` mirrors the command tree (`agm pkg check` → `commands/pkg/check.py`), while the Typer wiring stays in `cli.py`. Startup time matters, so handlers are imported at dispatch, and resolving a built-in command never loads the package command index or the AgL pipeline.

A first word that names no built-in command is looked up among the registered package commands. The longest matching path runs its program through the same host as `agm exec` ([packages.md](packages.md)), on a command line built with Click alone: a package command never loads Typer or the built-in tree. The Typer root group hands whatever else reaches a registered command to the same code. Library modules that most runs import but never use are loaded at first use (`core/deferred_modules.py`).

## Argument Handling

- **Containers.** Options parse into one typed dataclass per command — the contract between CLI surface and implementation.
- **Dry run.** `--dry-run` sets a mode that the shared primitives consult ([core.md](core.md)).
- **Program flags.** A selected `program def` gets its own Click command. Its arguments, the module and function parameters it reaches, and the engine settings all become ordinary flags through one type-directed projection. Execution, help, and completion use the same command, so they never disagree.
- **Spellings.** A parameter can be named by its bare name or by a more qualified one. Nearer declarations claim a contested spelling first, host flags before all; CLI flags and config keys share this one resolution ([config.md](config.md)).
- **One discovery per invocation.** A program's flags are unknown until its source is compiled, so `agm exec` takes its tail unparsed, discovers the program once, and hands its compiled entry to execution. A repeated run, help, or completion is served the kept entry and loads no compiler ([agl/hosting.md](agl/hosting.md)).

## Error Reporting

`cli_errors.error_boundary` is the one error boundary: usage errors, AgL failures, malformed config files, and operating-system errors each become a formatted message. Anything else is a defect and keeps its traceback.

## Help and Completion

Built-in help texts live in `parser.py`; a program's help comes from its `@doc` and parameter documentation. Completion discovers dynamic values from git, the project layout, the package index, and AgL source, including a type's own `Complete` instance ([agl/hosting.md](agl/hosting.md)). Completion is advisory: any failure yields no suggestions. `shell_completion.py` alone knows each shell's reply protocol and quoting.

Printed help is kept in the disposable cache with everything it derives from, and a repeated request is answered from there before the CLI is imported. Only the code that prints a page decides that it is kept, so new help output must state its sources; incomplete help never is. A page outside any project serves every such directory. `agm pkg install` and `agm pkg switch` prepare every registered command: they compile its program and keep its help ahead of the first use.

## Code Entry Points

- `src/agnette/agm/main.py` — executable entry point; `registered_commands.py` — package commands: lookup, help, running; `cli.py` — Typer apps, global flags, dispatch; `cli_dispatch.py` — Typer's root group; `cli_errors.py` — error boundary; `help_cache.py` — kept help pages, and `cli_support/help_pages.py` — what the help of registered commands derives from.
- `src/agnette/agm/parser.py` — help texts and usage errors; `completion.py` — dynamic completions; `shell_completion.py` — per-shell protocols; `src/agnette/command_catalog.py` — command-path shape and reserved names.
- `src/agnette/agm/commands/` — implementations. `commands/exec_program.py` is the shared host for file, installed-reference, and registered AgL programs; `check.py`, `test.py`, `repl.py` host the other AgL commands; `commands/dev/` holds development and editor tooling.
- `src/agnette/agm/cli_support/` — argument containers (`args.py`; `exec_args.py` for program runs), lazy command tree (`command_tree.py`), `exec` target and module roots (`exec_target.py`, `exec_roots.py`), program discovery and its Click command (`program_discovery.py`, `program_options.py`), engine seeds (`engine_seeds.py`), agents for tests (`real_agents.py`), `pkg` store selection (`pkg_store.py`), warning policy (`warning_levels.py`), shared run options (`execution_options.py`), error rendering (`agl_errors.py`).
- `src/agnette/host_params/` — CLI-free host-parameter resolution: type projection (`projection.py`), spelling claims (`surface.py`), config values (`config.py`), `@inherit` (`inherit.py`). `cli_support` keeps only the Click side.
- `docs/commands/` — the user-facing command reference.
