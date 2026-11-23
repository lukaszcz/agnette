"""The self-validation check of extern returns against their declared types.

Companions are trusted to return the declared type; under self-validation every return is
checked, and a mismatch raises a catchable ``ExternError`` naming the extern. The program is
``tests/agl/programs/externs/return_validation.agl``, whose accepted cases are corpus scenarios.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from agnette.agl.self_validation import self_validation_enabled
from tests.agl.ir_harness import evaluate_ir_with_externs
from tests.agl.scenario_harness import assert_program_scenario

PROGRAM = Path(__file__).parent / "agl" / "programs" / "externs" / "return_validation.agl"

_REJECTIONS: dict[str, str] = {
    "scalars": (
        "accepted\nrejected text_bad\nrejected int_bad\nrejected int_for_bool\n"
        "rejected decimal_for_int\naccepted\naccepted\nrejected json_bad\naccepted\n"
        "rejected unit_bad\nrejected none_for_text\n"
    ),
    "nominals": (
        "accepted\nrejected point_other\nrejected point_field\nrejected point_dict\n"
        "accepted\naccepted\nrejected slot_arg\naccepted\nrejected slot_as_point\n"
        "rejected slot_scalar\nrejected slot_other\naccepted\nrejected node_bad\n"
        "accepted\naccepted\nrejected unrelated_bad\nrejected exception_for_record\n"
        "accepted\nrejected coded_field\n"
    ),
    "containers": (
        "accepted\nrejected ints_bad\nrejected points_bad\naccepted\nrejected table_value\n"
        "rejected table_key\nrejected table_not_dict\nrejected array_not_array\naccepted\n"
        "rejected function_bad\n"
    ),
    "parameters": (
        "accepted\nrejected make_array\naccepted\nrejected make_slot\naccepted\n"
        "rejected make_one\naccepted\nrejected make_pair\n1\nrejected wild_bad\n"
    ),
    "traits": "a1\nrejected as_b\nrejected non_trait\n",
}


@pytest.fixture(autouse=True)
def _self_validation_on() -> None:
    assert self_validation_enabled()


@pytest.mark.parametrize("mode", _REJECTIONS)
def test_wrong_typed_returns_are_rejected(
    mode: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario: dict[str, Any] = {
        "name": mode,
        "params": {"mode": mode},
        "expect": {"stdout": _REJECTIONS[mode]},
    }
    assert_program_scenario(
        PROGRAM, scenario, lambda: capsys.readouterr().out, tmp_path, monkeypatch, None
    )


def test_cyclic_return_with_growing_phantom_arguments(tmp_path: Path) -> None:
    _, stdout = evaluate_ir_with_externs(
        """\
record Node[T, A, B]
  var kids: array[Node[array[T], B, A]]
  payload: A

extern def cycle() -> Node[int, int, int]
extern def mixed_cycle() -> Node[int, int, text]

print(cycle().kids[0].payload)
try
  let _ignored = mixed_cycle()
  print("accepted")
catch ExternError => print("rejected")
""",
        """\
import agl
from agl import Node


def cycle():
    node = Node(kids=agl.array([]), payload=1)
    node.kids.append(node)
    return node


mixed_cycle = cycle
""",
        tmp_path,
    )
    assert stdout == "1\nrejected\n"
