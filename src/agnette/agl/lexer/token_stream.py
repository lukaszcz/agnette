"""Materialized token streams for tests and tooling: strict and recovering."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from lark.lexer import Token

from agnette.agl.lexer.errors import LexError
from agnette.agl.lexer.layout import layout
from agnette.agl.lexer.lexer import apply_module_passes
from agnette.agl.lexer.scanner import _Scanner, scan


def tokenize(source: str) -> Iterator[Token]:
    """Tokenize *source* and yield :class:`lark.lexer.Token` objects.

    This is the public convenience entry point for tests and tooling; the
    Lark parser uses :class:`AglLexer` directly.
    """
    return iter(apply_module_passes(list(layout(scan(source))), source))


def tokenize_recover(source: str) -> tuple[list[Token], list[LexError]]:
    """Return tokens and diagnostics without rejecting malformed or incomplete input.

    Strict-accepted sources retain exactly the strict token stream order, values,
    and positions. Spans index normalized source; skipped trivia, trimmed literal
    margins, and synthetic layout positions are not a literal source partition.
    Consumers sort spans, clip overlaps, and fill unclaimed slices separately.
    Layout and clinging-slash diagnostics flag spans without replacing tokens.
    ``STRING_TAIL`` / ``VERBATIM_TAIL`` identify incomplete literals from their
    opening delimiter to EOF, including tails with Unicode errors. Recursion
    exhaustion flags the abandoned construct through EOF without dropping earlier
    diagnostics. Abandoned constructs receive zero-width closers
    so subsequent CODE lines retain their layout. Diagnostics follow strict encounter order
    (Unicode preflight, scanner/layout with lookahead, then module passes).
    """
    result = _tokenize_recover(source)
    return result.tokens, result.errors


@dataclass(frozen=True, slots=True)
class _RecoveryResult:
    tokens: list[Token]
    errors: list[LexError]
    comments: list[tuple[int, int]]


def _tokenize_recover(source: str) -> _RecoveryResult:
    """Materialize tokens, diagnostics and skipped comments in one recovery pass."""
    scanner = _Scanner(source, recover=True)
    tokens = apply_module_passes(
        list(layout(scanner.scan(), errors=scanner.errors)), source, errors=scanner.errors
    )
    return _RecoveryResult(tokens, scanner.errors, scanner.comment_spans)
