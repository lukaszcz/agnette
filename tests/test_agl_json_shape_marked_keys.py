"""JSON shape selection must not compare unread dictionary keys."""

from unittest.mock import create_autospec

import pytest

from agnette.agl.ir.contracts import DictDecode, DictKeyForm, ScalarDecode, ScalarKind
from agnette.agl.runtime.convert import decode_value
from agnette.agl.runtime.slot_reading import PlanCursor, ReadValue, Slot, SlotText
from agnette.agl.runtime.value_decode import host_param_text_to_json
from agnette.agl.semantics.values import IntValue


def test_equal_unread_entry_keys_can_parse_to_distinct_values() -> None:
    scalar = ScalarDecode(ScalarKind.INT)
    schema = DictDecode(DictKeyForm.ENTRIES, scalar, scalar)
    slot = create_autospec(Slot, instance=True)
    slot.read.side_effect = [ReadValue(IntValue(1), 1), ReadValue(IntValue(2), 2)]
    root = create_autospec(PlanCursor, instance=True)
    key = create_autospec(PlanCursor, instance=True)
    root.structure.return_value = root
    root.key.return_value = key
    root.value.return_value = None
    key.mark.side_effect = lambda text: SlotText(text, slot)

    result = host_param_text_to_json(
        '[{"key":"x","value":10},{"key":"x","value":20}]', schema, cursor=root
    )
    assert result == [
        {"key": ReadValue(IntValue(1), 1), "value": 10},
        {"key": ReadValue(IntValue(2), 2), "value": 20},
    ]
    decode_value(schema, result)

    slot.read.side_effect = [ReadValue(IntValue(1), 1), ReadValue(IntValue(1), 1)]
    duplicate = host_param_text_to_json(
        '[{"key":"x","value":10},{"key":"x","value":20}]', schema, cursor=root
    )
    with pytest.raises(ValueError):
        decode_value(schema, duplicate)
