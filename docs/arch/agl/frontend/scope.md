# AgL Name Resolution

The scope pass resolves every name over the whole module graph and publishes immutable side tables, including each module's reachable declaration identities. Typecheck, match compilation, lowering, and the REPL reuse these tables and their source views rather than rerunning scope. Scope never guesses: a module's own declaration wins, and two distinct contributed declarations where a spelling is decided are an ambiguity reported at that use.

## Full-Path Lookup

A scope path is part of a declaration's name; a `scope` region is not an entity, and regions of one path combine across modules. Lexical binders (parameters, block `let`/`var`, loop and pattern binders) are nearest; past them, one lookup (`scope/lookup.py`) decides every spelling in every position; the position picks the kind (type, value, constructor).

- **Steps** — a spelling `p` in `scope S1::S2` is tried at `S1::S2::p`, `S1::p`, then `p`. Each step reads own declarations at that path plus contributions anchored at or above it (imports, uses, prelude, injected enum and trait members); the first step selecting anything decides.
- **Identity** — distinctness is by declaration identity, so an alias and its target, or two routes to one declaration, count once. Constructor references resolve to a canonical `ConstructorRef`; spellings are never identity.
- **Hiding** — `hiding` removes by declaration identity (`scope/hiding.py`); each candidate carries what every way reaching it removes, and the walk alone issues the hidden verdict.
- **Sources** — `ModuleSources` (`scope/sources.py`) is what one module's lookups read: own declarations, import contributions, injected enum and trait members, reads beneath aliases. `UseReader` (`scope/uses.py`) reads `use` targets as written where each use is, seeing only the uses before it; once the module's tables are complete, what it learns per use is kept, and globs are consulted only for first names their targets reach, those of imported modules' roots found by an enumerated index. A non-static module (script, REPL entry) keeps the same, tracking which kept results read which own root or scoped `let`/`var` paths (`scope/read_memo.py`); binding one forgets exactly the results that read its path, directly or through another kept result. Dependencies retain invalidation edges without retaining discarded cache owners.

Every verdict is recorded once: bindings in `resolution`, qualified and named-type selections in `owner_declarations` by node id.

## Declarations and Aliases

Resolution runs in three phases over all modules: prepare (placement, declaration collection, headers), collect (constructor candidates and root bindings, once every module is prepared), and resolve (bodies in graph order). Header diagnostics of every module therefore precede body diagnostics of any.

- Function defaults see enclosing bindings and earlier parameters; the body sees all parameters.
- Module-level `let`/`var` of a static-root module (any but a REPL entry or a wrapped `-c` entry) are pre-populated like `def`s; those two keep textual visibility. Either way the name claims its scope path in the shared declaration registry, so collisions are order-independent.
- `return`, `break` and `continue` read a per-target exit context (absent, open, or finally); a `finally` body turns each open target into finally, so an exit leaving it is a dedicated error, while a function or loop inside the body opens its own.
- An alias declares no scope: declaring beneath an own alias name, or a method receiver through an alias, is an error. A path beneath an alias reads literally through its target, at the alias's site, under one re-entrancy guard.
- `TypeOwnerIndex` (`scope/type_owners.py`) holds one owner per type path: an enum owns its inline members, an alias the member table its target selects (minus its `hiding`). Inline enum members are nominal record declarations beneath the enum's scope. Retained REPL aliases keep declaration identity; reachability follows the current use view while their target spelling still selects that declaration, otherwise freezing at declaration time.
- Enum members (constructors) and trait members (functions) are injected as bare names by one rule, one index of `name -> owner -> ConstructorRef | TraitMemberRef` in `scope/sources.py`, wherever a spelling of their owner reaches a step; in value positions a record or exception of the same name at that step wins, and a built-in call or type outranks an injected trait member (`ModuleSources.injected`). Module-route injection is for root-declared owners only; hiding is by member identity.
- Scope owns declaration spelling: `ModuleSources.spell_constructor` finds the shortest verified spelling at a site (constructors, or types in a type position), used for ambiguity repairs, match witnesses and checker type suggestions (`ResolvedProgram.speller`/`type_speller` over per-`case`/call `site_regions`, recorded for every call including user infix operators, [matchcompile.md](matchcompile.md)). Post-resolution REPL reads preserve use-view projection through `ResolvedSources`; cached library selections stay fixed. Programs and retained source callbacks own source factories; type-owner callbacks borrow them.
- Patterns and `is` tests keep every visible candidate; typecheck selects from the matched nominal type.
- An instance is a value binding (`BinderKind.instance_binding`) exported, imported and persisted by the generic declaration machinery under `declaration_name` (`scope/instance_keys.py`): its own name, or for an unnamed one its syntactic spelling, so exports and routes never wait for resolution; user-facing text uses `display_name`. Same-spelling instances in one scope collide at registration; differently spelled duplicates are caught by head unification in typecheck. Any import route reaches every instance of the module, `hiding` removes only named ones, `use` changes nothing. Head and context resolve like a function's constraints; instances in nested blocks are rejected.

