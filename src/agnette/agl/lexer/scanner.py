"""Mode-stack raw scanner for the AgL lexer.

Produces a stream of :class:`lark.lexer.Token` objects from raw source text.
The scanner handles:

- CODE mode: keywords, identifiers, numbers, operators (maximal munch), and
  horizontal whitespace / ``#`` comments.
- Template mode: single- and triple-quoted string literals with expression
  (``%{...}``, ``%!{...}``) and environment (``%${NAME}``, ``%!${NAME}``)
  interpolation, plus the JSON escape set plus ``\\%``.
- Layout signalling: ``_NEWLINE`` tokens carrying the next real line's leading
  indentation width (tabs expanded at ``tab_len=4``, comments skipped).

The layout filter (``layout.py``) consumes this stream and injects
``_INDENT``/``_DEDENT`` tokens; together they form the full token stream fed
to the Lark parser.

Newline normalization
---------------------
The scanner normalizes line endings at entry, universal-newline style: every
``\\r\\n`` and every lone ``\\r`` is converted to a single ``\\n`` *before* any
scanning happens.  Layout measurement, string scanning, and triple-quoted
dedent therefore all operate on the normalized text.

**Offset convention (accepted ruling):** after normalization, every
``start_pos``/``end_pos`` on a token and every ``start_offset``/``end_offset``
on a :class:`SourceSpan` refers to an index into the *normalized* text, not the
original bytes.  Offsets are 0-based and end-exclusive; lines and columns are
1-based.
"""

from __future__ import annotations

import re
from collections.abc import Generator, Iterable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import cast

from lark.lexer import Token

from agnette.agl.diagnostics import (
    Diagnostic,
    SourceSpan,
    sentence,
    string_prefix_hint,
    warning_diagnostic,
)
from agnette.agl.keywords import KEYWORDS
from agnette.agl.lexer.errors import (
    IncompleteInputError,
    LexError,
    UnterminatedTripleQuotedStringError,
)
from agnette.agl.lexer.positions import TAB_LEN, token_span
from agnette.agl.lexer.tokens import (
    ARROW,
    ASSIGN,
    AT,
    COLON,
    COMMA,
    DCOLON,
    DECIMAL,
    DOT,
    ENV_HOLE,
    EQ,
    EQ_EQ,
    ERROR,
    GE,
    GT,
    INNER_AT,
    INT,
    INTERP_END,
    INTERP_START,
    LAYOUT_DELIMITERS,
    LBRACE,
    LE,
    LPAR,
    LSQB,
    LT,
    MINUS,
    NAME,
    NEQ,
    NEWLINE,
    OP_NAME,
    PIPE,
    PLACEHOLDER,
    PLACEHOLDER_NUM,
    PLUS,
    QUOTED_ENV_HOLE,
    RBRACE,
    RPAR,
    RSQB,
    SEMICOLON,
    SLASH,
    STAR,
    STRING_FRAGMENT,
    STRING_TAIL,
    TEMPLATE_END,
    TEMPLATE_START,
    THIN_ARROW,
    VERBATIM_END,
    VERBATIM_START,
    VERBATIM_TAIL,
)
from agnette.agl.operator_names import is_operator_name_char
from agnette.agl.value_syntax import lexical
from agnette.agl.value_syntax.errors import ValueSyntaxError
from agnette.agl.warnings import TAB_INDENTATION
from agnette.util.ident import is_identifier_start
from agnette.util.interp import INTERP_TRIGGER
from agnette.util.text import character_name, normalize_newlines
from agnette.util.unicode import SURROGATE, surrogate_index

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# ``IDENT_STOP`` (the characters that terminate an identifier scan) lives in
# ``agnette.util.ident`` so that AgL identifiers and the ``%{name}`` holes AgM
# interpolates at runtime cannot drift apart.  The scan itself is greedy:
# an identifier starts with a letter or ``_`` and continues until one of those
# structural delimiters.  ``=`` and ``@`` are stop characters so that ``a=b``
# lexes as NAME EQ NAME (required for no-space named arguments) and ``@arg-pos``
# lexes as AT NAME; the string quotes and ``+``/``*`` are not, so ``foo"bar``
# and ``a+b`` scan as single identifiers.

# The token each kind of hole opener emits.
_OPENER_TOKEN_TYPES: dict[lexical.HoleKind, str] = {
    lexical.HoleKind.EXPRESSION: INTERP_START,
    lexical.HoleKind.QUOTED_EXPRESSION: INTERP_START,
    lexical.HoleKind.ENVIRONMENT: ENV_HOLE,
    lexical.HoleKind.QUOTED_ENVIRONMENT: QUOTED_ENV_HOLE,
}
_EXPRESSION_KINDS = frozenset({lexical.HoleKind.EXPRESSION, lexical.HoleKind.QUOTED_EXPRESSION})

# Characters that end a verbatim run inside a `$` literal's payload: ``%`` may
# open a hole and ``\`` may escape one.  Everything between them is copied wholesale.
_PAYLOAD_RUN_STOP_RE = re.compile(rf"[\\{re.escape(INTERP_TRIGGER)}]")

# Raised when a `$` verbatim literal's payload is empty, whether immediately
# (nothing but spaces before the newline or end of input) or as an empty block.
_EMPTY_VERBATIM_ERROR = (
    "Empty verbatim literal; write its text after the '$' or as an indented block below it."
)


# Single-char operator table (must not overlap with maximal-munch multi-char ops).
# NOTE: "-" is intentionally absent — it is handled in the multi-char operator
# section of _scan_one_code_token so that "->" (THIN_ARROW) takes priority via
# maximal munch before falling back to MINUS.
_SINGLE_OPS: dict[str, str] = {
    "(": LPAR,
    ")": RPAR,
    "[": LSQB,
    "]": RSQB,
    "{": LBRACE,
    "}": RBRACE,
    ":": COLON,
    ",": COMMA,
    ".": DOT,
    "|": PIPE,
    ";": SEMICOLON,
    "+": PLUS,
    "*": STAR,
    "/": SLASH,
    "@": AT,
}

_RESERVED_OPERATOR_NAMES: dict[str, str] = {
    "=>": ARROW,
    "==": EQ_EQ,
    "=": EQ,
    "!=": NEQ,
    "<=": LE,
    "<": LT,
    ">=": GE,
    ">": GT,
    "->": THIN_ARROW,
    "-": MINUS,
    ":=": ASSIGN,
    "::": DCOLON,
    "?": PLACEHOLDER,
    **_SINGLE_OPS,
}
#: Spellings the scanner retypes from a maximal-munch operator run or punctuation.
RESERVED_OPERATOR_SPELLINGS: frozenset[str] = frozenset(_RESERVED_OPERATOR_NAMES)
#: The spelling of each operator and punctuation token type, for diagnostics.
OPERATOR_TOKEN_SPELLINGS: Mapping[str, str] = MappingProxyType(
    {token_type: spelling for spelling, token_type in _RESERVED_OPERATOR_NAMES.items()}
)


def tab_warning(line: int, col: int) -> Diagnostic:
    """Return the TAB advisory for the ``\\t`` at *line* and 1-based lexer column *col*."""
    return warning_diagnostic(
        TAB_INDENTATION,
        "TAB character outside string content; use spaces instead: a tab counts up to the next "
        f"multiple of {TAB_LEN} columns, whatever width an editor shows.",
        SourceSpan(line, col, line, col + 1, 0, 0),
    )


