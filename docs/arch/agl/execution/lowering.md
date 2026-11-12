# AgL Lowering and the Execution IR

## Lowering and Linking

Lowering consumes the match-compiled program and emits one linked, typeless executable. It translates expressions directed by expected types, allocates program-local symbols, functions, and sources (nominal identities are declaration handles), and links modules in dependency order, ordering static initializers so a binding precedes its readers.

- **Type facts are read, never re-inferred.** Argument bindings, selected constructors and methods, cast kinds, and contract specs come from checker side tables; lowering compiles them into typeless type descriptors, schemas, and encode plans (`coercions.py`, `conversions.py`, `type_schema.py`), and type arguments are erased. Nominal identity survives as `NominalId`; shapes come from the shared `TypeTable`. Checker-guaranteed shapes are trusted, not re-checked.
- **Modular reuse.** Imported modules use stable allocation namespaces and source identities (`lower/module.py`); file-mode IR persists independently. REPL library IR has a bounded memory-only cache keyed by checked-module identity and resource, builtin, and referenced allocation context; owners stay alive, resources are revalidated, and runtime values are never shared. Artifacts capture source-version allocation namespaces, not cumulative module ownership; older descriptors remain in the live image for retained values. REPL entries allocate dynamically; the session-owned link image snapshots library cursors independently for rollback and retry ([../repl.md](../repl.md)).
- **Host surface.** Each `program def` gets a host-facing parameter signature; `@param` bindings keep their binding symbols and decoders, `@param` `def` parameters their function and parameter index (`function_param_bindings`) with decoders and spans alongside; `@config` entries lower to checked constant expressions ([../hosting.md](../hosting.md)).

Notable shapes:

- **Built-in and operator values** lower to synthetic closures; direct calls, closures, and bound methods converge on one operand-level dispatch, so every route emits the same host-operation IR.
- **Methods** lower to direct receiver-first calls; `Session` operations to dedicated session nodes; a free `ask` to the default session.
- **Match sites** traverse the compiled decision DAG: `IrCase` switches on member-record identity or a literal key, and its arms bind the fields they need; irrefutable decompositions project through `IrField`.
- **Catch clauses** lower to the caught type's nominal identity; `_` and `Exception` are catch-all.
- **Externs** carry the declared name (for diagnostics) and the companion name from scope's `extern_names` ([../frontend/scope.md](../frontend/scope.md)). Type-directed externs take leading descriptor operands; value occurrences eta-expand into closures.
- **Resources** resolve at link time to absolute paths against the declaring module; a missing or escaping target stops linking.
- **Defaults.** Omitted call arguments and omitted defaulted constructor fields share one `UseDefault` sentinel; field defaults live on `NominalDescriptor.field_defaults`.

## The IR

The IR (`agl/ir/`) is a runtime-neutral data model: identities and source locations, a closed family of expression nodes, and a program container holding modules, symbols, functions, entry symbols, sources, nominals, type descriptors, and host-backed binding identities.

- **Type descriptors.** `type_descriptors` holds one `TypeDescriptor` per closed target type, content-addressed (`DescriptorId`) so modules lowered independently share entries (`lower/descriptors.py`; merges are collision-checked under self-validation). It bundles the label, the default codec (`ir/codecs.py:select_codec`, shared with the checker), one `DecodeRecipe` (key-sorted JSON Schema plus decode walk), the extern `TargetContractRequest` (JSON Schema, typeless `TypeTree`), a structured-`exec` flag (`ExecResult`), and its runtime-neutral type term. Unit has neither recipe nor target. `ask`/`exec` output contracts (unit, text, or JSON with format instructions) are derived from the descriptor by `output_contract`, never stored.
- **One derivation over terms.** Wire formats come from a single derivation (`type_derivation.py`) over a runtime-neutral term language and a table of nominal *shapes* (`ir/type_terms.py`; types with no wire form, such as functions, are opaque leaves that only phantom arguments may hold): record and enum structure as terms over the declaration's own parameters, JSON names, zones, defaults, docs, external names. `type_schema.py` is the compile-time adapter turning a checker `Type` into term plus shapes (`ShapeBuilder`), so no pass reads the type table for wire formats twice.
- **Templates.** A target with type-variable leaves becomes a `DescriptorTemplate` (term with numbered parameter leaves, arity) in `descriptor_templates`, content-addressed and independent of variable names. `nominal_shapes` holds the shape of every nominal reachable from any descriptor or template, merged by identity across modules and REPL inputs. `DescriptorRegistry.operand` returns `IrTypeDescriptor` for a closed target, the forwarded evidence expression for a bare variable, else `IrComposeDescriptor`.
- `IrComposeDescriptor(template_id, args)` is a descriptor operand whose arguments are descriptor operands; it composes the template with the argument descriptors at run time (`runtime/descriptors.py`) and is accepted wherever a descriptor operand is.
- Every target position reads its descriptor through a descriptor operand (`IrTypeDescriptor` or `IrComposeDescriptor`): `ask`/`exec`/`ask-request` nodes carry `descriptor`, `format`, and `strict_json` operands as written in source, `IrDecode` (text or JSON source) a `descriptor` operand whose label names the target, and type-directed extern calls leading descriptor operands. `IrConvert` covers conversions needing no descriptor (no-op, widening, decimal-to-`int` narrowing, rendering, `as json`).
- `program_signatures` and `program_configs` hold host-facing program data.
- Nominal descriptors are closed over every referenced record and exception `base` chain, so runtime conformance never needs the frontend.
- Each program carries only the function and symbol descriptors of modules it actually links ([../repl.md](../repl.md#retained-library-image)).
- `validate_ir` self-checks lowering output only under the self-validation toggle ([../../testing.md](../../testing.md)); the evaluator trusts the IR.

## Code Entry Points

- `src/agnette/agl/lower/lowerer.py`, `program.py` — lowering and linking; `coercions.py`, `conversions.py` — coercion and cast plans; `descriptors.py` — descriptor construction; `module.py` — persisted module IR; `repl.py` — incremental linking.
- `src/agnette/agl/ir/` — nodes, identities, contracts, the program container, builtin tables, `validate.py`.
