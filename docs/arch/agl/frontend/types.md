# AgL Type System and Checking

The semantic type model lives in `semantics/` and is consumed by `typecheck/`. It covers scalars, containers, records, enums, exceptions, trait values, unit, functions, a bottom type for divergence, and rigid type variables for generics. The solver's inference variables are distinct from these and never escape checked output.

## Nominal Types Are Handles

Record, enum, exception, and trait types are handles: identity is the declaration plus type arguments, never structure or path. Fields, members, methods, the exception hierarchy, and instances are all looked up in the shared `TypeTable` (`semantics/type_table.py`), keyed by declaration identity.

- Handles resolve regardless of build order, so recursive declarations, generic and cross-module ones included, need no ordering rule.
- A later declaration can take a path's name without invalidating earlier handles, which lets the REPL supersede declarations ([repl.md](../repl.md)).
- A type written through an alias carries the alias as provenance. Structural equality ignores it; assignability, instance selection, and displays take it into account, while wire schemas use the expansion.
- An enum is a closed union of member record declarations, so a member's value is the record itself. Widening from member to enum is directed and does not propagate through containers.
- Built-in and host-contract types (`ShellResult`, `Option`, the exception hierarchy, …) live in the same table. Their source `builtin` declarations are authoritative and validated against contracts in `typecheck/builtin_contracts.py`.
- Named types are read from scope's side tables, never re-resolved ([scope.md](scope.md#declarations-and-aliases)).

## Whole-Table Analyses

Recursive types make some questions global. `semantics/analyses.py` answers them as cached analyses of the declaration graph: whether a declaration has any finite value, whether a type supports equality, hashing, or conversion to and from JSON, and whether it has a finite JSON schema. The last is required wherever a schema is needed, such as agent and `exec` output.

## The Typecheck Pass

The checker selects the concrete behavior the evaluator relies on and publishes it in side tables, so lowering never re-infers. Checked artifacts hold concrete types and no solver state.

**Order.** Types and declared headers resolve program-wide first. Unannotated return types are then inferred per import SCC, and a final pass checks every body against finalized signatures; only that pass publishes artifacts (`typecheck/program.py`).

**Generics and traits.** Generics are rank-1: type parameters are rigid at the definition, instantiated afresh per use, and erased after checking. A declaration's constraints are *givens*, and each use that needs a trait poses a *goal*, solved against givens, instances, and the derivations of the built-in traits (`semantics/traits.py`). A solved goal that carries run-time data is recorded as an *evidence* term (`semantics/evidence.py`), which lowering turns into operands. Generic code may also need evidence it does not declare; that is inferred per import SCC (`typecheck/implied.py`).

**Aliases in inference.** The solver unifies structurally and ignores aliases. `typecheck/alias_flow.py` settles them separately, as a function of the collected constraints, so constraint order never matters.

**Shared rules.** Several language rules have one implementation that every use goes through:

- argument binding by parameter zone, for calls, constructors, and constructor patterns (`semantics/arguments.py`);
- member selection by receiver type, for fields, methods, and trait methods;
- cast classification over type terms, shared with the evaluator, which applies it to generic casts at run time (`ir/cast_plans.py`).

**Program reachability.** Reference summaries of callables, initializers, and defaults yield the functions and host parameters a program reaches ([hosting.md](../hosting.md)).

Exhaustiveness belongs to match compilation ([matchcompile.md](matchcompile.md)).

## Code Entry Points

- `src/agnette/agl/semantics/types.py`, `type_table.py`, `analyses.py` — semantic types, the type table, whole-table analyses.
- `src/agnette/agl/semantics/traits.py`, `instances.py`, `evidence.py` — goal solving, instance heads, evidence terms; `show_plans.py`, `parse_plans.py` — plans of derived rendering and parsing.
- `src/agnette/agl/semantics/values.py`, `exceptions.py`, `arguments.py` — runtime values, the exception model, the argument binder.
- `src/agnette/agl/typecheck/program.py`, `checker.py`, `env.py` — the whole-program driver, the body checker, the type environment and checked artifacts.
- `src/agnette/agl/typecheck/builder.py`, `declaration_validation.py`, `instances.py`, `instance_members.py`, `trait_members.py` — type building, declaration validation, instances, trait members.
- `src/agnette/agl/typecheck/function_inference.py`, `inference.py`, `alias_flow.py`, `implied.py` — return-type inference, the solver, alias settling, inferred evidence.
- `src/agnette/agl/typecheck/builtins.py`, `builtin_contracts.py`, `constructors.py`, `shell_holes.py` — built-in calls and contracts, constructors, shell command hole warnings.
- `src/agnette/agl/typecheck/references.py`, `reachability.py` — reference summaries and reachability.
- `src/agnette/agl/semantics/shapes.py`, `src/agnette/agl/type_schema.py`, `type_derivation.py` — from checker types to wire formats ([execution/lowering.md](../execution/lowering.md#the-ir)).
