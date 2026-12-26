"""Parse-layer ``AglSyntaxError`` construction with SourceSpan and friendly message.

This module maps Lark's ``UnexpectedToken`` (the only error the LALR parser
raises over the AgL lexer) and lexer ``LexError`` to ``AglSyntaxError``
carrying a ``SourceSpan`` and a user-facing message.

- A handful of recognizable mistakes get a message of their own (a missing
  ``=>`` after ``else``, an unclosed scope region, a misplaced placeholder, a
  compound form in an inline body, a ``try`` without clauses, a stray ``;``).
- The fallback names the unexpected token; one with no spelling is named
  instead: end of input, end of block, newline and indentation all reach the
  parser as zero-width layout tokens.  It then lists what the parser would have
  accepted there, when that is few enough alternatives to read (see
  :func:`_expected_clause`).
- Every message produced from a Lark exception (not a ``LexError``) gets a
  uniform final pass: a spacing hint is appended when a NAME token ending in
  ``$`` appears on the offending token's line before it, e.g. ``exec$ date``
  lexes as one NAME, not ``exec`` applied to a ``$ date`` verbatim literal;
  and a piping hint is appended when the offending token is a `$` literal
  opener immediately preceded by two operand-ending tokens (a further
  juxtaposed argument, e.g. ``print exec $ date``), since juxtaposition never
  chains.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Sequence

from lark import Tree
from lark.lexer import Token

from agnette.agl.diagnostics import AglSyntaxError as AglSyntaxError
from agnette.agl.diagnostics import dollar_spacing_hint, piping_hint
from agnette.agl.keywords import KEYWORDS, KW_END, SOFT_KEYWORDS
from agnette.agl.lexer.operators import OPERAND_END_TYPES, scanner_token_type
from agnette.agl.lexer.positions import token_span
from agnette.agl.lexer.scanner import OPERATOR_TOKEN_SPELLINGS
from agnette.agl.lexer.tokens import (
    ARROW,
    AT,
    CALL_LBRACE,
    DCOLON,
    DECIMAL,
    DEDENT,
    DO_LSQB,
    DOT,
    END,
    ENV_HOLE,
    EQ_EQ,
    EXPORT,
    GE,
    GRAMMAR_TOKEN_REMAP,
    GT,
    IMPORT,
    INDENT,
    INDEX_LSQB,
    INNER_AT,
    INT,
    INTERP_END,
    INTERP_START,
    LAYOUT_TOKENS,
    LBRACE,
    LE,
    LPAR,
    LSQB,
    LT,
    MINUS,
    MODPATH,
    MODQUAL,
    NAME,
    NEQ,
    NEWLINE,
    NOT,
    OP_NAME,
    PLACEHOLDER_NUM,
    PLUS,
    QUOTED_ENV_HOLE,
    SCOPE,
    SEMICOLON,
    SLASH,
    STAR,
    STRING_FRAGMENT,
    TEMPLATE_END,
    TEMPLATE_START,
    TYPEARG_LSQB,
    USE,
    VERBATIM_END,
    VERBATIM_START,
    WILDCARD,
)
from agnette.agl.syntax.spans import SourceSpan
from agnette.util.text import one_of

if TYPE_CHECKING:
    from lark.exceptions import UnexpectedToken

# Compound forms (``if`` / ``case`` / ``try``) that no inline position admits
# unparenthesized: an inline ``=>``/``catch`` body, an ``until`` condition, an
# operand.
_INLINE_BLOCKED: frozenset[str] = frozenset({"IF", "CASE", "TRY"})

_END_OF_INPUT = "$END"

_ELSE_BEFORE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])else\s*$")
# A genuine placeholder token (`?` or `?N`) starts a fresh token, so it is only
# ever preceded by whitespace, a structural delimiter (see the lexer's
# ``_IDENT_STOP``), or the start of input.  The negative lookbehind excludes any
# identifier-body character, so a name that merely ends in ``?`` (predicate names
# like ``empty?`` or the ``as?`` keyword) does not masquerade as a placeholder.
_PLACEHOLDER_BEFORE_TOKEN_RE = re.compile(r"(?<![^\s(){}\[\]:,.|;/@=])\?[0-9]*\s*$")

# Terminals that end an item.  When one is expected, the parser had a complete
# item in hand, so an unexpected indent is stray rather than a missing body.
_ITEM_ENDERS: frozenset[str] = frozenset({"$END", "_DEDENT", "_NEWLINE", "SEMICOLON"})

# Terminals that carry no spelling: quoting their value would print ``''``.  The
# LALR parser reports a premature end of input as an unexpected ``$END`` rather
# than raising Lark's own ``UnexpectedEOF``, and a source that runs out inside an
# indented block reaches ``_DEDENT`` first.  Layout tokens with a message of
# their own are handled ahead of this fallback naming.
_ZERO_WIDTH_TOKEN_NAMES: dict[str, str] = {
    _END_OF_INPUT: "end of input",
    DEDENT: "end of block",
    INDENT: "indentation",
    NEWLINE: "newline",
}

# How an "expected ..." list shows each terminal: its spelling in quotes, or a
# phrase for a token class.  Total over the grammar's terminals.
_TERMINAL_DISPLAY: dict[str, str] = {
    **{GRAMMAR_TOKEN_REMAP[keyword]: f"'{keyword}'" for keyword in KEYWORDS},
    **{keyword.upper(): f"'{keyword}'" for keyword in SOFT_KEYWORDS},
    **{token: f"'{spelling}'" for token, spelling in OPERATOR_TOKEN_SPELLINGS.items()},
    INDEX_LSQB: "'['",
    TYPEARG_LSQB: "'['",
    DO_LSQB: "'['",
    CALL_LBRACE: "'{'",
    INTERP_END: "'}'",
    INNER_AT: "'@!'",
    WILDCARD: "'/*'",
    PLACEHOLDER_NUM: "'?'",
    VERBATIM_START: "'$'",
    NAME: "a name",
    MODQUAL: "a name",
    MODPATH: "a module path",
    OP_NAME: "an operator",
    INT: "a number",
    DECIMAL: "a number",
    TEMPLATE_START: "a string",
    STRING_FRAGMENT: "string text",
    INTERP_START: "'%{'",
    ENV_HOLE: "'%${'",
    QUOTED_ENV_HOLE: "'%!${'",
    TEMPLATE_END: "the end of the string",
    VERBATIM_END: "the end of the string",
    NEWLINE: "a newline",
    INDENT: "an indented block",
    DEDENT: "the end of the block",
    _END_OF_INPUT: "the end of input",
}

# Tokens that begin an operand, and the further ones that begin an expression.
_OPERAND_STARTS: frozenset[str] = frozenset(
    {
        NAME,
        MODQUAL,
        DCOLON,
        DOT,
        INT,
        DECIMAL,
        "TRUE",
        "FALSE",
        "NULL",
        TEMPLATE_START,
        VERBATIM_START,
        LPAR,
        LSQB,
        LBRACE,
        MINUS,
        NOT,
        OP_NAME,
        "BREAK",
        "CONTINUE",
    }
)
_EXPRESSION_STARTS: frozenset[str] = _OPERAND_STARTS | {
    "IF",
    "CASE",
    "TRY",
    "DO",
    "FOR",
    "WHILE",
    "FN",
    "RAISE",
    "RETURN",
}
# Tokens that continue an operand: infix operators, record update and postfix forms.
_OPERATORS: frozenset[str] = frozenset(
    {
        "AND",
        "OR",
        "IN",
        "IS",
        "AS",
        "AS_QUESTION",
        "WITH",
        EQ_EQ,
        NEQ,
        LT,
        LE,
        GT,
        GE,
        PLUS,
        MINUS,
        STAR,
        SLASH,
        OP_NAME,
        DOT,
        DCOLON,
        LPAR,
        INDEX_LSQB,
        TYPEARG_LSQB,
        CALL_LBRACE,
    }
)
# Tokens that begin a declaration, attributes included.
_DECLARATION_STARTS: frozenset[str] = frozenset(
    {
        "LET",
        "VAR",
        "DEF",
        "PROGRAM",
        "RECORD",
        "ENUM",
        "EXCEPTION",
        "TYPE",
        "TRAIT",
        "INSTANCE",
        "INFIXL",
        "INFIXR",
        "BUILTIN",
        "EXTERN",
        IMPORT,
        USE,
        EXPORT,
        SCOPE,
        AT,
        INNER_AT,
    }
)
# Membership of these decides the parser's position: every operand start is
# accepted with the first, every infix operator with the second, every
# declaration with the third.
_OPERAND_PROBE: frozenset[str] = frozenset({NAME, INT, TEMPLATE_START})
_OPERATOR_PROBE: frozenset[str] = frozenset({EQ_EQ, PLUS, "AND"})
_DECLARATION_PROBE: frozenset[str] = frozenset({"LET", "DEF"})

# An "expected ..." list longer than this is noise rather than guidance.
_MAX_ALTERNATIVES = 6


# An inline `=>` body is a single item: no binders, no `;` sequence.  Both are
# legal once the body is parenthesized or written as an indented block, so the
# diagnostic names those two fixes rather than the grammar rule.
_INLINE_BODY_OPENERS: frozenset[str] = frozenset({"let", "var"})

# Tokens that end a `try` body.  Arriving at one while `catch` is still
# expected means the `try` has no `catch` or `finally` clause of its own.
_TRY_BODY_ENDERS: frozenset[str] = frozenset({"_NEWLINE", "_DEDENT", "$END"})

# Rules whose last child can be a nested `try` that took a body's clauses.
_TRY_TAIL_HOLDERS: frozenset[str] = frozenset({"let_decl", "var_decl", "lambda_expr"})


def _end_of_source_span(source_text: str) -> SourceSpan:
    """Span pinpointing the end of *source_text*."""
    offset = len(source_text)
    last_newline = source_text.rfind("\n")
    line = source_text.count("\n") + 1
    col = offset - last_newline
    return SourceSpan(
        start_line=line,
        start_col=col,
        end_line=line,
        end_col=col + 1,
        start_offset=offset,
        end_offset=offset + 1,
    )


def _make_inline_compound_error(keyword: str, span: SourceSpan, *, suite: bool) -> AglSyntaxError:
    """Targeted diagnostic for a compound form where only an inline operand may stand.

    ``if`` / ``case`` / ``try`` are open forms: unparenthesized, they extend
    rightwards past an inline position.  *suite* is whether an indented block
    may stand here instead (an ``=>`` or ``catch`` body); parentheses work
    everywhere.
    """
    if suite:
        return AglSyntaxError(
            f"'{keyword}' is not allowed inline here; "
            "write it as an indented block or parenthesize it.",
            span=span,
        )
    return AglSyntaxError(
        f"'{keyword}' is not allowed here unparenthesized; write '({keyword} ...)'.", span=span
    )


def _completed_try(exc: UnexpectedToken) -> bool:
    """Whether the parser had just completed a ``try`` expression, possibly as the tail
    of a binder's value or a lambda's body.

    Lets a diagnostic ask the parser what it had just finished reading rather
    than guessing from source text.
    """
    top = exc.interactive_parser.parser_state.value_stack[-1]
    while isinstance(top, Tree) and top.data in _TRY_TAIL_HOLDERS and top.children:
        top = top.children[-1]
    return isinstance(top, Tree) and top.data == "try_expr"


def _inline_body_guidance(value: str, source_text: str, token_pos: int) -> str | None:
    """Guidance for a binder opening an inline ``=>`` body, which takes one item.

    Returns ``None`` unless the binder really does open the body introduced by
    the nearest preceding ``=>`` on the same line, so that a stray ``let``
    elsewhere still takes the generic path.
    """
    arrow = source_text.rfind("=>", 0, token_pos)
    if arrow < 0 or "\n" in source_text[arrow:token_pos]:
        return None
    if source_text[arrow + 2 : token_pos].strip():
        return None
    return (
        f"A '{value}' binding cannot be an inline '=>' body; "
        f"parenthesize it ('({value} x = ...; x)') or use an indented block."
    )


def _make_missing_else_arrow_error(span: SourceSpan, *, else_if: bool) -> AglSyntaxError:
    """*else_if* is whether an ``if`` follows the ``else``: a further condition is a branch."""
    advice = "; write a further condition as a '| cond => ...' branch before 'else'"
    return AglSyntaxError(f"Missing '=>' after 'else'{advice if else_if else ''}.", span=span)


def _make_placeholder_position_error(span: SourceSpan) -> AglSyntaxError:
    return AglSyntaxError(
        "A '?' placeholder is only allowed as a whole parenthesized call argument.",
        span=span,
    )


def _alternatives(accepted: frozenset[str]) -> list[str]:
    """Name what *accepted*, the terminals the parser would take, stand for.

    A whole token class reads as one alternative: the starts of an expression
    where an operand may begin, operators (and a juxtaposed argument) where one
    may continue, the starts of a declaration.  A newline covers the end of the
    block and of the input.
    """
    rest = set(accepted)
    classes: set[str] = set()
    if _OPERAND_PROBE <= rest and EQ_EQ not in rest:
        classes.add("an expression")
        rest -= _EXPRESSION_STARTS
    elif _OPERATOR_PROBE <= rest:
        classes.add("an operator")
        if INT in rest:
            classes.add("an argument")
        rest -= _OPERATORS | _OPERAND_STARTS
    if _DECLARATION_PROBE <= rest:
        classes.add("a declaration")
        rest -= _DECLARATION_STARTS
    if NEWLINE in rest:
        rest -= {DEDENT, _END_OF_INPUT}
    if NAME in rest:
        # Where a name is declared or a type written, these spell names too.
        rest -= {OP_NAME, NOT}
    return sorted(classes | {_TERMINAL_DISPLAY[terminal] for terminal in rest}, key=_spelled_last)


def _spelled_last(alternative: str) -> tuple[bool, str]:
    """Order quoted spellings before phrases, each alphabetically."""
    return not alternative.startswith("'"), alternative


def _expected_clause(accepted: frozenset[str]) -> str:
    """``; expected A, B or C`` for *accepted*, or nothing when that is too many to read."""
    alternatives = _alternatives(accepted)
    return f"; expected {one_of(alternatives)}" if len(alternatives) <= _MAX_ALTERNATIVES else ""


def _accepted_instead(exc: UnexpectedToken, tokens: Sequence[Token]) -> frozenset[str]:
    """The terminals the parser would have taken in place of the unexpected token.

    The parser rejects a token only after making every reduction it allows, which
    can rule out continuations (an operator after an operand) that were valid
    before them. So the token stream is replayed up to the unexpected token from
    a copy reset to its bottom, start state.
    """
    replay = exc.interactive_parser.copy(deepcopy_values=False)
    state = replay.parser_state
    del state.state_stack[1:]
    state.value_stack.clear()
    end = (
        len(tokens)
        if exc.token.type == _END_OF_INPUT
        else next(index for index, tok in enumerate(tokens) if tok is exc.token)
    )
    for tok in tokens[:end]:
        replay.feed_token(tok)
    return frozenset(replay.accepts())


def _last_token(exc: UnexpectedToken, token_type: str) -> Token | None:
    """The token the parser shifted last, if it is a *token_type* not yet reduced."""
    top = exc.interactive_parser.parser_state.value_stack[-1]
    return top if isinstance(top, Token) and top.type == token_type else None


def _trailing_else(tokens: Sequence[Token], span: SourceSpan) -> bool:
    """Whether a bare ``else`` follows *span* on its line, as in ``a if c else b``.

    AgL's own ``else`` is followed by ``=>``.
    """
    rest = [
        tok
        for tok in tokens
        if (at := token_span(tok)).start_line == span.start_line
        and at.start_offset > span.start_offset
    ]
    return any(
        tok.type == "ELSE" and following.type != ARROW
        for tok, following in zip(rest, rest[1:], strict=False)
    )


def _first_token_after(tokens: Sequence[Token], span: SourceSpan) -> SourceSpan:
    """The span of the first real token after *span*'s start, else *span*."""
    return next(
        (
            following
            for tok in tokens
            if tok.type not in _LAYOUT_TOKEN_TYPES
            and (following := token_span(tok)).start_offset > span.start_offset
        ),
        span,
    )


