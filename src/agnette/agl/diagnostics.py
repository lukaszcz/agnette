"""Diagnostic types for the AgL pipeline.

`Diagnostic` is the user-visible error record: a human-readable message and
an optional 1-based source location.  `AglError` is the base class for all fatal pipeline
errors raised *before* evaluation begins (lex, parse, scope, typecheck).
Match-compilation failures use the same pre-execution diagnostic channel.

This module is also where user-facing diagnostic text shared by more than one
pipeline pass lives, so the wording is written once (see
:func:`static_root_message`).

``SourceSpan`` is defined in ``agnette.agl.syntax.spans`` and re-exported here
for diagnostic callers.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, NamedTuple, Self, Sequence, TypeVar, overload

# Re-export the canonical source-span definitions.
from agnette.agl.syntax.spans import UNKNOWN_SOURCE as UNKNOWN_SOURCE
from agnette.agl.syntax.spans import SourceSpan as SourceSpan
from agnette.agl.warnings import StaticWarning
from agnette.core.path import display_path
from agnette.util.text import (
    close_names,
    counted,
    name_clause,
    one_of,
    quoted,
    sentence_case,
)


@dataclass(frozen=True, slots=True)
class RelatedDiagnostic:
    """A non-recursive source location that explains a primary diagnostic.

    Related diagnostics are always rendered as ``note:`` entries and cannot
    themselves have related locations. This keeps a diagnostic's provenance
    deterministic and bounded while still allowing a primary error to point at
    every relevant source constraint.
    """

    message: str
    line: int
    column: int | None = None
    end_line: int | None = None
    end_column: int | None = None
    source_label: str | None = None


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A single pre-execution diagnostic.

    ``line`` and ``column`` are 1-based.  ``end_line``/``end_column`` are
    optional end-exclusive positions when the diagnostic has a range.  A
    diagnostic about something no source declares has no ``line`` (and no
    ``column``): it is reported without a location.
    ``message`` is a human-readable description.
    ``severity`` is ``"error"`` (the default) or ``"warning"``: warnings are
    reported to the user but, unlike errors, do not cause the run to fail (see
    ``RunResult.ok`` and the exit-code contract).
    ``warning_name`` is the catalog name of the static warning this diagnostic
    reports (see :mod:`agnette.agl.warnings` and :func:`warning_diagnostic`),
    kept when a denied warning is an error; formatting appends it as `` [NAME]``.
    Every static warning is built by :func:`warning_diagnostic`, so it is named.
    ``source_label`` is the display label of the source file this diagnostic
    originated from (e.g. a canonical file path, ``"<agl>"``, ``"<repl>"``).
    When set, it takes precedence over the ambient ``source_name`` argument
    passed to :func:`format_diagnostic_location` / :func:`format_diagnostic`.
    Populated automatically by :func:`diagnostic_from_span` from
    ``span.source.label``.
    """

    message: str
    line: int | None = None
    column: int | None = None
    end_line: int | None = None
    end_column: int | None = None
    severity: Literal["error", "warning"] = "error"
    source_label: str | None = None
    related: tuple[RelatedDiagnostic, ...] = ()
    warning_name: str | None = None


def _source_label_from_span(span: SourceSpan) -> str | None:
    """Return the display label encoded in *span*, if it has one."""
    return span.source.label if span.source is not UNKNOWN_SOURCE else None


def related_diagnostic_from_span(message: str, span: SourceSpan) -> RelatedDiagnostic:
    """Build a source-aware related note from a semantic message/span pair."""
    return RelatedDiagnostic(
        message=message,
        line=span.start_line,
        column=span.start_col,
        end_line=span.end_line,
        end_column=span.end_col,
        source_label=_source_label_from_span(span),
    )


_D = TypeVar("_D", bound=Diagnostic)


@overload
def diagnostic_from_span(message: str, span: SourceSpan | None) -> Diagnostic: ...


@overload
def diagnostic_from_span(
    message: str, span: SourceSpan | None, diagnostic_type: type[_D]
) -> _D: ...


