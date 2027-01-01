"""Typed access to what dataclasses declare."""

from __future__ import annotations

from dataclasses import Field, fields, is_dataclass
from typing import cast


def field_names(value: object) -> tuple[str, ...]:
    """Return the names of the fields of *value*, a dataclass or an instance; else none."""
    if not is_dataclass(value):
        return ()
    return tuple(field.name for field in cast("tuple[Field[object], ...]", fields(value)))