## Imports and `use`

An import contributes a module's exports by declaration identity, unfiltered; its `hiding` and the exporter's travel with the ways reaching each declaration. Import tails and `use` add bare names without narrowing qualified access; `use` reads only already-nameable paths and never loads a module. Exports and re-exports settle per import SCC to a fixpoint before any importer reads them (`scope/program.py`). A bounded surface cache shares owned immutable export geometry across builds (`scope/imports.py`), validating current content and exported-value identities even during SCC settling. Each environment overlays fresh import ways, tails, regions and hiding reads, and retains its maximum path depth. Loading-level rules are in [modules.md](../modules.md).

## Classification

Scope classifies what typecheck will type:

- A called name is a built-in only when it resolves to a `builtin def`; a method-call spelling records a provisional kind that typecheck confirms after member selection. Most builtin call names are reserved in bare position. Binding references retain builtin and method provenance across aliases.
- A `self`-receiver `def` attaches to the type its full path selects; scope classifies builtin receivers.
- `builtin var` bindings are host-backed; only root `std/config` bindings are engine settings.
- Simple static `let`/`var` bindings are exported like declarations. `scope/bindings.py` computes initialization reads of bindings and instances for cycle checking and initializer ordering. Lambda bodies and deferred member evidence are excluded; `typecheck/member_evidence.py` shares the eager/deferred split with lowering.
- A trait is a type-namespace declaration (a `TypeOwner` marked `is_trait`; its one constructor builds a trait value, none for a `builtin trait`) that exports, imports, hides, and persists across REPL entries like any type. Members are signatures registered at `Trait::member`, never reserved call names, and the constructor is never a pattern or `is` candidate. A `self` method under a trait is a derived method (`ReceiverOwner(trait=True)`, with `Self` in scope); a trait `def` without `self` is an ordinary scoped function.
- Constraint and `extends` entries use type lookup, including transparent trait aliases. Scope checks the written arity, parameter mentions, and repeated entries; typecheck resolves the applications and checks duplicates after alias expansion and entailment. Only a user-trait entry may be named (an immutable `BinderKind.evidence_binding` beside the parameters); an `extern`/`builtin def` admits builtin traits only. A `builtin trait` declaration's bare name is its host identity (`builtin_traits.builtin_trait_of`); its resolved supertraits must match the host contract (`typecheck/builder.py`).

## Operators

A user operator is a name. The body walk resolves each operator in a raw infix chain ([syntax.md](syntax.md)) and groups the chain by the fixity the selected declaration's module declares; `resolve` rewrites every chain once (`agl/infix.py`), so `ModuleResolution.program` is the grouped program. `ModuleResolution.fixities` publishes a module's declared fixities for importers reusing it and for later REPL entries.

## Attribute Recognition

