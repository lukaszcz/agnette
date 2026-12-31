"""Shared runtime ``%{name}`` string interpolation."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Final, TypeAlias

from agnette.util.ident import is_identifier

__all__ = [
    "INTERP_OPEN",
    "INTERP_TRIGGER",
    "Hole",
    "InterpolationError",
    "Literal",
    "Segment",
    "interp",
    "interp_segments",
    "split_template",
]

INTERP_TRIGGER: Final[str] = "%"
INTERP_OPEN: Final[str] = f"{INTERP_TRIGGER}{{"


@dataclass(frozen=True, slots=True)
class Literal:
    """A verbatim portion of an interpolation template."""

    text: str


@dataclass(frozen=True, slots=True)
class Hole:
    """A named interpolation hole and its trigger offset in the template."""

    name: str
    offset: int = field(default=0, compare=False)


Segment: TypeAlias = Literal | Hole


#: How a message words each error kind, around the ``%{...}`` text it concerns.
_PROBLEMS: Final[dict[str, str]] = {
    "unterminated hole": "'{hole}' has no closing brace",
    "invalid hole name": "'{hole}' does not name a variable; expected '%{{NAME}}'",
    "missing variable": "'{hole}' has no value; no variable of that name is set",
}


class InterpolationError(ValueError):
    """A malformed interpolation template or unavailable interpolation value."""

    kind: str
    text: str
    offset: int
    context: str | None

    def __init__(self, kind: str, text: str, offset: int) -> None:
        self.kind = kind
        self.text = text
        self.offset = offset
        # Callers that interpolate several templates in a row set *context* to
        # say which one failed; the offset alone is ambiguous across them.
        self.context = None
        hole = text if text.startswith(INTERP_OPEN) else f"{INTERP_OPEN}{text}}}"
        super().__init__(_PROBLEMS[kind].format(hole=hole))

    def __str__(self) -> str:
        message = super().__str__()
        return f"{message} ({self.context})" if self.context else message


def split_template(text: str) -> list[Segment]:
    """Split *text* into literal and named-hole segments; malformed holes raise."""
    # Every construct the scan recognises — a ``%{`` hole and its ``\%{``
    # escape — contains the trigger, so text without one is wholly literal.
    if INTERP_TRIGGER not in text:
        return [Literal(text)] if text else []

    segments: list[Segment] = []
    literal: list[str] = []
    position = 0

    def add_literal(part: str) -> None:
        if part:
            literal.append(part)

    def flush_literal() -> None:
        if literal:
            segments.append(Literal("".join(literal)))
            literal.clear()

    while position < len(text):
        # Jump straight to the next trigger; everything before it is literal.
        trigger = text.find(INTERP_TRIGGER, position)
        if trigger == -1:
            add_literal(text[position:])
            break
        if not text.startswith(INTERP_OPEN, trigger):
            add_literal(text[position : trigger + 1])
            position = trigger + 1
        elif trigger > position and text[trigger - 1] == "\\":
            # The backslash is still unconsumed, so this ``%{`` is escaped.
            add_literal(text[position : trigger - 1])
            add_literal(INTERP_OPEN)
            position = trigger + len(INTERP_OPEN)
        else:
            end = text.find("}", trigger + len(INTERP_OPEN))
            if end == -1:
                raise InterpolationError("unterminated hole", text[trigger:], trigger)
            name = text[trigger + len(INTERP_OPEN) : end]
            if not is_identifier(name):
                raise InterpolationError("invalid hole name", name, trigger)
            add_literal(text[position:trigger])
            flush_literal()
            segments.append(Hole(name, trigger))
            position = end + 1

    flush_literal()
    return segments


def interp_segments(segments: Iterable[Segment], variables: Mapping[str, str]) -> str:
    """Render *segments*, resolving each named hole from *variables*; an absent one raises."""
    parts: list[str] = []
    for segment in segments:
        if isinstance(segment, Literal):
            parts.append(segment.text)
        elif segment.name in variables:
            parts.append(variables[segment.name])
        else:
            raise InterpolationError("missing variable", segment.name, segment.offset)
    return "".join(parts)


def interp(template: str, variables: Mapping[str, str]) -> str:
    """Strictly interpolate named holes in *template* from *variables*."""
    return interp_segments(split_template(template), variables)
