"""INDENT / DEDENT filter for the AgL lexer.

Consumes the raw token stream from :mod:`agnette.agl.lexer.scanner` and injects
synthetic ``_INDENT`` and ``_DEDENT`` tokens according to the AgL indentation
rules.

Key rules
---------
- The indent stack starts at ``[0]``. The *base* is the indentation of the line holding the
  source's first token; every line's indentation is read relative to it, so a source indented
  uniformly by its base has the block structure of the source without it (tab stops are still
  measured from the line start, and the content lines of a triple-quoted string with margin 0
  keep the base). A line indented less than the base is a misaligned dedent that snaps to
  level 0, unless its indentation is unmeasured (inside brackets, after a trailing operator).
- Inside brackets/parens/braces (``paren_level > 0``) ``_NEWLINE`` tokens are
  suppressed (implicit line continuation).
- On a ``_NEWLINE`` token: compare the carried indentation width against the
  stack top.  Deeper → emit ``_INDENT``.  Same → emit ``_NEWLINE`` as-is.
  Shallower → emit one or more ``_DEDENT`` s and verify alignment.
- Continuation rule: when the first significant token on the next line cannot
  begin a construct — ``|``, ``else``, ``catch``, ``finally``, ``until``,
  ``done``, ``->``, ``=>``, or ``=`` — the ``_NEWLINE`` is suppressed and only the ``_DEDENT`` s
  needed to pop the stack to levels strictly greater than that token's column
  are emitted.  These lines never push an indent.  This is what lets branch
  markers and loop terminators align with the construct that owns them, and
  what lets a signature's return type or a body's ``=`` wrap onto its own
  line.
- Operator continuation: a line break is suppressed outright when it would
  separate an operator from its operand — when the line ends with an operator
  still awaiting one (its indentation is then unmeasured, as inside brackets),
  or when a *more indented* line opens with one whose left operand the line
  before closed.  A trailing ``:=`` is the one operator that also opens an
  indented suite, so a more indented line after it opens the assignment's block
  rather than continuing the line.  The indentation requirement on the second
  form is what keeps a block's own item — ``-x``, ``.map(f)`` — a statement of
  its own; a prefix word (``not ready``) takes no left operand, so it opens an
  item at any indentation.  A path item -- a module header, or a region's
  ``scope`` or ``end`` line, as :mod:`agnette.agl.lexer.path_items` decides
  from the item's tokens -- ends in a path segment awaiting no operand, so the
  first form never applies to it, nor the second to a region line, so a region's
  block may open with ``-x``; a module header owns no block and takes it.
  A suite's first line is no continuation either: the ``]`` of a loop
  bound closes no operand, and after a ``def`` signature without its ``=`` only
  the suite can open.  Operator position is decided by
  :mod:`agnette.agl.lexer.operators` from the neighbours soft-keyword promotion
  later reads -- the promoted type of the token before, none where an item
  starts -- so the two passes cannot disagree.
- At EOF: unwind remaining indent levels with ``_DEDENT`` s.
- Template tokens never produce ``_NEWLINE`` s (the scanner does not emit them
  inside templates).
- Misaligned-dedent diagnostics are positioned at the **first real token** on the
  offending line (i.e. the lookahead ``sig`` token), not at the ``_NEWLINE`` that
  precedes it.  This ensures the reported source line matches the line the user
  actually misindented.
- Synthetic ``done`` injection: when a multi-line loop body is popped without
  an explicit ``until``/``done`` terminator, a synthetic DONE token is emitted
  immediately after the ``_DEDENT``.  This lets the grammar always require a
  terminator while still allowing the omitted-terminator form for multi-line
  loops.  The DONE is *not* injected when the dedent is triggered by an
  ``until``/``done`` token aligned with the enclosing indent level (the
  enclosing level is recorded at the ``_INDENT`` push, not at the ``do`` column,
  so mid-line ``do`` keywords are handled correctly).
"""

from __future__ import annotations

from itertools import chain
from typing import Iterator, cast

from lark.lexer import Token

from agnette.agl.keywords import (
    KW_CATCH,
    KW_DEF,
    KW_DO,
    KW_DONE,
    KW_ELSE,
    KW_FINALLY,
    KW_UNTIL,
)
from agnette.agl.lexer.errors import LexError
from agnette.agl.lexer.operators import (
    continues_operand,
    opens_suite,
    promoted_type,
    stands_as_operator,
)
from agnette.agl.lexer.path_items import PATH_ITEM_WORDS, OpenRegions
from agnette.agl.lexer.positions import token_span
from agnette.agl.lexer.tokens import (
    ARROW,
    DEDENT,
    END,
    EQ,
    ERROR,
    INDENT,
    LAYOUT_DELIMITERS,
    LSQB,
    NAME,
    NEWLINE,
    PIPE,
    RSQB,
    SCOPE,
    SEMICOLON,
    THIN_ARROW,
)

