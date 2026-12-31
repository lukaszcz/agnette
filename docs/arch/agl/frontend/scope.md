# AgL Name Resolution

The scope pass resolves every name over the whole module graph and publishes immutable side tables. Typecheck, match compilation, lowering, and the REPL read these tables rather than resolving anything again. Scope never guesses: a module's own declaration wins, and two distinct imported declarations competing for a spelling are an ambiguity reported at that use.

## Full-Path Lookup

A scope path is part of a declaration's name; a `scope` region is not an entity, and regions of one path combine across modules. Past the lexical binders, one lookup (`scope/lookup.py`) decides every spelling in every position. It tries the enclosing scope paths from the innermost out, and the first at which anything is declared or contributed decides. The position only picks the kind: type, value, or constructor.

Distinctness is by declaration identity, never by spelling. An alias and its target, or two routes to one declaration, count once, and `hiding` removes by identity too.

## Declarations and Aliases

Resolution runs in three phases over all modules: collecting declarations and headers, collecting constructors once every header is known, and walking bodies. Cross-module recursion therefore needs no ordering, and header diagnostics of every module precede body diagnostics of any.

- **Static roots.** A module's `let`/`var` bindings are visible module-wide like `def`s. REPL entries and wrapped `-c` sources keep textual visibility instead.
- **Aliases** declare no scope; a path beneath an alias reads through its target.
- **Members.** Enum members and trait members are contributed as bare names wherever a spelling of their owner is reachable. A bare constructor pattern keeps every visible candidate for typecheck to select from by the matched type.
- **Instances** are value bindings handled by the ordinary declaration machinery. Every instance of a loaded module applies program-wide, whether or not its name is imported.
- **Spelling.** Scope is the one place that knows how a module could write a declaration, so diagnostics of every pass spell types and constructors through it.

## Imports and `use`

An import contributes a module's exports by declaration identity, together with what each way of reaching them hides. `use` adds bare names for paths already nameable and never loads a module. Exports settle per import SCC before any importer reads them. Loading-level rules are in [modules.md](../modules.md).

## Classification

Scope classifies what typecheck will type:

- A called name is a built-in only when it resolves to a `builtin def`, so a user declaration of the same name is an ordinary function.
- A `def` with a `self` receiver attaches to the type its full path selects.
- A trait is a type-namespace declaration like any other; its members are signatures beneath it, not reserved call names.
- `scope/bindings.py` records which static bindings and instances each initializer reads, for cycle checking and initializer ordering.

## Operators

A user operator is a name whose fixity belongs to the declaration it resolves to. The parser therefore leaves chains containing one ungrouped ([syntax.md](syntax.md)), and scope groups them while resolving (`agl/infix.py`); the resolved program holds only grouped chains.

## Attribute Recognition

The parser keeps attributes verbatim; scope gives them meaning. One walk checks each attribute against the catalog in `agl/attributes.py` and builds typed side tables (`AttributeFacts` in `scope/symbols.py`, which documents each fact) for the later passes and hosts. Adding an attribute adds a catalog entry and a fact builder, never another traversal.

`@command` writes no fact: scope only validates it, and the package command scan reuses the recognizer without a scope pass ([packages.md](../../packages.md)).

## Code Entry Points

- `src/agnette/agl/scope/program.py` — whole-program resolution, export settling, `ResolvedProgram`.
- `src/agnette/agl/scope/resolver.py` — one module's declaration collection, body walk, and classification.
- `src/agnette/agl/scope/lookup.py`, `hiding.py` — full-path lookup and its verdicts; identity-based hiding.
- `src/agnette/agl/scope/sources.py`, `imports.py`, `uses.py` — what a module's lookups read: own declarations and aliases, imports, `use`s; the speller.
- `src/agnette/agl/scope/suggestions.py` — what to write instead of a name that selects nothing, worked out only for the error that is reported.
- `src/agnette/agl/scope/type_owners.py`, `type_names.py` — the owner of each type path, alias targets.
- `src/agnette/agl/scope/attributes.py`, `bindings.py`, `instance_keys.py` — attribute recognition, static-binding reads, instance names.
- `src/agnette/agl/scope/symbols.py` — symbol kinds, side tables (`ModuleResolution`, `AttributeFacts`), scope errors.
- `src/agnette/agl/infix.py` — operator fixity and chain grouping.
