# AgL Evaluator

The evaluator interprets the linked program and imports no frontend module directly (the runtime's check-time contract path loads the checker transitively). `run()` initializes modules in link order, then invokes the host-selected entry symbol with pre-evaluated arguments under a pinned decimal context and a recursion boundary; it never selects an entry or decodes host values itself. Host seeds replace a static binding's initializer or a `@param` `def` parameter's default. Frames hold `let` and parameters directly and `var` bindings in shared cells. The evaluator trusts the IR: it performs no runtime shape checks against static invariants ([lowering.md](lowering.md#the-ir)).

Module function closures are installed before host constants are evaluated. Forward reads and writes initialize module bindings on demand, including shared evidence needed in preflight. Re-entry raises `CyclicValueError`; failed initializers replay their AgL error without repeating effects.

## Values and Aliasing

- Arrays, dicts, and records are shared by reference, so in-place updates are visible through every alias; text and exceptions are immutable. An enum-typed slot holds the member record directly.
- Cycles are possible: rendering and JSON encoding raise catchable `CyclicValueError`; equality (`semantics/values.py`) and `copy` (`semantics/copying.py`) terminate.
- `DictValue` encapsulates its storage, with a fast representation for `text` keys and a canonical-token representation for other hashable keys.
- Array iterators see element mutations ahead of the cursor but never run past the entry-time length; dict iteration snapshots its keys.

## Calls

Direct, indirect, extern, and program-entry calls share parameter-order argument binding in `eval/ir_interpreter.py`. Supplied arguments run in the caller's frame; omitted defaults run with the callee's captures and earlier bound parameters. A function value carries no defaults, so an indirect call supplies every argument. A host-seeded `(function, declared-parameter index)` default (the index excludes leading evidence) is instead a fresh deep copy of its seed, so mutable defaults are never shared across calls; explicit arguments always win. This one default-resolution point serves every other call form. Constraint evidence needs no separate mechanism: a direct call's leading evidence operands are ordinary arguments bound to the callee's leading evidence parameters, and function values reach no evidence because they captured it.

## Control Flow

`break`, `continue`, and `return` are internal signals caught only by their owning construct, so they unwind through `try`/`catch`, which catches only AgL raises. Matched handlers push their carrier on a stack for bare `raise`, restoring it on exit. A `finally` body runs exactly once after any AgL outcome (value, raise, `return`/`break`/`continue`) and after host terminations (`KeyboardInterrupt`, including an interrupted agent call's `AgentCancelled`, and `SystemExit`); a finalizer raise replaces an AgL outcome but is discarded under a termination, which takes precedence; a termination starting in the finalizer replaces any pending outcome. Other host failures skip finalizers. A specific `catch` matches by nominal conformance along the `base` chain. Recursion is bounded by `max_call_depth`, raising a catchable `RecursionError` before Python's limit. A span-less raise takes the location of the innermost IR node it unwinds through; a location inside a standard-library source (`SourceFile.is_standard_library`) is replaced by the first user-code node it unwinds through. Trace-record spans follow the same rule (`_user_site`, which walks the call-site stack). A dispatcher frame (`FunctionDescriptor.is_dispatcher`), including an inherited member's forwarder to its default body, is transparent: its nodes are never a reported location, a call it makes has no site of its own (so it stands for the call that entered it), and it does not count toward the call depth.

## Host-Backed Operations

Effects dispatch through `eval/effects.py`, which reads each call's descriptor, `format` and `strict_json` operands to derive its output contract once every operand is evaluated (raising `RangeError` when `format` or `strict-json` conflicts with the descriptor's codec, or retries are negative), composes prompts and records requests and responses for tracing. Interpreter-owned helpers borrow their context; escaped callbacks retain it. Host debug fallbacks retain only live registers, not interpreter scratch.

- **Agents.** An explicit-agent `ask` opens an ephemeral session spanning its parse-retry loop; a free `ask` uses the default session, whose environment is fixed on first use in each process; session nodes drive persistent handles ([runtime.md](runtime.md)).
- **Shell.** `exec` returns `ExecResult` for any exit code (the descriptor's target is the minted `ExecResult` nominal) or decodes stdout per its descriptor operand's contract, so a forwarded descriptor and a concrete one run the same code (runtime `unit` included: fire-and-forget, retries ignored); spawn failures, timeouts, sandbox-preparation failures and, for other targets, non-zero exits and exhausted parse retries raise `ExecError`. A `sandbox` operand routes through the shared sandbox library ([../../sandbox.md](../../sandbox.md)).
- **Conversions.** Casts and value parsing (`IrDecode`) convert a `text`, `json` or `unit` value into the operand `TypeDescriptor`'s type by `ir/wire_casts.py::wire_cast` (the rule the checker's concrete classification uses), decoding with its recipe strictly and raising `CastError`/`ValueParseError`; agent and `exec` output use the configurable strict/lenient codec. Casts and `is` share one nominal conformance check.
- **Host-minted values** (built-in exceptions, `ExecResult`, `AgentRequest`, `Option` members) take identity from the program's builtin nominal table, so they behave like source-constructed values.
- **Externs** delegate to the FFI registry ([ffi.md](ffi.md)).

## Code Entry Points

- `src/agnette/agl/eval/ir_interpreter.py` — interpreter, frames, entry invocation, recursion boundary.
- `src/agnette/agl/eval/effects.py` — agent and shell effects; `conversions.py`, `arith.py`, `indexing.py` — casts, arithmetic, container access.
- `src/agnette/agl/semantics/values.py`, `copying.py`, `cycles.py`, `arithmetic.py` — runtime values and equality, copying, cycle guards, arithmetic signals; `src/agnette/util/decimal.py` — the pinned decimal context.
