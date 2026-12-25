"""How the cases of a table test are named."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence
from typing import cast

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.runtime.render import render_value
from agnette.agl.semantics.values import (
    BoolValue,
    DecimalValue,
    IntValue,
    RecordValue,
    TextValue,
    Value,
)
from agnette.agl.value_syntax.lexical import escape_controls

__all__ = ["case_labels", "labelling_field"]


def labelling_field(value: Value) -> str | None:
    """The field whose text labels *value*: ``name`` if a text, else the first text one."""
    if not isinstance(value, RecordValue):
        return None
    fields = value.fields
    return next(
        (name for name in ("name", *fields) if isinstance(fields.get(name), TextValue)), None
    )


def case_labels(
    values: Sequence[Value],
    descriptors: ValueDescriptors,
    shown: Sequence[str | None] | None = None,
) -> tuple[str, ...]:
    """Return the one-line label of each case in *values*, in order.

    *shown* holds the text of each case that a ``show`` names, ``None`` for the others.
    Among those, a record is labelled by its :func:`labelling_field`;
    a text, int, decimal, bool or fieldless enum value by its interpolated rendering;
    any other case by ``#N``, its position counted from 1.
    Control characters and line separators are escaped as in text literals. Cases
    sharing a label each get the suffix ``#N``, repeatedly until all labels
    differ. *descriptors* are those of the values' program.
    """
    enum_members = {
        variant.member
        for descriptor in descriptors.nominals.values()
        for variant in descriptor.variants
    }
    labels: list[str] = []
    for position, (value, text) in enumerate(
        zip(values, shown or (None,) * len(values), strict=True), 1
    ):
        label = _label(value, descriptors, enum_members) if text is None else text
        labels.append(f"#{position}" if label is None else escape_controls(label))
    suffixed: set[int] = set()
    while len(set(labels)) < len(labels):
        shared = Counter(labels)
        for index, label in enumerate(labels):
            if shared[label] > 1 and index not in suffixed:
                suffixed.add(index)
                labels[index] = f"{label}#{index + 1}"
    return tuple(labels)


def _label(
    value: Value, descriptors: ValueDescriptors, enum_members: Collection[NominalId]
) -> str | None:
    match value:
        case RecordValue(fields=fields) if fields:
            field = labelling_field(value)
            return None if field is None else cast(TextValue, fields[field]).value
        case RecordValue(nominal=nominal) if nominal not in enum_members:
            return None
        case TextValue() | IntValue() | DecimalValue() | BoolValue() | RecordValue():
            return render_value(value, descriptors)
        case _:
            return None