# Tokens that increase paren depth (newlines suppressed inside these)
_OPEN_BRACKETS = frozenset(LAYOUT_DELIMITERS)
# Tokens that decrease paren depth
_CLOSE_BRACKETS = frozenset(LAYOUT_DELIMITERS.values())
# Tokens that no construct can begin with: a line opening with one of these
# continues the line before it instead of starting a new item.
_CONTINUATION = {
    PIPE,
    KW_ELSE,
    KW_CATCH,
    KW_FINALLY,
    KW_UNTIL,
    KW_DONE,
    THIN_ARROW,
    ARROW,
    EQ,
}


def _closing_position(last: Token) -> Token:
    """A zero-width token at the end of *last*, the position a closing layout token takes."""
    return Token(
        "",
        "",
        start_pos=last.end_pos,
        line=last.end_line,
        column=last.end_column,
        end_line=last.end_line,
        end_column=last.end_column,
        end_pos=last.end_pos,
    )


def _synthetic(typ: str, value: str, ref: Token) -> Token:
    """Create a synthetic layout token borrowing position from *ref*.

    Position rule: a synthetic ``_INDENT`` borrows the position of the ``_NEWLINE`` that
    introduces its line (the scanner positions it at the ``\\n`` character itself), and a
    closing token (``_DEDENT``, a loop's synthetic ``done``) that of :func:`_closing_position`,
    so a construct ends at its last real token whatever follows it on the line.
    """
    return Token(
        typ,
        value,
        start_pos=ref.start_pos,
        line=ref.line,
        column=ref.column,
        end_line=ref.end_line,
        end_column=ref.end_column,
        end_pos=ref.end_pos,
    )


