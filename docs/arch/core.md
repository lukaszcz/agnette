# Core Primitives

Two shared foundation packages serve both `agnette.agm` and `agnette.agl`. `agnette.core` holds the OS-facing building blocks; AgL's host runtime runs shell commands and agents, writes files, makes HTTP requests, and logs through them. `agnette.util` holds pure, stdlib-only helpers with no higher-layer imports.

## Process Execution

Subprocess work goes through `core/process.py`: terminal-inheriting, foreground, and captured runs, require-success variants that exit with an `error:` line, and process-group teardown so an interruption takes descendants down with it; `killing_descendants` also ends those that left the group (Linux).

- Captured output is held as bytes and decoded once: strictly for AgL-facing captures (invalid UTF-8 is a typed error), leniently for display and internal plumbing.
- A caller may register best-effort cleanup for a resource it owns but does not contain (`agm run`'s systemd scope).
- AgL hosts map terminating signals to `SystemExit`, so session cleanup runs.
- Deliberate exceptions include the persistent Pi RPC child ([agents.md](agents.md)), tmux's interactive terminal handoff, and the sandbox PTY relay.

`core/signals.py` sets the discipline for code that owns OS resources, because a raising signal handler can skip a frame's cleanup: ownership changes run with signals held, waits take signals only in their blocking calls, and cleanup that must survive a skipped frame is generator-owned (`core/cleanup.py`).

## Environment Handling

`core/env.py` clones and resolves environments, sources bash env files, and locates the installation prefix. Environments are passed explicitly as dictionaries, so each command controls what its subprocesses see; dotenv interpolation never mutates the process environment.

## Filesystem, TOML, and Dotenv I/O

`core/fs.py` is the dry-run-aware filesystem interface. `toml.py` reads through the stdlib parser and edits round-trip, so updating one key preserves the rest of a file; its one config loader also expands environment references ([config.md](config.md)). `dotenv.py` writes dotenv files (reads live in `env.py`). Its atomic writes go through one byte-writer, shared with streamed destinations such as HTTP downloads.

## Record Logs

`core/record_log.py` appends length-framed records to a file under an exclusive lock, so forked processes can share one log; a header makes appending and counting independent of its length.

## Startup

`agm/main.py` first opens any standard stream the process was started without (`core/std_streams.py`), before an import can take its descriptor. A short `agm` run is dominated by startup, so it then installs two process-wide policies before importing the CLI: `core/dataclass_code.py` serves the methods `dataclasses` generates from a per-interpreter cache under `$XDG_CACHE_HOME/agm` (`core/cache.py`), and `core/heap.py` keeps cyclic GC off until AgL evaluation starts.

## HTTP Transport

`core/http.py` is the only importer of `requests`: pooled sessions, streamed requests, atomic downloads with optional digest and size cap, and transport failures classified into one typed error. It never persists cookies or reads `~/.netrc`. Higher layers (`std/http`'s companion, the package fetcher) go through it.

## Python Environment

Package companions run in AgM's own interpreter. `core/pyenv.py` classifies PEP 508 requirements against that interpreter (or an overlay directory first) and installs them with `uv`, else `pip`; package installation, `agm pkg check`, and companion loading all use it ([package-store.md](package-store.md)).

## Dry Run and Cleanup

`--dry-run` sets an invocation mode consulted by the process and filesystem primitives, so planned and real operations share one implementation; `core/dry_run.py` also owns status output, so a dry run's stdout holds its plan only. Project-management, `pkg`, and `agm run` commands support it; AgL hosts never enable it. `core/cleanup.py` releases resources without masking an in-flight exception.

## Generic Utilities

`util/` is a dependency-free leaf usable from any layer: graph algorithms, Unicode scalar-text rules, message wording, the AgL identifier grammar, `%{name}` interpolation, `$NAME` environment references, a conservative POSIX shell quote-state scan, `ContextVar` scoping, a safe recursion-limit raise, and the pinned AgL decimal context.

## Code Entry Points

- `src/agnette/core/process.py`, `env.py` — subprocess execution and cleanup registration; environment handling.
- `src/agnette/core/signals.py`, `cleanup.py` — held-signal sections and waits; error-preserving and failure-only cleanup.
- `src/agnette/core/fs.py`, `toml.py`, `dotenv.py`, `path.py`, `parse.py` — dry-run-aware filesystem, TOML, dotenv writing, path (completion candidates, `~` expansion and configured-path anchoring included) and string-parsing helpers; `origin.py` — where a host value was written; `record_log.py` — logs shared by processes.
- `src/agnette/core/http.py` — the HTTP transport seam; `pyenv.py` — interpreter requirements.
- `src/agnette/core/dry_run.py`, `log.py` — dry-run state and output; trace-log files.
- `src/agnette/core/std_streams.py`, `dataclass_code.py`, `heap.py`, `cache.py` — closed standard streams and output redirection; startup caches and GC policy; the disposable cache directory.
- `src/agnette/__init__.py` — lifts Python's int digit limit process-wide, since AgL ints are unbounded.
- `src/agnette/util/` — the pure helpers.