The parser keeps attributes verbatim; scope gives them meaning. One walk checks each attribute against the catalog in `agl/attributes.py` (name, target, argument schema, repetition, conflicts) and hands survivors to per-attribute fact builders that write typed side tables (`AttributeFacts`). Adding an attribute adds a fact builder, never a traversal. Text arguments are folded as constants first ([syntax.md](syntax.md#constant-folding)).

| Fact | From | Consumer |
| --- | --- | --- |
| `param_zones` | `@arg-*` | typecheck parameter and field lists (the AST carries no zone) |
| `extern_names` | `@extern-name` | lowering and companion resolution ([execution/ffi.md](../execution/ffi.md)) |
| `external_names` | `@name`, `@json-name` | type building; collisions checked by typecheck |
| `params`, `program_options`, `inherits`, `docs` | `@param`, `@opt-*`, `@inherit`, `@doc` | program discovery and CLI projection ([hosting.md](../hosting.md)); `docs` also type building; `inherits` (with `inherit_spans`, each address's source span) also package validation ([packages.md](../../packages.md)) |
| `program_configs` | `@config` | typecheck (keys resolved, values checked as constants) and lowering ([hosting.md](../hosting.md)); a key naming a `def` parameter (`function::parameter`) resolves as the function reference, recorded in `ModuleResolution.config_param_functions` and checked against `BindingRef.host_params` (carried across imports like `is_param`; a non-`@param` parameter is legal only for the carrying `program def`); like a scope member, its chain selects the parameter under the function's path and the key resolves to the parameter, so navigation and highlighting need no special case; typecheck rejects a positional-only parameter |
| `module_doc`, `region_docs` | `@!doc` | REPL `:info` ([repl.md](../repl.md)) |
| `warning_allows` | `@allow`, `@!allow` | the warning policy ([hosting.md](../hosting.md)) |
| `warning_exemptions` | `@exempts` | function headers (`FunctionSignature.exempts`) → `exec` hole analysis ([types.md](types.md)) |
| `shell_quoted` | `@shell-quoted` | function headers (`FunctionSignature.shell_quoted`) → `exec` hole analysis ([types.md](types.md)) |
| `opaque` | `@opaque` | type building (`TypeDef.opaque`, [types.md](types.md#opaque-records)) |

Inner attributes (`@!doc`, `@!allow`; `Attribute.inner`) on `Program` and `ScopeRegion` go through the same catalog check under the `MODULE` / `SCOPE_REGION` targets; `region_docs` is keyed by full scope path, and neither doc enters `docs`.

`warning_allows` is a list of `AllowRegion(span, names)` (the declaration, attribute prefix included, reaching back to its line's start when only blanks precede it); `warning_exemptions` maps `FuncDef.node_id` to names; `shell_quoted` is a set of `FuncDef.node_id`s.

Argument shapes are `NONE`, `ONE_TEXT`, `TEXT_LIST` (`@allow`, `@exempts`: positional constant texts, folded alike) and `KEYED_ENTRIES`. A `TEXT_LIST` spec declares its `known` and `admitted` element sets (the warning catalog, and its exemptable subset for `@exempts`); the shared prefix validator rejects repeated, unknown and non-admitted elements at the offending argument, so parse-only callers see the same errors.

`@param` retargets its site (`PARAM_RETARGETS`) from a static binding, a `def` parameter, or a `program def` parameter to `PARAM_BINDING` / `PARAM_PARAMETER`, the host-parameter targets admitting `@opt-*`. `params` is keyed by the binding's or the `def` parameter's node id; `ModuleResolution.param_bindings()` and `function_param_bindings()` scan the bindings and the `def` parameters. Placement (declared `def`, not builtin or operator-named, not a receiver, not positional-only `program def`; a single name and a default; distinct external names per declaration route — one function, the module root, or one scope region) is checked here, the parameter type's closure and decodability by the checker (`_validate_host_parameters`).

`@command` writes no fact: scope only validates its path, and the package command scan reuses the recognizer without a scope pass ([packages.md](../../packages.md)).

## Code Entry Points

- `src/agnette/agl/scope/lookup.py`, `hiding.py` — full-path lookup, verdicts, identity-based hiding.
- `src/agnette/agl/scope/sources.py`, `uses.py` — per-module lookup sources, alias reads, constructor speller; `use` reads.
- `src/agnette/agl/scope/resolver.py` — declaration collection, the ordered walk, classification.
- `src/agnette/agl/scope/imports.py`, `program.py` — import contributions; export settling, cross-module resolution, `ResolvedProgram`.
- `src/agnette/agl/scope/type_owners.py`, `type_names.py` — type owners, alias targets, member selection.
- `src/agnette/agl/scope/attributes.py`, `bindings.py` — attribute recognition; static-binding reads.
- `src/agnette/agl/scope/instance_keys.py` — instance declaration names and display names.
- `src/agnette/agl/scope/symbols.py` — symbol kinds, `ConstructorRef`, selections, `ModuleResolution` and `AttributeFacts`, scope errors.
- `src/agnette/agl/infix.py` — operator fixity and chain grouping.
