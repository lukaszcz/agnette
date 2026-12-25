# AgL Evaluator

The evaluator interprets the linked program and imports no frontend module directly. `run()` initializes modules in link order, then invokes the host-selected entry symbol with pre-evaluated arguments under a pinned decimal context and a recursion boundary; it never selects an entry or decodes host values itself. It trusts the IR, performing no runtime shape checks against static invariants ([lowering.md](lowering.md#the-ir)).

Module bindings initialize once, in link order or on demand at a forward read or write, including across import cycles; re-entry raises `CyclicValueError`, and a failed initializer replays its error without repeating effects. Host seeds replace a static binding's initializer or a `@param` parameter's default.

## Values and Aliasing

- Arrays, dicts, and records are shared by reference, so in-place updates are visible through every alias; text and exceptions are immutable. An enum-typed slot holds the member record directly.
- Cycles are possible: rendering and JSON encoding raise a catchable `CyclicValueError`; equality and `copy` terminate.
- **Rendering** with custom `Show` instances calls back into the evaluator (`eval/showing.py`); without them it goes straight to the renderer.
- Array iterators see element mutations ahead of the cursor but never run past the entry-time length; dict iteration snapshots its keys.

## Calls

Direct, indirect, extern, and program-entry calls share one parameter-order argument binding. Supplied arguments run in the caller's frame; omitted defaults run with the callee's captures and earlier bound parameters. A function value carries no defaults, so an indirect call supplies every argument. Constraint evidence needs no separate mechanism: it binds as ordinary leading arguments, and function values have already captured theirs ([lowering.md](lowering.md)).

## Control Flow

`break`, `continue`, and `return` are internal signals caught only by their owning construct, so they unwind through `try`/`catch`, which catches only AgL raises. A `finally` body runs exactly once after any AgL outcome and after host terminations (interrupt, `SystemExit`), which take precedence over the finalizer's own outcome; other host failures skip finalizers. A specific `catch` matches by nominal conformance along the base chain. Recursion is bounded by `max_call_depth`, raising a catchable `RecursionError` before Python's limit. An error or trace location inside the standard library is reported at the first user-code site it unwinds through.

## Host-Backed Operations

Effects dispatch through `eval/effects.py`, which derives each call's output contract from its descriptor operands, composes prompts, and records requests and responses for tracing.

- **Agents.** An explicit-agent `ask` opens an ephemeral session spanning its parse-retry loop; a free `ask` uses the default session; session nodes drive persistent handles ([runtime.md](runtime.md)).
- **Shell.** `shell` returns `ShellResult` for any exit code; `exec` requires exit 0 and decodes stdout per its descriptor's contract; failures raise `ExecError`. Both run commands the same way. A `sandbox` operand routes through the shared sandbox library ([../../sandbox.md](../../sandbox.md)).
- **Conversions.** Casts decode strictly through the target descriptor's recipe, a generic cast once `cast_plan` over the actual terms has chosen it; failures raise `CastError`/`ValueParseError`; agent and `exec` output use the configurable strict/lenient codec. Casts and `is` share one nominal conformance check.
- **`parse`.** Every call of a `Parse` member (`IrParse`, its trait values, the host) goes through `IrInterpreter.run_parse`: the instance's function, then the derived reading of `eval/conversions.py` by the descriptor the trait value holds. Casts from `text` use it too where a type has its own notation, as does a generic cast reading `text`; the failure mode picks the exception. A purely derived one lowers to `IrDecode`.
- **Host-minted values** (built-in exceptions, `ShellResult`, `AgentRequest`, `Option` members) take identity from the program's builtin nominal table, so they behave like source-constructed values.
- **Externs** delegate to the FFI registry ([ffi.md](ffi.md)).

## Code Entry Points

- `src/agnette/agl/eval/ir_interpreter.py` — interpreter, frames, entry invocation, recursion boundary.
- `src/agnette/agl/eval/effects.py` — agent and shell effects; `conversions.py`, `arith.py`, `indexing.py` — casts, arithmetic, container access.
- `src/agnette/agl/semantics/values.py`, `copying.py`, `cycles.py`, `arithmetic.py` — runtime values and equality, copying, cycle guards, arithmetic signals; `src/agnette/util/decimal.py` — the pinned decimal context.
