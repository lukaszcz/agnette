"""How AgL writes what another language spells otherwise, for a program that fails to parse.

A hint completes the message of a syntax error already found. It is chosen by the tokens
around the error, but states only how AgL writes a form, which holds whatever was meant.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import dropwhile, takewhile

from lark.lexer import Token

from agnette.agl.diagnostics import string_prefix_hint
from agnette.agl.keywords import KW_EXPORT, KW_IMPORT, KW_USE
from agnette.agl.lexer.operators import OPERAND_END_TYPES, scanner_token_type
from agnette.agl.lexer.tokens import (
    ARROW,
    CALL_LBRACE,
    COLON,
    COMMA,
    DECIMAL,
    EQ,
    EQ_EQ,
    INT,
    LAYOUT_TOKENS,
    LBRACE,
    LPAR,
    MODQUAL,
    NAME,
    NOT,
    OP_NAME,
    PIPE,
    PLACEHOLDER,
    RBRACE,
    TEMPLATE_START,
    THIN_ARROW,
)

_CONDITIONAL = "A conditional is written 'if cond => a else => b'."
_CASE = "A case analysis is written 'case x of | pattern => a | pattern => b'."
_LOOP = "A loop is written 'for x in xs do ... done' or 'while cond do ... done'."
_FUNCTION = "A function is declared as 'def f(x: int) -> int = ...'."
_LAMBDA = "An anonymous function is written 'fn(x: int) => ...'."
_RECORD = "A record is declared as 'record P(x: int, y: int)'."
_BINDING = "A binding is declared as 'let x = ...', or as 'var x = ...' to assign to it later."
_HANDLER = "Exceptions are handled by 'try ... catch E as e => ...'."
_IMPORT = "An import is written 'import a/b' or 'import a/b::{name}'."

#: The form each word of another language stands for, where a further word follows it.
_WORDS: dict[str, str] = {
    **dict.fromkeys(("func", "function", "fun"), _FUNCTION),
    **dict.fromkeys(("class", "struct"), _RECORD),
    **dict.fromkeys(("const", "val", "mut"), _BINDING),
    **dict.fromkeys(("match", "switch"), _CASE),
    **dict.fromkeys(
        ("elif", "elsif", "elseif"),
        "A further condition is a '| cond => ...' branch before 'else'.",
    ),
    "then": _CONDITIONAL,
    "foreach": _LOOP,
    "lambda": _LAMBDA,
    "except": _HANDLER,
    "from": _IMPORT,
    "hiding": "'hiding' follows 'import a/b', 'export a/b' or 'use S::*'.",
    "where": "Constraints follow the type parameters, as in 'def f[T]{Eq[T]}(x: T) -> T'.",
}

#: The form each keyword begins.
_FORMS: dict[str, str] = {
    "DEF": _FUNCTION,
    "FN": f"{_LAMBDA} {_FUNCTION}",
    "RECORD": _RECORD,
    "ENUM": "An enum is declared as 'enum C = Red | Green'.",
    "IF": _CONDITIONAL,
    "CASE": _CASE,
    "FOR": _LOOP,
    "WHILE": _LOOP,
    "TRY": _HANDLER,
    "CATCH": _HANDLER,
}

#: The form each word opening a header begins, whether or not what follows it made it a keyword.
_HEADERS: dict[str, str] = {
    KW_IMPORT: _IMPORT,
    KW_USE: "A 'use' is written 'use S as T', 'use S::*' or 'use S::{name}'.",
    KW_EXPORT: "An export is written 'export a/b' or 'export a/b::{name}'.",
}

#: The punctuation other languages write a form of :data:`_FORMS` with.
_FORM_PUNCTUATION: frozenset[str] = frozenset(
    {COLON, LBRACE, CALL_LBRACE, RBRACE, LPAR, ARROW, THIN_ARROW}
)

#: Tokens that begin a one-token operand.
_ATOM_STARTS: frozenset[str] = frozenset(
    {NAME, MODQUAL, INT, DECIMAL, "TRUE", "FALSE", "NULL", TEMPLATE_START}
)

#: Tokens that show a word before them, by which another language opens a form, to be no name.
_AFTER_WORD: frozenset[str] = _ATOM_STARTS | {
    NOT,
    "RETURN",
    "RAISE",
    "BREAK",
    "CONTINUE",
    "IF",
    "CASE",
    "LET",
    "VAR",
}

_DECLARATIONS: frozenset[str] = frozenset({"DEF", "RECORD", "ENUM", "TYPE", "TRAIT", "LET", "VAR"})


def written_form_hint(tokens: Sequence[Token], index: int, accepted: frozenset[str]) -> str:
    """The hint for the parse of *tokens* failing at *index*, led by a space, or nothing.

    *index* is past the last token when the input ended too soon; *accepted* are the
    terminals the parser would have taken there.
    """
    written = _written_form(tokens, index, accepted)
    return f" {written}" if written else ""


def _written_form(tokens: Sequence[Token], index: int, accepted: frozenset[str]) -> str:
    line = list(takewhile(_within_line, reversed(tokens[:index])))[::-1]
    rest = list(takewhile(_within_line, tokens[index:]))
    at = rest[0].type if rest else ""
    # A line that parses, such as 'match x with', can fail only at the next one.
    through = [*(line or _line_above(tokens, index)), *rest[:1]]
    if any(tok.type == OP_NAME and tok.startswith(("//", "--", "/*")) for tok in through):
        return "A comment starts with '#'."
    if prefixed := string_prefix_hint(tok for tok in through if tok.type == NAME):
        return prefixed.strip()
    for word, following in zip(through, [*through[1:], *rest[1:2]], strict=False):
        if word.type == NAME and word in _WORDS and following.type in _AFTER_WORD:
            return _WORDS[word]
    if at in _DECLARATIONS and line and all(tok.type == NAME for tok in line):
        return f"AgL has no '{' '.join(line)}' modifier; remove it."
    # Padded, so that the last three always exist.
    last = [""] * 3 + [tok.type for tok in line]
    if line and line[0] in _HEADERS:
        return _HEADERS[line[0]]
    if at == EQ and line and EQ_EQ in accepted:
        return _of_equals(line[-1], rest[0])
    if at == PIPE:
        if [tok.type for tok in rest[1:2]] == ["NULL"]:
            return "An optional type is written 'Option[int]'."
        if last[-1] in {EQ, LPAR, COMMA}:
            return _LAMBDA
    if at == COLON and last[-1] == NAME and last[-2] in {LPAR, COMMA}:
        opened_by_name = last[-2] == COMMA or last[-3] == NAME
        return "A named argument is written 'f(x = 1)'." if opened_by_name else _LAMBDA
    ternary = PLACEHOLDER in {*last, at} and COLON in {tok.type for tok in rest}
    if ternary or _trailing_else(rest):
        return _CONDITIONAL
    if at in _ATOM_STARTS and "IS" in {last[-1], last[-2] if last[-1] == NOT else ""}:
        return "'is' tests for a constructor; values are compared with '==' and '!='."
    if at in _ATOM_STARTS and EQ_EQ in accepted and _ends_operand(line[-2:]):
        return "Only a single argument may follow a function without parentheses: write 'f(x, y)'."
    if at in _FORM_PUNCTUATION:
        return next((_FORMS[kind] for kind in reversed(last) if kind in _FORMS), "")
    return ""


def _within_line(tok: Token) -> bool:
    return tok.type not in LAYOUT_TOKENS


def _line_above(tokens: Sequence[Token], index: int) -> list[Token]:
    """The tokens of the last line to end before the token at *index*, which begins a line."""
    above = dropwhile(lambda tok: not _within_line(tok), reversed(tokens[:index]))
    return list(takewhile(_within_line, above))[::-1]


def _of_equals(before: Token, equals: Token) -> str:
    """The hint for ``=`` where an operator may stand, after the token *before*."""
    stem, operator = before[:-1], before[-1:]
    if before.type == NAME and before.end_pos == equals.start_pos and stem:
        if operator in "<>!":
            return f"Write '{stem} {operator}= ...' with spaces: '{before}' is one name."
        if operator in "+-*":
            return f"Assign with ':=', as in '{stem} := {stem} {operator} ...'."
    return "Equality is written '==', and assignment to a 'var' ':='."


def _trailing_else(rest: Sequence[Token]) -> bool:
    """Whether *rest* begins as ``if c else b`` does; AgL's own ``else`` is followed by ``=>``."""
    return [tok.type for tok in rest[:1]] == ["IF"] and any(
        tok.type == "ELSE" and following.type != ARROW
        for tok, following in zip(rest, rest[1:], strict=False)
    )


def _ends_operand(tokens: Sequence[Token]) -> bool:
    """Whether *tokens* are two that each end an operand, as a name and its bare argument do."""
    return len(tokens) == 2 and all(
        scanner_token_type(tok.type) in OPERAND_END_TYPES for tok in tokens
    )
