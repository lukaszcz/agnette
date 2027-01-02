"""Typed access to what dataclasses declare."""

from __future__ import annotations

from dataclasses import Field, fields, is_dataclass
from typing import cast

_FIELD_NAMES: dict[type[object], tuple[str, ...]] = {}


def field_names(value: object) -> tuple[str, ...]:
    """Return the names of the fields of *value*, an instance of a dataclass; else none."""
    cls = type(value)
    names = _FIELD_NAMES.get(cls)
    if names is None:
        declared = cast("tuple[Field[object], ...]", fields(value)) if is_dataclass(value) else ()
        names = _FIELD_NAMES[cls] = tuple(field.name for field in declared)
    return names
