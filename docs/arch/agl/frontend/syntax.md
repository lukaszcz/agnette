# AgL Syntax: Lexer, Parser, and AST

A hand-written lexer handles layout (INDENT/DEDENT), string templates with interpolation holes, and slash-path/`::` qualifier syntax. A Lark LALR grammar recognizes the token stream; the AST builder constructs frozen nodes with stable ids.

Parser lexing is strict. A separate recovery mode returns tokens plus diagnostics for malformed input, serving the [highlighter](../../highlighting.md) and REPL completion.

## Shared Lexical Leaves

- **Literal scanning** — escape, number, identifier, and hole-opener rules live in `agl/value_syntax/lexical.py`, shared by the lexer and the host value-syntax reader. It also spells values back as literals, so runtime rendering and constant folding cannot diverge.
- **Keywords** — `keywords.py` is the single inventory of reserved and soft keywords. The lexer, highlighter, portable grammar, and generated Emacs inventory import it; the parser grammar's literals and micro mode mirror it by hand.
- **Layout and soft keywords** — whether a token stands as an operator or a name (`lexer/operators.py`), and whether an item is a header line (`lexer/path_items.py`), is decided once for both layout continuation and keyword promotion, so the two always agree.

## Constant Folding

`syntax/constants.py` is the syntactic constant-expression predicate; `syntax/module_constants.py` folds a module's own constants from its AST alone. Needing no resolver lets the scope pass and the parse-only package command scan ([packages.md](../../packages.md)) fold attribute arguments identically — and is why a constant reference reaches only its declaring module.

## What the AST Preserves

The AST records source structure faithfully, so later passes never reconstruct spellings:

- A chain containing a user operator stays raw for scope to group ([scope.md](scope.md#operators)); chains of built-in operators are grouped at parse.
- Attributes are held verbatim. The AST never imports the attribute catalog; scope assigns their meaning ([scope.md](scope.md#attribute-recognition)).
- Purely syntactic sugar, such as environment and quoted template holes, desugars at parse, so later passes see ordinary calls.

Inline `agm exec -c` sources without a `program def` are wrapped into a synthetic entry at the AST level (`parser/wrap.py`). REPL entries are not wrapped.

## Code Entry Points

- `src/agnette/agl/keywords.py`, `lexer/` — keyword inventory and lexing; `lexer/scanner.py` raw scanning, `lexer/layout.py` INDENT/DEDENT and continuation.
- `src/agnette/agl/value_syntax/` — shared literal scanning and the host value-syntax reader.
- `src/agnette/agl/grammar/agl.lark`, `parser/` — grammar, AST construction, syntax errors and their hints (`hints.py`), inline-source wrapping.
- `src/agnette/agl/syntax/` — AST nodes, spans, the generic visitor, constant predicate and module-constant folding, resource paths.
- `src/agnette/agl/attributes.py` — the built-in attribute catalog.
