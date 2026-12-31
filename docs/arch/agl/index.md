# AgL Language Implementation

AgL (Agnette Language) is the statically typed workflow DSL run by AgM; agent and shell calls are ordinary typed expressions. The implementation is a compiler frontend, a typeless execution layer, and a host runtime. `PipelineDriver` compiles for `agm exec`, `agm check`, `agm test`, and registered package commands, and `ProgramHost` runs the result; the REPL reuses its passes incrementally, and package validation runs them only as far as it needs ([packages.md](../packages.md)).

## Compilation Pipeline

Every program, whole or one REPL entry at a time, flows through one pipeline:

```
source (.agl)
  → lexer        (INDENT/DEDENT, interpolation, one NAME token class)
  → parser       (Lark LALR grammar)
  → AST          (frozen dataclasses — the firewall)
  → scope        (whole-program name resolution, operator grouping)
  → typecheck    (whole-program checking; selects concrete operations)
  → match compile (exhaustiveness, redundancy, decision DAGs)
  → lower + link (closed, typeless executable program)
  → IR eval      (interpreter over the linked program)
        ↘ host runtime: agents and sessions, shell, Python FFI, codecs, rendering, tracing
```

- The linked IR is the only execution format; checked frontend objects never reach the evaluator.
- Passes never mutate the AST or another pass's output: each records conclusions in side tables keyed by stable node ids. Where scope cannot decide, it emits candidates that typecheck resolves.
- A successful compilation runs each stage once per source: results are handed forward and cached ([modules.md](modules.md)), and host-generated code compiles with the program.

## The Firewall

Only the lexer and parser (and the lexical highlighter, which reads lexer tokens) touch Lark; every later pass depends only on the AST dataclasses, and a compilation served from cache never loads Lark. Identifier case carries no meaning: types, constructors, and variables are distinguished by declaration namespace, never by spelling.

## Shared Agnette Layers

The firewall is semantic, not an I/O boundary. AgL uses the shared services under `agnette` without duplicating them:

- **Agents** — `agnette.agent`: specs, runner, sessions ([agents.md](../agents.md)).
- **Primitives** — `agnette.core` (process, env, fs, log, HTTP) and `agnette.util` ([core.md](../core.md)).
- **Configuration** — `agnette.config`: the engine-key catalog and qualified config tables ([config.md](../config.md)).
- **Packages** — `agnette.packages`: manifests, mounting, standard-library selection ([packages.md](../packages.md)).
- **Sandboxing** — `agnette.sandbox`, shared by agent and shell execution ([sandbox.md](../sandbox.md)).

The lazy `agnette.agl` façade preserves leaf imports. The temporary `agl` module is the Python companion API, not the implementation namespace ([execution/ffi.md](execution/ffi.md)).

## Expression-Oriented Design

AgL has no statement category: bindings, assignment, loops, and `if` without `else` are typed expressions, and a block yields its last item. Built-ins such as `print`, `exec`, and `ask`, and methods, are ordinary calls classified during resolution and checking, and all are first-class function values. Hence one call node in the AST and a unit type in the type system.

## Programs and Modules

A **program** is the entry module plus its transitive import and re-export dependencies. A `program def` is an ordinary function that is also a host-discoverable entry. See [modules.md](modules.md).

## Package Map

| Stage | Package |
|---|---|
| Lexer | `src/agnette/agl/lexer/` |
| Parser / grammar | `src/agnette/agl/parser/`, `src/agnette/agl/grammar/` |
| AST | `src/agnette/agl/syntax/` |
| Scope / name resolution | `src/agnette/agl/scope/`, `src/agnette/agl/infix.py` |
| Type checking | `src/agnette/agl/typecheck/` |
| Match compilation | `src/agnette/agl/matchcompile/` |
| Semantic foundation (values, types, type table, traits, analyses, exceptions) | `src/agnette/agl/semantics/` |
| Literal lexical rules and the value-syntax reader | `src/agnette/agl/value_syntax/` |
| Lowering / linking | `src/agnette/agl/lower/` |
| Execution IR | `src/agnette/agl/ir/` |
| Evaluator | `src/agnette/agl/eval/` |
| Host runtime services and FFI | `src/agnette/agl/runtime/` |
| Module loading | `src/agnette/agl/modules/` |
| REPL | `src/agnette/agl/repl/` |
| Test discovery, selection, runner, report | `src/agnette/agl/testing/` |
| Highlighting ([highlighting.md](../highlighting.md)) | `src/agnette/agl/highlight/` |
| Editor navigation (go-to-definition) | `src/agnette/agl/navigation.py` |
| Pipeline orchestrator, program host, compiled entry | `src/agnette/agl/pipeline.py`, `program_host.py`, `compiled_entry.py`, `entry_compilation.py` |
| Host leaves | `src/agnette/agl/diagnostics.py`, `recursion.py`, `warning_policy.py`, `standard_decoders.py`, `self_validation.py` |
| Program code run for the host, value completion | `src/agnette/agl/host_interpreter.py`, `completion.py` |
| Wire-format derivation | `src/agnette/agl/type_derivation.py`, `type_schema.py`, `semantics/shapes.py` |
| Compilation caches | `src/agnette/agl/artifact_cache.py`, `artifact_serialization.py`, `artifact_storage.py`, `entry_cache.py` |
| Shared vocabulary leaves | `src/agnette/agl/keywords.py`, `operator_names.py`, `zones.py`, `attributes.py`, `builtin_traits.py`, `warnings.py` |

## Layering

A test enforces the import contract ([testing.md](../testing.md)):

- The IR's data modules and the vocabulary leaves are the foundation; `semantics` builds on them; `syntax` is an AST-only leaf.
- `typecheck` reaches only scope's output, lower layers, and IR leaves; `matchcompile` imports nothing downstream.
- The IR depends only on its own data, the engine-key catalog, and the vocabulary leaves; the evaluator imports no frontend module directly; the runtime is eval-free; the program host sits on the evaluator and imports no pass; the pipeline sits on top. `highlight` sits above it; within AgL only the REPL and navigation import `highlight`.
- The vocabulary leaves, with `value_syntax/` and `modules/ids.py`, sit below every pass, so passes share vocabulary without depending on one another for it.

## What To Read Next

- [frontend/index.md](frontend/index.md) — lexer, parser, AST, scope, typecheck, match compilation.
- [execution/index.md](execution/index.md) — lowering, the IR, the evaluator, the host runtime, and the Python FFI.
- [modules.md](modules.md) — the module system and the compilation caches.
- [hosting.md](hosting.md) — the pipeline orchestrator, host parameters, tests, engine settings, diagnostics, warnings.
- [repl.md](repl.md) — the incremental REPL session and its front ends.

The language is documented for users in `docs/agl/reference/`; the standard library's sources under `packages/stdlib/src/` are its own reference.
