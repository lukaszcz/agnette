"""The extern return check walks only what the declared type constrains."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from agnette.agl.ir.type_terms import (
    ArrayTerm,
    DictTerm,
    ScalarKind,
    ScalarTerm,
    TypeTerm,
    UnknownTerm,
)
from agnette.agl.runtime.return_check import ExpectedReturn, ReturnMismatch, check_return
from agnette.agl.semantics.values import ArrayValue, DictValue, IntValue, TextValue, Value

_INT = ScalarTerm(ScalarKind.INT)
_TEXT = ScalarTerm(ScalarKind.TEXT)


class _Untouchable(list[Value]):
    """A list whose elements the check must never read."""

    def __iter__(self) -> Iterator[Value]:
        raise AssertionError("elements of an unknown type were read")


def _check(value: Value, term: TypeTerm) -> None:
    check_return(value, ExpectedReturn(term, {}, {}))


def test_an_array_of_an_unknown_type_is_not_read() -> None:
    array = ArrayValue(_Untouchable([IntValue(1)]))
    _check(array, ArrayTerm(UnknownTerm()))
    _check(DictValue({"k": array}), DictTerm(_TEXT, ArrayTerm(UnknownTerm())))
    _check(IntValue(1), UnknownTerm())


def test_a_mismatch_names_where_it_is() -> None:
    nested = ArrayValue([ArrayValue([IntValue(1), TextValue("x")])])
    with pytest.raises(ReturnMismatch, match=r"element 1 of element 0"):
        _check(nested, ArrayTerm(ArrayTerm(_INT)))
    with pytest.raises(ReturnMismatch, match=r"value for key 'k'"):
        _check(DictValue({"k": TextValue("x")}), DictTerm(_TEXT, _INT))


def test_a_scalar_root_is_checked_directly() -> None:
    _check(IntValue(1), _INT)
    with pytest.raises(ReturnMismatch):
        _check(TextValue("x"), _INT)


def _token_keyed() -> DictValue:
    table = DictValue()
    table.insert(IntValue(1), TextValue("a"))
    return table


def test_a_dict_with_non_text_keys_is_checked_by_key_and_value() -> None:
    _check(_token_keyed(), DictTerm(_INT, _TEXT))
    _check(_token_keyed(), DictTerm(UnknownTerm(), UnknownTerm()))
    for term in (DictTerm(_TEXT, _TEXT), DictTerm(_INT, _INT)):
        with pytest.raises(ReturnMismatch):
            _check(_token_keyed(), term)
