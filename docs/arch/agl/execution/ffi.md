# AgL Python FFI

An `extern def` declares a function implemented in a Python *companion* beside its module with a `.py` suffix. `runtime/externs.py` owns companion loading, the registry, dispatch, host-session-scoped state, the call window, and callable proxies; `runtime/boundary.py` owns value conversion, nominal class synthesis, and live views. The evaluator hands each extern call to the registry.

## Loading

- Companions import after static passes and before evaluation; `agm check` never imports them.
- Before import, the owning package's `[python]` requirements (for a test module's companion, `[test.python]` too) are checked; an unsatisfied one is a diagnostic pointing to its repair ([../../package-store.md](../../package-store.md)).
- The registry reuses a companion while its file is unchanged. In a REPL each linking of a module keeps the companion it was linked with, and one with new types imports it anew; bytecode is cached in the AgL artifact store ([../modules.md](../modules.md)), never beside the source.
- The Python lookup name comes from scope's `@extern-name` fact ([../frontend/scope.md](../frontend/scope.md)).

## The `agl` Module and the Call Window

Companions see the host through the temporary `agl` module: the linked program's nominal classes, value helpers, and `agl.runtime`, whose services bind to the active extern call's host session.

- **State.** Companion globals are registry-scoped; `runtime.state` is a per-host-session bag, so concurrent interpreters never share state. Values registered with `close` are closed deterministically when the bag closes, unless kept under `debug`. State is per process: registered fork hooks decide what a forked child inherits.
- **Services.** `runtime.processes` is the host session's `ProcessHost`, `runtime.trace` writes to the run's trace store ([runtime.md](runtime.md)), and host agent services are scoped to the call (`runtime/host_agents.py`).
- **Effects.** `runtime.effect_policy` is the host session's `EffectPolicy`, else `None` ([runtime.md](runtime.md)): a companion with effects consults it, and `std/test`'s requires a `TestContext`. The parameters and results of the handlers installed there never have types declared by `std/test` or `std/test-http`, so the host needs no knowledge of those modules.
- Standard-library companions reach the network only through `core.http` ([../../core.md](../../core.md)).

## Value Boundary

- **Value-directed conversion.** Arrays, dicts, and records with `var` fields cross as live views that write through; immutable records and exceptions cross as snapshots; a trait value crosses as an opaque handle. `json` payloads cross uncopied and unchecked.
- **Nominal classes.** One Python class is synthesized per nominal identity, carrying its descriptor, so decoding needs no call-scoped state. A companion can rely only on the nominals its module (transitively) imports. Encoding reads a process-global class table, so one program image is live per process. `@opaque` records need no special path: companions mint them through the same class, and the checker alone keeps source from constructing them.
- **Type descriptors.** An extern's `Decodable` evidence arrives as leading operands, like any function's ([lowering.md](lowering.md)); the companion receives each as an immutable `agl.TypeContract` (`runtime/type_contracts.py`). `Show` and `Complete` evidence arrives as the trait's member (`value -> str`, `prefix -> list[str]`), and `Parse` evidence as a `str -> value` one, through the callback proxy.

## Callables and Exceptions

- AgL function values cross as callable proxies valid only on the owning interpreter thread, during an extern call of that interpreter.
- AgL raises cross companion frames in a carrier that keeps their span; a session-host failure becomes `SessionError`; other Python `Exception`s become catchable `ExternError`; `BaseException`s propagate.
- Companion returns are trusted to have the declared type. Only under self-validation ([../../testing.md](../../testing.md)) does `runtime/return_check.py` check each return against the declared result.

## Value Transfer

`agl.transfer` (`runtime/transfer.py`) moves any value between processes of one program image as bytes. Values name program entities by linker ids, so a copy references the image rather than duplicating it, and sharing and cycles survive. A per-registry image token, shared by forked children, is checked before decoding, so bytes from a foreign image are rejected.

## Code Entry Points

- `src/agnette/agl/runtime/externs.py` — registry, loading, dispatch, state activation, callable proxies.
- `src/agnette/agl/runtime/boundary.py` — conversion, class synthesis, views, the exception carrier.
- `src/agnette/agl/runtime/return_check.py` — self-validation check of return values against the declared type.
- `src/agnette/agl/runtime/transfer.py` — `agl.transfer`, `agl.TransferError`.
- `src/agnette/agl/runtime/type_contracts.py` — `agl.TypeContract`.
- `packages/stdlib/src/*.py` — the standard library's companions.
