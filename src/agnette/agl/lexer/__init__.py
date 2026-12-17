"""AgL custom lexer package.

Exports load lazily, so a compilation served from cache can install the advisory
collectors (Lark-free :mod:`~agnette.agl.lexer.sinks`) without loading Lark.

Public API
----------
- :class:`LexError` — span-aware lexical error raised by the scanner /
  layout filter.
- :class:`IncompleteInputError` — a :class:`LexError` subtype raised only when
  more input could complete the construct; :class:`UnterminatedTripleQuotedStringError`
  narrows it to an unclosed triple-quoted string.
- :func:`tokenize` — strict token iterator for tests and tooling.
- :func:`tokenize_recover` — tokens plus diagnostics from every lexer stage;
  rejected scanner spans carry recovery-only error or incomplete-tail tokens.
- :data:`RESERVED_OPERATOR_SPELLINGS` — operator spellings with their own token types.
- :func:`lex_comment_spans` — offsets of the ``#`` comments the scan skipped
  for standalone consumers (comments carry no token).
- :func:`lex_open_quote_start` — recovery scanner recognition under the REPL's
  legacy raw-quote completion policy; not AgL string semantics.
- :func:`spaced_qualifier_collector` — collects lexical advisories for
  qualifier runs broken by whitespace before ``::``.
- :func:`lex_source` / :func:`lex_replay` — lex a text once (:class:`LexedSource`) and let
  every reading of exactly that text, under any grammar start rule, reuse the pass.
- :func:`token_collector` — the lexer's single materialized token pass, for a
  diagnostic that must read tokens beyond the offending one without re-lexing.
"""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agnette.agl.lexer.errors import (
        IncompleteInputError,
        LexError,
        UnterminatedTripleQuotedStringError,
    )
    from agnette.agl.lexer.lexer import (
        LexedSource,
        lex_replay,
        lex_source,
        lexed_slices,
        lexed_source,
        replayed_parse,
        token_collector,
        unclosed_scope_path,
    )
    from agnette.agl.lexer.scanner import (
        RESERVED_OPERATOR_SPELLINGS,
        lex_comment_spans,
        lex_open_quote_start,
        scan,
    )
    from agnette.agl.lexer.sinks import (
        spaced_qualifier_collector,
        tab_warning_collector,
        tab_warning_labels,
    )
    from agnette.agl.lexer.token_stream import (
        tokenize,
        tokenize_recover,
    )

__all__ = [
    "IncompleteInputError",
    "LexError",
    "LexedSource",
    "RESERVED_OPERATOR_SPELLINGS",
    "UnterminatedTripleQuotedStringError",
    "lex_comment_spans",
    "lex_open_quote_start",
    "lex_replay",
    "lex_source",
    "lexed_slices",
    "lexed_source",
    "replayed_parse",
    "scan",
    "spaced_qualifier_collector",
    "tab_warning_collector",
    "tab_warning_labels",
    "token_collector",
    "tokenize",
    "tokenize_recover",
    "unclosed_scope_path",
]

# name -> defining module.
_LAZY_EXPORTS: dict[str, str] = {
    "IncompleteInputError": "agnette.agl.lexer.errors",
    "LexError": "agnette.agl.lexer.errors",
    "LexedSource": "agnette.agl.lexer.lexer",
    "RESERVED_OPERATOR_SPELLINGS": "agnette.agl.lexer.scanner",
    "UnterminatedTripleQuotedStringError": "agnette.agl.lexer.errors",
    "lex_comment_spans": "agnette.agl.lexer.scanner",
    "lex_open_quote_start": "agnette.agl.lexer.scanner",
    "lex_replay": "agnette.agl.lexer.lexer",
    "lex_source": "agnette.agl.lexer.lexer",
    "lexed_slices": "agnette.agl.lexer.lexer",
    "lexed_source": "agnette.agl.lexer.lexer",
    "replayed_parse": "agnette.agl.lexer.lexer",
    "scan": "agnette.agl.lexer.scanner",
    "spaced_qualifier_collector": "agnette.agl.lexer.sinks",
    "tab_warning_collector": "agnette.agl.lexer.sinks",
    "tab_warning_labels": "agnette.agl.lexer.sinks",
    "token_collector": "agnette.agl.lexer.lexer",
    "tokenize": "agnette.agl.lexer.token_stream",
    "tokenize_recover": "agnette.agl.lexer.token_stream",
    "unclosed_scope_path": "agnette.agl.lexer.lexer",
}


def __getattr__(name: str) -> object:
    """Load one export only when a caller requests it."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value: object = getattr(import_module(module_path), name)
    return value
