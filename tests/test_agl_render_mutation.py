"""Rendering remains stable when custom Show implementations mutate containers."""

from collections.abc import Callable, Mapping

import pytest

from agnette.agl.ir.ids import NominalId
from agnette.agl.ir.program import ValueDescriptors
from agnette.agl.ir.show_plans import ShowArray, ShowCustom, ShowDict, ShowPlan
from agnette.agl.runtime.render import render_value
from agnette.agl.semantics.values import (
    ArrayValue,
    DictValue,
    IntValue,
    ShowInstances,
    ShowPosition,
    TextValue,
    Value,
)


class MutatingShows:
    def __init__(self, position: ShowPosition, mutate: Callable[[], None]) -> None:
        self.root = position
        self.mutate = mutate

    def exception_fields(self, nominal: NominalId) -> Mapping[str, ShowPosition]:
        return {}

    def custom_text(self, position: ShowPosition, value: Value) -> str:
        self.mutate()
        return "shown"

    def marker_text(self, position: ShowPosition) -> str:
        return "marker"


@pytest.mark.parametrize("kind", ["array", "text_dict", "other_dict"])
def test_render_snapshots_container_before_show_mutates_it(kind: str) -> None:
    custom = ShowCustom(0)
    value: ArrayValue | DictValue
    node: ShowArray | ShowDict
    if kind == "array":
        array = ArrayValue([IntValue(1), IntValue(2)])
        value = array
        node = ShowArray(custom)
        mutate = array.elements.clear
        expected = '["shown", "shown"]'
    else:
        dictionary = DictValue()
        value = dictionary
        first, second = (
            (TextValue("a"), TextValue("b")) if kind == "text_dict" else (IntValue(1), IntValue(2))
        )
        dictionary.insert(first, IntValue(1))
        dictionary.insert(second, IntValue(2))
        node = ShowDict(None, custom)
        mutate = dictionary.clear
        expected = (
            '{"a": "shown", "b": "shown"}' if kind == "text_dict" else '{1: "shown", 2: "shown"}'
        )
    plan = ShowPlan(node, (), ())
    shown = ShowInstances(NominalId(0), plan, ())
    shows = MutatingShows(ShowPosition(node, (), shown), mutate)
    assert render_value(value, ValueDescriptors({}, {}, {}), shows=shows) == expected