# ---------------------------------------------------------------------------
# Triple-quoted template segments (typed union)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _LitSeg:
    """A literal-text segment of a triple-quoted template.

    ``text`` is the raw (pre-dedent) literal text; ``start_pos``/``start_line``/
    ``start_col`` mark the first source character of the segment in the
    normalized text (used to position the synthesised ``STRING_FRAGMENT``).
    """

    text: str
    start_pos: int
    start_line: int
    start_col: int


@dataclass(frozen=True, slots=True)
class _InterpSeg:
    """An interpolation hole of a triple-quoted template.

    ``tokens`` are an expression hole's opener, body, and closer, or an
    environment hole's single token, all carrying their source positions.
    """

    tokens: list[Token]


# ---------------------------------------------------------------------------
# Scanner state
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _BlockLine:
    """One collected block-form line of a `$` verbatim literal, dedented source slice."""

    start_pos: int
    end_pos: int
    line: int
    column: int
    # Offset of the first character of the physical line.
    line_start_pos: int
    # Spaces standing in for the part of a TAB the dedent margin split in two;
    # empty for every line whose indentation ends on the margin.
    prefix: str = ""


class _Scanner:
    """Stateful scanner: processes ``source`` from left to right."""

    def __init__(self, source: str, *, recover: bool = False, raw_quotes: bool = False) -> None:
        # Raw quotes are the REPL's legacy completion policy, not AgL syntax.
        # Reuse delimiter recognition but retain raw newlines and escape pairs.
        self._raw_quotes = raw_quotes
        self._src = source if raw_quotes else normalize_newlines(source)
        self._recover = recover
        self.errors: list[LexError] = []
        self._pos = 0
        self._line = 1
        self._col = 1  # 1-based column
        # Offset of the first character of the current line (after newline normalization).
        self._line_start_pos = 0
        # TAB-character advisories accumulated during this single scan (one per
        # ``\t`` in code, indentation, a comment, or an interpolation hole —
        # literal string content is exempt).  The lexer is the sole producer of
        # these; there is no separate TAB scan pass.
        self._tab_warnings: list[Diagnostic] = []
        # ``(start, end)`` offsets of every ``#`` comment skipped during this
        # scan, in source order.  Comments carry no token, so this side channel
        # is the only record of where they were; the scanner is their sole
        # producer, which keeps ``#`` inside a string or a `$` literal out.
        self._comment_spans: list[tuple[int, int]] = []
        self._bracket_depth = 0
        self._pending_block_newline: Token | None = None
        # A `$` literal seen at nonzero bracket depth.  Held until the scan ends
        # because an unclosed bracket earlier in the file produces the same
        # depth without the payload being bracketed at all.
        self._deferred_bracket_error: LexError | None = None
        # Innermost incomplete literal's kind and delimiter position.
        self._incomplete_tail: tuple[str, int, int, int] | None = None

    @property
    def tab_warnings(self) -> list[Diagnostic]:
        return self._tab_warnings

    @property
    def comment_spans(self) -> list[tuple[int, int]]:
        return self._comment_spans

    def _skip_comment(self) -> None:
        """Consume the comment at the scan position and record its span.

        The scan position must be at the opening ``#``; on return it is at the
        line's newline (or end of input).  TAB advisories are recorded for the
        comment's own tabs, which are as discouraged as any other.
        """
        start = self._pos
        while not self._at_end() and self._peek() != "\n":
            self._advance()
        self._comment_spans.append((start, self._pos))

    def _record_tab(self, line: int, col: int) -> None:
        """Record a TAB advisory for a ``\\t`` on *line* at 1-based lexer column *col*.

        Indentation is measured, or stripped from a `$`-literal block, ahead of the
        scanner, so callers pass the column the tab starts at.
        """
        self._tab_warnings.append(tab_warning(line, col))

    # ------------------------------------------------------------------
    # Low-level helpers
    # ------------------------------------------------------------------

    def _peek(self, offset: int = 0) -> str:
        idx = self._pos + offset
        if idx < len(self._src):
            return self._src[idx]
        return ""

    def _at_end(self) -> bool:
        return self._pos >= len(self._src)

    def _advance(self, *, in_string: bool = False) -> str:
        ch = self._src[self._pos]
        # A TAB inside string-literal content is allowed; everywhere else (code,
        # indentation, comments, interpolation) a literal TAB is advised against.
        if ch == "\t" and not in_string:
            self._record_tab(self._line, self._col)
        self._pos += 1
        if ch == "\n":
            self._line += 1
            self._col = 1
            self._line_start_pos = self._pos
        else:
            self._col += 1
        return ch

    def _span_here(self) -> SourceSpan:
        return SourceSpan(
            start_line=self._line,
            start_col=self._col,
            end_line=self._line,
            end_col=self._col,
            start_offset=self._pos,
            end_offset=self._pos,
        )

    def _track_code_token(self, token: Token) -> None:
        if token.type in (LPAR, LSQB, LBRACE):
            self._bracket_depth += 1
        elif token.type in (RPAR, RSQB, RBRACE):
            self._bracket_depth -= 1

    def _make_token(
        self,
        typ: str,
        value: str,
        start_pos: int,
        start_line: int,
        start_col: int,
    ) -> Token:
        return Token(
            typ,
            value,
            start_pos=start_pos,
            line=start_line,
            column=start_col,
            end_line=self._line,
            end_column=self._col,
            end_pos=self._pos,
        )

    # ------------------------------------------------------------------
    # Indentation measurement
    # ------------------------------------------------------------------

    def _measure_indentation(self) -> int:
        """Return the leading indentation width of the current line.

        Advances past the leading whitespace and any full-line comments,
        but does NOT consume non-whitespace characters.  Returns the
        computed width of the *next real content line* (blank lines and
        comment-only lines are skipped).
        """
        while True:
            col = 0
            saved_pos = self._pos
            saved_line = self._line
            # TAB advisories recorded by THIS probe iteration; dropped if the
            # line turns out to be a whitespace-only EOF tail (restored below
            # and re-scanned in code mode, which records them once).
            saved_warn_count = len(self._tab_warnings)
            # Measure leading horizontal whitespace on this line
            while self._pos < len(self._src) and self._src[self._pos] in (" ", "\t"):
                ch = self._src[self._pos]
                if ch == "\t":
                    self._record_tab(self._line, col + 1)
                    col += TAB_LEN - (col % TAB_LEN)
                else:
                    col += 1
                self._pos += 1

            # What's at the current position after whitespace?
            if self._pos >= len(self._src):
                # EOF — no real line follows; restore position and drop the
                # probe's TAB advisories (they re-record on the code-mode rescan).
                self._pos = saved_pos
                self._line = saved_line
                del self._tab_warnings[saved_warn_count:]
                return 0

            ch = self._src[self._pos]
            if ch == "\n":
                # Blank line — skip it and try the next line
                self._pos += 1
                self._line += 1
                self._col = 1
                self._line_start_pos = self._pos
                continue
            if ch == "#":
                # Comment-only line — skip to end of line and try next
                self._skip_comment()
                if self._pos < len(self._src):
                    self._pos += 1
                    self._line += 1
                    self._col = 1
                    self._line_start_pos = self._pos
                continue
            # Real content line found; update column counter
            self._col = col + 1
            return col

    # ------------------------------------------------------------------
    # Escape decoding
    # ------------------------------------------------------------------

    def _decode_template_escape(self) -> str:
        """Decode the escape at the cursor (which sits at the backslash).

        Delegates the escape rule to :mod:`agnette.agl.value_syntax.lexical`, then
        replays `_advance` over the consumed characters so line/column
        tracking and TAB advisories apply. Raises :class:`LexError` for
        unknown or malformed escapes. Raw-quote compatibility consumes opaque pairs.
        """
        if self._raw_quotes:
            pair = self._advance(in_string=True)
            if not self._at_end():
                pair += self._advance(in_string=True)
            return pair
        backslash_offset = self._pos
        try:
            decoded, end_offset = lexical.decode_escape(self._src, backslash_offset)
        except ValueSyntaxError as exc:
            self._advance()  # backslash
            esc_line, esc_col = self._line, self._col
            newline_state: tuple[int, int, int, int] | None = None
            while self._pos < exc.end:
                if self._recover and self._peek() == "\n":
                    newline_state = self._pos, self._line, self._col, self._line_start_pos
                self._advance()
            span = SourceSpan(esc_line, esc_col, self._line, self._col, exc.start, self._pos)
            if newline_state is not None:
                # Keep the strict diagnostic, but leave the break for layout.
                # Restore measured columns, including tab-expanded indentation.
                self._pos, self._line, self._col, self._line_start_pos = newline_state
            escaped = self._src[backslash_offset + 1 : exc.end]
            hint = "" if escaped[:1] in ("", "u") else f" Write '\\\\{escaped}' for a backslash."
            raise LexError(f"{sentence(exc.message)}{hint}", span=span) from None
        while self._pos < end_offset:
            self._advance()
        return decoded

    # ------------------------------------------------------------------
    # Template sub-scanner
    # ------------------------------------------------------------------

    def _scan_template(
        self, start_pos: int, start_line: int, start_col: int, quote: str = '"'
    ) -> Iterator[Token]:
        """Scan a template (single- or triple-quoted) starting just after the opening quote.

        *quote* is either ``'"'`` or ``"'"``; it is the delimiter character already
        consumed by the caller.

        Yields:
            ``TEMPLATE_START``, zero or more (``STRING_FRAGMENT`` |
            ``INTERP_START`` … ``INTERP_END``), ``TEMPLATE_END``.
        """
        triple = self._peek() == quote and self._peek(1) == quote
        if triple:
            self._advance()
            self._advance()
        yield self._make_token(TEMPLATE_START, quote, start_pos, start_line, start_col)

        try:
            if triple:
                yield from self._scan_triple_template(start_line, start_col, quote)
            else:
                yield from self._scan_single_template(quote)
        except IncompleteInputError:
            if self._incomplete_tail is None:
                self._incomplete_tail = STRING_TAIL, start_pos, start_line, start_col
            raise

    def _scan_single_template(self, quote: str = '"') -> Iterator[Token]:
        """Scan the body of a single-line template delimited by *quote*, yielding tokens."""
        frag_start_pos = self._pos
        frag_start_line = self._line
        frag_start_col = self._col
        buf: list[str] = []

        while True:
            if self._at_end():
                span = self._span_here()
                raise LexError("Unterminated string literal.", span=span)
            ch = self._peek()
            if ch == quote:
                # End of template. Emit the literal fragment *before* consuming
                # the closing quote so its end_pos stops at the quote instead of
                # spanning it; an overlap would otherwise duplicate the quote in
                # span consumers such as the REPL syntax highlighter.
                yield self._make_token(
                    STRING_FRAGMENT,
                    "".join(buf),
                    frag_start_pos,
                    frag_start_line,
                    frag_start_col,
                )
                quote_pos, quote_line, quote_col = self._pos, self._line, self._col
                self._advance()
                yield self._make_token(TEMPLATE_END, quote, quote_pos, quote_line, quote_col)
                return
            if ch == "\n" and not self._raw_quotes:
                span = SourceSpan(
                    self._line, self._col, self._line, self._col, self._pos, self._pos
                )
                raise LexError(
                    "Unterminated single-line string literal; "
                    "text spanning lines must be triple-quoted."
                    f"{string_prefix_hint(self._src[self._line_start_pos : self._pos].split())}",
                    span=span,
                )
            if ch == "\\":
                buf.append(self._decode_template_escape())
            elif (interpolation := self._template_interpolation()) is not None:
                # The hole's first token settles the fragment boundary: an
                # expression hole has consumed its `%{` opener by the time it
                # yields one, so the fragment's diagnostic span covers the
                # opener; an environment hole consumes nothing before its
                # token, so the fragment ends in front of it.
                head = next(interpolation)
                yield self._make_token(
                    STRING_FRAGMENT,
                    "".join(buf),
                    frag_start_pos,
                    frag_start_line,
                    frag_start_col,
                )
                buf = []
                yield head
                yield from interpolation
                frag_start_pos = self._pos
                frag_start_line = self._line
                frag_start_col = self._col
            else:
                # Literal string content: a TAB here is allowed (not advised).
                self._advance(in_string=True)
                buf.append(ch)

    def _template_interpolation(self) -> Iterator[Token] | None:
        """Recognize a template hole in a quoted template, without advancing the cursor."""
        return None if self._raw_quotes else self._hole_at_cursor()

    def _hole_at_cursor(self) -> Iterator[Token] | None:
        """Scan the hole opened at the cursor, or return None when none opens there."""
        opener = lexical.hole_opener(self._src, self._pos)
        if opener is None:
            return None
        if opener.kind in _EXPRESSION_KINDS:
            return self._scan_interpolation(opener)
        return self._scan_environment_hole(opener)

    def _scan_interpolation(self, opener: lexical.HoleOpener) -> Iterator[Token]:
        """Emit an expression hole: its opener token, its code tokens, and its ``}``."""
        start_pos, start_line, start_col = self._pos, self._line, self._col
        for _ in range(opener.length):
            self._advance(in_string=True)
        yield self._make_token(
            _OPENER_TOKEN_TYPES[opener.kind], opener.value, start_pos, start_line, start_col
        )
        yield from self._scan_interp_code()

    def _scan_environment_hole(self, opener: lexical.HoleOpener) -> Iterator[Token]:
        """Emit one environment-hole token spanning a whole ``%${NAME}`` or ``%!${NAME}`` hole.

        The token carries the environment variable's name and the span of the
        spelling the author wrote; the parser builds the environment read from
        it.  It is yielded before its characters are consumed so that the
        literal fragment its caller flushes ends in front of the hole.
        """
        width = opener.length
        yield Token(
            _OPENER_TOKEN_TYPES[opener.kind],
            opener.value,
            start_pos=self._pos,
            line=self._line,
            column=self._col,
            end_line=self._line,
            end_column=self._col + width,
            end_pos=self._pos + width,
        )
        for _ in range(width):
            self._advance(in_string=True)

    def _scan_interp_code(self) -> Iterator[Token]:
        """Scan code tokens inside ``%{...}`` up to and including the closing ``}``.

        Tracks nested ``{...}`` so that a dict literal inside the interpolation
        does not prematurely close it.  Yields all code tokens then an
        ``INTERP_END`` token.
        """
        self._bracket_depth += 1
        try:
            yield from self._scan_interp_code_body()
        finally:
            self._bracket_depth -= 1

    def _scan_interp_code_body(self) -> Iterator[Token]:
        """Scan an interpolation body up to the ``}`` that closes it."""
        depth = 1
        while True:
            if self._at_end():
                span = self._span_here()
                raise LexError("Unterminated interpolation; expected '}'.", span=span)
            # Skip horizontal whitespace
            if self._peek() in (" ", "\t"):
                self._advance()
                continue
            # Newlines are not permitted inside an interpolation in AgL.
            if self._peek() == "\n":
                span = SourceSpan(
                    self._line, self._col, self._line, self._col, self._pos, self._pos
                )
                raise LexError(
                    "A newline is not allowed inside an interpolation; "
                    "close it with '}' on the line it opens.",
                    span=span,
                )
            if self._peek() == "{":
                depth += 1
                start_pos = self._pos
                start_line = self._line
                start_col = self._col
                self._advance()
                token = self._make_token(LBRACE, "{", start_pos, start_line, start_col)
                yield token
                self._track_code_token(token)
                continue
            if self._peek() == "}":
                depth -= 1
                if depth == 0:
                    # Closing interpolation
                    end_pos = self._pos
                    end_line = self._line
                    end_col = self._col
                    self._advance()
                    yield self._make_token(INTERP_END, "}", end_pos, end_line, end_col)
                    return
                start_pos = self._pos
                start_line = self._line
                start_col = self._col
                self._advance()
                token = self._make_token(RBRACE, "}", start_pos, start_line, start_col)
                yield token
                self._track_code_token(token)
                continue
            # Scan a code token
            for token in self._scan_one_code_token():
                yield token
                self._track_code_token(token)

    def _scan_triple_template(
        self, start_line: int, start_col: int, quote: str = '"'
    ) -> Iterator[Token]:
        """Scan the body of a triple-quoted template opened at *start_line*:*start_col*.

        Triple-quoted dedent rule:
        1. Collect decoded literal runs until the closing triple-quote, tracking
           interpolation holes as opaque segments.
        2. Measure indentation with holes as nonblank, then dedent the combined
           literal text and map its segment boundaries to the output.
        3. Emit tokens: STRING_FRAGMENT for each literal segment, with each hole's
           tokens (INTERP_START/inner/INTERP_END, or a single ENV_HOLE/QUOTED_ENV_HOLE)
           between them.

        Interpolation holes occupy their position in the text and are never
        dedented; only surrounding literal whitespace is stripped.

        Positions: the dedent transformation changes fragment *text*, but the
        synthesised tokens are positioned at their original source locations
        (the first source character of each literal segment, the opener of each
        interpolation, the closing triple-quote).  All positions therefore
        point INTO the template's true normalized-source range, never ``None``.
        """
        # Strictly alternating literal/interp segments (always lit-first and
        # lit-last), retaining literal starts and positioned hole tokens.
        segments: list[_LitSeg | _InterpSeg] = []
        current_lit: list[str] = []
        run_start = self._pos
        lit_start_pos = self._pos
        lit_start_line = self._line
        lit_start_col = self._col

        while True:
            if self._at_end():
                span = self._span_here()
                raise UnterminatedTripleQuotedStringError(
                    "Unterminated triple-quoted string literal "
                    f"(it opens at line {start_line}, column {start_col}).",
                    span=span,
                )
            ch = self._peek()
            if ch == quote and self._peek(1) == quote and self._peek(2) == quote:
                # End of triple-quoted string; record the closing-quote position.
                close_pos = self._pos
                close_line = self._line
                close_col = self._col
                current_lit.append(self._src[run_start:close_pos])
                self._advance()
                self._advance()
                self._advance()
                segments.append(
                    _LitSeg("".join(current_lit), lit_start_pos, lit_start_line, lit_start_col)
                )
                break
            if ch == "\\":
                current_lit.append(self._src[run_start : self._pos])
                current_lit.append(self._decode_template_escape())
                run_start = self._pos
            elif (interpolation := self._template_interpolation()) is not None:
                current_lit.append(self._src[run_start : self._pos])
                segments.append(
                    _LitSeg("".join(current_lit), lit_start_pos, lit_start_line, lit_start_col)
                )
                current_lit = []
                segments.append(_InterpSeg(list(interpolation)))
                lit_start_pos = self._pos
                lit_start_line = self._line
                lit_start_col = self._col
                run_start = self._pos
            else:
                # Literal string content: a TAB here is allowed (not advised).
                self._advance(in_string=True)

        # Build combined literal text (literals only — holes contribute zero
        # chars) and record where each literal segment boundary falls within it.
        # We use character-offset arithmetic so that no in-band marker is
        # needed and literal content containing any byte sequence is safe.
        lit_segs = [seg for seg in segments if isinstance(seg, _LitSeg)]
        interp_segs = [seg for seg in segments if isinstance(seg, _InterpSeg)]

        combined = "".join(seg.text for seg in lit_segs)
        # Boundaries: boundary[i] is the start offset of lit_segs[i] in combined.
        boundaries: list[int] = []
        offset = 0
        for seg in lit_segs:
            boundaries.append(offset)
            offset += len(seg.text)

        boundaries.append(offset)
        min_indent = _compute_min_indent(_template_lines(segments))
        dedented, mapped = _apply_triple_dedent(combined, min_indent, boundaries)

        # Emit STRING_FRAGMENT plus each hole's tokens per part.
        for part_idx, lit_seg in enumerate(lit_segs):
            lit_text = dedented[mapped[part_idx] : mapped[part_idx + 1]]
            yield Token(
                STRING_FRAGMENT,
                lit_text,
                start_pos=lit_seg.start_pos,
                line=lit_seg.start_line,
                column=lit_seg.start_col,
                end_line=lit_seg.start_line,
                end_column=lit_seg.start_col,
                end_pos=lit_seg.start_pos + len(lit_text),
            )
            if part_idx < len(interp_segs):
                interp_seg = interp_segs[part_idx]
                # Hole tokens retain their original source positions.
                yield from interp_seg.tokens

        yield Token(
            TEMPLATE_END,
            quote,
            start_pos=close_pos,
            line=close_line,
            column=close_col,
            end_line=close_line,
            end_column=close_col + 3,
            end_pos=close_pos + 3,
        )

    # ------------------------------------------------------------------
    # Verbatim-literal scanning
    #
    # A `$` verbatim text literal's inline-or-block payload: trims leading/
    # trailing horizontal whitespace, collects a same-line payload or an
    # indented block (dedented, blank lines handled identically), and scans
    # hole openers (``lexical.hole_opener``) with the ``\%`` escape before one.
    # An empty payload is a lex error.
    # ------------------------------------------------------------------

    def _indent_info(self, pos: int) -> tuple[int, int]:
        """Return the visual indentation width and character count at *pos*."""
        width = 0
        offset = 0
        while pos + offset < len(self._src) and self._src[pos + offset] in (" ", "\t"):
            if self._src[pos + offset] == "\t":
                width += TAB_LEN - (width % TAB_LEN)
            else:
                width += 1
            offset += 1
        return width, offset

    def _skip_to_line_end(self, line_end: int) -> None:
        """Consume the rest of a payload line already scanned for fragments.

        The span is newline-free, so the column advances by its length; this is
        the bulk form of stepping ``_advance(in_string=True)`` over each char.
        """
        self._col += line_end - self._pos
        self._pos = line_end

    def _payload_error(
        self,
        message: str,
        start_pos: int,
        line: int,
        col: int,
        *,
        error_cls: type[LexError] = LexError,
    ) -> LexError:
        """Build a verbatim-literal diagnostic anchored at a source location."""
        return error_cls(
            message,
            span=SourceSpan(line, col, line, col, start_pos, start_pos),
        )

    def _defer_bracketed_error(self, message: str, start_pos: int, line: int, col: int) -> None:
        """Record a `$`-literal bracket-depth diagnostic, keeping only the first.

        A `$` literal seen at nonzero bracket depth cannot fail immediately: an
        unclosed bracket earlier in the file raises the depth just the same,
        and that is the parser's error to report instead.  The error is held
        until :meth:`scan` decides which diagnosis applies.
        """
        if self._deferred_bracket_error is None:
            self._deferred_bracket_error = self._payload_error(message, start_pos, line, col)

    def _scan_block_lines(self, lines: list[_BlockLine]) -> Iterator[Token]:
        """Emit fragments and interpolation holes from dedented block line slices.

        Recognizes hole openers (``lexical.hole_opener``) and the ``\\%`` escape
        before one; every other backslash and ``${...}`` stay payload.
        """
        saved_state = (self._pos, self._line, self._col, self._line_start_pos)
        buf: list[str] = []
        frag_start: tuple[int, int, int] | None = None

        def start_fragment() -> None:
            nonlocal frag_start
            if frag_start is None:
                frag_start = (self._pos, self._line, self._col)

        def emit_fragment() -> Token | None:
            nonlocal frag_start
            if frag_start is None:
                return None
            token = self._make_token(STRING_FRAGMENT, "".join(buf), *frag_start)
            buf.clear()
            frag_start = None
            return token

        try:
            for line_index, raw_line in enumerate(lines):
                self._pos = raw_line.start_pos
                self._line = raw_line.line
                self._col = raw_line.column
                self._line_start_pos = raw_line.line_start_pos
                if raw_line.prefix:
                    start_fragment()
                    buf.append(raw_line.prefix)
                    self._col += len(raw_line.prefix)
                while self._pos < raw_line.end_pos:
                    if self._escapes_hole_opener(raw_line.end_pos):
                        # The escape writes the opener's `%` literally; the rest of the
                        # opener is then ordinary text.
                        start_fragment()
                        buf.append(INTERP_TRIGGER)
                        self._advance(in_string=True)
                        self._advance(in_string=True)
                    elif (interpolation := self._hole_at_cursor()) is not None:
                        fragment = emit_fragment()
                        if fragment is not None:
                            yield fragment
                        yield from interpolation
                    else:
                        # Copy the whole run up to the next character that could
                        # open a hole or escape it, rather than one char at a
                        # time.  A block line slice never contains a newline, so
                        # the column advances by the run length.
                        stop = _PAYLOAD_RUN_STOP_RE.search(
                            self._src, self._pos + 1, raw_line.end_pos
                        )
                        run_end = raw_line.end_pos if stop is None else stop.start()
                        start_fragment()
                        buf.append(self._src[self._pos : run_end])
                        self._col += run_end - self._pos
                        self._pos = run_end
                if line_index + 1 < len(lines):
                    start_fragment()
                    buf.append("\n")
            fragment = emit_fragment()
            if fragment is not None:
                yield fragment
        except (LexError, RecursionError) as error:
            if self._recover and (isinstance(error, RecursionError) or self._pos > saved_state[0]):
                # Recursion recovery needs the actual failing cursor and consumes
                # through EOF. Lexical recovery keeps only a later cursor, never
                # resuming CODE before a nested multiline hole's diagnostic.
                saved_state = self._pos, self._line, self._col, self._line_start_pos
            raise
        finally:
            self._pos, self._line, self._col, self._line_start_pos = saved_state

    def _escapes_hole_opener(self, line_end: int) -> bool:
        """Return True when the cursor's backslash escapes a hole opener within the line."""
        if self._peek() != "\\":
            return False
        opener = lexical.hole_opener(self._src, self._pos + 1)
        return opener is not None and self._pos + 1 + opener.length <= line_end

    def _dedented_block_line(
        self, line_start: int, line_end: int, line_no: int, line_col: int, margin: int
    ) -> _BlockLine:
        """Strip *margin* visual columns from a block line, keeping the remainder.

        A TAB whose expansion straddles the margin is consumed whole, so the
        columns it contributes past the margin come back as leading spaces. The content's
        column counts the margin's visual columns, as every column past indentation does.
        """
        consumed_width = 0
        strip_chars = 0
        while consumed_width < margin:
            ch = self._src[line_start + strip_chars]
            if ch == "\t":
                self._record_tab(line_no, consumed_width + 1)
                consumed_width += TAB_LEN - (consumed_width % TAB_LEN)
            else:
                consumed_width += 1
            strip_chars += 1
        content_start = line_start + strip_chars
        return _BlockLine(
            content_start,
            line_end,
            line_no,
            line_col + margin,
            line_start,
            prefix=" " * (consumed_width - margin),
        )

    def _block_newline_token(self, pos: int, line: int, col: int, indent: int) -> Token:
        """Build the layout ``_NEWLINE`` that follows a consumed `$`-literal block."""
        return Token(
            NEWLINE,
            str(indent),
            start_pos=pos,
            line=line,
            column=col,
            end_line=line,
            end_column=col + 1,
            end_pos=pos + 1,
        )

    def _scan_block(
        self,
        parent_indent: int,
        *,
        opener: tuple[int, int, int],
    ) -> Generator[Token, None, tuple[int, int, int]]:
        """Consume an indented block and emit its single `$`-literal payload.

        Returns the payload's end (offset, line, column), for the caller to
        position the closing token.  An empty block raises immediately,
        anchored at *opener* (the `$`).
        """
        self._advance()  # header newline
        margin: int | None = None
        lines: list[_BlockLine] = []
        pending_blank_lines: list[_BlockLine] = []
        last_newline: tuple[int, int, int] | None = None
        next_indent = 0
        payload_end: tuple[int, int, int] | None = None
        block_error: LexError | None = None

        while not self._at_end():
            line_start, line_no, line_col = self._pos, self._line, self._col
            line_end = self._src.find("\n", self._pos)
            if line_end == -1:
                line_end = len(self._src)
            indent, indent_chars = self._indent_info(line_start)
            blank = line_start + indent_chars == line_end
            end_col = line_col + indent + (line_end - line_start - indent_chars)

            if not blank and indent <= parent_indent:
                next_indent = self._measure_indentation()
                break
            if blank:
                # Held back until a later content line proves the line interior:
                # a blank run before the dedent separates the block from the
                # next item and is not part of the payload.
                pending_blank_lines.append(
                    _BlockLine(line_end, line_end, line_no, end_col, line_start)
                )
            else:
                if margin is None:
                    margin = indent
                elif indent < margin:
                    error = self._payload_error(
                        "Block line is under-indented; align it with the first block line.",
                        line_start + indent_chars,
                        line_no,
                        line_col + indent,
                    )
                    if not self._recover:
                        raise error
                    # The nearest CODE boundary is the block's dedent, not its
                    # next payload line. Collect through it before rejecting.
                    if block_error is None:
                        block_error = error
                    margin = indent
                lines.extend(pending_blank_lines)
                pending_blank_lines.clear()
                lines.append(
                    self._dedented_block_line(line_start, line_end, line_no, line_col, margin)
                )
                payload_end = (line_end, line_no, end_col)

            self._pos, self._col = line_end, end_col
            if self._at_end():
                last_newline = None
                break
            last_newline = (self._pos, self._line, self._col)
            self._advance(in_string=True)

        if payload_end is None:
            raise self._payload_error(_EMPTY_VERBATIM_ERROR, *opener)

        if block_error is not None:
            raise block_error
        yield from self._scan_block_lines(lines)
        if last_newline is not None:
            self._pending_block_newline = self._block_newline_token(*last_newline, next_indent)
        return payload_end

    def _scan_payload(
        self,
        *,
        opener: tuple[int, int, int],
    ) -> Iterator[Token]:
        """Scan a `$` verbatim literal's inline-or-block payload at the cursor.

        Skips leading horizontal whitespace, dispatches to the block form at
        end of line, and otherwise scans inline to end of line (trailing
        whitespace trimmed).  An empty payload — immediately (`$` at EOF or
        followed only by spaces) or as an empty block — raises a lex error
        anchored at *opener* (the `$`).  An immediately-empty payload raises
        :class:`~agnette.agl.lexer.errors.IncompleteInputError` rather than a
        plain :class:`LexError`, since more input (a payload) could still
        complete the construct.
        """
        while self._peek() in (" ", "\t"):
            self._advance()

        # Where the payload itself ends, which is where the closing token goes:
        # the scanner is by then past the block's terminating line break and the
        # next line's indentation, and past an inline payload's trailing spaces.
        payload_end_state: tuple[int, int, int]
        if self._at_end():
            raise self._payload_error(
                _EMPTY_VERBATIM_ERROR,
                *opener,
                error_cls=IncompleteInputError,
            )
        elif self._peek() == "\n":
            parent_indent, _ = self._indent_info(self._line_start_pos)
            payload_end_state = yield from self._scan_block(parent_indent, opener=opener)
        else:
            line_end = self._src.find("\n", self._pos)
            if line_end == -1:
                line_end = len(self._src)
            payload_end = line_end
            while payload_end > self._pos and self._src[payload_end - 1] in (" ", "\t"):
                payload_end -= 1
            payload_end_state = (payload_end, self._line, self._col + (payload_end - self._pos))
            block_line = _BlockLine(
                self._pos, payload_end, self._line, self._col, self._line_start_pos
            )
            yield from self._scan_block_lines([block_line])
            self._skip_to_line_end(line_end)

        end_pos, end_line, end_col = payload_end_state
        yield Token(
            VERBATIM_END,
            "",
            start_pos=end_pos,
            line=end_line,
            column=end_col,
            end_line=end_line,
            end_column=end_col,
            end_pos=end_pos,
        )
        if self._pending_block_newline is not None:
            yield self._pending_block_newline
            self._pending_block_newline = None

    def _scan_verbatim(self, start_pos: int, start_line: int, start_col: int) -> Iterator[Token]:
        """Scan a `$` verbatim text literal at token start.

        Emits ``VERBATIM_START``, the payload, and ``VERBATIM_END``.  Only hole
        openers (``lexical.hole_opener``) interpolate, and an empty literal is a
        lex error anchored at the `$` itself.  Inside brackets (including a
        hole) the error is deferred, so an unclosed bracket still yields the
        parser's diagnostic.
        """
        yield self._make_token(VERBATIM_START, "$", start_pos, start_line, start_col)
        if self._bracket_depth > 0:
            self._defer_bracketed_error(
                "'$' verbatim literals are not allowed inside brackets; use a quoted string.",
                start_pos,
                start_line,
                start_col,
            )
            return

        try:
            yield from self._scan_payload(opener=(start_pos, start_line, start_col))
        except IncompleteInputError:
            if self._incomplete_tail is None:
                self._incomplete_tail = VERBATIM_TAIL, start_pos, start_line, start_col
            raise

    # ------------------------------------------------------------------
    # Code token scanning
    # ------------------------------------------------------------------

    def _scan_one_code_token(self) -> Iterator[Token]:
        """Scan exactly one code-mode token from the current position."""
        start_pos = self._pos
        start_line = self._line
        start_col = self._col
        ch = self._advance()

        # Identifiers and keywords: start with a (Unicode) letter or ``_``,
        # then greedily consume every character that is not whitespace and not
        # an operator/punctuator delimiter (see ``IDENT_STOP``). This admits
        # arbitrary Unicode letters/digits as well as the symbol characters
        # ``-``, ``?``, ``!``, ``$``, so names like ``ask-prompt``, ``exec$`` or
        # ``do-it-now!`` scan as a single token.  Operator tokens (``->``, ``=>``,
        # ``!=``, ``<=``, ``>=``, field access ``.``, etc.) still lex as operators
        # when they appear as standalone reserved spellings.
        if is_identifier_start(ch):
            end = lexical.identifier_end(self._src, start_pos)
            while self._pos < end:
                self._advance()
            word = self._src[start_pos : self._pos]
            typ = word if word in KEYWORDS else NAME
            yield self._make_token(typ, word, start_pos, start_line, start_col)
            return

        # Numbers — ASCII digits only.  ``str.isdigit()`` admits non-ASCII
        # digit characters (e.g. fullwidth ``２`` or Arabic-Indic ``٠``); the
        # language defines numeric literals as ``[0-9]+`` / ``[0-9]+.[0-9]+``, so
        # the scan is restricted to the ASCII range.  Non-ASCII digits therefore
        # fall through to the ``Unexpected character`` path (or, when they follow
        # a letter, become part of a greedy identifier — see ``IDENT_STOP``).
        if lexical.is_ascii_digit(ch):
            is_decimal, end = lexical.scan_number(self._src, start_pos)
            while self._pos < end:
                self._advance()
            value = self._src[start_pos : self._pos]
            yield self._make_token(
                DECIMAL if is_decimal else INT, value, start_pos, start_line, start_col
            )
            return

        # Strings/templates
        if ch == '"':
            yield from self._scan_template(start_pos, start_line, start_col, quote='"')
            return
        if ch == "'":
            yield from self._scan_template(start_pos, start_line, start_col, quote="'")
            return

        if ch == "?" and lexical.is_ascii_digit(self._peek()):
            while not self._at_end() and lexical.is_ascii_digit(self._peek()):
                self._advance()
            yield self._make_token(
                PLACEHOLDER_NUM,
                self._src[start_pos : self._pos],
                start_pos,
                start_line,
                start_col,
            )
            return

        # A `$` at token start opens a verbatim text literal; an operator-name
        # run may still contain or end with `$` (`<$>`, `%$`), it just cannot
        # start with one.
        if ch == "$":
            yield from self._scan_verbatim(start_pos, start_line, start_col)
            return

        if is_operator_name_char(ch):
            while not self._at_end() and is_operator_name_char(self._peek()):
                self._advance()
            value = self._src[start_pos : self._pos]
            reserved_type = _RESERVED_OPERATOR_NAMES.get(value)
            if reserved_type is not None:
                yield self._make_token(reserved_type, value, start_pos, start_line, start_col)
            else:
                yield self._make_token(OP_NAME, value, start_pos, start_line, start_col)
            return

        # ":=" is destructive assignment and "::" introduces typed calls.
        if ch == ":" and self._peek() == "=":
            self._advance()
            yield self._make_token(ASSIGN, ":=", start_pos, start_line, start_col)
            return
        # "::" is DCOLON (type-argument introducer for typed calls, e.g.
        # ask::[Review](...)); bare ":" is COLON.  Maximal munch:
        # check the next character before falling back to the single-char op.
        if ch == ":" and self._peek() == ":":
            self._advance()
            yield self._make_token(DCOLON, "::", start_pos, start_line, start_col)
            return
        # "@!" opens an inner attribute; a lone "@" opens a prefix attribute.
        if ch == "@" and self._peek() == "!":
            self._advance()
            yield self._make_token(INNER_AT, "@!", start_pos, start_line, start_col)
            return
        # Single-char operators
        if ch in _SINGLE_OPS:
            yield self._make_token(_SINGLE_OPS[ch], ch, start_pos, start_line, start_col)
            return

        # Unknown character
        span = SourceSpan(start_line, start_col, self._line, self._col, start_pos, self._pos)
        repair = "; write an ordinary space or newline" if ch.isspace() else ""
        error = LexError(f"Unexpected character {character_name(ch)}{repair}.", span=span)
        if self._recover:
            self._record_recovery_error(error)
            yield self._make_token(ERROR, ch, start_pos, start_line, start_col)
            return
        raise error

    # ------------------------------------------------------------------
    # Main scanning loop (CODE mode)
    # ------------------------------------------------------------------

    def scan(self) -> Iterator[Token]:
        """Yield all tokens in CODE mode (the top-level entry point).

        Produces ``_NEWLINE`` tokens that carry the next real line's indentation
        width as their value.  The layout filter converts these into
        ``_INDENT``/``_DEDENT``/``_NEWLINE`` tokens.

        A `$` literal scanned at nonzero bracket depth is diagnosed here rather
        than where it was seen: only brackets that close somewhere really did
        enclose it, and an unclosed one belongs to the parser's diagnostic.

        Rejects a raw surrogate character anywhere in the source before
        scanning a single token: AgL source must be valid Unicode.
        """
        if self._recover:
            yield from self._scan_recover()
            return
        surrogate_at = surrogate_index(self._src)
        if surrogate_at is not None:
            while self._pos < surrogate_at:
                self._advance()
            start = self._pos, self._line, self._col
            self._advance()
            raise self._surrogate_error(start)
        try:
            yield from self._scan_code()
        except RecursionError:
            raise LexError(_RECURSION_MESSAGE, span=self._span_here()) from None
        except LexError:
            if self._deferred_bracket_error is not None:
                raise self._deferred_bracket_error from None
            raise
        if self._deferred_bracket_error is not None and self._bracket_depth == 0:
            raise self._deferred_bracket_error

    def _record_recovery_error(self, error: LexError) -> None:
        """Keep strict deferred-diagnostic precedence, without recording it twice."""
        deferred = self._deferred_bracket_error
        if deferred is not None and deferred not in self.errors:
            self.errors.append(deferred)
        self.errors.append(error)

    def _recover_code_token(self) -> Iterator[Token]:
        """Keep strict prefixes, then close abandoned delimiters for layout recovery."""
        start = self._pos, self._line, self._col
        bracket_depth = self._bracket_depth
        ch = self._peek()
        closers: list[str] = []
        try:
            for token in self._scan_one_code_token():
                if token.type in LAYOUT_DELIMITERS:
                    closers.append(LAYOUT_DELIMITERS[token.type])
                elif closers and token.type == closers[-1]:
                    closers.pop()
                yield token
                # Match the strict outer consumer before the nested scanner resumes.
                self._track_code_token(token)
        except RecursionError:
            self._record_recovery_error(LexError(_RECURSION_MESSAGE, span=self._span_here()))
            self._bracket_depth = bracket_depth
            # The unwound mode stack cannot establish a safe CODE boundary.
            # Keep the prefix and flag the remaining construct through EOF.
            while not self._at_end():
                self._advance(in_string=True)
            yield self._make_token(ERROR, self._src[start[0] : self._pos], *start)
        except IncompleteInputError as error:
            self._record_recovery_error(error)
            # The innermost literal owns the tail, even inside a buffered hole.
            kind, pos, line, col = cast(tuple[str, int, int, int], self._incomplete_tail)
            yield self._make_token(kind, self._src[pos : self._pos], pos, line, col)
        except LexError as error:
            self._record_recovery_error(error)
            self._bracket_depth = bracket_depth
            literal_end: Token | None = None
            if ch in {'"', "'"} or (ch == "$" and self._pos <= error.span.end_offset):
                # Abandon through the failing line, retaining any real closing
                # quote for recovery consumers. Zero-width closers below carry
                # layout only, not evidence that a literal was actually closed.
                delimiter = ch * 3 if self._src.startswith(ch * 3, start[0]) else ch
                while not self._at_end() and self._peek() != "\n":
                    if (
                        ch in {'"', "'"}
                        and literal_end is None
                        and self._src.startswith(delimiter, self._pos)
                    ):
                        closing = self._pos, self._line, self._col
                        for _ in delimiter:
                            self._advance(in_string=True)
                        literal_end = self._make_token(TEMPLATE_END, ch, *closing)
                    elif self._peek() == "\\":
                        self._advance(in_string=True)
                        if not self._at_end() and self._peek() != "\n":
                            self._advance(in_string=True)
                    else:
                        self._advance(in_string=True)
            yield self._make_token(ERROR, self._src[start[0] : self._pos], *start)
            if literal_end is not None:
                yield literal_end
                closers.remove(TEMPLATE_END)
        else:
            return
        # Zero-width closers unwind only the aborted construct's layout depth;
        # the surrounding CODE brackets retain their strict behavior.
        for kind in reversed(closers):
            yield self._make_token(kind, "", self._pos, self._line, self._col)
        if ch == "$" and self._line > start[1] and not self._at_end() and self._peek() != "\n":
            # Block collection already consumed the separating newline. Emit
            # its signal after closing holes so layout sees the next CODE item.
            yield self._make_token(NEWLINE, str(self._col - 1), self._pos, self._line, self._col)

    def _surrogate_error(self, start: tuple[int, int, int]) -> LexError:
        """Reject the surrogate just advanced over from *start* ``(pos, line, col)``."""
        pos, line, col = start
        return LexError(
            f"Invalid character in source: U+{ord(self._src[pos]):04X}.",
            span=SourceSpan(line, col, self._line, self._col, pos, self._pos),
        )

    def _scan_recover(self) -> Iterator[Token]:
        """Scan with Unicode preflight and deferred diagnostics kept recoverable."""
        original = self._src
        surrogate_tokens: list[Token] = []
        saved_state = self._pos, self._line, self._col, self._line_start_pos
        offsets = (
            []
            if surrogate_index(original) is None
            else [match.start() for match in SURROGATE.finditer(original)]
        )
        for offset in offsets:
            while self._pos < offset:
                self._advance(in_string=True)
            start = self._pos, self._line, self._col
            self._advance(in_string=True)
            token = self._make_token(ERROR, original[offset : offset + 1], *start)
            surrogate_tokens.append(token)
            self.errors.append(self._surrogate_error(start))
        self._pos, self._line, self._col, self._line_start_pos = saved_state
        # Surrogates become inert whitespace for scanning, including inside
        # comments/literals; their original spans are restored as errors below.
        if surrogate_tokens:
            self._src = SURROGATE.sub(" ", original)
        preflight_errors = list(self.errors)
        # Buffer tokens for surrogate/deferred flags, but replay diagnostics at
        # the token where strict scanning would fail. Layout's lookahead then
        # sees scan errors before its own diagnostic, exactly as in strict mode.
        events: dict[int, list[LexError]] = {}
        recorded = len(self.errors)
        tokens: list[Token] = []
        for token in self._scan_code():
            if token.type in {STRING_TAIL, VERBATIM_TAIL}:
                token = Token(
                    token.type,
                    original[token.start_pos : token.end_pos],
                    start_pos=token.start_pos,
                    line=token.line,
                    column=token.column,
                    end_line=token.end_line,
                    end_column=token.end_column,
                    end_pos=token.end_pos,
                )
            if recorded < len(self.errors):
                events[id(token)] = self.errors[recorded:]
                recorded = len(self.errors)
            tokens.append(token)
        deferred = self._deferred_bracket_error
        if deferred is not None and self._bracket_depth == 0 and deferred not in self.errors:
            self.errors.append(deferred)
        # Deferred bracket errors flag only the `$`: the strict scanner already
        # resumes CODE immediately after it, keeping later bracket tokens intact.
        flagged = {error.span.start_offset for error in self.errors if error is deferred}
        for token in tokens:
            if token.type == VERBATIM_START and token.start_pos in flagged:
                token.type = ERROR
        for bad in surrogate_tokens:
            bad_offset = token_span(bad).start_offset
            covered = False
            for token in tokens:
                span = token_span(token)
                if span.start_offset <= bad_offset < span.end_offset:
                    # Tails keep their literal identity; Unicode diagnostics
                    # already flag the invalid characters they contain.
                    if token.type not in {STRING_TAIL, VERBATIM_TAIL}:
                        token.type = ERROR
                    covered = True
            if not covered:
                insertion = next(
                    (
                        index
                        for index, token in enumerate(tokens)
                        if token_span(token).start_offset > bad_offset
                    ),
                    len(tokens),
                )
                tokens.insert(insertion, bad)
        completion_errors = self.errors[recorded:]
        self.errors[:] = preflight_errors
        self._src = original
        # Payload holes can rewind source positions; layout needs scanner order.
        for token in tokens:
            self.errors.extend(events.get(id(token), ()))
            yield token
        self.errors.extend(completion_errors)

    def _scan_code(self) -> Iterator[Token]:
        """Yield every CODE-mode token, leaving deferred diagnostics to ``scan``."""
        if not self._raw_quotes:
            # The first code line's indentation is measured, its columns tab-expanded, as
            # every later line's is.
            self._measure_indentation()
        while not self._at_end():
            ch = self._peek()

            # Completion historically ignores all syntax except quotes/comments.
            if self._raw_quotes and ch not in {'"', "'", "#"}:
                self._advance(in_string=True)
                continue

            # Horizontal whitespace — skip
            if ch in (" ", "\t"):
                self._advance()
                continue

            # Comments — skip to end of line
            if ch == "#":
                self._skip_comment()
                continue

            # Newline — emit _NEWLINE with next real line's indentation
            if ch == "\n":
                newline_offset = self._pos  # position of the '\n' itself
                newline_line = self._line
                newline_col = self._col
                self._advance()  # consume the newline
                # Measure indentation of next real line
                indent_width = self._measure_indentation()
                yield Token(
                    NEWLINE,
                    str(indent_width),
                    start_pos=newline_offset,
                    line=newline_line,
                    column=newline_col,
                    end_line=newline_line,
                    end_column=newline_col + 1,
                    end_pos=newline_offset + 1,
                )
                continue

            # All other tokens
            stream = self._recover_code_token() if self._recover else self._scan_one_code_token()
            for token in stream:
                yield token
                if not self._recover:
                    self._track_code_token(token)


