# AgL REPL

`agm repl` evaluates one entry at a time with the same passes and runtime as `agm exec`. This document covers what makes it incremental.

## Incremental Sessions

`ReplSession` keeps a persistent environment: each entry is compiled and evaluated exactly once against accumulated declarations, bindings, imports, `use`s, fixities, and runtime values, so agent calls never replay.

- **Entry scope.** Within an entry, resolution is a file's (declaration-wide). Across entries it is not: an entry sees no later declaration and a redeclaration supersedes, so `:load` of a plain file (one item per entry) can differ from `agm check`.
- **Supersession.** A redeclaration at the same path is a fresh declaration identity; retained values, aliases, methods, and instances keep the shape they were checked against. A later instance with the same head, in any scope, replaces an earlier one for implicit resolution, while the earlier stays usable by name. Imports and `use`s replace retained ones as scope decides.
- **Failure.** A statically rejected entry changes nothing. A runtime-failed entry keeps its completed effects and promotes only the declarations that completed with their dependencies available; the rest leave the prior generation intact.
- **Settings and seeds.** Engine settings are resolved once at startup without a program ([../config.md](../config.md)), then persist as ordinary state. Each entry runs in a fresh interpreter seeded with the session's module and function parameter values; with no program to reach them from, every loaded module's parameters are seeded from their declaration routes. Relinking a module seeds it anew, while its earlier functions keep their seeds. Seeds are read after companions are wired, so a type's own `parse` can read them, on a host-call interpreter ([hosting.md](hosting.md)) over a copy of the session's bindings.
- **Host lifetime.** One `HostSession` owns the agent sessions, companion state ([execution/ffi.md](execution/ffi.md)), and process host ([execution/runtime.md](execution/runtime.md)) shared by all entries. A failing entry terminates only the processes it forked; `close` and `:reset` terminate them all, and `:reset` replaces the host.

## Retained Library Image

Every entry compiles a whole program, but the session reuses library artifacts and linked code while their dependencies and wildcard expansions are unchanged. Relinking reuses parsed syntax with fresh declaration identities, preserving old values' types. A module checked before an import changed the built-in types keeps its checking, so its match sites stay out of the shared cache. Artifacts are retained with initialized library state and installed parameter seeds; failed entries retain only completed dependency-closed libraries. Runtime initialization tracks dependency closures separately from artifact versions, preserving state across unrelated builtin changes. Lowering uses a persistent link image (`lower/repl.py`); runtime state stays session-local.

## Front-End Seam

The UI-free `repl/loop.py` owns the loop, parameterized by a reader and writer. `repl/console.py` and `repl/themes.py` alone import prompt_toolkit; the console styles input with the shared lexical [highlighting](../highlighting.md) categories. `repl/plain_console.py` serves pipes, `TERM=dumb`, and `--plain`; Emacs uses it under `comint-mode`.

## Entries, Loading, and Introspection

- **One lex and parse per entry.** The front end lexes the buffer to classify it and hands the result through the loop to evaluation, so classification and evaluation share one lex and one parse. A statically rejected entry is re-read as a bare type off the same lex.
- **`:load`** runs a file as a sequence of entries placed at their file positions. A plain file is lexed and parsed once and split into entries; a saved transcript is split textually at its entry marks, each entry lexed and parsed alone, as typed. A file's leading `@!allow` governs every entry, and a transcript records the names each entry ran under, so a replay keeps its governance.
- **Rendering.** Entry results carry the compiled program's `ValueDescriptors`, so `repl/render.py` renders without a global registry; echo is decided from the checked static type. Values that a `Show` instance can take part in are rendered by an interpreter — the entry's only when echo is enabled for it, a fresh one over the latest program for `:bindings`/`:info`.
- **`:type`** checks against the same refreshed library graph as evaluation, without promoting it. **`:info`** resolves a spelling through ordinary scope lookup and describes retained declarations, including their `@doc` and `@!doc` attributes (`repl/info_docs.py`).

## Setting Persistence

`[repl]` settings (`theme`, `echo`, `echo-unit`) persist through one path: meta-commands report a change and `commands/repl.py` saves it via `config/general.py`. `--quiet` is session-only.

## Code Entry Points

- `src/agnette/agl/repl/session.py` — the incremental session; `entry_pipeline.py` — the incremental entry pipeline, reusing `PipelineDriver`'s host environment and helpers; `entry.py` — entry result types.
- `src/agnette/agl/repl/loop.py`, `console.py`, `plain_console.py` — the shared loop and front ends; `meta.py`, `render.py`, `type_display.py`, `info_docs.py`, `info_sections.py`, `themes.py`, `theme_selection.py` — meta-commands, rendering, type display, `:info` docs and sections, themes.
- `src/agnette/agl/lower/repl.py` — incremental linking.
- `src/agnette/agm/commands/repl.py` — the CLI host.
