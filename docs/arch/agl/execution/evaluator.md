# AgL Evaluator

The evaluator interprets the linked program and imports no frontend module. It initializes modules, then invokes the entry symbol the host selected, with arguments the host already decoded; it never selects an entry or decodes host values itself. It trusts the IR, performing no runtime checks of static invariants ([lowering.md](lowering.md#the-ir)).

Module bindings initialize exactly once, in link order or on demand at a forward access. Host seeds replace the initializer of a module parameter and the default of a function parameter.

## Values

- Arrays, dicts, and records are shared by reference, so in-place updates are visible through every alias; text and exceptions are immutable. Cyclic values are therefore possible, and every structural walk must handle them (`semantics/cycles.py`).
- An enum-typed slot holds the member record directly; there is no wrapper value.
- Values carry identity and data only. Names and layout for display come from the program ([runtime.md](runtime.md#rendering-and-serialization)).

## Calls and Control Flow

Direct, indirect, extern, and program-entry calls share one argument binding. Supplied arguments are evaluated in the caller's frame and omitted defaults in the callee's; a function value carries no defaults.

`break`, `continue`, `return`, and AgL raises are distinct Python signals. Only the owning construct catches a control signal, so none is mistaken for an exception the program can catch. Recursion is bounded by a call-depth setting, which raises a catchable error before Python's own limit. Errors and trace locations inside the standard library are reported at the user code that called it.

## Host-Backed Operations

`eval/effects.py` performs agent calls and shell execution, deriving each output contract from the call's type descriptor. It drives the services of the runtime layer ([runtime.md](runtime.md)) and the shared sandbox library ([sandbox.md](../../sandbox.md)). Extern calls go to the FFI registry ([ffi.md](ffi.md)).

- An `ask` on an explicit agent spans one ephemeral session, retries included; other asks use the default session.
- Every use of a `Parse` instance, by the program or for the host, goes through one evaluator entry point, so all surfaces read text alike.
- Values the host creates, such as built-in exceptions and `ShellResult`, take their identity from the program's own declarations, so they behave like source-constructed ones.

## Code Entry Points

- `src/agnette/agl/eval/ir_interpreter.py` — interpreter, frames, entry invocation, recursion boundary.
- `src/agnette/agl/eval/effects.py` — agent and shell effects; `conversions.py`, `arith.py`, `indexing.py`, `showing.py` — casts and parsing, arithmetic, container access, custom rendering.
- `src/agnette/agl/semantics/values.py`, `copying.py`, `cycles.py`, `arithmetic.py` — runtime values and equality, copying, cycle guards, arithmetic signals; `src/agnette/util/decimal.py` — the pinned decimal context.
