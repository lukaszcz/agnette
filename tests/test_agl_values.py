"""Equality and hashing contracts of the runtime values in agnette.agl.semantics.values."""

from __future__ import annotations

import decimal

import pytest

# ---------------------------------------------------------------------------
# Constructibility
# ---------------------------------------------------------------------------


def test_unit_value_singleton() -> None:
    """UNIT_VALUE is the singleton UnitValue instance."""
    from agnette.agl.semantics.values import UNIT_VALUE, UnitValue

    assert isinstance(UNIT_VALUE, UnitValue)
    assert UNIT_VALUE == UnitValue()


# ---------------------------------------------------------------------------
# JsonValue eq/hash invariants
# ---------------------------------------------------------------------------


def test_json_value_bool_not_equal_to_int() -> None:
    """JsonValue([True]) != JsonValue([1]) — bool/number conflation is prevented."""
    from agnette.agl.semantics.values import JsonValue

    assert JsonValue([True]) != JsonValue([1])
    assert JsonValue(True) != JsonValue(1)
    assert JsonValue(False) != JsonValue(0)


def test_json_value_numeric_equality() -> None:
    """JsonValue(1) == JsonValue(Decimal('1')) — int and Decimal compare equal."""
    from agnette.agl.semantics.values import JsonValue

    assert JsonValue(1) == JsonValue(decimal.Decimal("1"))
    assert JsonValue(2) == JsonValue(decimal.Decimal("2.0"))


def test_json_value_hash_consistent_with_eq() -> None:
    """JsonValue hash is consistent with eq."""
    from agnette.agl.semantics.values import JsonValue

    jv1 = JsonValue(1)
    jv2 = JsonValue(decimal.Decimal("1"))
    assert jv1 == jv2
    assert hash(jv1) == hash(jv2)

    # bool True hashes differently from int 1
    jvb = JsonValue(True)
    assert jvb != jv1
    # (No hash collision requirement here — just that equal things hash equal.)


@pytest.mark.parametrize(
    ("whole", "same"),
    [
        (2, decimal.Decimal("2.0")),
        (-(10**30), decimal.Decimal("-1e30")),
        (10**5000, decimal.Decimal("1e5000")),
        (-(10**5000), decimal.Decimal("-1.000e5000")),
        ([{"n": 10**5000}], [{"n": decimal.Decimal("10e4999")}]),
    ],
)
def test_equal_int_and_decimal_json_keys_are_one_dict_key(whole: object, same: object) -> None:
    """Equal int and decimal ``json`` numbers, of any size, hash equal and share a dict key."""
    from agnette.agl.semantics.values import DictValue, JsonValue, TextValue

    assert JsonValue(whole) == JsonValue(same)
    assert hash(JsonValue(whole)) == hash(JsonValue(same))
    entries = DictValue()
    entries.insert(JsonValue(whole), TextValue("whole"))
    assert entries.lookup(JsonValue(same)) == TextValue("whole")
    assert not entries.insert(JsonValue(same), TextValue("same"))
    assert len(entries) == 1


def test_json_value_nested_list_eq() -> None:
    """Nested JsonValue list equality follows the same bool/int rules."""
    from agnette.agl.semantics.values import JsonValue

    assert JsonValue([1, 2]) == JsonValue([1, 2])
    assert JsonValue([True, 2]) != JsonValue([1, 2])


def test_json_value_dict_eq() -> None:
    """JsonValue dict equality is key-and-value structural."""
    from agnette.agl.semantics.values import JsonValue

    assert JsonValue({"a": 1}) == JsonValue({"a": 1})
    assert JsonValue({"a": 1}) != JsonValue({"a": 2})
    assert JsonValue({"a": 1}) != JsonValue({"b": 1})


def test_dict_value_first_non_text_key_migrates_existing_text_entries() -> None:
    """Inserting a non-text key into text storage keeps every entry, in order."""
    from agnette.agl.semantics.values import DictValue, IntValue, TextValue

    d = DictValue(entries={"a": IntValue(1), "b": IntValue(2)})
    assert d.insert(IntValue(3), IntValue(3)) is True

    assert [(k, v) for k, v in d.items()] == [
        (TextValue("a"), IntValue(1)),
        (TextValue("b"), IntValue(2)),
        (IntValue(3), IntValue(3)),
    ]
    assert d.lookup(TextValue("b")) == IntValue(2)
    assert d.insert(TextValue("a"), IntValue(9)) is False
    assert d.lookup(TextValue("a")) == IntValue(9)
    assert len(d) == 3


# ---------------------------------------------------------------------------
# DictValue order-insensitive hash (type lives in agnette.agl.semantics.values)
# ---------------------------------------------------------------------------


