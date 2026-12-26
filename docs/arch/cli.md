# CLI and Command Dispatch

AgM's entry point is a Typer application that defines the command tree, parses arguments into typed containers, and dispatches to command modules. The CLI layer is thin: it validates and packages inputs; the command module owns the work.

## Command Tree

A root app plus one sub-app per command group. `src/agnette/agm/commands/` mirrors the tree (`agm pkg check` → `commands/pkg/check.py`); the Typer wiring stays in `cli.py`. Startup is lazy: handlers are imported at dispatch, and a run builds only the built-in commands its command line names (`cli_support/command_tree.py`).

`agm test` (`commands/test.py`) supplies the test runner ([agl/hosting.md](agl/hosting.md)) with a driver per file, on that file's module roots, after checking the requirements its package declares. Its command-line errors exit 2; other commands' exit 1.

`agm dev` owns development and integration tooling: highlighting export ([highlighting.md](highlighting.md)) and go-to-definition ([agl/hosting.md](agl/hosting.md)).

When no built-in command matches, a lazy fallback (`cli_dispatch.py`) resolves the longest registered package command path, then shows group help or runs the program through the same host as `agm exec` ([packages.md](packages.md)). Resolving a built-in command never loads the package command index or the AgL pipeline.

## Argument Handling

- **Containers.** Options parse into one typed dataclass per command (`cli_support/args.py`) — the contract between CLI surface and implementation.
- **Dry run.** `--dry-run` sets the mode consulted by shared primitives ([core.md](core.md)).
- **Program flags.** A selected `program def` gets its own Click command (`cli_support/program_options.py`): its arguments, the module and function parameters it statically reaches, and the engine settings become ordinary flags through one type-directed projection, decoded by the shared host value decoder ([agl/hosting.md](agl/hosting.md)). Value precedence is in [config.md](config.md).
- **Spellings.** A parameter is addressable from a bare name up to a fully qualified one. `host_params/surface.py` awards each spelling to the first claim level that claims it: reserved host flags, the program signature, every parameter's most qualified spelling, then parameters of the program's module, of its owner (the root or package mount it resolved through), of other owners, and finally engine settings. Nearer declarations therefore shadow farther ones, every named-module parameter stays addressable by its most qualified spelling, and a spelling contested within one level is ambiguous only where used. CLI flags and config keys resolve over the same levels.
- **`agm exec` tail.** `exec` takes its whole tail as one catch-all, because a program flag's arity is unknown until the target selects the program. Execution, help, and completion share that split and one memoized program discovery per invocation, whose compiled artifacts execution reuses.
- **Host flags.** Execution flags shared by `exec`, `repl`, and registered commands are declared once (`cli_support/execution_options.py`) and reserved against program flags. Each invocation resolves one warning policy (`cli_support/warning_levels.py`) and gives it to discovery and run alike.

## Error Reporting

`cli.main` is the one error boundary. Click runs non-standalone, so parse errors take AgM's usage-error shape (`parser.py`); AgL failures render through `cli_support/agl_errors.py`; an unparsable TOML file or an `OSError` becomes one `error:` line. Anything else is a defect and keeps its traceback.

## Help and Completion

Help texts and the command overview live in `parser.py`, keyed by command path; the overview appends registered package commands. A selected program renders its own help from its `@doc` and parameter docs. Shell completion (`completion.py`) discovers dynamic values — branches, dependencies, project paths, tmux sessions, registered command paths, and program parameters — from git, the project layout, the package index, and AgL source (AgM paths and path settings through `core/path.py`; program values from the candidates derived from their types, `agl/semantics/completion.py`, or from their type's `Complete` instance, the standard library's for `path`, `git::ref` and `duration` included, run by `agl/completion.py`, which only such a slot imports). Git ref completion runs through the AgL shell boundary and uses the `std/git` Python companion to discard undecodable names individually; failures degrade to no suggestions. Help, completion, and execution of a program derive from the same built command, so they never disagree.

`shell_completion.py` handles each shell's reply protocol: candidates and help are quoted or filtered, and `--flag=value` is completed as one word. An empty `Complete` result suppresses filename fallback in Bash and zsh. Bash's installed script passes the command line and cursor; Fish uses one reply for both candidates and the fallback decision.

## Code Entry Points

- `src/agnette/agm/main.py` — executable entry point; `cli.py` — Typer apps, global flags, dispatch, error boundary; `cli_dispatch.py` — registered-command fallback.
- `src/agnette/agm/parser.py` — help texts and usage errors; `completion.py` — dynamic completions; `shell_completion.py` — per-shell protocols; `src/agnette/command_catalog.py` — command-path shape and reserved names.
- `src/agnette/agm/commands/` — implementations; `commands/exec_program.py` is the shared host for file, installed-reference, and registered AgL programs; `commands/check.py` runs the static pipeline only; `commands/dev/` holds the development tooling.
- `src/agnette/agm/cli_support/` — argument containers (`args.py`), lazy command tree (`command_tree.py`), `exec` target and module roots (`exec_target.py`, `exec_roots.py`), program discovery and its Click command (`program_discovery.py`, `program_options.py`), engine seeds (`engine_seeds.py`), `pkg` store selection (`pkg_store.py`), warning policy (`warning_levels.py`), shared run options (`execution_options.py`), error rendering (`agl_errors.py`).
- `src/agnette/host_params/` — CLI-free host-parameter resolution: type projection (`projection.py`), spelling claims (`surface.py`), config values (`config.py`), `@inherit` (`inherit.py`). `cli_support` keeps only the Click projection.
- `docs/commands/` — the user-facing command reference.
