"""How the cases of a table test are named."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence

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

__all__ = ["case_labels"]


def case_labels(values: Sequence[Value], descriptors: ValueDescriptors) -> tuple[str, ...]:
    """Return the one-line label of each case in *values*, in order.

    A record is labelled by its ``name`` field if that is a text, else by its
    first text field; a text, int, decimal, bool or fieldless enum value by its
    interpolated rendering; any other case by ``#N``, its position counted from 1.
    Control characters and line separators are escaped as in text literals. Cases
    sharing a label each get the suffix ``#N``, repeatedly until all labels
    differ. *descriptors* are those of the values' program.
    """
    enum_members = {
        variant.member
        for descriptor in descriptors.nominals.values()
        for variant in descriptor.variants
    }
    labels = [
        f"#{position}" if label is None else escape_controls(label)
        for position, label in enumerate(
            (_label(value, descriptors, enum_members) for value in values), 1
        )
    ]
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
            for field in (fields.get("name"), *fields.values()):
                if isinstance(field, TextValue):
                    return field.value
            return None
        case RecordValue(nominal=nominal) if nominal not in enum_members:
            return None
        case TextValue() | IntValue() | DecimalValue() | BoolValue() | RecordValue():
            return render_value(value, descriptors)
        case _:
            return None