def test_dict_value_eq_order_insensitive() -> None:
    """DictValue equality is order-insensitive (same keys/values → equal)."""
    from agnette.agl.semantics.values import DictValue, IntValue

    d1 = DictValue(entries={"a": IntValue(1), "b": IntValue(2)})
    d2 = DictValue(entries={"b": IntValue(2), "a": IntValue(1)})
    # Python dicts preserve insertion order, but equality should ignore order.
    assert d1 == d2


def test_dict_value_eq_contract() -> None:
    """DictValue equality works correctly."""
    from agnette.agl.semantics.values import DictValue, IntValue, TextValue

    d1 = DictValue(entries={"x": IntValue(5)})
    d2 = DictValue(entries={"x": IntValue(5)})
    d3 = DictValue(entries={"x": TextValue("5")})
    assert d1 == d2
    assert d1 != d3


def test_dict_value_eq_different_key_sets_is_false() -> None:
    """Two dicts with different key sets are unequal (never reach a per-key compare)."""
    from agnette.agl.semantics.values import DictValue, IntValue

    d1 = DictValue(entries={"a": IntValue(1)})
    d2 = DictValue(entries={"a": IntValue(1), "b": IntValue(2)})
    assert d1 != d2


def test_array_value_eq_self_referential_array_terminates() -> None:
    """Comparing a self-referential array to itself terminates and is true."""
    from agnette.agl.semantics.values import ArrayValue, IntValue

    xs = ArrayValue([IntValue(1)])
    xs.elements.append(xs)  # a genuine self-reference, not just two equal arrays
    assert xs == xs


def test_records_sharing_subtrees_compare_in_linear_time() -> None:
    """Equality of deep diamond-shared records does not re-walk shared subtrees.

    Each level holds the previous one in two fields (``t := Pair(a = t, b = t)``); a walk
    that revisits shared subtrees costs ``2**depth`` and overruns the CPU budget.
    """
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import IntValue, RecordValue

    def diamond(depth: int, leaf: int) -> RecordValue:
        node = RecordValue(nominal=NominalId(1), fields={"tag": IntValue(leaf)})
        for i in range(depth):
            node = RecordValue(
                nominal=NominalId(1), fields={"a": node, "b": node, "tag": IntValue(i)}
            )
        return node

    assert diamond(64, 0) == diamond(64, 0)
    assert diamond(64, 0) != diamond(64, 1)


def test_dict_value_eq_terminates_on_cyclic_dicts() -> None:
    """`==` on two separately-built cyclic dicts is co-inductive and terminates."""
    from agnette.agl.semantics.values import DictValue, IntValue, TextValue

    d1 = DictValue(entries={"tag": IntValue(1)})
    d1.insert(TextValue("self"), d1)
    d2 = DictValue(entries={"tag": IntValue(1)})
    d2.insert(TextValue("self"), d2)

    assert d1 == d2

    d3 = DictValue(entries={"tag": IntValue(2)})
    d3.insert(TextValue("self"), d3)
    assert d1 != d3


# ---------------------------------------------------------------------------
# RecordValue eq/hash contract (type lives in agnette.agl.semantics.values)
# ---------------------------------------------------------------------------


def test_record_value_eq() -> None:
    """RecordValue equality considers nominal identity and fields.

    A record naming a different declaration is NOT equal, whether or not the
    two declarations render under the same spelling.
    """
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import IntValue, RecordValue

    nom_a = NominalId(1)
    nom_b = NominalId(2)

    r1 = RecordValue(nominal=nom_a, fields={"x": IntValue(1)})
    r2 = RecordValue(nominal=nom_a, fields={"x": IntValue(1)})
    # Another declaration → not equal.
    r3 = RecordValue(nominal=nom_b, fields={"x": IntValue(1)})
    # Same nominal, different fields → not equal.
    r5 = RecordValue(nominal=nom_a, fields={"x": IntValue(2)})

    assert r1 == r2
    assert r1 != r3  # different declaration
    assert r1 != r5  # different fields


def test_constructor_value_eq_and_hash() -> None:
    """ConstructorValue equality considers its record nominal."""
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import ConstructorValue

    nom_a = NominalId(1)
    nom_b = NominalId(2)

    c1 = ConstructorValue(nominal=nom_a)
    c2 = ConstructorValue(nominal=nom_a)
    # Another declaration → not equal.
    c3 = ConstructorValue(nominal=nom_b)
    # A repeated value with the same identity remains equal.
    c4 = ConstructorValue(nominal=nom_a)

    assert c1 == c2
    assert hash(c1) == hash(c2)
    assert c1 != c3  # different declaration
    assert c1 == c4


def test_record_value_eq_with_json_payload() -> None:
    """RecordValue equality is consistent with JsonValue eq (numerically equal payloads)."""
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import JsonValue, RecordValue

    nom = NominalId(1)
    r1 = RecordValue(nominal=nom, fields={"v": JsonValue(1)})
    r2 = RecordValue(nominal=nom, fields={"v": JsonValue(decimal.Decimal("1"))})
    # JsonValue(1) == JsonValue(Decimal("1")), so records are equal.
    assert r1 == r2


