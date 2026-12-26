# AgL Pipeline and Hosting

`PipelineDriver` (`agl/pipeline.py`) is the public entry point to AgL. It drives parse → scope → typecheck → match compile → lower/link → evaluate, assembles the host environment, and hands every artifact forward so a program compiles and lowers once however often a host resumes it. `agm exec`, registered commands (`commands/exec_program.py`), and `agm check` sit on it; the REPL drives the same passes incrementally ([repl.md](repl.md)), and package validation runs only module loading and scope. There is never a second pipeline: anything a host wants compiled is compiled with the program, and artifacts produced during CLI program discovery are handed to execution rather than recomputed. The sole exception is `standard_decoders.py`, which loads and scopes `std/config` itself when the program did not.

## Host Phases

- **Discovery.** `discover_programs` runs the static pipeline and reports each `program def`'s typed signature, `@doc`, and CLI option specs, plus the host parameters it reaches. Static reachability from the selected program — not module closure — decides which module and function parameters belong to it. Scope validates attributes, so hosts build command lines from these specs alone ([cli.md](../cli.md)).
- **Preflight.** `preflight_arguments` resolves every host parameter of the selected, lowered program in one pass. Values of every kind — program arguments, module and function parameters, engine settings — arrive in tiers ([config.md](../config.md)), rank by one tier order, and only the winners are decoded. Failures aggregate into pre-execution diagnostics: a usage error when the failing value was supplied by the invocation or an argument is missing or misbound, a configuration error otherwise. Engine settings are decoded first.
- **Own `Parse`.** For a parameter whose type reaches a custom `Parse`, the checker records its evidence (`CheckedModule.host_evidence`, lowered to `ExecutableProgram.host_evidence`) and preflight runs it through `agl/host_interpreter.py`: opened only when a text needs it, wired to companions, blocking agents and HTTP, with a fresh interpreter per slot reading and a host session per parameter reading, sharing no AgL state with the run. A refused invocation (invalid engine setting, unbound arguments) runs none. Config path readings share the preflight's starting directory, regardless of sibling parser effects.
- **Decoding.** One host-value decoder serves every surface: `text` crosses verbatim; anything else is strict JSON, else one [AgL value syntax](../../agl/reference/host-environment.md#value-syntax) literal read against the slot's decode schema. `Agent` adds its host shorthand ([agents.md](../agents.md)). Behavior is selected by the decode schema and the parameter's `Parse` evidence, both derived from its type, so dispatch cannot drift from it.
- **Execution.** `run_prepared` hands the interpreter its seeds: a module seed replaces that binding's initializer, a function seed that parameter's default, and engine seeds set the engine settings. Config-dependent services (agent dispatcher, session host, sandbox context) are built only after preflight succeeds.
- **Session end.** A run's interpreter owns a `HostSession`, which ends forked processes before closing agent sessions and companion state — settling after a normal end, terminating after any failure, interrupt, or signal — so no forked child outlives the run ([execution/runtime.md](execution/runtime.md)).
- **Tests.** `discover_tests` compiles a module and lists its `@test` functions with their case labels (`testing/labels.py`, by the case type's `Show` instance if it has one); `run_test` runs one on that artifact, on a test's host session ([execution/runtime.md](execution/runtime.md)) with declared defaults for every parameter and setting. `agm test` resolves targets to files, parsing each once (`testing/selection.py`), compiles them, and `testing/runner.py` runs the selected tests in forked processes over a `ProcessHost`, so its parent stays single-threaded and loads no companion; each potentially selected table renders its case labels by `show` in separate processes (`testing/isolation.py`) loading only the companions that `show`, or one of an exception, can reach, with a fresh host session per case (`host_interpreter.py`) and a supervisor cleaning up descendants on Linux; `testing/report.py` writes the report. The runner takes a file loader from its host and does not depend on `agnette.agm`.
- **Completion.** A parameter whose `Complete` evidence reaches a custom instance carries a `completion_key`; `completion.py` lowers the checked program and calls the instance through `host_interpreter.py` (blocked agents and HTTP, initial bindings, declared defaults) under a time limit in a dedicated forked supervisor, which cleans up its own descendants without touching the caller's children ([cli.md](../cli.md)).
- **Check only.** `agm check` stops after lowering: it binds no program arguments and imports no companions.
- **Navigation.** `agm dev definition` runs load, scope, and best-effort typecheck; `agl/navigation.py` then maps a source position to declaration locations from scope side tables, refined by type-check results for type-directed selections. Name occurrences come from the semantic highlighter ([highlighting.md](../highlighting.md)).

## Engine Settings

Engine settings are root `builtin var` bindings of `std/config`, catalogued in `config/engine_keys.py` ([config.md](../config.md)). Each is also a host parameter, so command surfaces project, rank, and shadow it like any other. Hosts seed the resolved values into the interpreter; a source write overrides a seed from that program point on. Agent output echo is a host option, not an engine setting.

## Diagnostics

All passes report through `agl/diagnostics.py`. A static warning is a diagnostic carrying its catalog name (`agl/warnings.py`). Only anticipated failures (`AglError`, resource and host-configuration errors, match issues) become diagnostics; unexpected exceptions propagate. `agl/recursion.py` turns stack exhaustion on over-deep source into a pre-execution diagnostic.

## Warning Policy

Static passes and caches keep every warning raw; `agl/warning_policy.py` decides per invocation which reach the user. An invocation resolves one `WarningPolicy` (`--warning` over `[warnings]` over the catalog default) and gives it to every driver it creates, so discovery, run, check, and REPL filter alike. The policy applies after type checking, in order:

1. **Dependency cap** — drops warnings anchored in *installed* files (store packages, the managed or shipped `std`) at any level, so a user `deny` cannot block an installed command. Origin is decided where packages and the standard library are selected, never read from cached module images.
2. **Source regions** — drops a warning inside an `@allow` region that names it.
3. **Levels** — `allow` drops, `warn` reports, `deny` turns the warning into an error that keeps its name.

A denied warning fails the invocation before match compilation, lowering, and evaluation.

## Self-Validation

Compiler self-checks (checker closure, match artifacts, deep IR validation, FFI class shapes, companion return checks) are gated by one toggle in `agl/self_validation.py`: on in tests, off in production ([testing.md](../testing.md)).

## Code Entry Points

- `src/agnette/agl/pipeline.py` — `PipelineDriver`: preparation, discovery, preflight, execution; `testing/` — test discovery, selection, runner, report.
- `src/agnette/agl/diagnostics.py`, `recursion.py`, `self_validation.py` — host-facing leaves; `warning_policy.py` — levels, `@allow` regions, denial.
- `src/agnette/agl/navigation.py` — position → declaration locations for editors.
- `src/agnette/agl/runtime/arguments.py`, `param_resolution.py`, `value_decode.py`, `engine_config.py` — argument binding, host parameter ranking and decoding, host-value decoding, engine settings; `src/agnette/agl/standard_decoders.py` — engine-setting decoders over the standard declarations.
- `src/agnette/agm/commands/exec_program.py`, `check.py`, `test.py`, `repl.py` — the CLI hosts; `src/agnette/agm/cli_support/` — discovery, CLI projection, engine seeds; `src/agnette/host_params/` — type projection, spellings, config and `@inherit` values.
