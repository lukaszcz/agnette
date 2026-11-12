"""Runtime behavior of an opaque trait value: rendering, copying, identity, and data boundaries."""

from __future__ import annotations

import pytest

from agnette.agl.ir.builtin_nominals import BuiltinNominals
from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import NominalDescriptor, NominalKind, ValueDescriptors
from agnette.agl.modules.ids import ENTRY_ID
from agnette.agl.runtime.boundary import (
    decode_boundary_value,
    encode_boundary_value,
    synthesize_nominal_classes,
)
from agnette.agl.runtime.render import render_value
from agnette.agl.runtime.serialize import (
    AglNonDataValue,
    WalkTags,
    value_to_json_obj,
    value_to_trace_json_obj,
)
from agnette.agl.semantics.copying import deep_copy_value, shallow_copy_value
from agnette.agl.semantics.values import ArrayValue, IntValue, TraitValue

_NOMINAL = NominalId(1)
_DESCRIPTORS = ValueDescriptors(
    nominals={
        _NOMINAL: NominalDescriptor(
            nominal=_NOMINAL,
            module_id=ENTRY_ID,
            scope_path=("Kit",),
            declared_name="Show",
            kind=NominalKind.RECORD,
            fields=("show",),
            field_json_names=("show",),
            is_trait=True,
        )
    },
    functions={},
    exception_field_encodes={},
)


def _trait() -> TraitValue:
    return TraitValue(_NOMINAL, {"show": IntValue(1)})


def test_renders_opaquely_by_scoped_name() -> None:
    assert render_value(_trait(), _DESCRIPTORS) == "<Kit::Show>"
    assert render_value(ArrayValue([_trait()]), _DESCRIPTORS) == "[<Kit::Show>]"


def test_copies_share_the_handle() -> None:
    trait = _trait()
    container = ArrayValue([trait])

    assert shallow_copy_value(trait) is trait
    assert deep_copy_value(trait) is trait
    copied = deep_copy_value(container)
    assert isinstance(copied, ArrayValue)
    assert copied.elements[0] is trait


def test_has_identity_equality_only() -> None:
    assert _trait() != _trait()
    trait = _trait()
    assert trait == trait


def test_is_not_data() -> None:
    with pytest.raises(AglNonDataValue):
        value_to_json_obj(_trait(), tags=WalkTags(member_tags={}, field_names={}))
    traced = value_to_trace_json_obj(_trait(), _DESCRIPTORS, BuiltinNominals(declared={}))
    assert isinstance(traced, str)


def test_crosses_the_boundary_as_an_opaque_handle() -> None:
    synthesize_nominal_classes(_DESCRIPTORS.nominals.values())
    trait = _trait()

    handle = encode_boundary_value(trait, _DESCRIPTORS)
    again = encode_boundary_value(trait, _DESCRIPTORS)

    assert decode_boundary_value(handle) is trait
    assert handle == again
    assert hash(handle) == hash(again)
    assert handle != encode_boundary_value(_trait(), _DESCRIPTORS)
    assert not hasattr(handle, "show")
    assert handle != 1
    assert type(handle).__name__ in repr(handle)
    with pytest.raises(TypeError):
        type(handle)()
    with pytest.raises(AttributeError):
        handle.other = 1
