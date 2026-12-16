"""Operator position: whether a token stands as an operator or as a name.

One inventory of the token types that close an operand, begin one, or mark a
name, plus the predicates that read them.  Two passes ask the same question and
must never disagree: the layout filter joins the lines a line break would
otherwise wedge between an operator and its operand
(:mod:`agnette.agl.lexer.layout`), and the soft-keyword promotion pass then decides
whether an operator word is an operator or a member name
(:mod:`agnette.agl.lexer.lexer`).  Both read :func:`promoted_type`, and both
give it the same neighbours: the *promoted* type of the token before, ``None``
where a line break stands there, and the type of the token after, a joined
break ignored.

The inventories are kept in canonical *scanner* form, so the public tokenizer's
lowercase keywords and the Lark stream's remapped keywords share them; use
:func:`scanner_token_type` on any type that may already be remapped.
"""

from __future__ import annotations

from lark.lexer import Token

from agnette.agl.keywords import OPERATOR_SOFT_KEYWORDS, PREFIX_SOFT_KEYWORDS
from agnette.agl.lexer.tokens import (
    ASSIGN,
    COLON,
    DCOLON,
    DECIMAL,
    DOT,
    EQ,
    EQ_EQ,
    GE,
    GRAMMAR_TOKEN_REMAP,
    GT,
    INT,
    LBRACE,
    LE,
    LPAR,
    LSQB,
    LT,
    MINUS,
    MODQUAL,
    NAME,
    NEQ,
    NOT,
    OP_NAME,
    PLUS,
    RBRACE,
    RPAR,
    RSQB,
    SLASH,
    STAR,
    TEMPLATE_END,
    TEMPLATE_START,
    THIN_ARROW,
    VERBATIM_START,
)

_GRAMMAR_TOKEN_UNMAP = {
    grammar_type: scanner_type for scanner_type, grammar_type in GRAMMAR_TOKEN_REMAP.items()
}


def scanner_token_type(token_type: str) -> str:
    """Return the public scanner spelling for a possibly parser-remapped token type."""
    return _GRAMMAR_TOKEN_UNMAP.get(token_type, token_type)


# Canonical scanner token types that delimit closed expressions and begin infix
# operands.
EXPRESSION_END_TYPES = frozenset(
    {
        NAME,
        OP_NAME,
        INT,
        DECIMAL,
        "true",
        "false",
        "null",
        TEMPLATE_END,
        RPAR,
        RSQB,
        RBRACE,
        "break",
        "continue",
    }
)
INFIX_OPERAND_START_TYPES = frozenset(
    {
        NAME,
        OP_NAME,
        INT,
        DECIMAL,
        "true",
        "false",
        "null",
        TEMPLATE_START,
        LPAR,
        LSQB,
        LBRACE,
        MODQUAL,
        DCOLON,
        "break",
        "continue",
        NOT,
        MINUS,
    }
)
SLASH_LEFT_OPERAND_TYPES = EXPRESSION_END_TYPES | {MODQUAL}

# Token types that can begin the operand of a prefix operator word.  A soft
# operator word still counts: it is a plain NAME until its own promotion.
PREFIX_OPERAND_START_TYPES = INFIX_OPERAND_START_TYPES | {DOT, VERBATIM_START}

# Token types that close an operand, and so put the next token in operator
# position.  An operator name does not close one (it expects an operand of its
# own), and neither do `break`/`continue`, which end a statement rather than a
# value.
OPERAND_END_TYPES = EXPRESSION_END_TYPES - {OP_NAME, "break", "continue"}

# A soft operator word followed by one of these spells a name: `=` opens a
# named argument or a default, `:` a field or parameter type.  No operand
# starts with either.
NAME_MARKER_TYPES = frozenset({EQ, COLON})

# Positions where only a name can stand, whatever follows.  Infix words are
# excluded from these anyway (none closes an operand); the prefix word `not`
# needs them spelled out.
NAME_ONLY_PREV_TYPES = frozenset(
    {DOT, DCOLON, "def", "record", "enum", "exception", "type", "trait", "instance", "for", "as"}
)