def _is_missing_arrow_after_else(*, source_text: str, token_pos: int, expected: set[str]) -> bool:
    return (
        expected == {"ARROW"} and _ELSE_BEFORE_TOKEN_RE.search(source_text[:token_pos]) is not None
    )


def _is_placeholder_position_error(*, token_type: str, source_text: str, token_pos: int) -> bool:
    return (
        token_type in {"PLACEHOLDER", "PLACEHOLDER_NUM"}
        or _PLACEHOLDER_BEFORE_TOKEN_RE.search(source_text[:token_pos]) is not None
    )


# Zero-width layout/end token types that carry no line of their own: the
# spacing hint's anchor line for one of these is borrowed from the last real
# token before it, the same way Lark borrows $END's reported position.
_LAYOUT_TOKEN_TYPES: frozenset[str] = LAYOUT_TOKENS | {_END_OF_INPUT}


def _dollar_spacing_hint(
    tokens: Sequence[Token],
    *,
    offending_type: str,
    line: int,
    pos: int,
) -> str:
    """Hint suffix when a ``$``-suffixed NAME precedes the error on its anchor line.

    *tokens* is the parse's single materialized token pass (see
    :func:`~agnette.agl.lexer.token_collector`). The anchor line is *line* (the
    offending token's own line), except for a zero-width layout/end token —
    ``_INDENT``/``_DEDENT``/``_NEWLINE``/``$END`` have no line of their own, so
    their anchor is the line of the last real token strictly before *pos*.
    Reports the first ``$``-suffixed NAME on the anchor line before *pos*,
    delegating the stem check to :func:`~agnette.agl.diagnostics.dollar_spacing_hint`.
    """
    spans = [(tok, token_span(tok)) for tok in tokens]
    anchor_line = line
    if offending_type in _LAYOUT_TOKEN_TYPES:
        anchor_line = 0
        for tok, span in spans:
            if tok.type not in _LAYOUT_TOKEN_TYPES and span.start_offset < pos:
                anchor_line = span.start_line
    for tok, span in spans:
        if tok.type != NAME or span.start_line != anchor_line or span.start_offset >= pos:
            continue
        hint = dollar_spacing_hint(str(tok))
        if hint:
            return hint
    return ""


