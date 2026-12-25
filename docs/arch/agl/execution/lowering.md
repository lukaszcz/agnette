# AgL Lowering and the Execution IR

## Lowering and Linking

Lowering consumes the match-compiled program and emits one linked, typeless executable. It translates expressions directed by expected types, allocates program-local symbols, functions, and sources, and links modules in dependency order.

- **Type facts are read, never re-inferred.** Argument bindings, selected constructors and methods, cast kinds, and evidence terms come from checker side tables; lowering compiles them into typeless type descriptors, schemas, and encode plans, and erases type arguments. Nominal identity survives as `NominalId`; checker-guaranteed shapes are trusted, not re-checked.
- **Modular reuse.** Imported modules lower once into stable allocation namespaces (`lower/module.py`) and are relinked per invocation; the REPL links incrementally into a session-owned image ([../repl.md](../repl.md)).
- **Host surface.** Each `program def` gets a host-facing parameter signature; `@param` bindings keep their symbols and `@param` parameters their function and index, each with a decoder; `@config` entries lower to checked constant expressions ([../hosting.md](../hosting.md)). `ExecutableProgram.tests` gives each `@test` declaration its function and lowered `@cases` array, if any, with elements of the parameter's type.

Notable shapes:

- **Calls.** Built-in and operator values lower to synthetic closures; a built-in's direct call, function value, and bound method converge on one operand-level builder, so every route emits the same host-operation IR. Methods lower to direct calls with the receiver as first declared argument, after any evidence. Operands evaluate in written order — receiver, evidence, then arguments — and omitted defaults after them.
- **Match sites** traverse the compiled decision DAG: a case node switches on member-record identity or a literal key, and its arms bind the fields they need.
- **Evidence.** A function with non-erased constraint entries takes one leading parameter per entry, inferred ones after written ones (an extern companion receives only the written); a call prepends the operands lowered from the checker's evidence terms — a type descriptor, a forwarded evidence parameter, an explicit entry, or an instance. Function values capture their evidence at creation, except evidence reading a polymorphic member's own givens, which is evaluated per call.
- **Trait values** are record-shaped: hidden supertrait slots, hidden slots for the `Show`, `Complete` and type terms its default bodies need of the trait's parameters (filled where the value is built), then one slot per member. A member call indirect-calls the slot of the trait value leading its evidence; a per-member *dispatcher* function resolves defaults for calls that omit arguments. `Show`'s and `Complete`'s members are nodes that read their evidence: an instance's closure answers, derived evidence renders or offers its candidates. `Parse`'s trait value holds the raw function and the type it reads, attached by `IrParseValue` to a copy per type read; every member call is `IrParse`.
- **Parse plans.** A derived reading reaching a type with its own `Parse` or `Show` follows a plan of where (`semantics/parse_plans.py`, `ir/parse_plans.py`), one definition per exact type, linear in the types reached. A derived value of a type with neither says that nested strings at it are not read.
- **Parse definitions.** Definitions refer to each other by symbol and build their `Parse` values on first use: closed ones are module-owned (`ExecutableProgram.parse_definitions`), those reading a given live in a scope opened at the use (`IrParseScope`).
- **Show plans.** Derived `Show` evidence whose structure reaches a custom instance, or a type variable whose given may, carries a plan of where (`semantics/show_plans.py`, `ir/show_plans.py`); every rendering node takes such evidence as an optional operand. A plan passes each instance all its evidence: `Show` as plan nodes, any other as static operands, for which definitions are keyed by type arguments where needed (no finite plan is a static error, or a `<TypeName>` marker in exception plans). Exceptions render by runtime type, so linking plans their fields into one program-wide table, rebuilt per link.
- **Instances.** A context-free instance binds its trait value statically, ordered with the module's `let`/`var` initializers by what each reads; an instance with a context or hidden evidence lowers to a function.
- **Externs** carry the declared name and the companion name from scope ([../frontend/scope.md](../frontend/scope.md)).
- **Resources** resolve at link time to absolute paths against the declaring module's resource root (its package root, else its directory); a missing or escaping target stops linking.

## The IR

The IR (`agl/ir/`) is a runtime-neutral data model: identities and source locations, a closed family of expression nodes, and a program container holding modules, symbols, functions, entry symbols, sources, nominals, type descriptors, and host-backed binding identities.

- **Type descriptors.** Each closed target type has one `TypeDescriptor` per spelling, addressed by a hash of its term and display term so modules and cached artifacts agree on ids. The display term, which alone may name aliases, gives the label; the term drives the default codec, the decode recipe (JSON Schema plus decode walk) and the extern target contract. Nominal shapes likewise pair each field and member-argument term with its display term, which only diagnostics read. The descriptor carries both terms; `ask`/`exec` output contracts are derived from it, never stored.
- **One derivation over terms.** Wire formats come from a single derivation (`type_derivation.py`) over a runtime-neutral term language and a table of nominal *shapes* (`ir/type_terms.py`). `semantics/shapes.py` turns a checker type into term plus shapes, and `type_schema.py` is the compile-time adapter onto the derivation, so schemas, decode plans, and encode plans share one derivation.
- **Templates.** A target with type-variable leaves becomes a descriptor template (term and display term), composed at run time with the descriptors its evidence supplies (`runtime/descriptors.py`) by the same derivation, so a composed descriptor equals the concrete descriptor of the instantiated type.
- **Type terms.** A cast decided by the actual types takes both sides' type terms as operands (inferred evidence), built from the caller's terms or `Decodable` descriptors and publishing the shapes they name; the evaluator plans it with `ir/cast_plans.py` over the program's shapes and nominal facts, both linked program-wide.
- **Descriptor operands.** Every target position (`ask`, `exec`, decoding casts, extern evidence) reads its descriptor through an operand, so a forwarded descriptor and a concrete one run the same code.
- **Closure.** Nominal descriptors are closed over every referenced record and exception base chain, so runtime conformance never needs the frontend; a program carries only the function and symbol descriptors of the modules it links.
- **Validation.** `validate_ir` self-checks lowering output only under the self-validation toggle ([../../testing.md](../../testing.md)); the evaluator trusts the IR.

## Code Entry Points

- `src/agnette/agl/lower/lowerer.py`, `program.py` — lowering and linking; `coercions.py`, `conversions.py` — coercion and cast plans; `descriptors.py`, `nominal_descriptors.py` — type-descriptor construction and nominal descriptors; `module.py` — persisted module IR; `repl.py` — incremental linking.
- `src/agnette/agl/ir/` — nodes, identities, contracts, the program container, builtin tables, `validate.py`.
