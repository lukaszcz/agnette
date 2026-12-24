# AgL Name Resolution

The scope pass resolves every name over the whole module graph and publishes immutable side tables, including each module's reachable declaration identities. Typecheck, match compilation, lowering, and the REPL reuse these tables rather than rerunning scope. Scope never guesses: a module's own declaration wins, and two distinct contributed declarations where a spelling is decided are an ambiguity reported at that use.

## Full-Path Lookup

A scope path is part of a declaration's name; a `scope` region is not an entity, and regions of one path combine across modules. Lexical binders (parameters, block `let`/`var`, loop and pattern binders) are nearest; past them, one lookup (`scope/lookup.py`) decides every spelling in every position; the position picks the kind (type, value, constructor).

- **Steps** — a spelling `p` in `scope S1::S2` is tried at `S1::S2::p`, `S1::p`, then `p`. Each step reads own declarations at that path plus contributions anchored at or above it (imports, uses, prelude, injected enum and trait members); the first step selecting anything decides.
- **Identity** — distinctness is by declaration identity, so an alias and its target, or two routes to one declaration, count once. Spellings are never identity.
- **Hiding** — `hiding` removes by declaration identity (`scope/hiding.py`).
- **Sources** — `ModuleSources` (`scope/sources.py`) is what one module's lookups read: own declarations, import contributions, injected members, and reads beneath aliases. `scope/uses.py` reads `use` targets as written, each seeing only the uses before it.

Every verdict is recorded once, by node id, in the module's resolution side tables.

## Declarations and Aliases

Resolution runs in three phases over all modules: prepare (placement, declaration collection, headers), collect (constructor candidates and root bindings, once every module is prepared), and resolve (bodies, module by module in load order). Header diagnostics of every module therefore precede body diagnostics of any.

- Module-level `let`/`var` of a static-root module (any but a REPL entry or a wrapped `-c` entry) are pre-populated like `def`s; those two keep textual visibility.
- An alias declares no scope; a path beneath an alias reads through its target.
- Each type path has one owner (`scope/type_owners.py`): an enum owns its inline members, an alias the member table its target selects. Enum members (constructors) and trait members (functions) are injected as bare names wherever a spelling of their owner is reachable.
- Scope owns declaration spelling: it finds the shortest verified spelling of a constructor or type at a site, used for ambiguity repairs, match witnesses, and type suggestions.
- Bare pattern and `is` spellings keep every visible constructor for typecheck to select from the matched nominal type; qualified ones are decided like values.
- An instance is a value binding handled by the generic declaration machinery under a syntactic declaration name (`scope/instance_keys.py`), so exports and routes never wait for resolution. Any import route reaches every instance of the module; `hiding` removes only named ones.

## Imports and `use`

An import contributes a module's exports by declaration identity, unfiltered; its `hiding` and the exporter's travel with the ways reaching each declaration. Import tails and `use` add bare names without narrowing qualified access; `use` reads only already-nameable paths and never loads a module. Exports and re-exports settle per import SCC to a fixpoint before any importer reads them (`scope/program.py`). Loading-level rules are in [modules.md](../modules.md).

## Classification

Scope classifies what typecheck will type:

- A called name is a built-in only when it resolves to a `builtin def`; a method-call spelling records a provisional kind that typecheck confirms after member selection.
- A `self`-receiver `def` attaches to the type its full path selects.
- `builtin var` is stdlib-only and host-backed; typecheck treats only root `std/config` bindings as engine settings.
- A trait is a type-namespace declaration that exports, imports, hides, and persists across REPL entries like any type; its members are signatures registered beneath it, never reserved call names.
- Constraint and `extends` entries use type lookup; scope checks their written shape, and typecheck resolves the applications.
- `scope/bindings.py` computes the initialization reads of static bindings and instances, for cycle checking and initializer ordering.

## Operators

A user operator is a name. The body walk resolves each operator in a raw infix chain ([syntax.md](syntax.md)) and groups the chain by the fixity the selected declaration's module declares (`agl/infix.py`), so the resolved program is the grouped program. A module publishes its declared fixities for importers and later REPL entries.

## Attribute Recognition

The parser keeps attributes verbatim; scope gives them meaning. One walk checks each attribute against the catalog in `agl/attributes.py` (name, target, argument schema, repetition, conflicts) and hands survivors to per-attribute fact builders that write typed side tables (`AttributeFacts`). Adding an attribute adds a fact builder, never a traversal. Text arguments are folded as constants first ([syntax.md](syntax.md#constant-folding)).

| Attributes | Consumer |
| --- | --- |
| `@arg-*` (parameter zones) | typecheck parameter and field lists |
| `@extern-name` | lowering and companion resolution ([execution/ffi.md](../execution/ffi.md)) |
| `@name`, `@json-name`, `@opaque` | type building ([types.md](types.md)) |
| `@param`, `@opt-*`, `@inherit` | host parameters: program discovery, CLI projection, lowering ([hosting.md](../hosting.md)); package validation ([packages.md](../../packages.md)) |
| `@doc` | program and parameter help ([hosting.md](../hosting.md)); schema descriptions ([types.md](types.md)); REPL `:info` ([repl.md](../repl.md)) |
| `@config` | typecheck and lowering ([hosting.md](../hosting.md)) |
| `@test`, `@cases` (`tests`) | typecheck and lowering ([execution/lowering.md](../execution/lowering.md)); package validation ([packages.md](../../packages.md)) |
| `@!doc` | REPL `:info` ([repl.md](../repl.md)) |
| `@allow`, `@!allow` | the warning policy ([hosting.md](../hosting.md)) |
| `@exempts`, `@shell-command`, `@shell-quoted` | shell command hole analysis ([types.md](types.md)) |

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