# Token types that can END an operand: the lexer's own inventory, plus
# ``VERBATIM_END``.  A `$` literal runs to the end of its line, so nothing can
# follow it in operator position and the lexer leaves it out; here it closes an
# operand like any other literal.  Used to recognize a `$` literal opener
# rejected as a further juxtaposed argument (juxtaposition applies exactly one
# argument, so a THIRD juxtaposed token — name or `$` literal alike — is always
# rejected the same way).  Membership is tested in scanner form, since these
# tokens carry the grammar spellings of the reserved words.
_OPERAND_ENDING_TOKEN_TYPES: frozenset[str] = OPERAND_END_TYPES | {VERBATIM_END}


def _piping_hint(
    tokens: Sequence[Token],
    *,
    offending_type: str,
    line: int,
    pos: int,
) -> str:
    """Hint suffix when a `$` literal opener is rejected as a further juxtaposed argument.

    Fires only when the offending token is a `$` literal opener (a
    ``VERBATIM_START``) and the two tokens immediately preceding it on its own
    line are both operand-ending (see :data:`_OPERAND_ENDING_TOKEN_TYPES`) —
    the shape of ``f x $ y``, where ``f x`` is already a full juxtaposed
    application and the `$` literal was meant as a further, piped argument.
    Delegates the wording to :func:`~agnette.agl.diagnostics.piping_hint`.
    """
    if offending_type != VERBATIM_START:
        return ""
    preceding = [
        tok
        for tok in tokens
        if (span := token_span(tok)).start_offset < pos and span.start_line == line
    ]
    if len(preceding) < 2:
        return ""
    if (
        scanner_token_type(preceding[-1].type) in _OPERAND_ENDING_TOKEN_TYPES
        and scanner_token_type(preceding[-2].type) in _OPERAND_ENDING_TOKEN_TYPES
    ):
        return piping_hint()
    return ""