# ---------------------------------------------------------------------------
# RecordValue eq/hash (type lives in agnette.agl.semantics.values)
# ---------------------------------------------------------------------------


def test_enum_value_eq() -> None:
    """RecordValue equality considers member nominal identity and fields."""
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import RecordValue

    nom_color = NominalId(1)
    nom_shape = NominalId(2)

    e1 = RecordValue(nominal=nom_color, fields={})
    e2 = RecordValue(nominal=nom_color, fields={})
    # Distinct member nominals are not equal.
    e3 = RecordValue(nominal=nom_shape, fields={})
    # A repeated member nominal remains equal.
    e5 = RecordValue(nominal=nom_color, fields={})

    assert e1 == e2
    assert e1 != e3
    assert e1 == e5


# ---------------------------------------------------------------------------
# ExceptionValue eq/hash (type lives in agnette.agl.semantics.values)
# ---------------------------------------------------------------------------


def test_exception_value_eq() -> None:
    """ExceptionValue equality considers nominal identity and fields."""
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import ExceptionValue, TextValue

    nom_err = NominalId(1)
    nom_err2 = NominalId(2)

    ex1 = ExceptionValue(nominal=nom_err, fields={"message": TextValue("oops")})
    ex2 = ExceptionValue(nominal=nom_err, fields={"message": TextValue("oops")})
    # Another declaration → not equal.
    ex3 = ExceptionValue(nominal=nom_err2, fields={"message": TextValue("oops")})

    assert ex1 == ex2
    assert ex1 != ex3


# ---------------------------------------------------------------------------
# ArrayValue (type lives in agnette.agl.semantics.values)
# ---------------------------------------------------------------------------


def test_array_value_eq() -> None:
    """ArrayValue equality compares elements structurally."""
    from agnette.agl.semantics.values import ArrayValue, IntValue

    lv1 = ArrayValue(elements=[IntValue(1), IntValue(2)])
    lv2 = ArrayValue(elements=[IntValue(1), IntValue(2)])
    lv3 = ArrayValue(elements=[IntValue(1)])

    assert lv1 == lv2
    assert lv1 != lv3


# ---------------------------------------------------------------------------
# Unhashability: ArrayValue, DictValue, RecordValue, ExceptionValue
# ---------------------------------------------------------------------------


def test_array_dict_record_enum_exception_hash_raises() -> None:
    """Every mutable-payload value type raises TypeError on hash() — never a stable hash."""
    from agnette.agl.ir.ids import NominalId
    from agnette.agl.semantics.values import (
        ArrayValue,
        DictValue,
        ExceptionValue,
        IntValue,
        RecordValue,
        TextValue,
    )

    nom = NominalId(1)
    values: tuple[object, ...] = (
        ArrayValue(elements=[IntValue(1)]),
        DictValue(entries={"a": IntValue(1)}),
        RecordValue(nominal=nom, fields={"x": IntValue(1)}),
        RecordValue(nominal=nom, fields={}),
        ExceptionValue(
            nominal=NominalId(2),
            fields={"message": TextValue("oops")},
        ),
    )
    for value in values:
        with pytest.raises(TypeError):
            hash(value)


def test_json_eq_compares_numbers_and_bools_by_value_but_not_with_each_other() -> None:
    """``json_eq`` equates numerically equal numbers and keeps bools distinct from them."""
    from agnette.agl.semantics.values import json_eq, json_hash

    assert json_eq(1, decimal.Decimal("1")) is True
    assert json_hash(1) == json_hash(decimal.Decimal("1.0"))
    assert json_eq(True, 1) is False
    assert json_eq(1, True) is False
    assert json_eq(True, False) is False
    assert json_eq({"x": [True]}, {"x": [False]}) is False
    assert json_eq({"x": [True]}, {"x": [True]}) is True


def test_ir_closure_value_identity_equality() -> None:
    """IrClosureValue uses identity-based equality (__eq__ = self is other)."""
    from agnette.agl.ir.ids import FunctionId
    from agnette.agl.semantics.values import IrClosureValue

    v = IrClosureValue(function_id=FunctionId(0), captures=())
    # Same object is equal to itself
    assert v == v
    # Different object (even with same content) is not equal
    other = IrClosureValue(function_id=FunctionId(0), captures=())
    assert v != other
    assert v != 42


def test_ir_closure_value_is_an_identity_set_member() -> None:
    """IrClosureValue set membership is by identity."""
    from agnette.agl.ir.ids import FunctionId
    from agnette.agl.semantics.values import IrClosureValue

    v = IrClosureValue(function_id=FunctionId(0), captures=())
    s: set[IrClosureValue] = {v}
    assert v in s
    assert IrClosureValue(function_id=FunctionId(0), captures=()) not in s
