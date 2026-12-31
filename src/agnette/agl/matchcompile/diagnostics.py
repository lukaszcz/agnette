"""Structured diagnostics reconstructed from compiled pattern-decision DAGs."""

from __future__ import annotations

import decimal
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeAlias, cast

from agnette.agl.diagnostics import AglError
from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.type_table import DeclKey
from agnette.agl.semantics.types import Type
from agnette.agl.syntax.spans import SourceSpan
from agnette.agl.value_syntax.lexical import quote_text

from .model import LiteralConstructor, LiteralKind


@dataclass(frozen=True, slots=True)
class WildcardWitness:
    """An unconstrained child of a structural missing pattern."""


@dataclass(frozen=True, slots=True)
class BoolWitness:
    """A concrete missing boolean value."""

    value: bool


@dataclass(frozen=True, slots=True)
class LiteralWitness:
    """A concrete scalar literal required by a failure path."""

    kind: LiteralKind
    value: decimal.Decimal | str | None


@dataclass(frozen=True, slots=True)
class WitnessField:
    """One declaration-order field of an enum witness."""

    name: str
    witness: MatchWitness


ConstructorSpeller: TypeAlias = Callable[[DeclKey, int], str | None]
"""Spells a constructor, by its declaration, as written in the ``case`` with the given node id.

``None`` when no spelling there selects it."""

ConstructorSpellers: TypeAlias = Callable[[ModuleId], ConstructorSpeller]
"""A module's :data:`ConstructorSpeller`."""


@dataclass(frozen=True, slots=True)
class ConstructorWitness:
    """A concrete enum member or record constructor with structural child witnesses."""

    constructor: DeclKey
    case_node_id: int
    fields: tuple[WitnessField, ...]


@dataclass(frozen=True, slots=True)
class OpenComplementWitness:
    """The remainder of an open domain after excluding observed literals."""

    subject_type: Type
    excluded: tuple[LiteralConstructor, ...]


MatchWitness: TypeAlias = (
    WildcardWitness | BoolWitness | LiteralWitness | ConstructorWitness | OpenComplementWitness
)


@dataclass(frozen=True, slots=True)
class NonExhaustiveIssue:
    """One source case has a reachable failure path.

    *witness* is a value it leaves unmatched; *further* are the other constructors
    of the scrutinee's type no arm mentions.
    """

    site_node_id: int
    span: SourceSpan
    witness: MatchWitness
    module_id: ModuleId
    further: tuple[MatchWitness, ...] = ()


@dataclass(frozen=True, slots=True)
class RedundantArmIssue:
    """One source arm action is unreachable in the compiled decision DAG."""

    site_node_id: int
    action_id: int
    span: SourceSpan


MatchIssue: TypeAlias = NonExhaustiveIssue | RedundantArmIssue


class NonExhaustiveMatchError(AglError):
    """Static error for a :class:`NonExhaustiveIssue`: one case has a reachable failure path."""


class RedundantArmError(AglError):
    """Static error for a :class:`RedundantArmIssue`: one arm is unreachable."""


def _render_literal(kind: LiteralKind, value: decimal.Decimal | str | None) -> str:
    if kind is LiteralKind.TEXT:
        return quote_text(cast(str, value))
    if kind is LiteralKind.NULL:
        return "null"
    return format(cast(decimal.Decimal, value), "f")


def _open_complement(witness: OpenComplementWitness, path: tuple[str, ...]) -> str:
    """Say which values the ``_`` at field *path* stands for: an open domain's remainder."""
    subject = f"'{'.'.join(path)}' is " if path else ""
    domain = f"{subject}any '{witness.subject_type!r}' value"
    if not witness.excluded:
        return domain
    excluded = ", ".join(
        _render_literal(constructor.kind, constructor.value) for constructor in witness.excluded
    )
    return f"{domain} other than {excluded}"


def _render(
    witness: MatchWitness, speller: ConstructorSpeller, path: tuple[str, ...], notes: list[str]
) -> str:
    """Render *witness*, at field *path*, as a pattern; note each open remainder in *notes*."""
    if isinstance(witness, WildcardWitness):
        return "_"
    if isinstance(witness, BoolWitness):
        return "true" if witness.value else "false"
    if isinstance(witness, LiteralWitness):
        return _render_literal(witness.kind, witness.value)
    if isinstance(witness, OpenComplementWitness):
        notes.append(_open_complement(witness, path))
        return "_"
    constructor_name = speller(witness.constructor, witness.case_node_id)
    if constructor_name is None:
        return "_"
    if not witness.fields:
        return constructor_name
    fields = ", ".join(
        f"{field.name} = {_render(field.witness, speller, (*path, field.name), notes)}"
        for field in witness.fields
    )
    return f"{constructor_name}({fields})"


def render_witness(witness: MatchWitness, speller: ConstructorSpeller) -> str:
    """Render *witness* as a pattern an arm can be written with, constructors by *speller*.

    The remainder of an open domain is ``_``: no other pattern matches it.
    """
    return _render(witness, speller, (), [])


def open_remainders(witness: MatchWitness, speller: ConstructorSpeller) -> tuple[str, ...]:
    """Say what each ``_`` of :func:`render_witness` standing for an open remainder matches."""
    notes: list[str] = []
    _render(witness, speller, (), notes)
    return tuple(notes)


def match_issue_error(issue: MatchIssue, spellers: ConstructorSpellers) -> AglError:
    """Build the one real static error a compiled match issue is reported as.

    *spellers* spell the constructors of a missing pattern in the module of its ``case``.

    The sole synthesis of a match issue's user-facing message and span, so
    every consumer (a raised failure, or a rendered ``Diagnostic`` via
    :func:`~agnette.agl.matchcompile.stage.diagnostic_from_match_issue`) derives
    from this.
    """
    if isinstance(issue, NonExhaustiveIssue):
        speller = spellers(issue.module_id)
        missing = [render_witness(item, speller) for item in (issue.witness, *issue.further)]
        remainders = "; ".join(open_remainders(issue.witness, speller))
        note = f" ({remainders})" if remainders else ""
        several = len(missing) > 1
        own = "" if missing == ["_"] else f"a branch for {'each' if several else 'it'}, or "
        message = (
            f"Non-exhaustive case; missing pattern{'s' if several else ''}: "
            f"{', '.join(missing)}{note}. Add {own}a final '| _ => ...'."
        )
        return NonExhaustiveMatchError(message, span=issue.span)
    message = (
        "Redundant case arm; its pattern matches no value that the arms above it leave. "
        "Remove it, or move it up if it is more specific than one of them."
    )
    return RedundantArmError(message, span=issue.span)


def issue_sort_key(issue: MatchIssue) -> tuple[str, int, int, int, int, int, int]:
    """Return the deterministic cross-source ordering key used by the stage adapter."""
    if isinstance(issue, NonExhaustiveIssue):
        kind_order = 0
        action_id = -1
    else:
        kind_order = 1
        action_id = issue.action_id
    span = issue.span
    return (
        span.source.label,
        span.start_offset,
        span.end_offset,
        span.start_line,
        span.start_col,
        kind_order,
        action_id,
    )


__all__ = [
    "BoolWitness",
    "ConstructorSpeller",
    "ConstructorSpellers",
    "ConstructorWitness",
    "LiteralWitness",
    "MatchIssue",
    "MatchWitness",
    "NonExhaustiveIssue",
    "NonExhaustiveMatchError",
    "OpenComplementWitness",
    "RedundantArmIssue",
    "RedundantArmError",
    "WildcardWitness",
    "WitnessField",
    "issue_sort_key",
    "match_issue_error",
    "open_remainders",
    "render_witness",
]
