"""Constructors for standard ``Option`` member-record values."""

from __future__ import annotations

from typing import cast

from agnette.agl.ir.builtin_nominals import BuiltinNominals, resolve_standard_member_name
from agnette.agl.ir.ids import NominalId
from agnette.agl.semantics.values import RecordValue, TextValue, Value


def _member(nominals: BuiltinNominals, name: str, *, declared: bool) -> NominalId:
    """Resolve an ``Option`` member's identity under the selected precedence.

    ``declared`` follows the program's own ``builtin enum Option`` when it
    declares one — the identity a value the language itself produces (an
    ``as?`` result) must carry, matching the type the checker gives that
    expression. The default is the standard representation every host-minted
    contract field uses.
    """
    resolve = nominals.resolve_member if declared else nominals.resolve_standard_member
    return resolve("Option", name)


def some_value(value: Value, *, nominals: BuiltinNominals, declared: bool = False) -> RecordValue:
    """Build an ``Option::Some(value)`` member record."""
    nominal = _member(nominals, "Some", declared=declared)
    return RecordValue(nominal=nominal, fields={"value": value})


def none_value(*, nominals: BuiltinNominals, declared: bool = False) -> RecordValue:
    """Build an ``Option::None`` member record."""
    return RecordValue(nominal=_member(nominals, "None", declared=declared), fields={})


def optional_value(value: Value | None, *, nominals: BuiltinNominals) -> RecordValue:
    """Build the ``Option`` member record of *value*: ``None`` for ``None``, else ``Some``."""
    return none_value(nominals=nominals) if value is None else some_value(value, nominals=nominals)


def option_payload(value: RecordValue, *, nominals: BuiltinNominals) -> Value | None:
    """Return the value an ``Option`` member record carries, or ``None``."""
    if resolve_standard_member_name(value.nominal, "Option", ("Some",), nominals) is None:
        return None
    return value.fields["value"]


def option_text(value: RecordValue, *, nominals: BuiltinNominals) -> str | None:
    """Return the text an ``Option[text]`` member record carries, or ``None``."""
    payload = option_payload(value, nominals=nominals)
    return None if payload is None else cast(TextValue, payload).value
