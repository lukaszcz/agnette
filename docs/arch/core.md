# Core Primitives

Two shared foundation packages serve both `agnette.agm` and `agnette.agl`. `agnette.core` holds the OS-facing building blocks; AgL's host runtime runs shell commands and agents, writes files, makes HTTP requests, and logs through them. `agnette.util` holds pure, stdlib-only helpers with no higher-layer imports.

## Process Execution

Subprocess work goes through `core/process.py`: terminal-inheriting and captured runs, require-success variants, and process-group management (`kill_process_group` tears down a `Popen`'s group; `kill_group` signals any group by id, e.g. a forked AgL child's) so an interruption tears down descendants.

- The CLI variants (`require_*`, `*_or_exit`) exit with an `error:` line naming the command when it fails or cannot start; an absent program is reported as not installed.
- Callers may register a time-bounded, best-effort cleanup command for a resource they own but do not contain (`agm run`'s systemd scope). A timeout warns that cleanup could not be confirmed without aborting teardown. AgL hosts map terminating signals to `SystemExit` so session cleanup runs.
- A foreground variant ignores interactive signals while the child runs (editor behavior).
- Captured output is held as bytes and decoded once: strictly for AgL-facing captures (invalid UTF-8 is a typed error), leniently for display and internal plumbing.
- Captured stdout can stream through a temporary file instead of a pipe for CLIs that cannot tolerate pipe backpressure.
- Deliberate exceptions: the persistent Pi RPC child ([agents.md](agents.md)) and tmux's interactive terminal handoff.

`core/signals.py` holds signal primitives. A raising handler can skip a frame's `finally`/`__exit__` (under CPython's monitoring callbacks), so OS-resource code follows three rules:

- Ownership changes (pipe close, release, attach) run held (`held_signals`). `deferred_interrupts` (`core/process.py`) holds signals only while swapping handlers, so subprocesses inherit no extra mask.
- Waits take signals only in their blocking calls (`signal_wakeup`, `SignalWakeup.unheld`); held code runs no callbacks and blocks only on SIGKILLed children.
- Cleanup that must survive a skipped frame is generator-owned (`core/cleanup.py`'s `cleanup_on_failure`).

Only signals with a Python handler are held; helper threads take none (`start_signal_free`).

## Environment Handling

`core/env.py` clones and resolves environments, sources bash env files, and locates the installation prefix. Environments are passed explicitly as dictionaries, so each command controls what its subprocesses see; dotenv interpolation never mutates the process environment.

## Filesystem, TOML, and Dotenv I/O

`core/fs.py` is the dry-run-aware filesystem interface; `toml.py` reads through the stdlib parser (floats as exact `Decimal`s) and edits round-trip, so updating one key preserves the rest of a file; `dotenv.py` writes dotenv files (reads live in `env.py`). Atomic writes (temporary sibling, then replace) go through one byte-writer, `write_bytes_atomic`, shared with streamed destinations such as HTTP downloads; plain `write_text` is not atomic.

## Startup

`core/dataclass_code.py` caches the compiled methods `dataclasses` generates (a third of a cold start otherwise) in a per-interpreter marshal file under `core/cache.py`'s `$XDG_CACHE_HOME/agm`; the `agm` executable (`agm/main.py`) installs it before importing the CLI. `core/heap.py` keeps cyclic GC off through startup and static passes; `IrInterpreter.run` freezes that heap and resumes collection, and `agm/main.py` freezes the heap on exit so teardown skips a pass over it.

## HTTP Transport

`core/http.py` is the only importer of `requests`: pooled sessions, streamed requests and atomic downloads with optional digest and size cap, transport failures classified into one typed error, and strict charset decoding. It never persists cookies or reads `~/.netrc`. Higher layers (`std/http`'s companion, the package fetcher) never import `requests`.

## Python Environment

Package companions run in AgM's own interpreter. `core/pyenv.py` classifies PEP 508 requirements against that interpreter (or an overlay directory first) and installs them (`uv`, else `pip`; optionally `--target` an overlay, under constraints pinning every distribution installed in the interpreter); package installation, `agm pkg check`, and companion loading all use it.

## Dry Run and Cleanup

`--dry-run` sets an invocation mode consulted by the process and filesystem primitives, so planned and real operations share one implementation. Commands print progress and result lines through `dry_run.print_status` and `dry_run.print_result`, so a dry run's stdout holds its plan only, never outcomes. Project-management, `pkg`, and `agm run` commands support it; AgL hosts never enable it. `core/cleanup.py` releases resources without masking an in-flight exception.

## Generic Utilities

`util/` is a dependency-free leaf usable from any layer: graph algorithms, newline and Unicode scalar-text rules, message wording (counted nouns, bounded and quoted excerpts), the AgL identifier grammar, `%{name}` interpolation, a conservative POSIX shell quote-state scan, `ContextVar` scoping, a thread-safe recursion-limit raise, and the pinned AgL decimal context.

## Code Entry Points

- `src/agnette/core/process.py`, `env.py` — subprocess execution and cleanup registration; environment handling.
- `src/agnette/core/signals.py` — held-signal waits and sections, signal-free threads; `core/cleanup.py` — failure-only cleanup.
- `src/agnette/core/fs.py`, `toml.py`, `dotenv.py`, `path.py` — dry-run-aware filesystem, TOML, dotenv writing, path helpers.
- `src/agnette/core/http.py` — the HTTP transport seam; `pyenv.py` — interpreter requirements.
- `src/agnette/core/dry_run.py`, `cleanup.py`, `log.py` — dry-run state, error-preserving cleanup, logging.
- `src/agnette/__init__.py` — lifts Python's int digit limit process-wide, since AgL ints are unbounded.
- `src/agnette/util/` — the pure helpers.