def diagnostic_from_span(
    message: str, span: SourceSpan | None, diagnostic_type: type[Diagnostic] = Diagnostic
) -> Diagnostic:
    """Build an error diagnostic (of *diagnostic_type*) pinned to a source span.

    A ``None`` *span* yields a diagnostic with no location.

    When ``span.source`` is a real (non-default) ``SourceId``, the diagnostic's
    ``source_label`` is populated from ``span.source.label`` so that multi-file
    diagnostics identify their origin file.  When the span carries the default
    ``UNKNOWN_SOURCE``, ``source_label`` is left as ``None`` so that callers
    can supply a ``source_name`` argument to the formatting functions.
    """
    if span is None:
        return diagnostic_type(message=message)
    return diagnostic_type(
        message=message,
        line=span.start_line,
        column=span.start_col,
        end_line=span.end_line,
        end_column=span.end_col,
        source_label=_source_label_from_span(span),
    )


def warning_diagnostic(warning: StaticWarning, message: str, span: SourceSpan) -> Diagnostic:
    """Build the *warning* diagnostic pinned to *span*.

    The only way to build a warning, so every one carries its catalog name.
    """
    return replace(
        diagnostic_from_span(message, span), severity="warning", warning_name=warning.name
    )


def _format_diagnostic_location(
    *,
    line: int,
    column: int | None,
    end_line: int | None,
    end_column: int | None,
    source_label: str | None,
    source_name: str | None,
) -> str:
    """Format fields shared by primary diagnostics and related notes.

    A source label supplied by a span takes precedence over the ambient
    ``source_name``; the latter is used for source-less diagnostics.
    """
    effective_source: str | None = source_label if source_label is not None else source_name
    prefix = f"{display_path(Path(effective_source))}:" if effective_source is not None else ""
    if column is None:
        return f"{prefix}{line}"
    if end_line is None or end_column is None:
        return f"{prefix}{line}:{column}"
    if end_line == line and end_column > column + 1:
        return f"{prefix}{line}:{column}-{end_column - 1}"
    if end_line != line:
        return f"{prefix}{line}:{column}-{end_line}:{end_column}"
    return f"{prefix}{line}:{column}"


def format_diagnostic_location(
    diagnostic: Diagnostic | RelatedDiagnostic, *, source_name: str | None = "<agl>"
) -> str:
    """Return a compiler-style source location for a diagnostic or related note.

    A diagnostic without a ``line`` has no location: the result is empty.
    """
    if diagnostic.line is None:
        return ""
    return _format_diagnostic_location(
        line=diagnostic.line,
        column=diagnostic.column,
        end_line=diagnostic.end_line,
        end_column=diagnostic.end_column,
        source_label=diagnostic.source_label,
        source_name=source_name,
    )


def configured_diagnostics(
    diagnostics: Iterable[Diagnostic], usage_diagnostics: Iterable[Diagnostic]
) -> list[Diagnostic]:
    """Return the *diagnostics* that are not among *usage_diagnostics*."""
    usage = tuple(usage_diagnostics)
    return [diag for diag in diagnostics if diag not in usage]


def format_diagnostic(diagnostic: Diagnostic, *, source_name: str | None = "<agl>") -> str:
    """Return a user-visible primary diagnostic followed by its related notes."""
    suffix = "" if diagnostic.warning_name is None else f" [{diagnostic.warning_name}]"
    location = format_diagnostic_location(diagnostic, source_name=source_name)
    head = f"{location}: " if location else ""
    primary = f"{head}{diagnostic.severity}: {diagnostic.message}{suffix}"
    notes = (
        f"  {format_diagnostic_location(note, source_name=source_name)}: note: {note.message}"
        for note in diagnostic.related
    )
    return "\n".join((primary, *notes))


def static_root_message(
    message: str,
    *,
    advice: str = "",
    subject: str,
    file_backed: bool,
    declares_program_entry: bool,
) -> str:
    """Return a static-module-root rejection, explained where that helps.

    Inline source that declares its own ``program def`` is an ordinary module
    rather than a wrapped command, which is the one situation the extra
    sentence explains; a file module and inline source with no entry of its own
    get the bare rule and the *advice*, if any. *subject* names what the offending root item is (for
    example ``"statements"`` or ``"bindings"``) so the sentence reads correctly
    at every rejection site.
    """
    if file_backed or not declares_program_entry:
        return f"{message} {advice}" if advice else message
    return (
        f"{message} Inline source that declares a 'program def' is an ordinary "
        f"module: move {subject} into the program body."
    )


def wrong_type_argument_count(subject: str, expected: int, given: int) -> str:
    """The clause rejecting *given* type arguments to *subject*, which takes *expected*."""
    return f"{subject} takes {counted(expected, 'type argument')}, got {given}"


