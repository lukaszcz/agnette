"""Reading a text by a :mod:`parse plan <agnette.agl.ir.parse_plans>`: the planned slots.

A :class:`PlanCursor` follows a plan alongside the decode schema. A text met at a slot is
first only marked, as a :class:`SlotText`, so that the form of the whole text can be chosen
without running any reader; the chosen form's marks are then read once each.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from agnette.agl.ir.contracts import EncodePlan, TypeDescriptor
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.parse_plans import (
    ParseArray,
    ParseDict,
    ParseFields,
    ParseNode,
    ParseRef,
    ParseSlot,
    ParseVariants,
)
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.ir.type_terms import NominalShape
from agnette.agl.runtime.serialize import encode_value
from agnette.agl.semantics.values import Value
from agnette.agl.type_derivation import derive_finite_encode_plan

__all__ = [
    "Definition",
    "PlanCursor",
    "RefusedText",
    "Slot",
    "SlotEncoder",
    "SlotText",
    "UnreadText",
]


class RefusedText(str):
    """A slot's text that its ``parse`` refused for *reason*: decoded as the string it is."""

    reason: str

    def __new__(cls, text: str, reason: str) -> RefusedText:
        refused = super().__new__(cls, text)
        refused.reason = reason
        return refused


@dataclass(frozen=True, slots=True)
class ReadValue:
    """A typed slot result and its wire form for validation."""

    value: Value
    wire: object


def wire_value(obj: object) -> object:
    """Replace typed slot results with their wire forms for validation."""
    if isinstance(obj, ReadValue):
        return obj.wire
    if isinstance(obj, list):
        return [wire_value(item) for item in obj]
    if isinstance(obj, dict):
        return {key: wire_value(value) for key, value in cast(dict[str, object], obj).items()}
    return obj


class UnreadText(str):
    """A slot's text left unread, no form of the whole text having been chosen."""


class Slot(Protocol):
    """The ``Parse`` value of one slot."""

    def reads_strings(self) -> bool:
        """Whether it reads a string met at the slot."""
        ...

    def read(
        self,
        text: str,
        derived_text: str | None = None,
        *,
        derive: bool = True,
        wrap_cursor: Callable[[PlanCursor | None], PlanCursor | None] | None = None,
    ) -> object:
        """Read *text*, optionally using *derived_text* for its derived reading."""
        ...

    def structure(self) -> PlanCursor | None:
        """The plan of the derived reading of the slot's type."""
        ...


@dataclass(frozen=True, slots=True, eq=False)
class SlotText:
    """A *text* that *slot* is to read."""

    text: str
    slot: Slot

    def __repr__(self) -> str:
        return repr(self.text)


class Definition(Protocol):
    """One definition of a plan."""

    @property
    def node(self) -> ParseNode | None:
        """The node of the type's structure."""
        ...

    def ref(self, index: int) -> Definition:
        """The definition its node names by *index*."""
        ...

    def slot(self) -> Slot:
        """Its ``Parse`` value, as a slot."""
        ...


@dataclass(frozen=True, slots=True)
class PlanCursor:
    """A position in a plan: *node*, never a reference, of *definition*."""

    definition: Definition
    node: ParseNode

    @classmethod
    def at(cls, definition: Definition, node: ParseNode | None) -> PlanCursor | None:
        """The cursor at *node* of *definition*, ``None`` where nothing below is planned."""
        while isinstance(node, ParseRef):
            definition = definition.ref(node.definition)
            node = definition.node
        return None if node is None else cls(definition, node)

    def mark(self, text: str) -> SlotText | None:
        """Mark *text*, met here, for reading if this is a slot whose strings are read."""
        node = self.node
        if not isinstance(node, ParseSlot):
            return None
        slot = self.definition.ref(node.slot).slot()
        return SlotText(text, slot) if slot.reads_strings() else None

    def structure(self) -> PlanCursor | None:
        """The cursor to follow into data that is no text to read."""
        node = self.node
        if not isinstance(node, ParseSlot):
            return self
        return self.definition.ref(node.slot).slot().structure()

    def element(self) -> PlanCursor | None:
        node = self.node
        return self._child(node.element if isinstance(node, ParseArray) else None)

    def key(self) -> PlanCursor | None:
        node = self.node
        return self._child(node.key if isinstance(node, ParseDict) else None)

    def value(self) -> PlanCursor | None:
        node = self.node
        return self._child(node.value if isinstance(node, ParseDict) else None)

    def field(self, name: str) -> PlanCursor | None:
        node = self.node
        fields = node.fields if isinstance(node, ParseFields) else ()
        return self._child(next((child for field, child in fields if field == name), None))

    def member(self, nominal: NominalId) -> PlanCursor | None:
        node = self.node
        variants = node.variants if isinstance(node, ParseVariants) else ()
        return self._child(next((fields for member, fields in variants if member == nominal), None))

    def _child(self, node: ParseNode | None) -> PlanCursor | None:
        return PlanCursor.at(self.definition, node)


class SlotEncoder:
    """Gives a slot's read value its JSON-native form, compiling one plan per type."""

    def __init__(self, shapes: Mapping[NominalId, NominalShape]) -> None:
        self._shapes = shapes
        self._plans: dict[TypeDescriptor, EncodePlan] = {}

    def encode(
        self, value: Value, descriptor: TypeDescriptor, descriptors: ValueDescriptors
    ) -> object:
        if (plan := self._plans.get(descriptor)) is None:
            plan = self._plans[descriptor] = derive_finite_encode_plan(
                descriptor.term, self._shapes
            )
        return encode_value(plan, value, descriptors.exception_field_encodes)