# ---------------------------------------------------------------------------
# Triple-quoted dedent rule
# ---------------------------------------------------------------------------


def _template_lines(segments: list[_LitSeg | _InterpSeg]) -> Iterator[str]:
    """Yield indentation-probe lines, treating each hole as non-whitespace."""
    parts: list[str] = []
    for seg in segments:
        text = seg.text if isinstance(seg, _LitSeg) else "X"
        start = 0
        while (end := text.find("\n", start)) != -1:
            parts.append(text[start:end])
            yield "".join(parts)
            parts.clear()
            start = end + 1
        parts.append(text[start:])
    yield "".join(parts)


def _compute_min_indent(lines: Iterable[str]) -> int:
    """Return the minimum leading whitespace count of non-blank lines."""
    min_ind: int | None = None
    for line in lines:
        if not line.strip():
            continue  # blank lines don't contribute
        indent = len(line) - len(line.lstrip(" \t"))
        if min_ind is None or indent < min_ind:
            min_ind = indent
    return min_ind if min_ind is not None else 0


def _apply_triple_dedent(
    text: str, min_indent: int, boundaries: list[int]
) -> tuple[str, list[int]]:
    """Dedent literal text and map its ordered segment boundaries to output.

    Drop one leading newline, remove the hole-aware minimum indentation from
    each literal line, then drop one trailing newline. Holes have zero width
    here; the caller measures indentation separately with holes as nonblank.
    Removed positions map to the next retained character, including duplicate
    boundaries around adjacent holes. Only requested offsets are recorded.
    """
    parts: list[str] = []
    mapped: list[int] = []
    out = 0
    start = 1 if text.startswith("\n") else 0
    while True:
        newline = text.find("\n", start)
        line_end = len(text) if newline == -1 else newline
        kept_start = min(start + min_indent, line_end)
        kept_end = line_end if newline == -1 else line_end + 1
        while len(mapped) < len(boundaries) and boundaries[len(mapped)] <= kept_end:
            mapped.append(out + max(0, boundaries[len(mapped)] - kept_start))
        parts.append(text[kept_start:kept_end])
        out += kept_end - kept_start
        if newline == -1:
            break
        start = kept_end

    dedented = "".join(parts)
    if dedented.endswith("\n"):
        dedented = dedented[:-1]
        mapped = [min(offset, len(dedented)) for offset in mapped]
    return dedented, mapped


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