def sentence(fragment: str) -> str:
    """Return a message *fragment* as a diagnostic sentence: capitalized, with a period."""
    return f"{sentence_case(fragment)}."


def name_hint(name: str, known: Iterable[str], label: str) -> str:
    """Return the sentence, led by a space, telling what to write for the unknown *name*.

    Empty when nothing is *known*; see :func:`~agnette.util.text.name_clause`.
    """
    clause = sentence_case(name_clause(name, known, label))
    return f" {clause}{'' if clause.endswith('?') else '.'}" if clause else ""


def close_name_hint(
    name: str, known: Iterable[str], accept: Callable[[str], bool] | None = None
) -> str:
    """Return the sentence, led by a space, offering the *known* names spelled like *name*.

    Empty when none is; for a *known* too many to list, such as every name of a scope. See
    :func:`~agnette.util.text.close_names` for *accept*.
    """
    return name_hint(name, close_names(name, known, accept), "")


#: At most this many spellings of what an unresolved name may mean are offered.
OFFERED_SPELLINGS = 4


def spelled_hint(spellings: Sequence[str]) -> str:
    """Return the sentence, led by a space, giving the *spellings* that work for a name."""
    return f" It is reachable as {one_of(map(quoted, spellings[:OFFERED_SPELLINGS]))}."


#: The start of a word written as a prefixed string literal is, as in ``f"..."``.
_PREFIXED_STRING = re.compile(r"""(?:\w*\()*(?:f|r|b|fr|rf|br|rb)["']""", re.IGNORECASE)


def string_prefix_hint(words: Iterable[str]) -> str:
    """Return the hint for *words* one of which begins as a prefixed string does, or nothing.

    Such a prefix is part of a name in AgL: ``f"x"`` is one name, and ``f"x y"`` are two.
    """
    if not any(map(_PREFIXED_STRING.match, words)):
        return ""
    return " A string literal takes no prefix, and interpolates with '%{x}'."


def dollar_spacing_hint(name: str) -> str | None:
    """Return a spacing hint for *name* if it looks like a mistyped verbatim literal.

    A ``$`` inside an identifier is an ordinary character, not the verbatim
    literal opener: ``exec$ date`` lexes as one NAME, not ``exec`` applied to
    a ``$ date`` template. For a *name* ending in ``$`` with a nonempty stem,
    returns a clause suggesting the spaced form; ``None`` when *name* does not
    end in ``$`` or has no stem (a bare ``$`` is never a NAME — it always
    opens a verbatim literal at the token-start position). Also fires for a
    legitimately named ``x$`` binding; the hint is harmless there.
    """
    if not name.endswith("$") or len(name) < 2:
        return None
    stem = name[:-1]
    return f" Write '{stem} $ …' with a space before the verbatim literal."


def piping_hint() -> str:
    """Return a hint suggesting piping for a `$` literal chained as a further argument.

    Application by juxtaposition (``f x``) takes exactly one argument; a
    further juxtaposed argument is rejected the same way whether it is a name
    (``f x y``) or a `$` literal (``f x $ y``). The hint suggests piping the
    literal in instead, e.g. ``print <| exec $ date``.
    """
    return (
        " Only a single argument may follow a function without parentheses: "
        "pipe the '$' literal instead, e.g. 'print <| exec $ date'."
    )


class AglError(Exception):
    """Base class for all fatal AgL pipeline errors.

    ``related`` carries semantic ``(message, SourceSpan)`` pairs until the
    error is converted into a source-aware :class:`Diagnostic`. ``advise``, when
    set, returns what to write instead, as a sentence led by a space, or nothing.
    It may read every name of the program, so it is asked only once nothing
    catches the error to try another reading (:meth:`advised`).
    """

    advise: Callable[[], str] | None = None

    def __init__(
        self,
        message: str,
        *,
        span: SourceSpan | None = None,
        related: Sequence[tuple[str, SourceSpan]] = (),
    ) -> None:
        super().__init__(message)
        self.span = span
        self.related = tuple(related)

    def advised(self) -> Self:
        """This error, its message completed with the advice."""
        if self.advise is not None:
            self.args = (f"{self}{self.advise()}",)
            self.advise = None
        return self

    def to_diagnostic(self) -> Diagnostic:
        related = tuple(
            related_diagnostic_from_span(message, span) for message, span in self.related
        )
        return replace(diagnostic_from_span(str(self), self.span), related=related)

    def diagnostics(self) -> tuple[Diagnostic, ...]:
        """Every diagnostic this error reports; consumers render this, not one diagnostic."""
        return (self.to_diagnostic(),)


