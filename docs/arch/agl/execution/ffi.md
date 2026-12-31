# AgL Python FFI

An `extern def` declares a function implemented in a Python *companion* beside its module with a `.py` suffix. The evaluator hands each extern call to the registry (`runtime/externs.py`), which owns loading, dispatch, and companion state; `runtime/boundary.py` converts the values.

## Loading

- Companions import after the static passes and before evaluation; `agm check` never imports them.
- The owning package's Python requirements are checked first, and an unsatisfied one is a diagnostic ([package-store.md](../../package-store.md)).
- A companion is imported once per version of its file; the REPL also imports it anew for a module it relinks with new types. Nothing is ever written beside the source, which may lie in an immutable package tree.

## The `agl` Module

Companions see the host through a temporary `agl` module: the linked program's nominal classes, value helpers, and `agl.runtime`, whose services belong to the active call's host session ([runtime.md](runtime.md#host-sessions-and-processes)).

- **State.** Module globals of a companion outlive a run, so per-run state goes in `runtime.state`, which the host session owns and closes. State is per process: registered fork hooks decide what a forked child inherits.
- **Effects.** A companion that performs effects itself must consult `runtime.effect_policy`. Standard-library companions reach the network only through `core.http` ([core.md](../../core.md)).

## Value Boundary

- **Value-directed conversion.** Conversion follows the runtime value, not declared types. Mutable containers and records cross as live views that write through, immutable records and exceptions as snapshots, and trait values as opaque handles.
- **Nominal classes.** One Python class is synthesized per nominal identity and kept for the life of the process, so one program image is live per process. A companion may rely only on the nominals its module transitively imports.
- **Evidence.** The written constraints of an extern arrive as leading arguments: a type description (`agl.TypeContract`) for `Decodable`, a callable for the member of `Show`, `Parse`, or `Complete`.
- **Trusted returns.** Companion returns are trusted to have the declared type; only self-validation checks them ([testing.md](../../testing.md)).

## Callables and Exceptions

AgL function values cross as callable proxies, valid only during an extern call and on the interpreter's thread. AgL raises pass through companion frames unchanged, and an ordinary Python exception becomes a catchable AgL one.

## Value Transfer

`agl.transfer` moves any value between processes of one program image as bytes, preserving sharing and cycles. Bytes refer to the image rather than containing it, so those from another image are rejected.

## Code Entry Points

- `src/agnette/agl/runtime/externs.py` — registry, loading, dispatch, companion state, callable proxies.
- `src/agnette/agl/runtime/boundary.py` — conversion, class synthesis, views, the exception carrier.
- `src/agnette/agl/runtime/type_contracts.py`, `transfer.py`, `return_check.py` — `agl.TypeContract`, `agl.transfer`, the return check.
- `packages/stdlib/src/*.py` — the standard library's companions.
