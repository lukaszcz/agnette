# AgL Pipeline and Hosting

Hosting has two halves. `PipelineDriver` (`agl/pipeline.py`) runs the passes; `ProgramHost` (`agl/program_host.py`), its base, assembles the host environment and runs what they produced without importing any of them. `agm check` and `agm test` sit on the driver; the REPL drives the same passes incrementally ([repl.md](repl.md)).

Between them stands the `CompiledEntry` (`agl/compiled_entry.py`): data describing and linking every `program def` of an entry module, with only the functions they reach (`agl/reachable_functions.py`). `compile_entry` (`agl/entry_compilation.py`) returns it, compiled or kept from an earlier run ([modules.md](modules.md#compilation-caches)). Running, help, and completion of `agm exec` and registered commands all read that one artifact.

There is never a second pipeline: anything a host wants compiled is compiled with the program, and the compiled entry of CLI program discovery is handed to execution rather than recomputed. The sole exception is `standard_decoders.py`, which loads and scopes `std/config` itself when the program did not.

## Host Phases

- **Discovery** runs the static pipeline and reports each `program def` with its typed signature, documentation, CLI option specs, and the host parameters it reaches. Static reachability from the selected program, not module closure, decides which module and function parameters belong to it. Hosts build command lines from these specs alone ([cli.md](../cli.md)).
- **Preflight** resolves every host parameter of the selected, lowered program in one pass: program arguments, module and function parameters, and engine settings. All kinds share one tier order ([config.md](../config.md)), and only the winning values are decoded. Failures aggregate into diagnostics before anything executes.
- **Execution** seeds the interpreter with the decoded values. Services that depend on configuration are built only after preflight succeeds. The run's host session ends with it, whatever its outcome, and with it every attached process ([execution/runtime.md](execution/runtime.md#host-sessions-and-processes)).
- **Check only.** `agm check` stops after lowering: it binds no program arguments and imports no companions.

One host-value decoder serves every surface that supplies a value as text. Its behavior follows from the decode schema derived from the parameter's type, so no surface has rules of its own.

## Running Program Code for the Host

A parameter's type may have its own `Parse`, `Show`, or `Complete` instance, which the host must run outside the program's execution: to read an argument, name a test case, or complete a value. The checker records the evidence for such host uses, and `host_interpreter.py` runs it on the already compiled program, in an interpreter that shares no state with the run and has agents and HTTP blocked. Where the host process must not load program code, as for completion and case labels, this happens in a forked process with a time limit.

## Tests

`PipelineDriver` compiles a module once and lists its `@test` functions; each selected test then runs on that artifact. The runner behind `agm test` (`agl/testing/`) runs every test in a forked process of its own, so its parent stays single-threaded and loads no companion. It takes a file loader from its host and does not depend on `agnette.agm`. A test's effects are governed by its test context ([execution/runtime.md](execution/runtime.md#effect-policy)).

## Navigation

`agm dev definition` runs load, scope, and best-effort typecheck. `agl/navigation.py` then maps a source position to declarations from the passes' side tables, taking name occurrences from the semantic highlighter ([highlighting.md](../highlighting.md)).

## Engine Settings

Engine settings are root `builtin var` bindings of `std/config`, catalogued in `config/engine_keys.py` ([config.md](../config.md)). Each is also a host parameter, so command surfaces treat it like any other. Hosts seed the resolved values into the interpreter, and a source write overrides a seed from that program point on.

## Diagnostics

All passes report through `agl/diagnostics.py`. Only anticipated failures (source, resource, and host-configuration errors) become diagnostics; unexpected exceptions propagate. Stack exhaustion on over-deep source counts as anticipated (`agl/recursion.py`).

A message states what is wrong, what was expected, and how to repair it, in terms the reader can act on. The shared phrasing helpers are in `agl/diagnostics.py` and `util/text.py`; an unknown name is answered with the names that are valid there.

## Warning Policy

Static passes and module caches keep every warning raw; a compiled entry is kept per policy, with the warnings it reports. Each invocation resolves one `WarningPolicy` ([config.md](../config.md)) and gives it to every driver it creates, so discovery, run, check, and REPL filter alike. The policy applies after type checking, and a denied warning fails the invocation before match compilation. Warnings of *installed* packages never reach the user, so a `deny` level cannot block an installed command; origin is decided where packages are selected, never read from cached artifacts.

## Self-Validation

Compiler self-checks and the check of companion return values are gated by one toggle in `agl/self_validation.py`: on in tests, off in production ([testing.md](../testing.md)).

## Code Entry Points

- `src/agnette/agl/pipeline.py` — `PipelineDriver`: preparation, discovery, lowering, tests.
- `src/agnette/agl/program_host.py` — `ProgramHost`: preflight, companion wiring, execution; run results and errors.
- `src/agnette/agl/compiled_entry.py`, `entry_compilation.py`, `entry_cache.py` — the compiled entry, how a host obtains it, and how it is kept.
- `src/agnette/agl/host_interpreter.py`, `completion.py` — program code run for the host; value completion.
- `src/agnette/agl/testing/` — test discovery, target selection, case labels, isolation, runner, report.
- `src/agnette/agl/diagnostics.py`, `recursion.py`, `self_validation.py`, `warning_policy.py` — host-facing leaves.
- `src/agnette/agl/navigation.py` — source position to declarations, for editors.
- `src/agnette/agl/runtime/arguments.py`, `param_resolution.py`, `value_decode.py`, `engine_config.py` — argument binding, host-parameter ranking, host-value decoding, engine settings; `src/agnette/agl/standard_decoders.py` — engine-setting decoders over the standard declarations.
- `src/agnette/agm/commands/exec_program.py`, `check.py`, `test.py`, `repl.py`, `dev/definition.py` — the CLI hosts; `src/agnette/agm/cli_support/`, `src/agnette/host_params/` — CLI projection and host-parameter values ([cli.md](../cli.md)).
