# AgL Lowering and the Execution IR

## Lowering and Linking

Lowering consumes the match-compiled program and emits one linked, typeless executable. It translates expressions directed by expected types, allocates program-local symbols, functions, and sources, and links modules in dependency order.

- **Type facts are read, never re-inferred.** Argument bindings, selected constructors and methods, cast kinds, and evidence come from checker side tables. Checker-guaranteed shapes are trusted, not re-checked. Type arguments are erased; nominal identity survives as `NominalId`.
- **Modular reuse.** Each imported module lowers once into a stable allocation namespace (`lower/module.py`) and is relinked per invocation. The REPL links incrementally into an image its session owns ([repl.md](../repl.md)).
- **One route per operation.** Every form of a call to a built-in (direct, partial, function value, bound method) emits the same host-operation IR, and methods lower to direct calls, so the evaluator needs no special cases.
- **Evidence is an ordinary argument.** A function whose constraints carry run-time data takes one leading parameter per entry, and each call passes the operands lowered from the checker's evidence terms. Function values capture theirs, so indirect calls never mention evidence.
- **Match sites** become switches that follow the compiled decision DAG.
- **Host surface.** Alongside the code, the executable describes what hosts address: program signatures, host parameters with their decoders, configured values, and tests ([hosting.md](../hosting.md)).
- **Resources** resolve at link time against the declaring module's package or directory; a missing target stops linking.

## The IR

The IR (`agl/ir/`) is a runtime-neutral data model: identities and source locations, a closed family of expression nodes, and a program container of modules, functions, symbols, sources, nominals, and type descriptors. It holds no checker types and no callables. The evaluator trusts it; `ir/validate.py` checks lowering's output only under self-validation ([testing.md](../../testing.md)).

**Type descriptors.** Every position that needs a target type at run time (`ask`, `exec`, decoding casts, extern evidence) reads one `TypeDescriptor`, which holds the type's label, JSON Schema, and decode recipe. Descriptors are addressed by content, so separately lowered modules agree on them.

**One derivation.** All wire formats come from `type_derivation.py`, which works on runtime-neutral type *terms* and nominal *shapes* (`ir/type_terms.py`) and knows nothing of the checker. `semantics/shapes.py` and `type_schema.py` adapt checker types to it. A target that mentions type parameters lowers to a descriptor *template*, composed at run time by the same derivation (`runtime/descriptors.py`), so a composed descriptor equals the one lowering would have built.

**Plans.** Where custom `Show` or `Parse` instances occur inside a type, a static plan records where they apply (`ir/show_plans.py`, `ir/parse_plans.py`), so rendering and parsing never resolve instances at run time.

## Code Entry Points

- `src/agnette/agl/lower/program.py`, `lowerer.py` — whole-program linking; lowering of one module.
- `src/agnette/agl/lower/coercions.py`, `conversions.py` — coercion and cast plans; `descriptors.py`, `nominal_descriptors.py` — type and nominal descriptors.
- `src/agnette/agl/lower/module.py`, `repl.py` — reusable module IR; incremental linking.
- `src/agnette/agl/ir/nodes.py`, `program.py`, `ids.py`, `operations.py`, `contracts.py` — expression nodes, the program container, identities, operations, descriptors.
- `src/agnette/agl/ir/type_terms.py`, `cast_plans.py`, `builtin_nominals.py`, `reserved_nominals.py`, `validate.py` — terms and shapes, cast classification, host-known nominals, validation.
