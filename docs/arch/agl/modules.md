# AgL Modules

AgL programs are file-based module graphs. A module is addressed by a slash path such as `tools/format`; the loader resolves the entry module and its transitive import and re-export dependencies into a `ModuleGraph` before the whole-program passes run.

## Roots and Visibility

- **Loose roots** are a loose entry file's directory (or the working directory for inline source and the REPL), the global library in the AgM home, `[modules]` config, and CLI module paths. They resolve any path beneath them, and loose modules import freely.
- **Packages** are not roots: each selected package, and the standard library as `std`, mounts its module trees under its name. A package module may import only its own package, `std`, and declared dependencies; test modules are hidden from all other package modules ([packages.md](../packages.md)).
- **Uniqueness.** A path must resolve to exactly one `.agl` file across all roots; no root shadows another.
- **Identity.** An entry file owned by a package keeps that package's module id. Any other entry (inline, REPL, loose file) is anonymous and cannot be imported.

Scope resolves what imports, `use`, `hiding`, and re-exports contribute ([frontend/scope.md](frontend/scope.md#imports-and-use)).

## Prelude and Built-in Declarations

- Every module except `std/prelude` receives the prelude unless the host disables it. The prelude only re-exports other standard modules. Outside the loader, only the parser names it, as the target of template-hole sugar ([frontend/syntax.md](frontend/syntax.md)).
- A built-in's standard declaration is its `builtin` declaration, in whichever standard-library module holds it. A `builtin` declaration outside the standard library overrides it, and a built-in that no loaded module declares has a reserved identity. A module importing the prelude reads built-in types only as that import brings them; any other module reads them bare.
- Modules with `extern def` declarations have Python companions ([execution/ffi.md](execution/ffi.md)).

## Compilation Caches

Imported modules are compiled on demand and reused in memory and across processes. A successfully compiled entry file is kept whole, linked with everything it loads, so repeating a run loads no compiler pass; installing a package does this ahead of the first run of each registered command ([cli.md](../cli.md)). Other entries (inline, REPL, tests) are compiled afresh, with only their parse cached.

- **Scope.** The output of every static stage and of lowering is retained per module. Linking, companion imports, configuration values, initializer evaluation, and runtime state belong to one invocation and are never cached.
- **Validity.** An artifact is valid for the exact sources of its module's dependencies, the sources of program-wide built-in types, and the compiler version. A kept entry file is valid while its modules' sources, the resolution of its imports, package ownership and dependencies, companions, and resources are what its compilation saw. Any unusable entry falls back to ordinary compilation.
- **Identity.** Declaration identities derive from module content, so an unchanged declaration keeps its identity across processes. This is what lets separately compiled modules link.
- **Data only.** Persisted artifacts hold allowlisted data. A checked module persists its own facts, which are replayed onto each program's environment; the whole-program environment is never persisted.

## Code Entry Points

- `src/agnette/agl/modules/` — module ids, roots, resolution, graph loading, the parsed-module and disk caches.
- `src/agnette/agl/artifact_cache.py`, `artifact_serialization.py`, `artifact_storage.py` — the artifact cache, its serialization, and its on-disk storage; `entry_cache.py` — kept entry files.
- `src/agnette/config/module_roots.py`, `src/agnette/packages/` — configured and package-mounted roots.
- `packages/stdlib/src/` — the standard library.
