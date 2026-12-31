# AgL REPL

`agm repl` evaluates one entry at a time with the same passes and runtime as `agm exec`. This document covers what makes it incremental.

## Incremental Sessions

`ReplSession` keeps a persistent environment. Each entry is compiled and evaluated exactly once against the accumulated declarations, imports, and runtime values, so agent calls never replay.

- **Entry scope.** Resolution within an entry is declaration-wide, as in a file. An entry sees no later entry's declarations, so loading a plain file, one item per entry, can differ from `agm check`.
- **Supersession.** A redeclaration is a fresh declaration identity. Retained values, aliases, methods, and instances keep the declaration they were checked against.
- **Failure.** A statically rejected entry changes nothing. An entry that fails at run time keeps its completed effects and promotes only the declarations that completed with their dependencies.
- **Settings and parameters.** With no program to reach them from, engine settings are resolved once at startup and then persist as ordinary state, and the parameters of every loaded module are seeded from their configuration ([config.md](../config.md)).
- **Host lifetime.** One host session is shared by all entries and lasts until the REPL is closed or reset ([execution/runtime.md](execution/runtime.md#host-sessions-and-processes)).

## Retained Libraries

Every entry compiles a whole program, but library modules keep their compiled artifacts, linked code, and initialized state while their dependencies are unchanged. An entry that invalidates a library relinks it under fresh declaration identities, and values of the old types stay valid. Code links into a persistent image (`lower/repl.py`); neither it nor runtime state leaves the session.

## Front Ends

`repl/loop.py` owns the UI-free loop, parameterized by a reader and writer. `repl/console.py` and `repl/themes.py` alone import prompt_toolkit; the console styles input with the shared lexical categories ([highlighting.md](../highlighting.md)). `repl/plain_console.py` serves pipes and dumb terminals, and the Emacs mode runs on it.

A front end lexes the buffer to decide whether an entry is complete, and hands that lex on to evaluation, so classification and evaluation share one lex and one parse.

Meta-commands live in `repl/meta.py`. Those that inspect the session use ordinary scope lookup and type checking and promote nothing; those that change a persistent `[repl]` setting report the change, and the CLI host saves it.

## Code Entry Points

- `src/agnette/agl/repl/session.py` — the incremental session; `entry_pipeline.py` — the pipeline of one entry; `entry.py` — entry result types.
- `src/agnette/agl/repl/loop.py`, `console.py`, `plain_console.py` — the shared loop and front ends; `meta.py` — meta-commands.
- `src/agnette/agl/repl/render.py`, `type_display.py`, `info_docs.py`, `info_sections.py`, `themes.py`, `theme_selection.py` — rendering, type display, `:info` output, themes.
- `src/agnette/agl/lower/repl.py` — incremental linking.
- `src/agnette/agm/commands/repl.py` — the CLI host.