class AglSyntaxError(AglError):
    """A syntax error: raised by the parser, and by operator grouping and fixity.

    Carries a :class:`~agnette.agl.syntax.spans.SourceSpan` pinpointing the
    offending location in the source (never ``None``, unlike the base
    ``AglError``).
    """

    span: SourceSpan

    def __init__(self, message: str, *, span: SourceSpan) -> None:
        super().__init__(message, span=span)


class AglTypeError(AglError):
    """A fatal static type error.

    Raised by the type checker on the first type violation.  Carries an
    optional ``SourceSpan`` for source location.
    """


def type_name_not_a_value(
    name: str, span: SourceSpan, *, is_trait: bool = False, instead: str = "it has no constructor"
) -> AglTypeError:
    """Return the diagnostic for a type name that denotes no constructor value.

    Raised wherever a type name is found in a value position -- by scope when
    no value of that name is visible, by typecheck when a constructor
    position names a type without one -- so the reader is told the same
    thing wherever the name was written and whatever declared it. *instead*
    is the clause saying what to write, when more is known than that nothing
    constructs the type.
    """
    if is_trait:
        return AglTypeError(f"'{name}' is a trait, not a value.", span=span)
    return AglTypeError(f"'{name}' is a type name, not a value; {instead}.", span=span)


class CycleAlias(NamedTuple):
    """One alias of a cycle: its declaration order, declared path and declaration span."""

    order: tuple[int, ...]
    spelling: str
    span: SourceSpan


def _declaration_order(alias: CycleAlias) -> tuple[int, ...]:
    return alias.order


def alias_cycle_error[E: AglError](error: type[E], cycle: Iterable[CycleAlias]) -> E:
    """Return the *error* for an alias cycle, reported at its alias declared first.

    Each alias of a cycle denotes no type: scope decides a cycle of nominal
    targets, typecheck one through a structural target.
    """
    _order, spelling, span = min(cycle, key=_declaration_order)
    return error(
        f"Type alias '{spelling}' is part of a cycle: its target leads back to it; "
        "declare a recursive type as a 'record' or an 'enum'.",
        span=span,
    )


def unknown_type(name: str, span: SourceSpan | None) -> AglTypeError:
    """Return the diagnostic for a bare type name selecting nothing and naming no built-in type.

    Raised by scope, where the name is written.
    """
    return AglTypeError(f"Unknown type '{name}'.", span=span)


def not_a_type(spelling: str, span: SourceSpan | None) -> AglTypeError:
    """Return the diagnostic for a qualified type spelling selecting only a value."""
    return AglTypeError(f"'{spelling}' does not name a type.", span=span)


class HiddenMemberError(AglTypeError):
    """An owner spelling that names a member no route at its site currently reaches.

    The ``hiding`` of an import, a ``use`` or a re-export removes it --
    directly, or through an alias whose target it removes. Scope raises it
    wherever owner selection fails: values, patterns, ``is`` tests, method
    receivers, and type annotations alike.
    """

    def __init__(self, owner: str, member: str, *, span: SourceSpan | None) -> None:
        spelled = f"{owner}::{member}" if owner else member
        super().__init__(
            f"'{spelled}' is hidden by the 'hiding' list of an import, 'use' or export; "
            "remove the entry naming it, or the scope or type it is in, from that list.",
            span=span,
        )


class ReferencedMemberError(AglTypeError):
    """An enum owner spelling that selects a member the enum only references.

    Only an enum's inline members are in its scope; a referenced member keeps
    its own declaration path, so ``Owner::member`` or a module qualifier
    (``mylib::member``) names nothing. Scope is the one place that decides
    this, identically wherever an owner is spelled: values, patterns, ``is``
    tests, method receivers, and type annotations alike. ``member`` is the
    referenced member's name.
    """

    def __init__(self, owner: str, member: str, *, span: SourceSpan | None) -> None:
        super().__init__(
            f"'{member}' is a referenced member of enum '{owner}', not one of its inline "
            f"members; spell it at its own declaration path or by its bare name.",
            span=span,
        )
        self.member = member
