"""Labels of the cases of a table test."""

from __future__ import annotations

from decimal import Decimal

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import (
    NominalDescriptor,
    NominalKind,
    ValueDescriptors,
    VariantDescriptor,
)
from agnette.agl.modules.ids import ModuleId
from agnette.agl.semantics.values import (
    ArrayValue,
    BoolValue,
    DecimalValue,
    IntValue,
    JsonValue,
    RecordValue,
    TextValue,
    Value,
)
from agnette.agl.testing.labels import case_labels

_MODULE = ModuleId.from_path("suite")
_CASE = NominalId(1)
_COLOR = NominalId(2)
_RED = NominalId(3)
_ROOT = NominalId(4)


def _record(nominal: NominalId, name: str, *fields: str) -> NominalDescriptor:
    return NominalDescriptor(
        nominal=nominal,
        module_id=_MODULE,
        scope_path=(),
        declared_name=name,
        kind=NominalKind.RECORD,
        fields=fields,
    )


_DESCRIPTORS = ValueDescriptors(
    nominals={
        _CASE: _record(_CASE, "Case", "n", "title", "name"),
        _COLOR: NominalDescriptor(
            nominal=_COLOR,
            module_id=_MODULE,
            scope_path=(),
            declared_name="Color",
            kind=NominalKind.ENUM,
            variants=(VariantDescriptor("Red", (), _RED, "Red", ()),),
        ),
        _RED: NominalDescriptor(
            nominal=_RED,
            module_id=_MODULE,
            scope_path=("Color",),
            declared_name="Red",
            kind=NominalKind.RECORD,
        ),
        _ROOT: _record(_ROOT, "Root"),
    },
    functions={},
    exception_field_encodes={},
)


def _labels(*values: Value) -> tuple[str, ...]:
    return case_labels(values, _DESCRIPTORS)


def _case(**fields: Value) -> RecordValue:
    return RecordValue(nominal=_CASE, fields=fields)


def test_a_text_name_field_labels_a_record() -> None:
    value = _case(title=TextValue("first text"), name=TextValue("named"))

    assert _labels(value) == ("named",)


def test_the_first_text_field_labels_a_record_without_a_text_name() -> None:
    value = _case(name=IntValue(1), title=TextValue("first"), other=TextValue("second"))

    assert _labels(value) == ("first",)


def test_a_record_without_text_is_labelled_by_position() -> None:
    assert _labels(_case(n=IntValue(1)), _case(n=IntValue(2))) == ("#1", "#2")


def test_scalars_and_fieldless_enum_values_render_as_interpolated() -> None:
    values = (
        TextValue('say "%{x}"'),
        IntValue(-3),
        DecimalValue(Decimal("2.50")),
        BoolValue(True),
        RecordValue(nominal=_RED),
    )

    assert _labels(*values) == ('say "%{x}"', "-3", "2.5", "true", "Color::Red")


def test_other_values_are_labelled_by_position() -> None:
    values = (ArrayValue([IntValue(1)]), RecordValue(nominal=_ROOT), JsonValue("text"))

    assert _labels(*values) == ("#1", "#2", "#3")


def test_shared_labels_get_their_position() -> None:
    values = (TextValue("1h"), TextValue("5s"), IntValue(7), TextValue("1h"), TextValue("7"))

    assert _labels(*values) == ("1h#1", "5s", "7#3", "1h#4", "7#5")


def test_a_label_taken_by_a_suffix_is_suffixed_too() -> None:
    values = (TextValue("a"), TextValue("a"), TextValue("a#1"))

    assert _labels(*values) == ("a#1", "a#2", "a#1#3")


def test_suffixing_repeats_until_every_label_is_unique() -> None:
    values = (TextValue("a"), TextValue("a"), TextValue("a#1"), TextValue("a#1#3"))

    assert _labels(*values) == ("a#1", "a#2", "a#1#3", "a#1#3#4")


def test_line_and_control_characters_beyond_ascii_are_escaped() -> None:
    value = TextValue("a\x7fb\x85c\x9fd\u2028e\u2029f\xa0")

    assert _labels(value) == ("a\\u007fb\\u0085c\\u009fd\\u2028e\\u2029f\xa0",)


def test_control_characters_are_escaped_as_in_text_literals() -> None:
    value = TextValue('a\nb\tc\rd\x00e\\"')

    assert _labels(value) == ('a\\nb\\tc\\rd\\u0000e\\"',)


def test_labels_equal_after_escaping_are_shared() -> None:
    assert _labels(TextValue("a\nb"), TextValue("a\\nb")) == ("a\\nb#1", "a\\nb#2")


def test_no_cases_have_no_labels() -> None:
    assert _labels() == ()
