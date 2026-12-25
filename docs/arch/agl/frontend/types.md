# AgL Type System and Checking

The semantic type model lives in `semantics/` and is consumed by `typecheck/`. Besides scalars, containers, records, enums, and exceptions it has trait applications (the type of a trait value), unit, function types, a bottom type for divergence, and rigid type variables for generics. Solver inference variables are distinct from source variables and never escape checked output.

## Nominal Types Are Handles

Record, enum, exception, and trait types are handles: identity is the declaration plus type arguments, never structure or path. All shape lookup — fields, enum membership, exception hierarchy, methods, trait members, instances — goes through the shared `TypeTable` (`semantics/type_table.py`), keyed by declaration identity.

- A type written through an alias carries the alias's identity (`Type.aliases`). `==` and hashing ignore it; assignability and comparison require the chains to agree (`convertible`), except in the arguments of trait types, which are exact (`same_identity`); common types join them (`join_aliases`), displays name the outermost alias, and schemas and definitions use the expansion. The table records alias declarations for spelling them.
- Handles resolve regardless of build order, so recursive declarations (mutual, generic, cross-module) need no acyclicity rule.
- A later declaration can take a path's name without invalidating earlier handles, which lets the REPL supersede declarations ([repl.md](../repl.md)).
- Named types and qualified owners are read from scope's side tables, never re-resolved ([scope.md](scope.md#declarations-and-aliases)).
- An enum is a closed nominal union of member record declarations; widening (member → enum, enum → superset enum) is directed and does not propagate through containers.
- Built-in and host-contract shapes (`ExecResult`, `AgentRequest`, `Option`, the exception hierarchy) live in the same table: source `builtin` declarations (the standard library's unless a program declares its own) are authoritative over the seeded shapes and validated against contracts in `typecheck/builtin_contracts.py`. Lowering derives its host nominal table from the same queries.
- Diagnostics spell a type as the erroring module could write it, through scope's speller.
- `@opaque` records are companion- or host-minted handles: the checker rejects source construction and treats them as non-data, while fields stay readable.

## Whole-Table Analyses

Recursive types make some questions global; `semantics/analyses.py` answers them over the whole table as cached declaration-graph analyses:

- **Inhabitation** — a declaration that can never produce a finite value is rejected.
- **Data properties** — `Eq`, `Hashable`, `Decodable`, JSON convertibility, and extern keyability share one parameterised fixpoint.
- **Finite-schema closure** — whether a type admits a finite JSON schema, required wherever a schema is needed (agent and `exec` outputs, fallible casts, parameters, extern signatures).

## The Typecheck Pass

The checker selects the concrete behavior the evaluator relies on and publishes it in checked-program side tables, so lowering never re-infers.

- **Member selection** — one field/method rule for selection and assignment targets. Candidates come from the receiver's type (a record's own and its owning enums', an exception's own and its ancestors', a builtin type's, a trait value's members), falling back to visible trait methods whose trait applies to the receiver. Several candidates are ambiguous; none is an error.
- **Built-ins** — dispatched from scope's classification and bound by the zones of their `builtin def`, like any call. `ask`/`exec` take result types from context with documented defaults, and every target carries a `Decodable` constraint.
- **Casts and parsing** — one classification over type terms (`cast_plan`, `ir/cast_plans.py`) chooses each source/target conversion; `cast_classification` (`semantics/type_table.py`) turns it into the checker's cast kind: total, nominal up/downcast, fallible, or a static error. A cast over type variables that does not hold under every instantiation is generic (`as_cast_classification`): the evaluator plans it from the actual terms (`IrGenericCast`). A cast from `text` whose reading uses a `Parse` instance or given takes `Parse` evidence instead (`CastSpec.parses`); a generic one holds it beside the terms.
- **Generics** — rank-1: type parameters are rigid at the definition, freshly instantiated per use in an inference region (`typecheck/inference.py`), and erased after checking. Declared constraints and their supertraits are *givens*; instantiation sites and builtin operators register *goals*, solved against builtin derivations, givens, and instances (`semantics/traits.py`). Heads are matched and overlap is judged with aliases (`semantics/instances.py`): the candidate needing the least alias expansion wins. Method selection considers only the instances of the module's dependency closure (`TypeEnvironment.instance_modules`).
- **Evidence** — a solved goal that carries run-time data is recorded per occurrence as an evidence term (`semantics/evidence.py`): a received given, a type descriptor, an explicit `::{…}` entry, an instance with its context's evidence, the type term of a generic cast's side (`TermEv`), or a derived builtin trait value (`DerivedEv`): of `Show` and `Complete`, which every type has (their instances are tried first, and their dot methods are selected last), and of `Parse`, which `Decodable` types have. A `Parse` value belongs to a group of definitions, one per type read (`ParseGroupEv`), so components of a reading are read by their own types' evidence. Derived `Complete` of an optional is composed from its value type's evidence; candidates are read from the type alone (`semantics/completion.py`), for the evaluator and shell completion alike. Renderings at closed types take `Show` evidence only where custom instances apply. `Eq`/`Hashable` are erased. Functions, methods, contextual instances and traits (for their default bodies, held in the trait value) infer their omitted `Show`, `Complete`, type-term and, where `Decodable` is given, `Parse` needs, while a trait member always takes all of those implied for each of its own type parameters: body checks record requests and generic uses, and per import SCC `typecheck/implied.py` infers the needs from them, publishes `implied_constraints` and then builds each occurrence's evidence (hidden entries, `ImpliedEv` in the declaration, after the written ones). Lowering turns the terms into operands ([execution/lowering.md](../execution/lowering.md)).
- **Traits and instances** — registered in the `TypeTable` (`typecheck/builder.py`, `instances.py`, which also holds the home rule and the program-wide overlap check). Member signatures derive from the trait declaration or the instance header; trait construction and member calls reuse the ordinary constructor and method-selection paths.
- **Functions** — declared headers resolve program-wide; unannotated return types are inferred in provisional passes per import SCC (`typecheck/function_inference.py`); bodies are then checked against finalized signatures, and only that final check publishes artifacts. All bodies of an import SCC are checked before any of its modules is finalized.
- **Module-level bindings** — a program-wide pre-pass types every static-root module's exported bindings before function inference, ordering same-module constants by dependency.
- **Arguments and patterns** — one zone-binding algorithm (`semantics/arguments.py`, AST-free) serves calls, constructors, and constructor patterns. Exhaustiveness belongs to match compilation.
- **Common types** — branch results, literal elements, and inferred type arguments join concrete types, including aliases to their closest common ancestor, `int` → `decimal` widening, and widening to a known enum target. The solver unifies structurally, ignoring aliases; `typecheck/alias_flow.py` settles them separately by one-way, monotone flow from values into positions (function parameters take from the slot), so constraint order never matters. A block takes its last item's type.
- **`extern def`** — shares the body-less signature path; a `Decodable` entry hands the companion the type's descriptor, a `Show`, `Complete` or `Parse` entry its member as a callable ([execution/ffi.md](../execution/ffi.md)).
- **`exec` command holes** — `typecheck/shell_holes.py` warns on command-template holes that are not `int`/`decimal`/`bool`, constant, a `@shell-quoted` call, or `@exempts`-exempt, and on quoting holes inside author-written shell quotes, judged by the pure quote-state scan in `util/posix_shell.py`.
- **Reference summaries** — `typecheck/references.py` summarizes what each callable, initializer, and default reads; `typecheck/reachability.py` walks the summaries across modules to compute the functions and `@param`s reachable from a program ([hosting.md](../hosting.md)).
- **`@config`** — keys resolve by ordinary scope lookup; values are checked as constants against the target's type.
- **`@test`** — the checker enforces the test signature, and checks `@cases` as a constant array assignable element-wise to the parameter.

Checked artifacts hold concrete types and no solver state. Each checked module owns one immutable type interface and a journal of its own declarations, replayed onto later environments ([modules.md](../modules.md)).

## Code Entry Points

- `src/agnette/agl/semantics/` — values, semantic types, `TypeTable`, traits, evidence terms and instance heads, whole-table analyses, exceptions, the pure argument binder, arithmetic signals.
- `src/agnette/agl/typecheck/` — `program.py` (whole-program driver, binding pre-pass), `env.py` (type environment, checked-module artifacts and journal), `checker.py`, `builder.py` (type building), builtin rules and contracts, `exec` hole warnings, the inference solver, function-header inference, declaration validation, trait and instance members, reference summaries and reachability.
- `src/agnette/agl/semantics/shapes.py` — checker types as terms and nominal shapes; `src/agnette/agl/type_schema.py` — compile-time adapter onto the wire-format derivation; `src/agnette/agl/type_derivation.py` — the checker-free JSON schema, decode, encode-plan, and descriptor derivation over them.
