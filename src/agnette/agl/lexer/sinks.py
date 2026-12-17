"""Ambient sinks the lexer deposits its advisories into.

Free of Lark, so a compilation served from cache installs the collectors without
loading the parser stack.
"""

from __future__ import annotations

import contextvars
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import TypeVar

from agnette.agl.diagnostics import Diagnostic
from agnette.agl.syntax.advisories import SpacedQualifier
from agnette.util.scoping import ScopedVar

_T = TypeVar("_T")


@contextmanager
def ambient_list_sink(var: contextvars.ContextVar[list[_T] | None]) -> Iterator[list[_T]]:
    """Bind *var* to a fresh empty list for the ``with`` block and yield it.

    Shared install/teardown for every ambient sink below: a ``ContextVar``
    holding a list that a single materialized lexer pass deposits into,
    keeping nested/reentrant parses isolated.
    """
    sink: list[_T] = []
    with ScopedVar(var, sink):
        yield sink


# Ambient sink for TAB advisories produced during a Lark-driven parse.  The
# lexer scans the source exactly once (no separate TAB pass); when a sink is
# active, ``AglLexer.lex`` deposits the scan's TAB advisories into it so the
# caller (e.g. ``PipelineDriver.prepare``) can surface them alongside parse
# diagnostics.
TAB_WARNING_SINK: contextvars.ContextVar[list[Diagnostic] | None] = contextvars.ContextVar(
    "agl_tab_warning_sink", default=None
)


@contextmanager
def tab_warning_collector() -> Iterator[list[Diagnostic]]:
    """Collect TAB advisories produced by parses within the ``with`` block.

    Yields a list that ``AglLexer.lex`` appends to as it scans.  The list is
    populated even when the parse fails (the scan runs to completion before the
    grammar is consulted), so callers get every TAB advisory on every path.
    """
    with ambient_list_sink(TAB_WARNING_SINK) as sink:
        yield sink


@contextmanager
def tab_warning_labels(source_label: str | None) -> Iterator[None]:
    """Label the TAB advisories produced within the block as coming from *source_label*.

    The scanner sees text, not its origin; the parse that knows the source
    stamps its advisories so each one names its own module.  Applied even when
    the block raises.
    """
    sink = TAB_WARNING_SINK.get()
    start = 0 if sink is None else len(sink)
    try:
        yield
    finally:
        if sink is not None and source_label is not None:
            sink[start:] = [replace(w, source_label=source_label) for w in sink[start:]]


# Ambient sink for spaced-qualifier advisories, mirroring the TAB sink above.
# ``_merge_modqual`` deposits into it as it walks the token stream, so the
# advisories are complete whether or not the grammar later accepts the program.
SPACED_QUALIFIER_SINK: contextvars.ContextVar[list[SpacedQualifier] | None] = (
    contextvars.ContextVar("agl_spaced_qualifier_sink", default=None)
)


@contextmanager
def spaced_qualifier_collector() -> Iterator[list[SpacedQualifier]]:
    """Collect spaced-qualifier advisories produced by lexing within the ``with`` block.

    Yields a list that the module-qualifier merge pass appends to.  Callers keep
    the result alongside the parsed module so later passes can explain a
    reference that whitespace turned into an unrelated expression.
    """
    with ambient_list_sink(SPACED_QUALIFIER_SINK) as sink:
        yield sink


def deposit(var: contextvars.ContextVar[list[_T] | None], items: Iterable[_T]) -> None:
    """Append *items* to the ambient sink *var*, if one is active."""
    sink = var.get()
    if sink is not None:
        sink.extend(items)
