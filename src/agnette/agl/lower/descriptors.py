"""Type-descriptor builder for the AgL lowering phase.

``build_type_descriptor`` is the ONLY place that reads a checker ``Type`` to
produce the typeless ``TypeDescriptor`` every ask, exec, cast and type-directed
extern position reads. It derives schema, decode plan and type tree from one
recursion plan, so a type costs one derivation however many positions use it.
``descriptor_id`` content-addresses a descriptor, so modules lowered
independently still agree on one table entry per type; ``merge_descriptors``
adds entries to a table and, under self-validation, checks that equal keys name
equal descriptors.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, MutableMapping

from agnette.agl.ir.contracts import DecodeRecipe, TargetContractRequest, TypeDescriptor
from agnette.agl.ir.ids import DescriptorId
from agnette.agl.ir.validate import InvalidIrError
from agnette.agl.self_validation import self_validation_enabled
from agnette.agl.semantics.type_table import TypeTable
from agnette.agl.semantics.types import Type, UnitType, select_codec
from agnette.agl.type_schema import derive_schema_decode_and_tree

__all__ = ["build_type_descriptor", "descriptor_id", "merge_descriptors"]


def build_type_descriptor(target: Type, type_table: TypeTable) -> TypeDescriptor:
    """Build the descriptor of the concrete type *target*."""
    label = repr(target)
    if isinstance(target, UnitType):
        return TypeDescriptor(label=label, codec="none", decode=None, target=None)
    schema, decode_plan, tree = derive_schema_decode_and_tree(target, type_table)
    codec = select_codec(target.kind)
    assert codec is not None, f"compiler bug: no codec for {label}"
    return TypeDescriptor(
        label=label,
        codec=codec,
        # Key-sorted: decode errors list in a canonical order.
        decode=DecodeRecipe(json.dumps(schema, sort_keys=True), decode_plan.root, decode_plan.defs),
        target=TargetContractRequest(json_schema=json.dumps(schema), type_tree=tree),
        structured_exec=target == type_table.contract_type("ExecResult"),
    )


def descriptor_id(descriptor: TypeDescriptor) -> DescriptorId:
    """Return the content-addressed handle of *descriptor*."""
    return DescriptorId(hashlib.sha256(repr(descriptor).encode()).hexdigest()[:24])


def merge_descriptors(
    table: MutableMapping[DescriptorId, TypeDescriptor],
    entries: Mapping[DescriptorId, TypeDescriptor],
) -> None:
    """Add the entries of *entries* missing from *table*, keeping existing objects.

    Keeping the first object preserves identity-keyed caches across inputs.
    Self-validation checks a shared key names an equal descriptor.
    """
    if self_validation_enabled():
        for key, descriptor in entries.items():
            existing = table.get(key)
            if existing is not None and existing != descriptor:
                raise InvalidIrError(f"descriptor key {key!r} names two different descriptors")
    for key, descriptor in entries.items():
        table.setdefault(key, descriptor)