_RECURSION_MESSAGE = "Interpolations are nested too deeply."


def scan(source: str) -> Iterator[Token]:
    """Yield raw tokens from *source* (code mode, with ``_NEWLINE`` signals)."""
    return _Scanner(source).scan()


def lex_open_quote_start(source: str) -> int | None:
    """Recognize an open raw quote for legacy completion using recovery scanning.

    Quotes in `$` text still count; holes are literal, escape pairs are opaque,
    and comments apply only outside quotes. Offsets index the unnormalized input.
    This compatibility policy does not alter strict/recovery AgL tokenization.
    """
    opening: int | None = None
    for token in _Scanner(source, recover=True, raw_quotes=True).scan():
        if token.type == TEMPLATE_START:
            opening = token.start_pos
        elif token.type == TEMPLATE_END:
            span = token_span(token)
            if span.end_offset > span.start_offset:
                opening = None
    return opening


def lex_comment_spans(source: str) -> list[tuple[int, int]]:
    """Return the ``(start, end)`` offsets of every ``#`` comment in *source*.

    Drives the real lexer scan — the single source of truth for which ``#`` opens
    a comment and which is ordinary string or `$`-literal content — and returns
    the spans it skipped, in source order.  Offsets index the *normalized*
    source and are end-exclusive; the span runs from the ``#`` to the end of
    its line.

    Scanner recovery keeps collecting after malformed input; incomplete
    literals consume the remaining input as a tail.
    """
    scanner = _Scanner(source, recover=True)
    for _ in scanner.scan():
        pass
    return scanner.comment_spans