def syntax_error_from_lark(
    exc: UnexpectedToken, *, source_text: str, tokens: Sequence[Token]
) -> AglSyntaxError:
    """Convert the parser's ``UnexpectedToken`` on *source_text* to ``AglSyntaxError``.

    *tokens* is the parse's materialized token pass (see
    :func:`~agnette.agl.lexer.token_collector`); every message gets one uniform
    final pass appending :func:`_dollar_spacing_hint` or :func:`_piping_hint`.
    """
    error = _unexpected_token_error(exc, source_text=source_text, tokens=tokens)
    offending_type = exc.token.type
    hint = _dollar_spacing_hint(
        tokens,
        offending_type=offending_type,
        line=error.span.start_line,
        pos=error.span.start_offset,
    ) or _piping_hint(
        tokens,
        offending_type=offending_type,
        line=error.span.start_line,
        pos=error.span.start_offset,
    )
    if not hint:
        return error
    return AglSyntaxError(f"{error}{hint}", span=error.span)


def _unexpected_token_error(
    exc: UnexpectedToken, *, source_text: str, tokens: Sequence[Token]
) -> AglSyntaxError:
    """Build the syntax error for an unexpected token, without the spacing hint."""
    tok = exc.token
    if tok.type == _END_OF_INPUT and tok.end_pos is None:
        # Lark borrows $END's position from the last token unless that
        # token is falsy (zero-width, e.g. VERBATIM_END); its synthetic
        # (1, 1) fallback has no end position.
        span = _end_of_source_span(source_text)
    else:
        span = token_span(tok)
    pos = span.start_offset
    if _is_missing_arrow_after_else(
        source_text=source_text, token_pos=pos, expected=set(exc.expected)
    ):
        return _make_missing_else_arrow_error(span, else_if=tok.type == "IF")
    if END in exc.expected and (tok.type == _END_OF_INPUT or tok.value == KW_END):
        from agnette.agl.lexer import unclosed_scope_path

        # An ``end`` line that is not exactly a closer reads as a name.
        problem = "Missing" if tok.type == _END_OF_INPUT else "Malformed"
        return AglSyntaxError(
            f"{problem} scope closer; expected 'end {unclosed_scope_path(source_text[:pos])}'.",
            span=span,
        )
    if _is_placeholder_position_error(token_type=tok.type, source_text=source_text, token_pos=pos):
        return _make_placeholder_position_error(span)
    # What the parser would take here instead.  Unlike ``exc.expected``, which
    # lists the state's lookaheads, this leaves out every token that would only
    # fail a few reductions later.
    accepted = _accepted_instead(exc, tokens)
    operand_position = _OPERAND_PROBE <= accepted and EQ_EQ not in accepted
    # An open compound form where an operand may begin: an inline `=>`/`catch`
    # body (which a suite may replace), an `until` condition, an infix operand.
    if tok.type in _INLINE_BLOCKED and operand_position:
        return _make_inline_compound_error(tok.value, span, suite=INDENT in accepted)
    # A binder written directly in an inline `=>` body, which takes a
    # single item.  It is legal parenthesized or as an indented block.
    if tok.value in _INLINE_BODY_OPENERS:
        guidance = _inline_body_guidance(str(tok.value), source_text, pos)
        if guidance is not None:
            return AglSyntaxError(guidance, span=span)
    # The `try` body ended while a `catch` was still expected.
    if tok.type in _TRY_BODY_ENDERS and "CATCH" in exc.expected:
        return AglSyntaxError(
            "A 'try' expression requires a 'catch' or 'finally' clause.",
            span=span,
        )
    # A nested `try` closed a marked body's final item: it consumed every
    # `catch`/`finally`, so the enclosing `try` has none and the body has no value.
    if tok.type in _TRY_BODY_ENDERS and SEMICOLON in exc.expected and _completed_try(exc):
        return AglSyntaxError(
            "A nested 'try' at the end of a 'try' body takes the enclosing "
            "'catch'/'finally' clauses; parenthesize it.",
            span=span,
        )
    if tok.type == INDENT:
        # The token sits at the line break; the indented line is what is wrong.
        span = _first_token_after(tokens, span)
        if _ITEM_ENDERS & set(exc.expected):
            # A complete item was already in hand (its terminators are expected),
            # so this indentation is stray — never a misplaced `$` literal,
            # whose payload the lexer would have consumed on the header line.
            return AglSyntaxError(
                "Unexpected indentation; this line is more indented than its block.",
                span=span,
            )
    if tok.type == NEWLINE:
        if INDENT in exc.expected:
            return AglSyntaxError(
                "Expected an indented block or inline expression after this line.",
                span=span,
            )
        separator = _last_token(exc, SEMICOLON)
        if separator is not None:
            return AglSyntaxError(
                "Unexpected ';' at the end of a line; "
                "';' only separates items written on one line, so remove it.",
                span=token_span(separator),
            )
    found = _ZERO_WIDTH_TOKEN_NAMES.get(tok.type) or repr(tok.value)
    if accepted == {DEDENT} and _last_token(exc, NEWLINE) is not None:
        # Only the `|`-separated bodies admit nothing after a line break.
        return AglSyntaxError(
            f"Unexpected {found}; a further case branch or enum member starts with '|'.",
            span=span,
        )
    conditional = (
        " A conditional is written 'if cond => a else => b'."
        if tok.type == "IF" and _trailing_else(tokens, span)
        else ""
    )
    return AglSyntaxError(
        f"Unexpected {found}{_expected_clause(accepted)}.{conditional}", span=span
    )