def layout(tokens: Iterator[Token], *, errors: list[LexError] | None = None) -> Iterator[Token]:
    """Inject ``_INDENT``/``_DEDENT`` tokens into *tokens*.

    Parameters
    ----------
    tokens:
        Raw token stream from the scanner (contains ``_NEWLINE`` tokens with
        indentation widths as values).
    errors:
        Optional recovery sink: misaligned dedents snap to the nearest enclosing
        level and flag the content span without replacing its token.

    Yields
    ------
    Token
        The augmented token stream with layout tokens injected.
    """
    stream = iter(tokens)
    # The base is the column of the first token on the first code line. Recovery may flag an
    # invalid character in a comment ahead of it, on a line of its own.
    head: list[Token] = []
    for token in stream:
        head.append(token)
        if token.type != ERROR:
            break
    stream = chain(head, stream)
    line_head = next((t for t in head if t.line == head[-1].line), None)
    base = 0 if line_head is None else token_span(line_head).start_col - 1
    indent_stack: list[int] = [0]
    # Parallel stack aligned with indent_stack: each entry is either the
    # enclosing indent level (indent_stack top before the _INDENT push) when a
    # loop body was opened at that indent level, or None if this level is not a
    # loop body.  Seeded with [None] to match indent_stack's initial [0].
    loop_body_enclosing: list[int | None] = [None]
    paren_level = 0

    # One-token lookahead buffer for the branch/compound continuation rule.
    buffered: list[Token] = []

    # Pending loop body flag: set True when a KW_DO token is seen, carried
    # across the bound bracket (if any), cleared on the first non-bound-bracket
    # token on the same line (inline body) or on the _INDENT that opens the body.
    _pending_loop_body: bool = False
    # When we see `do[`, track the paren_level AT which the bound `[` was
    # opened (after incrementing paren_level for that bracket).  Reset to -1
    # when the matching `]` is seen.  Keeps _pending_loop_body alive inside the
    # bound expression so we can still tag the subsequent _INDENT.
    # Note: the `do[` bracket arrives as plain LSQB in the layout pass;
    # DO_LSQB is generated later by _remap_adjacent_brackets, so layout must
    # detect the bound bracket itself using `_pending_loop_body`.
    _do_bound_paren_level: int = -1

    def _next() -> Token | None:
        if buffered:
            return buffered.pop(0)
        try:
            return next(stream)
        except StopIteration:
            return None

    def _peek_pair() -> tuple[Token | None, Token | None]:
        """Peek at the next two tokens without consuming either."""
        first = _next()
        second = _next() if first is not None else None
        for token in (second, first):
            if token is not None:
                buffered.insert(0, token)
        return first, second

    def _relative(width: int, line_token: Token | None) -> int:
        """Return *width*, the line indentation of *line_token*, relative to the base.

        A code line below the base is a misaligned dedent, flagged on *line_token* and read at
        level 0; the end of the source, with no line after it, is level 0.
        """
        if width >= base or line_token is None:
            return max(width - base, 0)
        error = LexError(
            f"Misaligned dedent: indentation {width} is less than the first line's, {base}.",
            span=token_span(line_token),
        )
        if errors is None:
            raise error
        errors.append(error)
        return 0

    def _pop_level(triggering_tok: Token | None) -> Iterator[Token]:
        """Pop one indent level, emit _DEDENT, and inject synthetic DONE if needed.

        Parameters
        ----------
        triggering_tok:
            The first significant token that caused the pop (peeked but not consumed),
            or None at EOF.  Used to determine whether this pop is caused by an
            explicit until/done aligned with the do.
        """
        enclosing_col = loop_body_enclosing.pop()
        indent_stack.pop()
        closing = _closing_position(cast(Token, last_real))
        yield _synthetic(DEDENT, "", closing)
        if enclosing_col is not None:
            # This is a loop-body level.  Inject a synthetic DONE unless
            # the triggering token is an explicit until/done whose column
            # equals the enclosing indent level (which means it's the
            # explicit terminator).
            is_explicit_terminator = (
                triggering_tok is not None
                and triggering_tok.type in (KW_UNTIL, KW_DONE)
                and token_span(triggering_tok).start_col - 1 - base == enclosing_col
            )
            if not is_explicit_terminator:
                yield _synthetic(KW_DONE, KW_DONE, closing)

    # Anchor of every closing `_DEDENT`/`done`.
    last_real: Token | None = None
    # Promoted type of the token before `last_real` in its item, None when
    # `last_real` opens it: the left neighbour promotion gives `last_real`.
    left_type: str | None = None
    # First token of the current item, kept across every suppressed newline and
    # cleared when a line break is emitted or a `;` ends the item.
    item_start: Token | None = None
    # The tokens so far of an item opening with a word that may spell a path,
    # else None; the regions such items open, read as promotion reads them.
    path_item: list[Token] | None = None
    regions = OpenRegions()
    # Whether the item is a `def` signature still awaiting its `=` or suite.
    in_signature = False
    # Whether `last_real` is the `]` of a loop bound, which closes no operand.
    bound_closed = False

    def _last_type(following: Token | None) -> str:
        """The promoted type `last_real` shows *following*; a loop bound's `]` shows its `do`."""
        if bound_closed:
            return KW_DO
        return promoted_type(cast(Token, last_real), left_type, following)

    def _path_item_type() -> str | None:
        """The type promotion gives the first token of the item ending here."""
        if path_item is None:
            return None
        return regions.item_type(path_item, len(indent_stack))

    def _end_item(item_type: str | None) -> None:
        """End the current item, of *item_type*, before any layout token for its boundary."""
        nonlocal path_item
        regions.close_item(item_type, len(indent_stack))
        path_item = None

    def _advance(token: Token, *, closes_bound: bool = False) -> None:
        """Record *token* as the last real token of its item."""
        nonlocal last_real, left_type, item_start, path_item, in_signature, bound_closed
        if token.type == SEMICOLON:
            _end_item(_path_item_type())
        elif item_start is None:
            path_item = [token] if token.type == NAME and str(token) in PATH_ITEM_WORDS else None
        elif path_item is not None:
            path_item.append(token)
        if item_start is None:
            item_start, left_type, in_signature = token, None, False
        else:
            left_type = _last_type(token)
        if token.type == KW_DEF:
            in_signature = True
        elif token.type == EQ and paren_level == 0:
            in_signature = False
        last_real, bound_closed = token, closes_bound
        if token.type == SEMICOLON:
            item_start = None

    while True:
        tok = _next()
        if tok is None:
            break

        # Track bracket/template depth
        if tok.type in _OPEN_BRACKETS:
            paren_level += 1
            _advance(tok)
            if _pending_loop_body and _do_bound_paren_level == -1:
                # First open bracket on the `do` line (before any body token).
                if tok.type == LSQB:
                    # This [ is the bound bracket of the loop — keep _pending_loop_body
                    # and remember the paren_level at which the bound opened.
                    _do_bound_paren_level = paren_level
                else:
                    # Any other open bracket (LPAR, LBRACE, …) means the body
                    # starts inline.
                    _pending_loop_body = False
            yield tok
            continue

        if tok.type in _CLOSE_BRACKETS:
            closes_bound = _do_bound_paren_level == paren_level and tok.type == RSQB
            if paren_level > 0:
                if closes_bound:
                    # Closing the loop-bound bracket.  The bound is done;
                    # the next significant token determines inline vs suite.
                    _do_bound_paren_level = -1
                paren_level -= 1
            _advance(tok, closes_bound=closes_bound)
            yield tok
            continue

        if tok.type != NEWLINE:
            # Track: if we see a non-layout token on the same line as a `do`
            # (after the bound bracket, if any) that is NOT the DO_LSQB itself,
            # the body is inline → clear _pending_loop_body.
            if tok.type == KW_DO:
                # New `do` token: flag that a loop body may follow as a suite.
                _pending_loop_body = True
                _do_bound_paren_level = -1
            elif _pending_loop_body and _do_bound_paren_level == -1:
                # A significant token appeared on the `do` line after the bound
                # (or without a bound) → body is inline, clear pending.
                _pending_loop_body = False
            _advance(tok)
            yield tok
            continue

        # --- _NEWLINE token ---

        # Suppressed inside brackets/templates
        if paren_level > 0:
            continue

        # A newline while _pending_loop_body is set means the loop has a multi-line
        # (suite) body — _do_bound_paren_level is already -1 here because
        # paren_level == 0 (bound is closed) or there was no bound.
        # The _INDENT will push the new level tagged with do_col.
        indent_width = int(str(tok))

        # Peek at the next two tokens: the first for the continuation rules, the
        # second for the operator-position test the leading one applies to it.
        sig, after_sig = _peek_pair()

        # A path item's last segment awaits no operand, whatever it is spelled.
        item_type = _path_item_type()
        in_header = item_type is not None
        current_level = indent_stack[-1]

        # Dangling-operator rule: the line ended with an operator still awaiting
        # its operand, so it is unfinished.  Suppress the _NEWLINE and let the
        # next line continue it at any indentation, exactly as brackets do.  An
        # operator that also opens a suite yields to a more indented line, which
        # opens the block instead.
        if (
            not in_header
            and last_real is not None
            and not (indent_width - base > current_level and opens_suite(last_real))
            and stands_as_operator(last_real, left_type, sig)
        ):
            continue

        if sig is not None and sig.type in _CONTINUATION:
            # Continuation rule: suppress the _NEWLINE and emit only the DEDENTs
            # needed to pop the stack to levels strictly greater than the
            # token's column.  These lines never push an indent.
            kw_col = _relative(token_span(sig).start_col - 1, sig)

            if len(indent_stack) > 1 and indent_stack[-1] > kw_col:
                # The dedent ends the item for promotion.
                _end_item(item_type)
            while len(indent_stack) > 1 and indent_stack[-1] > kw_col:
                yield from _pop_level(sig)

            # Suppress the _NEWLINE — the token continues the current construct.
            # Clear any _pending_loop_body: the `do` body must have been inline
            # (we already cleared it on the first significant token after `do`).
            _pending_loop_body = False
            continue

        indent_width = _relative(indent_width, sig)

        if indent_width > current_level:
            # Leading-operator rule: a more indented line opening with an
            # operator on the operand the line before closed continues that
            # line instead of opening a block.  Requiring the indentation is
            # what keeps a block's own item — `-x`, `.map(f)` — a statement of
            # its own.  After a signature or a region line only its block can open.
            if (
                item_type not in (SCOPE, END)
                and not in_signature
                and sig is not None
                and continues_operand(sig, _last_type(sig), after_sig)
            ):
                continue
            _end_item(item_type)
            # Indent: push new level, emit _INDENT.
            # Tag this level with the enclosing indent level if a loop body is being opened.
            indent_stack.append(indent_width)
            tag = current_level if _pending_loop_body else None
            loop_body_enclosing.append(tag)
            _pending_loop_body = False
            item_start = None
            yield _synthetic(INDENT, "", tok)
        elif indent_width == current_level:
            # Same level: emit _NEWLINE as-is
            _end_item(item_type)
            _pending_loop_body = False
            item_start = None
            yield tok
        else:
            # Dedent: pop levels and emit _DEDENT for each
            _end_item(item_type)
            deeper = current_level
            while len(indent_stack) > 1 and indent_stack[-1] > indent_width:
                deeper = indent_stack[-1]
                yield from _pop_level(sig)

            if indent_stack[-1] != indent_width:
                # Misaligned dedent — the new indentation is not on the stack.
                # Use the lookahead token (``sig``) to position the diagnostic
                # on the *offending* line rather than the preceding ``_NEWLINE``
                # (which sits on the line before the misaligned content).
                error = LexError(
                    f"Misaligned dedent: indentation {indent_width} matches no enclosing "
                    f"block; the nearest are {indent_stack[-1]} and {deeper}.",
                    span=token_span(sig if sig is not None else tok),
                )
                if errors is None:
                    raise error
                # Popping already snapped to the nearest enclosing level. Keep
                # the content token; the diagnostic flags its misaligned span.
                errors.append(error)
            # Emit _NEWLINE at the restored level
            _pending_loop_body = False
            item_start = None
            yield tok

    # EOF: unwind remaining indent levels with _DEDENT tokens anchored at the
    # last real token, which any pushed indent follows.
    while len(indent_stack) > 1:
        yield from _pop_level(None)
