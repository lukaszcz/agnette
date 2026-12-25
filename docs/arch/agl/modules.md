# AgL Modules

AgL programs are file-based module graphs. A module is addressed by a slash path such as `tools/format`; the loader resolves the entry module and its transitive import and re-export dependencies into a `ModuleGraph` before the whole-program passes run.

## Roots and Visibility

- **Loose roots** — a loose entry file's directory (or the working directory for inline source and the REPL), the global library in the AgM home, `[modules]` config, and CLI module paths — resolve any path beneath them; loose modules import freely.
- **Packages** are not roots: each selected package, and the standard library as `std`, mounts its trees (`PackageInfo.module_trees`): `src/` under its name, `tests/` under `<name>/tests`. A wildcard enters a tree only if its prefix includes that mount. Package modules may import only their own package, `std`, and declared dependencies; test modules are hidden from all other package modules ([packages.md](../packages.md)).
- A path must resolve to exactly one `.agl` file across all roots.
- A module's *owner* is the root or mount it resolved through; the entry's is its package, else the invocation root.
- An entry file owned by a package keeps that package's module id; an unowned entry (inline, REPL, loose file) is anonymous and cannot be imported.

Import, `use`, `hiding`, re-exports, and scoped imports are resolved by scope ([frontend/scope.md](frontend/scope.md#imports-and-use)); operator fixity travels with the declaring module ([frontend/scope.md](frontend/scope.md#operators)).

## Prelude and Built-in Declarations

- Every module except `std/prelude` receives the prelude unless the host disables it; the prelude only re-exports other standard modules.
- The standard declaration of a built-in name is its `builtin` declaration in any standard-library module; a non-stdlib `builtin` declaration overrides it. Undeclared built-ins (e.g. under `--no-stdlib`) fall back to reserved identities.
- Standard modules may declare host-backed `builtin var` bindings; only root `std/config` bindings are engine settings ([hosting.md](hosting.md)).
- Modules with `extern def` declarations have Python companions ([execution/ffi.md](execution/ffi.md)).

Library naming conventions are documented for users in `docs/agl/reference/modules.md`.

## Graph Adjacency

The graph keeps two adjacencies: full import/export edges, used to narrow a program's linked modules, and source-authored edges without loader injections, used for a `program def`'s declaration closure.

## Compilation Caches

Imported modules are precompiled on demand and reused in memory and across processes; an entry module is compiled afresh, with only its parse cached.

- **Stages.** Each stage's per-module output is retained: parsed syntax, resolution, type interfaces, checked bodies, match sites, and lowered IR. Linking, companion imports, configuration values, initializer evaluation, and runtime state stay per invocation.
- **Validation.** `artifact_cache.py` keys artifacts on the module's import/export closure and the sources of program-wide builtin types; disk reuse is content- and compiler-derived.
- **Identity.** `modules/parsed_module_cache.py` assigns content-addressed node namespaces, so unchanged declarations keep identity across processes. AST-only callers (package command discovery) parse through the same cache.
- **Checked modules** persist their side tables, an immutable type interface, and a journal of their environment mutations, replayed onto each program's environment; the whole-program environment is never persisted. Cached data is allowlisted by `artifact_serialization.py`.
- **Match sites** persist without their checked module or type table; each compilation pairs them with its own, so every host writes and reuses the same entries. A REPL session declaring its own builtins neither writes nor reads them.
- **Library preparation.** Whole-program scope and typecheck preparation over a set of reused library modules is retained in memory; each program forks it and prepares only its entry.
- **Storage.** `artifact_storage.py` owns the versioned on-disk slot under `$XDG_CACHE_HOME/agm/agl`: compiler-digest validation, atomic writes, and background reclamation. Any unusable or evicted entry falls back to ordinary compilation.

## Code Entry Points

- `src/agnette/agl/modules/` — module ids, roots, resolution, graph loading, the parsed-module and disk caches.
- `src/agnette/agl/artifact_cache.py`, `artifact_serialization.py`, `artifact_storage.py` — cross-compilation artifact cache, its serialization, and its storage.
- `src/agnette/config/module_roots.py`, `src/agnette/packages/` — configured and package-mounted roots.
- `packages/stdlib/src/` — the standard library.
