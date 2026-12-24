"""Derived completion candidates: those of a type without a ``Complete`` instance.

Read from the checked type alone, so that offering them runs no program code.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import (
    BoolType,
    EnumType,
    Type,
    is_standard_option_enum,
    is_standard_optional_enum,
)

__all__ = [
    "DerivedCompletion",
    "derived_candidates",
    "derived_completion",
    "matching_candidates",
    "optional_candidates",
    "optional_value_type",
]


@dataclass(frozen=True, slots=True)
class DerivedCompletion:
    """A type's derived candidates: ``own``, after those of ``payload``.

    ``payload`` is the value type of an ``Option`` or ``Optional``, whose candidates depend on
    its own ``Complete``. An optional of an optional has none at all.
    """

    own: tuple[str, ...] = ()
    payload: Type | None = None


def optional_value_type(typ: Type) -> Type | None:
    """Return ``T`` of an ``Option[T]`` or ``Optional[T]``, ``None`` for any other type."""
    if is_standard_option_enum(typ) or is_standard_optional_enum(typ):
        return typ.type_args[0]
    return None


def derived_completion(typ: Type, table: TypeTable) -> DerivedCompletion:
    """Return the derived candidates of *typ*.

    An enum offers its members by their value-syntax names (``@name`` when present), omitting
    those with a required field: they need an argument list.
    """
    if (payload := optional_value_type(typ)) is not None:
        own = ("default",) if is_standard_optional_enum(typ) else ()
        return DerivedCompletion(own, payload)
    if isinstance(typ, BoolType):
        return DerivedCompletion(("true", "false"))
    if not isinstance(typ, EnumType):
        return DerivedCompletion()
    return DerivedCompletion(
        tuple(
            spelling
            for member in table.enum_members(typ)
            if all(has_default for _, has_default in table.field_has_default(member))
            for spelling in (
                table.external_name(member).value_names(member.name)[1:] or (member.name,)
            )
        )
    )


def derived_candidates(typ: Type, table: TypeTable) -> tuple[str, ...]:
    """Return every candidate of *typ* when no part of it has a ``Complete`` instance."""
    completion = derived_completion(typ, table)
    if completion.payload is None:
        return completion.own
    value = derived_completion(completion.payload, table)
    return optional_candidates(None if value.payload is not None else value.own, completion.own)


def optional_candidates(
    value: Iterable[str] | None, own: tuple[str, ...], prefix: str = ""
) -> tuple[str, ...]:
    """Return the candidates of an optional: its value type's, then its own.

    Parameters
    ----------
    value:
        The candidates of the value type, already matching *prefix*; ``None`` when that is an
        optional too, so that the whole offers nothing.
    own:
        The optional's own candidates, filtered here. A word among them always means the
        optional's member, so an equal value candidate is dropped.
    prefix:
        The typed start of the word.
    """
    if value is None:
        return ()
    return (*(v for v in value if v not in own), *matching_candidates(own, prefix))


def matching_candidates(candidates: Iterable[str], prefix: str) -> tuple[str, ...]:
    """Return the *candidates* starting with *prefix* and holding no line break."""
    return tuple(
        candidate
        for candidate in candidates
        if candidate.startswith(prefix) and "\n" not in candidate and "\r" not in candidate
    )
