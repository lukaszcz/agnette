# Core Primitives

Two shared foundation packages serve both `agnette.agm` and `agnette.agl`. `agnette.core` holds the OS-facing building blocks; `agnette.util` holds pure, stdlib-only helpers usable from any layer.

## Process Execution

Subprocess work goes through `core/process.py`, which offers terminal-inheriting, foreground, and captured runs and tears down whole process groups, so an interruption takes descendants with it. Output captured for AgL is decoded strictly and output for display leniently. The few direct users of `subprocess` need something it does not offer, such as Pi's persistent RPC child ([agents.md](agents.md)) or handing the terminal to tmux.

Python signal handlers can raise anywhere and skip a frame's cleanup. Code that changes the owner of an OS resource must therefore follow the discipline described in `core/signals.py`.

## Environment and Filesystem

- Environments are passed explicitly as dictionaries, so each command controls what its subprocesses see.
- `core/fs.py` is the dry-run-aware filesystem interface.
- `core/toml.py` reads through the stdlib parser and edits round-trip, so updating one key preserves the rest of a file.
- `core/record_log.py` is the append-only log format that forked processes can share.

## Startup

A short `agm` run is dominated by startup, so `agm/main.py` answers a repeated help request from a cache ([cli.md](cli.md)) before importing the CLI, and otherwise first installs process-wide startup policies: a cache of generated dataclass code and deferred garbage collection. Whatever runs before the CLI imports only the lightest standard modules.

## HTTP Transport

`core/http.py` is the only importer of `requests`. The standard library's HTTP companion and the package fetcher both use it. It never persists cookies or reads `~/.netrc`.

## Python Environment

Package companions run in AgM's own interpreter. `core/pyenv.py` checks Python requirements against it and installs them; package installation, `agm pkg check`, and companion loading all use it ([package-store.md](package-store.md)).

## Dry Run

`--dry-run` sets an invocation mode consulted by the process and filesystem primitives, so planned and real operations share one implementation. Project-management, `pkg`, and `agm run` commands support it; commands that run AgL programs do not.

## Code Entry Points

- `src/agnette/core/process.py`, `env.py` — subprocess execution; environment handling.
- `src/agnette/core/signals.py`, `cleanup.py` — signal discipline; cleanup that preserves an exception in flight.
- `src/agnette/core/fs.py`, `toml.py`, `dotenv.py`, `path.py`, `parse.py` — filesystem, TOML, dotenv writing, path and string-parsing helpers; `origin.py` — where a host value was written; `record_log.py` — logs shared by processes.
- `src/agnette/core/http.py`, `pyenv.py` — HTTP transport; interpreter requirements.
- `src/agnette/core/dry_run.py`, `log.py` — dry-run state and output; trace-log files.
- `src/agnette/core/std_streams.py`, `dataclass_code.py`, `lazy_dataclasses.py`, `deferred_modules.py`, `heap.py` — standard streams and startup policies, cheap dataclass definitions and deferred library modules among them; `cache.py`, `code_fingerprint.py` — the disposable cache directory, and the identity of the code whose results it holds; `terminal.py` — the help width.
- `src/agnette/__init__.py` — lifts Python's int digit limit process-wide, since AgL ints are unbounded.
- `src/agnette/util/` — the pure helpers: graph algorithms, Unicode text rules, the AgL identifier grammar, interpolation, shell quote scanning, scoped context variables, dataclass reflection, and the pinned decimal context.
