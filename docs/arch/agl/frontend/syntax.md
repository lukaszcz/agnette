# AgL Syntax: Lexer, Parser, and AST

A hand-written lexer handles layout (INDENT/DEDENT), string templates with interpolation holes, and slash-path/`::` qualifier syntax. A Lark LALR grammar recognizes the token stream; the AST builder constructs frozen nodes with stable ids. Comments expose spans through a side channel, not tokens.

Parser lexing is strict. A separate recovery mode returns tokens plus diagnostics for malformed input, serving the [highlighter](../../highlighting.md) and REPL completion.

## Shared Lexical Leaves

- **Literal scanning** — escape, number, identifier, and hole-opener rules live in `agl/value_syntax/lexical.py`, shared by the lexer and the host value-syntax reader; it also spells values back as literals, so runtime rendering and constant folding cannot diverge.
- **Keywords** — `keywords.py` is the single inventory of reserved and soft keywords (soft keywords are ordinary names outside their promotion window). The lexer, highlighter, portable grammar, and generated Emacs inventory import it; the parser grammar's literals and micro mode mirror it by hand.
- **Operator position and path items** — layout continuation and soft-keyword promotion share one reading of a token's neighbours (`lexer/operators.py`) and one classification of header items such as `import`, `use`, `export`, `scope`, and `end` (`lexer/path_items.py`), so they always agree on which lines continue.
- **Spans** — a construct's span ends at its last real token; closing layout tokens are zero-width.

## Constant Folding

`syntax/constants.py` is the syntactic constant-expression predicate; `syntax/module_constants.py` folds a module's own constants from its AST alone. Needing no resolver lets the scope pass and the parse-only package command scan ([packages.md](../../packages.md)) fold attribute arguments identically — and is why a constant reference reaches only its declaring module.

## What the AST Preserves

The AST records source structure faithfully so later passes never reconstruct spellings:

- A builtin-operator chain is grouped at parse; one containing a user operator stays a raw infix chain for scope to group ([scope.md](scope.md#operators)).
- Qualified expressions, types, patterns, and `is` tests share one qualifier-chain node with per-segment spans and type arguments.
- Declarations carry canonical scope paths, method receivers, constraint blocks, and trait and instance declarations as written.
- Explicit evidence `::{…}` is a postfix suffix on calls and values, like type arguments `::[…]`.
- A partial-application placeholder is a call argument, never an expression; a leading-dot chain becomes a marked unary lambda over a hygienic receiver.
- Environment and quoted holes (`%${NAME}`, `%!{e}`) desugar at parse into qualified `std/prelude` calls spanning the written hole, so later passes see ordinary calls.
- Attributes, including inner attributes `@!name(...)`, are held verbatim; the AST never imports the attribute catalog, and scope assigns their meaning ([scope.md](scope.md#attribute-recognition)).

Inline `agm exec -c` sources are wrapped syntactically (`parser/wrap.py`): unless the source declares a `program def`, declarations and the bindings they need stay at the module root and everything else moves into a synthetic entry. REPL entries are not wrapped.

## Code Entry Points

- `src/agnette/agl/keywords.py`, `lexer/` — keyword inventory and lexing; `lexer/operators.py` operator position, `lexer/path_items.py` header items, `lexer/layout.py` INDENT/DEDENT and continuation.
- `src/agnette/agl/value_syntax/` — shared literal scanning and the host value-syntax reader.
- `src/agnette/agl/grammar/agl.lark`, `parser/` — grammar, AST construction, inline-source wrapping.
- `src/agnette/agl/syntax/` — AST nodes, spans, the generic visitor, constant predicate and module-constant folding, resource-path validation and resolution.
- `src/agnette/agl/attributes.py` — the built-in attribute catalog.