# Symbolic tokens that are operators wherever an operand precedes them.  `=`
# and `=>` are excluded: both also open an indented suite, so a line break after
# one must keep opening a block.  A bare operator name is a value rather than an
# operator, and `*` spells a wildcard header, so the operand test below is what
# separates those readings.
SYMBOLIC_OPERATOR_TYPES = frozenset(
    {
        OP_NAME,
        PLUS,
        MINUS,
        STAR,
        SLASH,
        LT,
        LE,
        GT,
        GE,
        EQ_EQ,
        NEQ,
        DOT,
        THIN_ARROW,
        ASSIGN,
        "as",
        "as?",
    }
)


# Symbolic operators that also take a prefix form: with or without a left
# operand, one awaits the operand to its right.
PREFIX_OPERATOR_TYPES = frozenset({MINUS})

# Operators that also open an indented suite.  A binder's ``:=`` continues its
# line like any other operator, but a *more indented* next line opens the
# binder's block instead.  (``=`` and ``=>`` never reach this test: they are not
# operators at all.)
SUITE_OPENING_OPERATOR_TYPES = frozenset({ASSIGN})


def opens_suite(token: Token) -> bool:
    """Whether *token* opens an indented suite as well as standing as an operator."""
    return scanner_token_type(token.type) in SUITE_OPENING_OPERATOR_TYPES


def promoted_type(token: Token, prev_type: str | None, following: Token | None) -> str:
    """The type *token* carries once operator words are promoted.

    An infix word is an operator exactly when it follows an operand.  The
    prefix word ``not`` is one where an operand may begin -- not directly after
    another, where only an application argument can stand -- unless the next
    token cannot begin its operand; at the end of the input it still awaits
    one.  Either way a following ``=`` or ``:`` marks a name, as does a ``::``
    attached to the word, which it then qualifies; and a preceding ``.``,
    ``::``, declaration keyword, ``for`` or ``as`` means only a name can stand
    there.

    *prev_type* is the promoted type of the token before, ``None`` at the start
    of a line or of the input; *following* is ``None`` at the end of the input.
    Types are compared in scanner form: promotion runs after the parser path has
    remapped reserved keywords to their grammar spellings, and the token
    inventories above are canonical scanner types.
    """
    word = str(token)
    if scanner_token_type(token.type) != NAME or word not in OPERATOR_SOFT_KEYWORDS:
        return token.type
    prev = scanner_token_type(prev_type) if prev_type is not None else None
    next_type = scanner_token_type(following.type) if following is not None else None
    if (
        next_type in NAME_MARKER_TYPES
        or prev in NAME_ONLY_PREV_TYPES
        or (following is not None and next_type == DCOLON and token.end_pos == following.start_pos)
    ):
        return token.type
    operator = _closes_operand(prev_type)
    if word in PREFIX_SOFT_KEYWORDS:
        operator = not operator and (next_type is None or next_type in PREFIX_OPERAND_START_TYPES)
    return word.upper() if operator else token.type


def stands_as_operator(token: Token, prev_type: str | None, following: Token | None) -> bool:
    """Whether *token* stands as an operator awaiting an operand to its right.

    True for a symbolic operator whose left neighbour closes an operand or that
    takes none, and for an operator word in its promotion window.  The
    neighbours are those of :func:`promoted_type`.
    """
    kind = scanner_token_type(token.type)
    if kind in SYMBOLIC_OPERATOR_TYPES:
        return kind in PREFIX_OPERATOR_TYPES or _closes_operand(prev_type)
    return promoted_type(token, prev_type, following) != token.type


def continues_operand(token: Token, prev_type: str | None, following: Token | None) -> bool:
    """Whether *token* stands as an operator on the operand *prev_type* closes.

    A prefix word takes no left operand, so it never does: opening a line, it
    begins an item rather than continuing the line before.
    """
    return _closes_operand(prev_type) and stands_as_operator(token, prev_type, following)


def _closes_operand(token_type: str | None) -> bool:
    return token_type is not None and scanner_token_type(token_type) in OPERAND_END_TYPES
