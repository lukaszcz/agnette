"""Value-syntax dictionary keys resolve before duplicate checks."""

from unittest.mock import create_autospec

from agnette.agl.ir.contracts import DictDecode, DictKeyForm, ScalarDecode, ScalarKind
from agnette.agl.runtime.slot_reading import PlanCursor, ReadValue, Slot, SlotText
from agnette.agl.runtime.value_decode import host_param_text_to_json
from agnette.agl.semantics.values import IntValue


def test_quoted_and_numeric_keys_remain_distinct_after_parsing() -> None:
    scalar = ScalarDecode(ScalarKind.INT)
    schema = DictDecode(DictKeyForm.OBJECT_STRINGIFIED, scalar, scalar)
    slot = create_autospec(Slot, instance=True)
    slot.read.return_value = ReadValue(IntValue(2), 2)
    root = create_autospec(PlanCursor, instance=True)
    key = create_autospec(PlanCursor, instance=True)
    root.structure.return_value = root
    root.key.return_value = key
    root.value.return_value = None
    key.mark.side_effect = lambda text: SlotText(text, slot)

    assert host_param_text_to_json('{"1":10, 1:20}', schema, cursor=root) == {
        "2": 10,
        "1": 20,
    }
    slot.read.side_effect = [ReadValue(IntValue(2), 2), ReadValue(IntValue(3), 3)]
    assert host_param_text_to_json('{"1":10, "1":20}', schema, cursor=root) == {
        "2": 10,
        "3": 20,
    }
